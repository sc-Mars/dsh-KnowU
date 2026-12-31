"""Feedback ledger write handlers and read store (feedback_events / edge_exposure_state).

T-1829 minimal M1 increment (authorized by the T-1829 manager decision, option A):
* ``FeedbackApplyOp`` inserts the append-only ``feedback_events`` ledger row FIRST and then
  applies planned U/A/P deltas through the existing related-delta write path in the same
  SQLite transaction (the ledger row and every edge change commit or roll back together).
* ``FeedbackExposureSyncOp`` rebuilds the derived ``edge_exposure_state`` cache (upsert only,
  never deletes).
* ``FeedbackLedgerStore`` exposes read-only queries used by M2 replay/idempotency.

No DDL/migration/schema/trigger change and no behavioural change to existing operations.
"""

from __future__ import annotations

import json
import math
from typing import Any, Mapping, Sequence

from .errors import StorageError
from .pure import state_hash
from .store_log import StoreLogDraft
from .stores import _read
from .write_common import OpOutcome, TxEnv
from .write_edges import (
    _append_related_delta,
    _load_events,
    _load_snapshot,
    _require_edge,
    _write_snapshot,
)
from .replay import fold_related_events

_CHANNELS = ("U", "A", "P")
_JSON_LIST_FIELDS = ("used_ids", "unused_ids", "rejected_ids", "channel_deltas", "evidence")
_JSON_OPTIONAL_LIST_FIELDS = ("exposed_snapshot",)
_JSON_OBJECTFIELDS = ("params_snapshot", "attribution")


def _json_text(value: Any, field: str) -> str:
    try:
        return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    except (TypeError, ValueError) as exc:  # pragma: no cover - defensive
        raise StorageError("E_FEEDBACK_EVENT_INVALID", "反馈账本字段无法序列化为 JSON", details={"field": field}) from exc


def _require_non_empty(value: Any, field: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise StorageError(
            "E_FEEDBACK_EVENT_INVALID", "反馈账本字段必须是非空字符串", details={"field": field}
        )
    return value


def _require_mapping(value: Any, field: str) -> Mapping[str, Any]:
    if not isinstance(value, Mapping):
        raise StorageError("E_FEEDBACK_EVENT_INVALID", "反馈账本字段必须是对象", details={"field": field})
    return value


def _optional_str(value: Any, field: str) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise StorageError("E_FEEDBACK_EVENT_INVALID", "反馈账本字段必须是字符串或 null", details={"field": field})
    return value


def _feedback_row_to_record(row: Any) -> dict[str, Any]:
    def _loads(name: str, default: Any = None) -> Any:
        raw = row[name]
        if raw is None:
            return default
        return json.loads(raw)

    return {
        "seq": int(row["seq"]),
        "event_id": row["event_id"],
        "idempotency_key": row["idempotency_key"],
        "scene_id": row["scene_id"],
        "session_id": row["session_id"],
        "query_id": row["query_id"],
        "rcpt": row["rcpt"],
        "effect": row["effect"],
        "tier": row["tier"],
        "direction": row["direction"],
        "used_ids": _loads("used_ids", []),
        "unused_ids": _loads("unused_ids", []),
        "rejected_ids": _loads("rejected_ids", []),
        "exposed_snapshot": _loads("exposed_snapshot", None),
        "channel_deltas": _loads("channel_deltas", []),
        "attribution": _loads("attribution", None),
        "params_hash": row["params_hash"],
        "params_snapshot": _loads("params_snapshot", {}),
        "evidence": _loads("evidence", []),
        "reason": row["reason"],
        "confidence": row["confidence"],
        "actor_id": row["actor_id"],
        "created_at": row["created_at"],
        "operation_id": row["operation_id"],
        "batch_id": row["batch_id"],
        "rollback_of_event_id": row["rollback_of_event_id"],
    }


def insert_feedback_ledger_row(env: TxEnv, ledger: Mapping[str, Any]) -> tuple[int, dict[str, Any]]:
    """Insert one append-only feedback_events row (ledger-first write path)."""

    row = _require_mapping(ledger, "ledger")
    event_id = _require_non_empty(row.get("event_id"), "event_id")
    idempotency_key = _require_non_empty(row.get("idempotency_key"), "idempotency_key")
    scene_id = _require_non_empty(row.get("scene_id"), "scene_id")
    effect = row.get("effect")
    tier = row.get("tier")
    batch_id = row.get("batch_id")
    if effect is not None and effect not in ("helped", "referenced", "irrelevant", "wrong"):
        raise StorageError("E_FEEDBACK_EVENT_INVALID", "effect 取值非法", details={"effect": effect})
    if tier is not None and tier not in ("T1", "T2", "T3", "T4", "T5", "T6", "T7"):
        raise StorageError("E_FEEDBACK_EVENT_INVALID", "tier 取值非法", details={"tier": tier})
    if batch_id is None:
        if tier is None or effect is None:
            raise StorageError(
                "E_FEEDBACK_EVENT_INVALID",
                "实时反馈账本行必须同时包含 tier 与 effect",
            )
    else:
        if tier is not None or effect is not None:
            raise StorageError(
                "E_FEEDBACK_EVENT_INVALID",
                "历史回填批账本行 tier/effect 必须为 NULL",
            )
    direction = _optional_str(row.get("direction"), "direction")
    if direction is not None and direction not in ("+", "-"):
        raise StorageError("E_FEEDBACK_EVENT_INVALID", "direction 取值非法", details={"direction": direction})
    params_hash = _require_non_empty(row.get("params_hash"), "params_hash")
    if len(params_hash) != 64:
        raise StorageError("E_FEEDBACK_EVENT_INVALID", "params_hash 必须为 64 位十六进制摘要")
    params_snapshot = _require_mapping(row.get("params_snapshot"), "params_snapshot")
    evidence = row.get("evidence")
    if not isinstance(evidence, (list, tuple)):
        raise StorageError("E_FEEDBACK_EVENT_INVALID", "evidence 必须是数组")
    channel_deltas = row.get("channel_deltas")
    if not isinstance(channel_deltas, (list, tuple)):
        raise StorageError("E_FEEDBACK_EVENT_INVALID", "channel_deltas 必须是数组")
    for field in ("used_ids", "unused_ids", "rejected_ids"):
        value = row.get(field)
        if value is None:
            value = []
        if not isinstance(value, (list, tuple)) or not all(isinstance(item, str) for item in value):
            raise StorageError("E_FEEDBACK_EVENT_INVALID", f"{field} 必须是字符串数组", details={"field": field})
    exposed = row.get("exposed_snapshot")
    if exposed is not None and (
        not isinstance(exposed, (list, tuple)) or not all(isinstance(item, str) for item in exposed)
    ):
        raise StorageError("E_FEEDBACK_EVENT_INVALID", "exposed_snapshot 必须是字符串数组或 null")
    attribution = row.get("attribution")
    if attribution is not None and not isinstance(attribution, Mapping):
        raise StorageError("E_FEEDBACK_EVENT_INVALID", "attribution 必须是对象或 null")
    confidence = row.get("confidence")
    if confidence is not None:
        if isinstance(confidence, bool) or not isinstance(confidence, (int, float)) or not math.isfinite(float(confidence)):
            raise StorageError("E_FEEDBACK_EVENT_INVALID", "confidence 必须是有限数值")
        confidence = float(confidence)
    actor_id = _require_non_empty(row.get("actor_id"), "actor_id")
    operation_id = _require_non_empty(row.get("operation_id"), "operation_id")
    rollback_of = _optional_str(row.get("rollback_of_event_id"), "rollback_of_event_id")
    session_id = _optional_str(row.get("session_id"), "session_id")
    query_id = _optional_str(row.get("query_id"), "query_id")
    rcpt = _optional_str(row.get("rcpt"), "rcpt")
    reason = _optional_str(row.get("reason"), "reason")
    cursor = env.conn.execute(
        "INSERT INTO feedback_events (event_id, idempotency_key, scene_id, session_id, query_id, rcpt,"
        " effect, tier, direction, used_ids, unused_ids, rejected_ids, exposed_snapshot, channel_deltas,"
        " attribution, params_hash, params_snapshot, evidence, reason, confidence, actor_id, created_at,"
        " operation_id, batch_id, rollback_of_event_id)"
        " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            event_id,
            idempotency_key,
            scene_id,
            session_id,
            query_id,
            rcpt,
            effect,
            tier,
            direction,
            _json_text(list(row.get("used_ids") or []), "used_ids"),
            _json_text(list(row.get("unused_ids") or []), "unused_ids"),
            _json_text(list(row.get("rejected_ids") or []), "rejected_ids"),
            None if exposed is None else _json_text(list(exposed), "exposed_snapshot"),
            _json_text(list(channel_deltas), "channel_deltas"),
            None if attribution is None else _json_text(dict(attribution), "attribution"),
            params_hash,
            _json_text(dict(params_snapshot), "params_snapshot"),
            _json_text(list(evidence), "evidence"),
            reason,
            confidence,
            actor_id,
            env.now,
            operation_id,
            batch_id,
            rollback_of,
        ),
    )
    seq = int(cursor.lastrowid)
    stored = env.conn.execute("SELECT * FROM feedback_events WHERE seq = ?", (seq,)).fetchone()
    return seq, _feedback_row_to_record(stored)


def _apply_feedback_delta(env: TxEnv, spec: Any, *, tolerance: float, drafts: list[StoreLogDraft]) -> dict[str, Any]:
    edge_id = _require_non_empty(getattr(spec, "edge_id", None), "edge_id")
    channel = getattr(spec, "channel", None)
    direction = getattr(spec, "direction", None)
    magnitude = getattr(spec, "magnitude", None)
    before = getattr(spec, "before", None)
    after = getattr(spec, "after", None)
    evidence = getattr(spec, "evidence", ()) or ()
    if channel not in _CHANNELS:
        raise StorageError("E_FEEDBACK_EVENT_INVALID", "delta channel 非法", details={"channel": channel})
    if direction not in ("+", "-"):
        raise StorageError("E_FEEDBACK_EVENT_INVALID", "delta direction 非法", details={"direction": direction})
    for name, value in (("magnitude", magnitude), ("before", before), ("after", after)):
        if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(float(value)):
            raise StorageError("E_FEEDBACK_EVENT_INVALID", f"delta {name} 必须是有限数值", details={"field": name})
    if float(magnitude) <= 0 or float(before) < 0 or float(after) < 0:
        raise StorageError("E_FEEDBACK_EVENT_INVALID", "delta magnitude 必须 > 0 且通道值非负")
    edge = _require_edge(env.conn, edge_id)
    if edge.type != "related":
        raise StorageError(
            "E_EDGE_VALIDATION",
            "feedback delta 只能写入 related 边",
            details={"edge_id": edge_id, "type": edge.type},
        )
    if edge.revoked:
        raise StorageError("E_EDGE_REVOKED", "已撤销边不可写入反馈通道", details={"edge_id": edge_id})
    if edge.status == "archived":
        raise StorageError("E_EDGE_ARCHIVED", "归档边不可写入反馈通道", details={"edge_id": edge_id})
    snapshot = _load_snapshot(env.conn, edge_id)
    if snapshot is None:
        state = fold_related_events(edge_id, _load_events(env.conn, edge_id), env.params)
        snapshot = _write_snapshot(
            env,
            edge_id=edge_id,
            u=state.u,
            a=state.a,
            p=state.p,
            weight=state.weight,
            params_hash=state.params_hash,
            last_event_seq=state.last_event_seq,
            updated_at=env.now,
        )
    values = {"U": snapshot.u, "A": snapshot.a, "P": snapshot.p}
    current = values[channel]
    if abs(current - float(before)) > tolerance:
        raise StorageError(
            "E_FEEDBACK_PLAN_MISMATCH",
            "反馈计划的通道前值与事务内实际值不一致，整批回滚",
            details={
                "edge_id": edge_id,
                "channel": channel,
                "planned_before": float(before),
                "actual_before": current,
                "tolerance": tolerance,
            },
        )
    updated = _append_related_delta(
        env,
        edge,
        channel=channel,
        direction=direction,
        magnitude=float(magnitude),
        evidence=[dict(item) for item in evidence],
        drafts=drafts,
    )
    actual_after = {"U": updated.u, "A": updated.a, "P": updated.p}[channel]
    if abs(actual_after - float(after)) > tolerance:
        raise StorageError(
            "E_FEEDBACK_PLAN_MISMATCH",
            "反馈计划的通道后值与事务内实际值不一致，整批回滚",
            details={
                "edge_id": edge_id,
                "channel": channel,
                "planned_after": float(after),
                "actual_after": actual_after,
                "tolerance": tolerance,
            },
        )
    return {
        "edge_id": edge_id,
        "channel": channel,
        "direction": direction,
        "magnitude": float(magnitude),
        "before": current,
        "after": actual_after,
    }


def _sync_exposure_update(env: TxEnv, update: Any) -> dict[str, Any]:
    edge_id = _require_non_empty(getattr(update, "edge_id", None), "edge_id")
    action = getattr(update, "action", None)
    if action not in ("increment", "reset"):
        raise StorageError(
            "E_FEEDBACK_EVENT_INVALID", "exposure update action 必须是 increment|reset", details={"action": action}
        )
    row = env.conn.execute(
        "SELECT e.type, s.state AS state FROM edges e JOIN edge_effective_state s ON s.edge_id = e.id WHERE e.id = ?",
        (edge_id,),
    ).fetchone()
    if row is None:
        raise StorageError("E_EDGE_NOT_FOUND", "边不存在", details={"edge_id": edge_id})
    if row["type"] != "related":
        raise StorageError(
            "E_EDGE_VALIDATION", "曝光状态只适用于 related 边", details={"edge_id": edge_id, "type": row["type"]}
        )
    return {"edge_id": edge_id, "action": action}


def _upsert_exposure_state(env: TxEnv, edge_id: str, consecutive: int, last_signal_seq: int, updated_at: str) -> None:
    env.conn.execute(
        "INSERT INTO edge_exposure_state (edge_id, consecutive_unadopted, last_signal_seq, updated_at)"
        " VALUES (?, ?, ?, ?)"
        " ON CONFLICT(edge_id) DO UPDATE SET"
        " consecutive_unadopted = excluded.consecutive_unadopted,"
        " last_signal_seq = excluded.last_signal_seq,"
        " updated_at = excluded.updated_at",
        (edge_id, int(consecutive), int(last_signal_seq), updated_at),
    )


def handle_feedback_apply(env: TxEnv, op: Any) -> OpOutcome:
    ledger = _require_mapping(op.ledger, "ledger")
    tolerance = getattr(op, "tolerance", 1e-9)
    if isinstance(tolerance, bool) or not isinstance(tolerance, (int, float)) or not math.isfinite(float(tolerance)) or float(tolerance) < 0:
        raise StorageError("E_WRITE_OPERATION_INVALID", "tolerance 必须是 >= 0 的有限数值")
    tolerance = float(tolerance)
    event_id = _require_non_empty(ledger.get("event_id"), "event_id")
    idempotency_key = _require_non_empty(ledger.get("idempotency_key"), "idempotency_key")
    # Persistent idempotency: the ledger is the truth; a duplicate returns the stored row
    # and performs zero edge/exposure writes.
    existing = env.conn.execute(
        "SELECT * FROM feedback_events WHERE idempotency_key = ? OR event_id = ? ORDER BY seq LIMIT 1",
        (idempotency_key, event_id),
    ).fetchone()
    if existing is not None:
        record = _feedback_row_to_record(existing)
        reason = (
            "event_id"
            if record["event_id"] == event_id and record["idempotency_key"] != idempotency_key
            else ("idempotency_key" if record["idempotency_key"] == idempotency_key else "event_id")
        )
        return OpOutcome(
            value={
                "duplicate": True,
                "duplicate_reason": reason,
                "seq": record["seq"],
                "event": record,
                "applied": [],
                "skipped": [],
            }
        )
    # Ledger FIRST, then edge deltas / exposure counters in the same transaction.
    seq, record = insert_feedback_ledger_row(env, ledger)
    drafts: list[StoreLogDraft] = []
    applied: list[dict[str, Any]] = []
    for spec in getattr(op, "deltas", ()) or ():
        applied.append(_apply_feedback_delta(env, spec, tolerance=tolerance, drafts=drafts))
    exposure_applied: list[dict[str, Any]] = []
    for update in getattr(op, "exposure_updates", ()) or ():
        checked = _sync_exposure_update(env, update)
        edge_id = checked["edge_id"]
        current_row = env.conn.execute(
            "SELECT consecutive_unadopted FROM edge_exposure_state WHERE edge_id = ?", (edge_id,)
        ).fetchone()
        old_value = int(current_row["consecutive_unadopted"]) if current_row is not None else 0
        new_value = 0 if checked["action"] == "reset" else old_value + 1
        _upsert_exposure_state(env, edge_id, new_value, seq, env.now)
        exposure_applied.append(
            {"edge_id": edge_id, "action": checked["action"], "before": old_value, "after": new_value}
        )
    drafts.append(
        StoreLogDraft(
            event_type="feedback_apply",
            object_kind="feedback_event",
            object_id=record["event_id"],
            before=None,
            after={
                "version": seq,
                "hash": state_hash(
                    {
                        "event_id": record["event_id"],
                        "tier": record["tier"],
                        "effect": record["effect"],
                        "deltas": applied,
                        "exposure": exposure_applied,
                    }
                ),
            },
            extra={
                "seq": seq,
                "tier": record["tier"],
                "effect": record["effect"],
                "applied_deltas": len(applied),
                "exposure_updates": len(exposure_applied),
            },
        )
    )
    return OpOutcome(
        value={
            "duplicate": False,
            "duplicate_reason": None,
            "seq": seq,
            "event": record,
            "applied": applied,
            "exposure": exposure_applied,
            "skipped": [],
        },
        drafts=drafts,
    )


def handle_feedback_exposure_sync(env: TxEnv, op: Any) -> OpOutcome:
    states = getattr(op, "states", ()) or ()
    applied: list[dict[str, Any]] = []
    seen: set[str] = set()
    for item in states:
        if not isinstance(item, Mapping):
            raise StorageError("E_WRITE_OPERATION_INVALID", "exposure sync state 必须是对象")
        edge_id = _require_non_empty(item.get("edge_id"), "edge_id")
        if edge_id in seen:
            raise StorageError("E_WRITE_OPERATION_INVALID", "exposure sync 含重复 edge_id", details={"edge_id": edge_id})
        seen.add(edge_id)
        consecutive = item.get("consecutive_unadopted", 0)
        last_seq = item.get("last_signal_seq", 0)
        for name, value in (("consecutive_unadopted", consecutive), ("last_signal_seq", last_seq)):
            if isinstance(value, bool) or not isinstance(value, int) or value < 0:
                raise StorageError("E_WRITE_OPERATION_INVALID", f"{name} 必须是非负整数", details={"field": name})
        updated_at = item.get("updated_at") or env.now
        if not isinstance(updated_at, str) or len(updated_at) < 20:
            raise StorageError("E_WRITE_OPERATION_INVALID", "updated_at 必须是时间字符串")
        row = env.conn.execute(
            "SELECT e.type FROM edges e WHERE e.id = ?", (edge_id,)
        ).fetchone()
        if row is None:
            raise StorageError("E_EDGE_NOT_FOUND", "边不存在", details={"edge_id": edge_id})
        if row["type"] != "related":
            raise StorageError(
                "E_EDGE_VALIDATION", "曝光状态只适用于 related 边", details={"edge_id": edge_id, "type": row["type"]}
            )
        _upsert_exposure_state(env, edge_id, int(consecutive), int(last_seq), updated_at)
        applied.append({"edge_id": edge_id, "consecutive_unadopted": int(consecutive), "last_signal_seq": int(last_seq)})
    return OpOutcome(value={"upserted": len(applied), "states": applied})


class FeedbackLedgerStore:
    """Read-only queries over the append-only feedback_events ledger and exposure cache."""

    def __init__(self, engine: Any) -> None:
        self._engine = engine

    def get_by_event_id(self, event_id: str) -> dict[str, Any] | None:
        with _read(self._engine) as conn:
            row = conn.execute("SELECT * FROM feedback_events WHERE event_id = ?", (event_id,)).fetchone()
        return None if row is None else _feedback_row_to_record(row)

    def get_by_idempotency_key(self, idempotency_key: str) -> dict[str, Any] | None:
        with _read(self._engine) as conn:
            row = conn.execute(
                "SELECT * FROM feedback_events WHERE idempotency_key = ?", (idempotency_key,)
            ).fetchone()
        return None if row is None else _feedback_row_to_record(row)

    def find_duplicate(self, *, event_id: str | None = None, idempotency_key: str | None = None) -> dict[str, Any] | None:
        clauses: list[str] = []
        params: list[Any] = []
        if event_id:
            clauses.append("event_id = ?")
            params.append(event_id)
        if idempotency_key:
            clauses.append("idempotency_key = ?")
            params.append(idempotency_key)
        if not clauses:
            return None
        with _read(self._engine) as conn:
            row = conn.execute(
                f"SELECT * FROM feedback_events WHERE {' OR '.join(clauses)} ORDER BY seq LIMIT 1", params
            ).fetchone()
        return None if row is None else _feedback_row_to_record(row)

    def find_latest_by_base_key(self, base_key: str) -> dict[str, Any] | None:
        """Return the newest row whose idempotency_key is ``base_key`` or ``base_key#<epoch_ms>``.

        Used by the M2 sliding-window idempotency: explicit keys are stored verbatim
        (permanent unique) while derived keys carry the creation epoch millis suffix so the
        window is measured from the first recorded request, not from fixed epoch buckets.
        """

        escaped = base_key.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        pattern = escaped + "#%"
        with _read(self._engine) as conn:
            row = conn.execute(
                "SELECT * FROM feedback_events WHERE idempotency_key = ?"
                " OR idempotency_key LIKE ? ESCAPE '\\' ORDER BY seq DESC LIMIT 1",
                (base_key, pattern),
            ).fetchone()
        return None if row is None else _feedback_row_to_record(row)

    def list(
        self,
        *,
        scene_id: str | None = None,
        session_id: str | None = None,
        query_id: str | None = None,
        batch_id: str | None = None,
        tier: str | None = None,
        effect: str | None = None,
        after_seq: int | None = None,
        limit: int | None = None,
        offset: int = 0,
        descending: bool = False,
    ) -> list[dict[str, Any]]:
        clauses: list[str] = []
        params: list[Any] = []
        for column, value in (
            ("scene_id", scene_id),
            ("session_id", session_id),
            ("query_id", query_id),
            ("batch_id", batch_id),
            ("tier", tier),
            ("effect", effect),
        ):
            if value is not None:
                clauses.append(f"{column} = ?")
                params.append(value)
        if after_seq is not None:
            clauses.append("seq > ?")
            params.append(int(after_seq))
        where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
        order = "DESC" if descending else "ASC"
        sql = f"SELECT * FROM feedback_events{where} ORDER BY seq {order}"
        if limit is not None:
            sql += " LIMIT ?"
            params.append(int(limit))
        elif offset:
            sql += " LIMIT -1"
        if offset:
            sql += " OFFSET ?"
            params.append(int(offset))
        with _read(self._engine) as conn:
            rows = conn.execute(sql, params).fetchall()
        return [_feedback_row_to_record(row) for row in rows]

    def iter_all(self) -> list[dict[str, Any]]:
        return self.list()

    def latest_seq(self) -> int:
        with _read(self._engine) as conn:
            row = conn.execute("SELECT COALESCE(MAX(seq), 0) AS seq FROM feedback_events").fetchone()
        return int(row["seq"]) if row is not None else 0

    def count(self, *, scene_id: str | None = None, batch_id: str | None = None) -> int:
        clauses: list[str] = []
        params: list[Any] = []
        if scene_id is not None:
            clauses.append("scene_id = ?")
            params.append(scene_id)
        if batch_id is not None:
            clauses.append("batch_id = ?")
            params.append(batch_id)
        where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
        with _read(self._engine) as conn:
            row = conn.execute(f"SELECT COUNT(*) AS n FROM feedback_events{where}", params).fetchone()
        return int(row["n"]) if row is not None else 0

    def exposure_state(self, edge_id: str | None = None) -> list[dict[str, Any]]:
        sql = "SELECT * FROM edge_exposure_state"
        params: list[Any] = []
        if edge_id is not None:
            sql += " WHERE edge_id = ?"
            params.append(edge_id)
        sql += " ORDER BY edge_id"
        with _read(self._engine) as conn:
            rows = conn.execute(sql, params).fetchall()
        return [
            {
                "edge_id": row["edge_id"],
                "consecutive_unadopted": int(row["consecutive_unadopted"]),
                "last_signal_seq": int(row["last_signal_seq"]),
                "updated_at": row["updated_at"],
            }
            for row in rows
        ]
