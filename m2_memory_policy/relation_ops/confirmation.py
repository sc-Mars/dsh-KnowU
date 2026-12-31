"""Persistent one-time preview -> confirm tokens for relation merge/split/rollback.

Same discipline as the M3 archive confirmation authority (hashed tokens, server-side
binding, expiry, single-use, JSONL ledger) living in M2 so the policy layer never
imports M3.
"""

from __future__ import annotations

import copy
import hashlib
import hmac
import json
import math
import os
import secrets
import threading
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Mapping

from m1_memory_core.storage import (
    Actor,
    Clock,
    StorageError,
    SystemClock,
    canonical_json,
    parse_rfc3339_utc,
    sha256_hex,
    to_rfc3339_millis,
)

from .errors import RelationOpsError


@dataclass(frozen=True)
class RelationConfirmationRef:
    preview_id: str
    token_ref: str
    confirmed_by: str
    confirmed_at: str
    expires_at: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "preview_id": self.preview_id,
            "token_ref": self.token_ref,
            "confirmed_by": self.confirmed_by,
            "confirmed_at": self.confirmed_at,
            "expires_at": self.expires_at,
        }

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> "RelationConfirmationRef":
        if not isinstance(raw, Mapping):
            raise RelationOpsError("E_RELATION_CONFIRMATION_INVALID", "confirmation must be an object")
        values = {
            "preview_id": raw.get("preview_id"),
            "token_ref": raw.get("token_ref"),
            "confirmed_by": raw.get("confirmed_by"),
            "confirmed_at": raw.get("confirmed_at"),
            "expires_at": raw.get("expires_at"),
        }
        missing = [key for key in ("preview_id", "token_ref", "confirmed_by", "confirmed_at") if not values[key]]
        if missing:
            raise RelationOpsError(
                "E_RELATION_CONFIRMATION_INVALID",
                "confirmation fields are incomplete",
                details={"missing": missing},
            )
        return cls(
            preview_id=str(values["preview_id"]),
            token_ref=str(values["token_ref"]),
            confirmed_by=str(values["confirmed_by"]),
            confirmed_at=str(values["confirmed_at"]),
            expires_at=None if values["expires_at"] is None else str(values["expires_at"]),
        )


class RelationConfirmationAuthority:
    """Append-only JSONL ledger of preview/confirm/applied records (token hashes only)."""

    def __init__(
        self,
        ledger_path: str | Path,
        *,
        ttl_seconds: float,
        clock: Clock | None = None,
    ) -> None:
        if (
            isinstance(ttl_seconds, bool)
            or not isinstance(ttl_seconds, (int, float))
            or not math.isfinite(float(ttl_seconds))
            or float(ttl_seconds) <= 0
        ):
            raise ValueError("ttl_seconds must be a finite number > 0")
        self._ledger_path = Path(ledger_path)
        self._ttl_seconds = float(ttl_seconds)
        self._clock = clock or SystemClock()
        self._lock = threading.RLock()
        self._previews: dict[str, dict[str, Any]] = {}
        self._confirmations: dict[str, dict[str, Any]] = {}
        self._load_ledger()

    @property
    def ledger_path(self) -> Path:
        return self._ledger_path

    # ------------------------------------------------------------------ preview
    def create_preview(
        self,
        *,
        action: str,
        tool: str,
        binding: Mapping[str, Any],
    ) -> tuple[str, str, str]:
        if action not in ("merge", "split", "rollback"):
            raise RelationOpsError("E_RELATION_CONFIRMATION_INVALID", "unsupported relation action")
        if not isinstance(tool, str) or not tool.strip():
            raise RelationOpsError("E_RELATION_CONFIRMATION_INVALID", "tool must be non-empty")
        if not isinstance(binding, Mapping):
            raise RelationOpsError("E_RELATION_CONFIRMATION_INVALID", "binding must be an object")
        normalized_binding = copy.deepcopy(dict(binding))
        binding_hash = sha256_hex(canonical_json(normalized_binding))
        now = self._clock.now()
        preview_id = f"rpreview:{secrets.token_hex(8)}"
        raw_token = secrets.token_urlsafe(32)
        expires_at = to_rfc3339_millis(now + timedelta(seconds=self._ttl_seconds))
        record = {
            "kind": "preview",
            "preview_id": preview_id,
            "action": action,
            "tool": tool,
            "binding": normalized_binding,
            "binding_hash": binding_hash,
            "token_hash": sha256_hex(raw_token),
            "created_at": to_rfc3339_millis(now),
            "expires_at": expires_at,
        }
        with self._lock:
            self._append(record)
            self._previews[preview_id] = {
                "preview_id": preview_id,
                "action": action,
                "tool": tool,
                "binding": normalized_binding,
                "binding_hash": binding_hash,
                "token_hash": record["token_hash"],
                "created_at": record["created_at"],
                "expires_at": expires_at,
                "confirmation": None,
                "applied": None,
            }
        return preview_id, raw_token, expires_at

    def get_preview(self, preview_id: str) -> dict[str, Any] | None:
        if not isinstance(preview_id, str) or not preview_id:
            return None
        with self._lock:
            preview = self._previews.get(preview_id)
            return copy.deepcopy(preview) if preview is not None else None

    def token_hash_matches(self, preview: Mapping[str, Any], raw_token: str) -> bool:
        if not isinstance(raw_token, str) or not raw_token:
            return False
        expected = preview.get("token_hash")
        if not isinstance(expected, str):
            return False
        return hmac.compare_digest(sha256_hex(raw_token), expected)

    # ------------------------------------------------------------------ confirm
    def confirm(
        self,
        preview_id: str,
        raw_token: str,
        confirmed_by: str,
        *,
        confirmed_at: str | None = None,
    ) -> RelationConfirmationRef:
        if (
            not isinstance(confirmed_by, str)
            or not confirmed_by.startswith("user:")
            or len(confirmed_by.strip()) <= len("user:")
        ):
            raise RelationOpsError(
                "E_RELATION_CONFIRMATION_REQUIRED",
                "confirmed_by must identify a user (user:<id>)",
                details={"field": "confirmed_by"},
            )
        if not isinstance(raw_token, str) or not raw_token:
            raise RelationOpsError("E_RELATION_CONFIRM_TOKEN_INVALID", "confirmation token is missing")
        now = self._clock.now()
        with self._lock:
            preview = self._previews.get(preview_id)
            if preview is None:
                raise RelationOpsError("E_RELATION_CONFIRM_TOKEN_INVALID", "unknown preview_id")
            if not self.token_hash_matches(preview, raw_token):
                raise RelationOpsError("E_RELATION_CONFIRM_TOKEN_INVALID", "confirmation token does not match preview")
            existing = preview.get("confirmation")
            if existing is not None:
                ref = RelationConfirmationRef.from_dict(existing)
                if ref.confirmed_by != confirmed_by:
                    raise RelationOpsError(
                        "E_RELATION_CONFIRMATION_CONFLICT",
                        "preview already confirmed by another user",
                    )
                # Idempotent retry: returning the existing confirmation (even past
                # expiry) lets the service replay the first applied result.
                return ref
            if now >= parse_rfc3339_utc(str(preview["expires_at"])):
                raise RelationOpsError("E_RELATION_CONFIRM_TOKEN_INVALID", "confirmation preview expired")
            stamp = confirmed_at or to_rfc3339_millis(now)
            try:
                parse_rfc3339_utc(stamp)
            except ValueError as exc:
                raise RelationOpsError("E_RELATION_CONFIRMATION_INVALID", "confirmed_at must be RFC3339 UTC") from exc
            token_ref = f"rconfirm:{secrets.token_hex(8)}"
            confirmation = {
                "preview_id": preview_id,
                "token_ref": token_ref,
                "confirmed_by": confirmed_by,
                "confirmed_at": stamp,
                "expires_at": preview["expires_at"],
            }
            self._append({"kind": "confirm", **confirmation})
            preview["confirmation"] = confirmation
            self._confirmations[token_ref] = dict(confirmation)
            return RelationConfirmationRef(
                preview_id=preview_id,
                token_ref=token_ref,
                confirmed_by=confirmed_by,
                confirmed_at=stamp,
                expires_at=str(preview["expires_at"]),
            )

    # ------------------------------------------------------------------ verify
    def verify(
        self,
        ref: RelationConfirmationRef | Mapping[str, Any] | None,
        *,
        action: str,
        tool: str,
        binding_hash: str,
        actor: Actor | None = None,
    ) -> dict[str, Any]:
        if ref is None:
            raise RelationOpsError("E_RELATION_CONFIRMATION_REQUIRED", "confirmation is required")
        if isinstance(ref, Mapping):
            ref = RelationConfirmationRef.from_dict(ref)
        if not isinstance(ref, RelationConfirmationRef):
            raise RelationOpsError("E_RELATION_CONFIRMATION_INVALID", "confirmation must be a relation confirmation")
        now = self._clock.now()
        with self._lock:
            confirmed = self._confirmations.get(ref.token_ref)
            if confirmed is None:
                raise RelationOpsError("E_RELATION_CONFIRM_TOKEN_INVALID", "confirmation reference is unknown")
            preview = self._previews.get(str(confirmed.get("preview_id")))
            if preview is None:
                raise RelationOpsError("E_RELATION_CONFIRM_TOKEN_INVALID", "confirmation preview is missing")
            if (
                ref.preview_id != confirmed.get("preview_id")
                or ref.confirmed_by != confirmed.get("confirmed_by")
                or ref.confirmed_at != confirmed.get("confirmed_at")
            ):
                raise RelationOpsError("E_RELATION_CONFIRMATION_INVALID", "confirmation reference fields do not match")
            if actor is not None:
                actor_id = actor.id if actor.id.startswith("user:") else f"user:{actor.id}"
                if actor.kind != "user" or actor_id != confirmed.get("confirmed_by"):
                    raise RelationOpsError(
                        "E_RELATION_CONFIRMATION_INVALID",
                        "confirming user does not match the write actor",
                        details={"actor_kind": actor.kind},
                    )
            if preview.get("action") != action or preview.get("tool") != tool:
                raise RelationOpsError("E_RELATION_CONFIRM_TOKEN_INVALID", "confirmation action/tool does not match")
            if preview.get("binding_hash") != binding_hash:
                raise RelationOpsError("E_RELATION_CONFIRM_TOKEN_INVALID", "confirmation binding does not match")
            if preview.get("applied") is None and now >= parse_rfc3339_utc(str(preview.get("expires_at"))):
                raise RelationOpsError("E_RELATION_CONFIRM_TOKEN_INVALID", "confirmation expired")
            return copy.deepcopy(preview)

    # ------------------------------------------------------------------ applied
    def mark_applied(
        self,
        ref: RelationConfirmationRef | Mapping[str, Any],
        *,
        op_id: str,
        receipt: Mapping[str, Any],
    ) -> None:
        if isinstance(ref, Mapping):
            ref = RelationConfirmationRef.from_dict(ref)
        now = to_rfc3339_millis(self._clock.now())
        with self._lock:
            preview = self._previews.get(ref.preview_id)
            if preview is None:
                raise RelationOpsError("E_RELATION_CONFIRM_TOKEN_INVALID", "confirmation preview is missing")
            existing = preview.get("applied")
            if isinstance(existing, Mapping):
                if existing.get("op_id") == op_id:
                    return
                raise RelationOpsError(
                    "E_RELATION_CONFIRMATION_CONFLICT",
                    "confirmation token was already applied to another operation",
                    details={"op_id": existing.get("op_id")},
                )
            applied = {"op_id": op_id, "receipt": copy.deepcopy(dict(receipt)), "at": now}
            self._append(
                {
                    "kind": "applied",
                    "preview_id": ref.preview_id,
                    "token_ref": ref.token_ref,
                    "op_id": op_id,
                    "receipt": applied["receipt"],
                    "at": now,
                }
            )
            preview["applied"] = applied

    # ------------------------------------------------------------------ internals
    def _append(self, record: Mapping[str, Any]) -> None:
        self._ledger_path.parent.mkdir(parents=True, exist_ok=True)
        line = (canonical_json(dict(record)) + "\n").encode("utf-8")
        with open(self._ledger_path, "ab") as handle:
            handle.write(line)
            handle.flush()
            os.fsync(handle.fileno())

    def _load_ledger(self) -> None:
        if not self._ledger_path.is_file():
            return
        try:
            data = self._ledger_path.read_bytes()
        except OSError:
            return
        for raw_line in data.splitlines():
            try:
                record = json.loads(raw_line.decode("utf-8"))
            except (UnicodeDecodeError, ValueError):
                continue
            if not isinstance(record, dict):
                continue
            kind = record.get("kind")
            if kind == "preview":
                preview_id = record.get("preview_id")
                if not isinstance(preview_id, str) or not preview_id:
                    continue
                self._previews[preview_id] = {
                    "preview_id": preview_id,
                    "action": record.get("action"),
                    "tool": record.get("tool"),
                    "binding": record.get("binding") or {},
                    "binding_hash": record.get("binding_hash"),
                    "token_hash": record.get("token_hash"),
                    "created_at": record.get("created_at"),
                    "expires_at": record.get("expires_at"),
                    "confirmation": None,
                    "applied": None,
                }
            elif kind == "confirm":
                preview_id = record.get("preview_id")
                preview = self._previews.get(str(preview_id))
                token_ref = record.get("token_ref")
                if preview is None or not isinstance(token_ref, str) or not token_ref:
                    continue
                confirmation = {
                    "preview_id": preview_id,
                    "token_ref": token_ref,
                    "confirmed_by": record.get("confirmed_by"),
                    "confirmed_at": record.get("confirmed_at"),
                    "expires_at": preview.get("expires_at"),
                }
                preview["confirmation"] = confirmation
                self._confirmations[token_ref] = dict(confirmation)
            elif kind == "applied":
                preview_id = record.get("preview_id")
                preview = self._previews.get(str(preview_id))
                if preview is None:
                    continue
                preview["applied"] = {
                    "op_id": record.get("op_id"),
                    "receipt": record.get("receipt") or {},
                    "at": record.get("at"),
                }
