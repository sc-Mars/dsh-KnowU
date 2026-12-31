"""Engine-issued preview -> confirm tokens with server-side binding, expiry and single use."""

from __future__ import annotations

import hashlib
import hmac
import json
import math
import os
import secrets
import threading
from datetime import timedelta
from pathlib import Path
from typing import Any, Mapping, Sequence

from m1_memory_core.storage import (
    Actor,
    Clock,
    ConfirmationRef,
    StorageError,
    SystemClock,
    canonical_json,
    parse_rfc3339_utc,
    sha256_hex,
    to_rfc3339_millis,
)


class ConfirmationAuthority:
    """Persists preview/confirm/consume records (token hashes only) under the bank logs dir."""

    def __init__(self, bank_dir: str | Path, *, ttl_seconds: float, clock: Clock | None = None) -> None:
        if (
            isinstance(ttl_seconds, bool)
            or not isinstance(ttl_seconds, (int, float))
            or not math.isfinite(float(ttl_seconds))
            or float(ttl_seconds) <= 0
        ):
            raise ValueError("ttl_seconds must be a finite number > 0")
        self._bank_dir = Path(bank_dir)
        self._ttl_seconds = float(ttl_seconds)
        self._clock = clock or SystemClock()
        self._ledger_path = self._bank_dir / "logs" / "archive-confirmations.jsonl"
        self._lock = threading.RLock()
        self._previews: dict[str, dict[str, Any]] = {}
        self._confirmations: dict[str, dict[str, Any]] = {}
        self._consumed: set[str] = set()
        self._load_ledger()

    @property
    def ledger_path(self) -> Path:
        return self._ledger_path

    def create_preview(
        self,
        *,
        action: str,
        target_kind: str,
        target_ids: Sequence[str],
    ) -> tuple[str, str, str]:
        if action not in ("archive",):
            raise StorageError("E_ARCHIVE_CONFIRMATION_INVALID", "unsupported confirmation action")
        normalized_ids = sorted({str(item) for item in target_ids})
        now = self._clock.now()
        preview_id = f"preview:{secrets.token_hex(8)}"
        raw_token = secrets.token_urlsafe(32)
        expires_at = to_rfc3339_millis(now + timedelta(seconds=self._ttl_seconds))
        record = {
            "kind": "preview",
            "preview_id": preview_id,
            "action": action,
            "target_kind": target_kind,
            "target_ids": normalized_ids,
            "token_hash": sha256_hex(raw_token),
            "created_at": to_rfc3339_millis(now),
            "expires_at": expires_at,
        }
        with self._lock:
            self._append(record)
            self._previews[preview_id] = {
                "preview_id": preview_id,
                "action": action,
                "target_kind": target_kind,
                "target_ids": normalized_ids,
                "token_hash": record["token_hash"],
                "created_at": record["created_at"],
                "expires_at": expires_at,
                "confirmation_ref": None,
            }
        return preview_id, raw_token, expires_at

    def confirm(
        self,
        preview_id: str,
        raw_token: str,
        confirmed_by: str,
        *,
        confirmed_at: str | None = None,
    ) -> ConfirmationRef:
        if not isinstance(confirmed_by, str) or not confirmed_by.startswith("user:") or len(confirmed_by) <= 5:
            raise StorageError(
                "E_ARCHIVE_FORBIDDEN", "confirmed_by must identify a real user (user:<id>)"
            )
        if not isinstance(raw_token, str) or not raw_token:
            raise StorageError("E_ARCHIVE_CONFIRMATION_INVALID", "confirmation token is missing")
        now = self._clock.now()
        with self._lock:
            preview = self._previews.get(preview_id)
            if preview is None:
                raise StorageError("E_ARCHIVE_CONFIRMATION_INVALID", "unknown preview_id")
            if now >= parse_rfc3339_utc(preview["expires_at"]):
                raise StorageError("E_ARCHIVE_CONFIRMATION_INVALID", "confirmation preview expired")
            if not hmac.compare_digest(sha256_hex(raw_token), preview["token_hash"]):
                raise StorageError("E_ARCHIVE_CONFIRMATION_INVALID", "confirmation token does not match preview")
            existing = preview.get("confirmation_ref")
            if existing is not None:
                existing_ref = self._normalize_confirmation_ref(existing, preview_id)
                if existing_ref.confirmed_by != confirmed_by:
                    raise StorageError("E_ARCHIVE_CONFIRMATION_INVALID", "preview already confirmed by another user")
                return existing_ref
            stamp = confirmed_at or to_rfc3339_millis(now)
            parse_rfc3339_utc(stamp)
            token_ref = f"confirm:{secrets.token_hex(8)}"
            record = {
                "kind": "confirm",
                "preview_id": preview_id,
                "token_ref": token_ref,
                "confirmed_by": confirmed_by,
                "confirmed_at": stamp,
            }
            self._append(record)
            confirmed = {
                "preview_id": preview_id,
                "token_ref": token_ref,
                "confirmed_by": confirmed_by,
                "confirmed_at": stamp,
                "expires_at": preview["expires_at"],
            }
            confirmation_ref = ConfirmationRef(
                preview_id=preview_id, confirmed_by=confirmed_by, confirmed_at=stamp, token_ref=token_ref
            )
            preview["confirmation_ref"] = confirmation_ref
            self._confirmations[token_ref] = confirmed
            return confirmation_ref

    def verify_and_consume(
        self,
        ref: ConfirmationRef | Mapping[str, Any] | None,
        *,
        action: str,
        target_kind: str,
        target_ids: Sequence[str],
        actor: Actor,
    ) -> dict[str, Any]:
        if ref is None:
            raise StorageError("E_ARCHIVE_CONFIRMATION_REQUIRED", "人工归档需要用户确认凭证")
        if isinstance(ref, Mapping):
            ref = ConfirmationRef.from_dict(ref)
        if not isinstance(ref, ConfirmationRef):
            raise StorageError("E_ARCHIVE_CONFIRMATION_INVALID", "confirmation must be a ConfirmationRef")
        now = self._clock.now()
        with self._lock:
            confirmed = self._confirmations.get(ref.token_ref)
            if confirmed is None:
                raise StorageError("E_ARCHIVE_CONFIRMATION_INVALID", "confirmation reference is unknown or forged")
            preview = self._previews.get(confirmed["preview_id"])
            if preview is None:
                raise StorageError("E_ARCHIVE_CONFIRMATION_INVALID", "confirmation preview is missing")
            if (
                ref.preview_id != confirmed["preview_id"]
                or ref.confirmed_by != confirmed["confirmed_by"]
                or ref.confirmed_at != confirmed["confirmed_at"]
            ):
                raise StorageError("E_ARCHIVE_CONFIRMATION_INVALID", "confirmation reference fields do not match")
            if actor.kind != "user":
                raise StorageError(
                    "E_ARCHIVE_FORBIDDEN",
                    "Agent/program cannot stand in for the user's archive confirmation",
                    details={"actor_kind": actor.kind},
                )
            if actor.id != confirmed["confirmed_by"] and f"user:{actor.id}" != confirmed["confirmed_by"]:
                raise StorageError("E_ARCHIVE_CONFIRMATION_INVALID", "confirming user does not match the actor")
            if ref.token_ref in self._consumed:
                raise StorageError("E_ARCHIVE_CONFIRMATION_INVALID", "confirmation token was already consumed")
            if preview["action"] != action:
                raise StorageError("E_ARCHIVE_CONFIRMATION_INVALID", "confirmation action does not match")
            if preview["target_kind"] != target_kind:
                raise StorageError("E_ARCHIVE_CONFIRMATION_INVALID", "confirmation target kind does not match")
            if sorted({str(item) for item in target_ids}) != preview["target_ids"]:
                raise StorageError("E_ARCHIVE_CONFIRMATION_INVALID", "confirmation target set does not match")
            if now >= parse_rfc3339_utc(confirmed["expires_at"]):
                raise StorageError("E_ARCHIVE_CONFIRMATION_INVALID", "confirmation expired")
            self._append(
                {
                    "kind": "consume",
                    "preview_id": confirmed["preview_id"],
                    "token_ref": ref.token_ref,
                    "at": to_rfc3339_millis(now),
                }
            )
            self._consumed.add(ref.token_ref)
            return dict(confirmed)

    # ------------------------------------------------------------------ internals
    @staticmethod
    def _normalize_confirmation_ref(existing: Any, preview_id: str) -> ConfirmationRef:
        """Accept both in-memory dict entries and reloaded ConfirmationRef values."""

        if isinstance(existing, ConfirmationRef):
            normalized = existing
        elif isinstance(existing, Mapping):
            normalized = ConfirmationRef.from_dict(existing)
        else:
            raise StorageError(
                "E_ARCHIVE_CONFIRMATION_INVALID",
                "stored confirmation reference is invalid",
            )
        if (
            normalized.preview_id != preview_id
            or not normalized.confirmed_by
            or not normalized.confirmed_at
            or not normalized.token_ref
        ):
            raise StorageError(
                "E_ARCHIVE_CONFIRMATION_INVALID",
                "stored confirmation reference is invalid",
            )
        return normalized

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
                    "target_kind": record.get("target_kind"),
                    "target_ids": list(record.get("target_ids") or []),
                    "token_hash": record.get("token_hash"),
                    "created_at": record.get("created_at"),
                    "expires_at": record.get("expires_at"),
                    "confirmation_ref": None,
                }
            elif kind == "confirm":
                preview_id = record.get("preview_id")
                preview = self._previews.get(preview_id)
                token_ref = record.get("token_ref")
                if preview is None or not isinstance(token_ref, str) or not token_ref:
                    continue
                confirmed = {
                    "preview_id": preview_id,
                    "token_ref": token_ref,
                    "confirmed_by": record.get("confirmed_by"),
                    "confirmed_at": record.get("confirmed_at"),
                    "expires_at": preview.get("expires_at"),
                }
                self._confirmations[token_ref] = confirmed
                preview["confirmation_ref"] = ConfirmationRef(
                    preview_id=preview_id,
                    confirmed_by=str(record.get("confirmed_by")),
                    confirmed_at=str(record.get("confirmed_at")),
                    token_ref=token_ref,
                )
            elif kind == "consume":
                token_ref = record.get("token_ref")
                if isinstance(token_ref, str):
                    self._consumed.add(token_ref)
