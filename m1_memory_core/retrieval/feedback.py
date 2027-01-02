"""Feedback attribution, idempotency, rate limiting and non-blocking receipts."""

from __future__ import annotations

import json
import math
import re
import secrets
import sqlite3
from typing import Any, Mapping

from ..storage import canonical_json, sha256_hex
from .actions import (
    QueryAction,
    load_action,
    pending_count,
    receipt_query_id,
    remove_pending,
)
from .cache import DerivedCache
from .errors import RetrievalError
from .models import FeedbackEvent
from .settings import RetrievalSettings

_EFFECTS = ("helped", "referenced", "irrelevant", "wrong")
_LEN_200_RE = re.compile(r"^.{0,200}$", re.DOTALL)
_IDEMPOTENCY_KEY_RE = re.compile(r"^.{8,128}$", re.DOTALL)


def _now_ts(clock: Any) -> float:
    return clock.now().timestamp()


def _text_limit(value: Any, name: str) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str) or _LEN_200_RE.fullmatch(value) is None:
        raise RetrievalError(
            "invalid_argument", f"{name} must be a string of at most 200 characters"
        )
    return value


def _id_list(value: Any, name: str) -> list[str]:
    if value is None:
        return []
    if isinstance(value, (str, bytes)) or not isinstance(value, (list, tuple)):
        raise RetrievalError("invalid_argument", f"{name} must be an array of node ids")
    ordered: list[str] = []
    seen: set[str] = set()
    for item in value:
        if not isinstance(item, str) or not item.strip():
            raise RetrievalError("invalid_argument", f"{name} entries must be non-empty strings")
        if item not in seen:
            seen.add(item)
            ordered.append(item)
    return ordered


def _confidence(value: Any) -> float | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise RetrievalError("invalid_argument", "confidence must be a number within [0, 1]")
    number = float(value)
    if not math.isfinite(number) or number < 0.0 or number > 1.0:
        raise RetrievalError("invalid_argument", "confidence must be a number within [0, 1]")
    return number


class FeedbackProcessor:
    """The single attribution/ledger pipeline shared by memory_feedback and piggyback."""

    def __init__(
        self,
        cache: DerivedCache,
        settings: RetrievalSettings,
        clock: Any,
        port: Any | None,
    ) -> None:
        self._cache = cache
        self._settings = settings
        self._clock = clock
        self._port = port
        self.attributed_events = 0

    def process(self, request: Any, *, server_session_id: str | None = None) -> dict[str, Any]:
        if not isinstance(request, Mapping):
            raise RetrievalError("invalid_argument", "feedback must be an object")
        try:
            connection = self._cache.connect()
        except (sqlite3.Error, OSError) as exc:
            raise RetrievalError(
                "retrieval_unavailable",
                "feedback runtime store is unavailable",
                {"engine_code": type(exc).__name__},
            ) from exc
        try:
            with connection:
                return self._process(connection, request, server_session_id)
        finally:
            connection.close()

    def _resolve_action(
        self,
        connection: sqlite3.Connection,
        scene_id: str,
        query_id_raw: Any,
        rcpt_raw: Any,
        now_ts: float,
    ) -> tuple[QueryAction, str | None]:
        query_id = query_id_raw
        rcpt = rcpt_raw
        if query_id is not None and (not isinstance(query_id, str) or not query_id.strip()):
            raise RetrievalError("invalid_argument", "query_id must be a non-empty string")
        if rcpt is not None and (not isinstance(rcpt, str) or not rcpt.strip()):
            raise RetrievalError("invalid_argument", "rcpt must be a non-empty string")
        if query_id is None and rcpt is None:
            raise RetrievalError(
                "query_id_required", "feedback requires query_id or rcpt from a recent retrieval"
            )
        resolved_from_rcpt: str | None = None
        if rcpt is not None:
            resolved_from_rcpt = receipt_query_id(connection, rcpt)
            if resolved_from_rcpt is None:
                raise RetrievalError("feedback_unattributed", "receipt is unknown or expired")
            if query_id is not None and resolved_from_rcpt != query_id:
                raise RetrievalError(
                    "feedback_receipt_mismatch", "query_id and rcpt refer to different retrievals"
                )
        effective_query_id = query_id if query_id is not None else resolved_from_rcpt
        action = load_action(connection, str(effective_query_id))
        if action is None:
            raise RetrievalError("feedback_unattributed", "query_id is unknown")
        if now_ts >= action.expires_at:
            raise RetrievalError("feedback_unattributed", "query_id is expired")
        if scene_id != action.scene_id:
            raise RetrievalError(
                "feedback_receipt_mismatch", "scene_id does not match the exposure scene"
            )
        return action, rcpt

    def _process(
        self,
        connection: sqlite3.Connection,
        request: Mapping[str, Any],
        server_session_id: str | None,
    ) -> dict[str, Any]:
        now_ts = _now_ts(self._clock)
        scene_id = request.get("scene_id")
        if not isinstance(scene_id, str) or not scene_id.strip():
            raise RetrievalError("feedback_scene_required", "scene_id is required for feedback")
        action, rcpt = self._resolve_action(
            connection,
            scene_id,
            request.get("query_id"),
            request.get("rcpt"),
            now_ts,
        )
        used = _id_list(request.get("used"), "used")
        unused = _id_list(request.get("unused"), "unused")
        rejected = _id_list(request.get("rejected"), "rejected")
        union_ids: list[str] = []
        seen: set[str] = set()
        for item in (*used, *unused, *rejected):
            if item not in seen:
                seen.add(item)
                union_ids.append(item)
        if not union_ids:
            raise RetrievalError("feedback_ids_required", "at least one node id is required")
        if len(union_ids) > self._settings.feedback_max_ids_per_request:
            raise RetrievalError(
                "feedback_ids_too_many",
                "too many node ids in one feedback request",
                {"max_ids": self._settings.feedback_max_ids_per_request},
            )
        effect = request.get("effect")
        if effect is None:
            effect = "helped"
        if not isinstance(effect, str) or effect not in _EFFECTS:
            raise RetrievalError(
                "invalid_argument", "effect must be one of helped|referenced|irrelevant|wrong"
            )
        evidence = _text_limit(request.get("evidence"), "evidence")
        reason = _text_limit(request.get("reason"), "reason")
        confidence = _confidence(request.get("confidence"))
        idempotency_raw = request.get("idempotency_key")
        if idempotency_raw is not None:
            if not isinstance(idempotency_raw, str) or _IDEMPOTENCY_KEY_RE.fullmatch(idempotency_raw) is None:
                raise RetrievalError(
                    "invalid_argument", "idempotency_key must be a string of 8..128 characters"
                )
        client_session = request.get("session_id")
        if client_session is not None and (
            not isinstance(client_session, str) or not client_session.strip()
        ):
            raise RetrievalError("invalid_argument", "session_id must be a non-empty string")
        exposure = set(action.exposure_ids())
        if (
            isinstance(client_session, str)
            and action.session_id
            and client_session != action.session_id
        ):
            exposure = set()
        skipped: list[dict[str, Any]] = []
        for node_id in union_ids:
            if node_id not in exposure:
                skipped.append({"card_id": node_id, "reason": "not_recently_exposed"})
        att_used = [node_id for node_id in used if node_id in exposure]
        att_unused = [node_id for node_id in unused if node_id in exposure]
        att_rejected = [node_id for node_id in rejected if node_id in exposure]
        attributable: list[str] = []
        for item in (*att_used, *att_unused, *att_rejected):
            if item not in attributable:
                attributable.append(item)
        if not attributable:
            raise RetrievalError(
                "feedback_unattributed",
                "no feedback ids belong to this retrieval exposure",
                {"skipped": skipped},
            )
        session_scope = action.session_id or client_session or ""
        scene_key = f"{action.scene_id}|{session_scope}"
        if idempotency_raw is not None:
            key_source = {"kind": "explicit", "key": idempotency_raw}
        else:
            key_source = {
                "kind": "derived",
                "query_id": action.query_id,
                "used": sorted(used),
                "unused": sorted(unused),
                "rejected": sorted(rejected),
                "effect": effect,
                "evidence": evidence or "",
            }
        idem_key = sha256_hex(
            canonical_json(
                {
                    "scene": action.scene_id,
                    "session": session_scope,
                    "source": key_source,
                }
            )
        )
        existing = connection.execute(
            "SELECT * FROM feedback_receipts WHERE idem_key = ?", (idem_key,)
        ).fetchone()
        if existing is not None and float(existing["expires_at"]) > now_ts:
            try:
                cached = json.loads(existing["receipt"])
            except (TypeError, ValueError):
                cached = None
            if isinstance(cached, dict):
                cached["idempotent_replay"] = True
                cached["duplicate"] = True
                cached["pending_feedback"] = {
                    "count": pending_count(
                        connection,
                        action.query_id,
                        now_ts,
                        self._settings.pending_window_seconds,
                    )
                }
                return cached
        count_row = connection.execute(
            "SELECT COUNT(*) AS n FROM feedback_requests WHERE scene_key = ? AND request_at >= ?",
            (scene_key, now_ts - self._settings.feedback_rate_limit_window_seconds),
        ).fetchone()
        if int(count_row["n"]) >= self._settings.feedback_rate_limit_max_requests:
            oldest_row = connection.execute(
                "SELECT MIN(request_at) AS oldest FROM feedback_requests "
                "WHERE scene_key = ? AND request_at >= ?",
                (scene_key, now_ts - self._settings.feedback_rate_limit_window_seconds),
            ).fetchone()
            oldest = float(oldest_row["oldest"] or now_ts)
            retry_after = max(
                1,
                math.ceil(
                    oldest
                    + self._settings.feedback_rate_limit_window_seconds
                    - now_ts
                ),
            )
            raise RetrievalError(
                "feedback_rate_limited",
                "feedback rate limit exceeded",
                {"retry_after_s": retry_after},
            )
        connection.execute(
            "INSERT INTO feedback_requests(scene_key, request_at) VALUES (?, ?)",
            (scene_key, now_ts),
        )
        connection.execute(
            "DELETE FROM feedback_requests WHERE request_at < ?",
            (now_ts - max(self._settings.feedback_rate_limit_window_seconds, self._settings.exposure_window_seconds),),
        )
        event = FeedbackEvent(
            feedback_event_id="fbev_" + secrets.token_hex(16),
            scene_id=action.scene_id,
            query_id=action.query_id,
            rcpt=rcpt,
            used=tuple(att_used),
            unused=tuple(att_unused),
            rejected=tuple(att_rejected),
            effect=effect,
            evidence=evidence,
            reason=reason,
            confidence=confidence,
            idempotency_key=idempotency_raw,
            client_session_id=client_session,
            server_session_id=server_session_id or action.session_id,
        )
        port_result: Mapping[str, Any] = {}
        error_code: str | None = None
        if self._port is None:
            error_code = "feedback_failed"
        else:
            try:
                raw_result = self._port.apply_feedback(event)
                if isinstance(raw_result, Mapping):
                    port_result = raw_result
                else:
                    error_code = "feedback_failed"
            except RetrievalError as exc:
                error_code = exc.code
            except Exception:  # noqa: BLE001 - feedback failures never block retrieval
                error_code = "feedback_failed"
        if not error_code:
            if "ok" in port_result and not port_result["ok"]:
                error_code = str(port_result.get("error_code") or "feedback_failed")
            elif port_result.get("error_code"):
                error_code = str(port_result.get("error_code"))
        applied = not error_code
        our_recorded = {
            "used": len(att_used),
            "unused": len(att_unused),
            "rejected": len(att_rejected),
        }
        recorded_raw = port_result.get("recorded")
        if applied:
            recorded = (
                dict(recorded_raw)
                if isinstance(recorded_raw, Mapping)
                else our_recorded
            )
        else:
            recorded = {"used": 0, "unused": 0, "rejected": 0}
        skipped_all = list(skipped)
        port_skipped = port_result.get("skipped")
        if isinstance(port_skipped, (list, tuple)):
            skipped_all.extend(list(port_skipped))
        pending_value = 0
        if applied:
            remove_pending(connection, action.query_id, attributable)
            self.attributed_events += 1
            pending_value = pending_count(
                connection,
                action.query_id,
                now_ts,
                self._settings.pending_window_seconds,
            )
        else:
            pending_value = pending_count(
                connection,
                action.query_id,
                now_ts,
                self._settings.pending_window_seconds,
            )
        receipt: dict[str, Any] = {
            "ok": applied,
            "applied": applied,
            "recorded": recorded,
            "skipped": skipped_all,
            "nodes_touched": int(port_result.get("nodes_touched") or 0) if applied else 0,
            "edges_strengthened": int(port_result.get("edges_strengthened") or 0) if applied else 0,
            "edges_weakened": int(port_result.get("edges_weakened") or 0) if applied else 0,
            "observe_only": bool(port_result.get("observe_only", False)),
            "error_code": error_code,
            "duplicate": bool(port_result.get("duplicate", False)),
            "idempotent_replay": False,
            "pending_feedback": {"count": pending_value},
        }
        # Additive receipt-only observability: pass the engine receipt's inline weight /
        # not-effective fields through unchanged; they are never part of any ledger row.
        port_channel_deltas = port_result.get("channel_deltas")
        if isinstance(port_channel_deltas, (list, tuple)):
            receipt["channel_deltas"] = [
                dict(item) for item in port_channel_deltas if isinstance(item, Mapping)
            ]
        port_reasons = port_result.get("not_effective_reasons")
        if isinstance(port_reasons, Mapping):
            receipt["not_effective_reasons"] = {
                str(key): list(value) if isinstance(value, (list, tuple)) else []
                for key, value in port_reasons.items()
            }
        connection.execute(
            "INSERT OR REPLACE INTO feedback_receipts(idem_key, scene_key, created_at, expires_at, receipt) "
            "VALUES (?, ?, ?, ?, ?)",
            (
                idem_key,
                scene_key,
                now_ts,
                now_ts + self._settings.feedback_idempotency_window_seconds,
                json.dumps(receipt, ensure_ascii=False),
            ),
        )
        return receipt
