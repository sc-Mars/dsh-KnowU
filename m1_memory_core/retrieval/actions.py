"""Query action metadata, exposure receipts, drill-down pending sets and hint envelopes."""

from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass, field
from typing import Any, Sequence

from .cache import is_legacy_action_payload, sanitize_action_payload

_HINT_REQUIRED = ["scene_id", "query_id", "used|unused|rejected"]
_HINT_OPTIONAL = ["rcpt", "effect", "evidence", "reason", "confidence", "idempotency_key"]


@dataclass
class QueryAction:
    query_id: str
    scene_id: str
    session_id: str | None
    created_at: float
    expires_at: float
    payload: dict[str, Any] = field(default_factory=dict)

    def exposure_ids(self) -> list[str]:
        return list(self.payload.get("exposure_ids") or [])

    def match_meta(self, node_id: str) -> dict[str, Any] | None:
        matches = self.payload.get("matches") or {}
        if node_id not in matches:
            return None
        return dict(matches[node_id])

    def query_terms(self) -> tuple[str, ...]:
        return tuple(self.payload.get("query_terms") or ())


def _dumps(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), sort_keys=True)


def insert_action(conn: sqlite3.Connection, action: QueryAction) -> None:
    payload = (
        sanitize_action_payload(action.payload)
        if is_legacy_action_payload(action.payload)
        else action.payload
    )
    conn.execute(
        "INSERT INTO query_actions(query_id, scene_id, session_id, created_at, expires_at, payload) "
        "VALUES (?, ?, ?, ?, ?, ?)",
        (
            action.query_id,
            action.scene_id,
            action.session_id,
            action.created_at,
            action.expires_at,
            _dumps(payload),
        ),
    )


def update_action_payload(conn: sqlite3.Connection, action: QueryAction) -> None:
    payload = sanitize_action_payload(action.payload)
    conn.execute(
        "UPDATE query_actions SET payload = ?, expires_at = ? WHERE query_id = ?",
        (_dumps(payload), action.expires_at, action.query_id),
    )


def load_action(conn: sqlite3.Connection, query_id: str) -> QueryAction | None:
    row = conn.execute(
        "SELECT * FROM query_actions WHERE query_id = ?", (query_id,)
    ).fetchone()
    if row is None:
        return None
    try:
        payload = json.loads(row["payload"])
    except (TypeError, ValueError):
        payload = {}
    if not isinstance(payload, dict):
        payload = {}
    elif is_legacy_action_payload(payload):
        # Never re-persist or expose legacy raw query fields in memory; the
        # startup migration owns adoption into the process-local context cache.
        payload = sanitize_action_payload(payload)
    return QueryAction(
        query_id=str(row["query_id"]),
        scene_id=str(row["scene_id"]),
        session_id=row["session_id"],
        created_at=float(row["created_at"]),
        expires_at=float(row["expires_at"]),
        payload=payload,
    )


def register_exposure_receipt(
    conn: sqlite3.Connection,
    *,
    rcpt: str,
    action: QueryAction,
) -> None:
    conn.execute(
        "INSERT OR REPLACE INTO exposure_receipts(rcpt, query_id, scene_id, session_id, created_at, expires_at) "
        "VALUES (?, ?, ?, ?, ?, ?)",
        (rcpt, action.query_id, action.scene_id, action.session_id, action.created_at, action.expires_at),
    )


def receipt_query_id(conn: sqlite3.Connection, rcpt: str) -> str | None:
    row = conn.execute(
        "SELECT query_id FROM exposure_receipts WHERE rcpt = ?", (rcpt,)
    ).fetchone()
    return None if row is None else str(row["query_id"])


def register_pending(conn: sqlite3.Connection, query_id: str, node_id: str, now_ts: float) -> None:
    conn.execute(
        "INSERT OR IGNORE INTO query_pending(query_id, node_id, read_at) VALUES (?, ?, ?)",
        (query_id, node_id, now_ts),
    )


def remove_pending(conn: sqlite3.Connection, query_id: str, node_ids: Sequence[str]) -> None:
    for node_id in set(node_ids):
        conn.execute(
            "DELETE FROM query_pending WHERE query_id = ? AND node_id = ?",
            (query_id, node_id),
        )


def pending_node_ids(
    conn: sqlite3.Connection,
    query_id: str,
    now_ts: float,
    window_seconds: int,
) -> list[str]:
    cutoff = now_ts - window_seconds
    rows = conn.execute(
        "SELECT node_id FROM query_pending WHERE query_id = ? AND read_at >= ? "
        "ORDER BY read_at, node_id",
        (query_id, cutoff),
    ).fetchall()
    return [str(row["node_id"]) for row in rows]


def pending_count(
    conn: sqlite3.Connection,
    query_id: str,
    now_ts: float,
    window_seconds: int,
) -> int:
    return len(pending_node_ids(conn, query_id, now_ts, window_seconds))


def build_pending_envelope(
    node_ids: Sequence[str],
    hint_max_pending: int,
    *,
    include_hint: bool = True,
) -> dict[str, Any]:
    count = len(node_ids)
    shown = list(node_ids[:hint_max_pending])
    envelope: dict[str, Any] = {
        "count": count,
        "shown_ids": shown,
        "hint_max_pending": hint_max_pending,
    }
    if include_hint:
        envelope["feedback_hint"] = {
            "tool": "memory_feedback",
            "required": list(_HINT_REQUIRED),
            "optional": list(_HINT_OPTIONAL),
            "text": (
                f"有 {count} 条节点内容待反馈：请调用 memory_feedback（scene_id、query_id、"
                "used/unused/rejected），或在下次检索时捎带 feedback；不反馈不影响后续查询。"
            ),
        }
    envelope["shown_ids_truncated"] = count > len(shown)
    return envelope


def pending_envelope_for(
    conn: sqlite3.Connection,
    action: QueryAction,
    now_ts: float,
    settings: Any,
) -> dict[str, Any]:
    node_ids = pending_node_ids(
        conn, action.query_id, now_ts, settings.pending_window_seconds
    )
    return build_pending_envelope(node_ids, settings.hint_max_pending)
