"""Candidate capture/transition and consolidation queue writes (v5.1, 5712/5713).

Minimal storage additions required by the M2 candidate / consolidation services.
All writes go through the single ``MemoryEngine`` writer transaction; every state
change appends a candidate event (append-only) in the same transaction.  No DDL
or migration is defined here: the tables come from 0005_governance_stores.sql.
"""

from __future__ import annotations

import json
from typing import Any, Mapping, Sequence

from .errors import StorageError
from .operations import (
    CandidateCaptureOp,
    CandidateTransitionOp,
    ConsolidationCompleteOp,
    ConsolidationEnqueueOp,
)
from .rowmap import json_text
from .store_log import StoreLogDraft
from .stores import _read
from .validation import (
    FieldValidationError,
    validate_evidence,
    validate_source_refs,
)
from .write_common import OpOutcome, TxEnv

_CANDIDATE_STATUSES = ("pending", "submitted", "confirmed", "rejected")
_JOB_STATUSES = ("pending", "running", "done", "failed", "skipped")


def _text_field(value: Any, field: str, *, allow_empty: bool = False) -> str:
    if not isinstance(value, str) or (not allow_empty and not value.strip()):
        raise StorageError(
            "E_CANDIDATE_INVALID",
            f"{field} must be {'a string' if allow_empty else 'a non-empty string'}",
            details={"field": field},
        )
    return value


def _candidate_record(row: Any) -> dict[str, Any]:
    return {
        "candidate_id": row["candidate_id"],
        "scene_id": row["scene_id"],
        "title": row["title"],
        "body": row["body"],
        "type": row["type"],
        "source_kind": row["source_kind"],
        "source_refs": json.loads(row["source_refs"]),
        "evidence": json.loads(row["evidence"]),
        "status": row["status"],
        "actor_id": row["actor_id"],
        "session_id": row["session_id"],
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
        "batch_id": row["batch_id"],
        "reason": row["reason"],
        "confirmed_by": row["confirmed_by"],
        "confirmed_at": row["confirmed_at"],
        "node_id": row["node_id"],
    }


def _job_record(row: Any) -> dict[str, Any]:
    return {
        "job_id": row["job_id"],
        "idempotency_key": row["idempotency_key"],
        "scene_id": row["scene_id"],
        "session_id": row["session_id"],
        "turns": json.loads(row["turns"]),
        "status": row["status"],
        "attempts": int(row["attempts"]),
        "available_at": row["available_at"],
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
        "error": row["error"],
        "result": json.loads(row["result"]) if row["result"] is not None else None,
    }


def _candidate_event(
    env: TxEnv,
    *,
    candidate_id: str,
    action: str,
    actor_id: str,
    session_id: str | None,
    detail: Mapping[str, Any],
) -> str:
    event_id = env.new_id("candev")
    env.conn.execute(
        "INSERT INTO candidate_events(event_id, candidate_id, action, actor_id, session_id, created_at, detail)"
        " VALUES (?, ?, ?, ?, ?, ?, ?)",
        (
            event_id,
            candidate_id,
            action,
            actor_id,
            session_id,
            env.now,
            json_text(dict(detail)),
        ),
    )
    return event_id


def handle_candidate_capture(env: TxEnv, op: CandidateCaptureOp) -> OpOutcome:
    candidate_id = _text_field(op.candidate_id, "candidate_id")
    scene_id = _text_field(op.scene_id, "scene_id")
    title = _text_field(op.title, "title")
    if len(title.strip()) > 256:
        raise StorageError(
            "E_CANDIDATE_INVALID",
            "candidate title must be <= 256 characters",
            details={"field": "title"},
        )
    if not isinstance(op.body, str):
        raise StorageError("E_CANDIDATE_INVALID", "body must be a string", details={"field": "body"})
    source_kind = _text_field(op.source_kind, "source_kind")
    actor_id = _text_field(op.actor_id, "actor_id")
    if op.type is not None and not isinstance(op.type, str):
        raise StorageError("E_CANDIDATE_INVALID", "type must be NULL or a string", details={"field": "type"})
    if op.session_id is not None and not isinstance(op.session_id, str):
        raise StorageError("E_CANDIDATE_INVALID", "session_id must be NULL or a string", details={"field": "session_id"})
    try:
        source_refs = validate_source_refs(op.source_refs or ())
        evidence = validate_evidence(op.evidence or ())
    except FieldValidationError as exc:
        raise StorageError(
            "E_CANDIDATE_INVALID",
            "candidate requires parseable source_refs and evidence",
            details={"field": exc.field, "reason": "source_required"},
        ) from exc

    existing = env.conn.execute(
        "SELECT 1 FROM candidate_nodes WHERE candidate_id = ?", (candidate_id,)
    ).fetchone()
    if existing is not None:
        raise StorageError(
            "E_CANDIDATE_INVALID",
            "candidate_id already exists",
            details={"field": "candidate_id"},
        )
    queue_max = op.queue_max
    if queue_max is not None:
        if isinstance(queue_max, bool) or not isinstance(queue_max, int) or queue_max < 1:
            raise StorageError(
                "E_CANDIDATE_INVALID",
                "queue_max must be a positive integer",
                details={"field": "queue_max"},
            )
        active = env.conn.execute(
            "SELECT COUNT(*) AS n FROM candidate_nodes WHERE scene_id = ? AND status IN ('pending','submitted')",
            (scene_id,),
        ).fetchone()
        if int(active["n"]) >= queue_max:
            raise StorageError(
                "E_CANDIDATE_LIMIT",
                "candidate queue is full (only pending/submitted candidates count)",
                details={
                    "scene_id": scene_id,
                    "queue_count": int(active["n"]),
                    "queue_max": queue_max,
                },
            )

    env.conn.execute(
        "INSERT INTO candidate_nodes(candidate_id, scene_id, title, body, type, source_kind, source_refs, evidence,"
        " status, actor_id, session_id, created_at, updated_at, batch_id)"
        " VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'pending', ?, ?, ?, ?, ?)",
        (
            candidate_id,
            scene_id,
            title,
            op.body,
            op.type,
            source_kind,
            json_text(list(source_refs)),
            json_text(list(evidence)),
            actor_id,
            op.session_id,
            env.now,
            env.now,
            op.batch_id,
        ),
    )
    event_id = _candidate_event(
        env,
        candidate_id=candidate_id,
        action="captured",
        actor_id=actor_id,
        session_id=op.session_id,
        detail={
            "operation_id": env.ctx.operation_id,
            "batch_id": op.batch_id,
            "scene_id": scene_id,
            "queue_max": queue_max,
        },
    )
    record = _candidate_record(
        env.conn.execute("SELECT * FROM candidate_nodes WHERE candidate_id = ?", (candidate_id,)).fetchone()
    )
    drafts = [
        StoreLogDraft(
            event_type="candidate_capture",
            object_kind="candidate",
            object_id=candidate_id,
            before=None,
            after={
                "status": "pending",
                "scene_id": scene_id,
                "title": title,
                "source_refs_count": len(source_refs),
                "evidence_count": len(evidence),
            },
            extra={"event_id": event_id, "session_id": op.session_id, "batch_id": op.batch_id},
        )
    ]
    return OpOutcome(
        value={
            "candidate": record,
            "candidate_id": candidate_id,
            "status": "pending",
            "event_id": event_id,
            "created": True,
        },
        drafts=drafts,
    )


def handle_candidate_transition(env: TxEnv, op: CandidateTransitionOp) -> OpOutcome:
    from .records import UNSET

    candidate_id = _text_field(op.candidate_id, "candidate_id")
    actor_id = _text_field(op.actor_id, "actor_id")
    action = op.action
    if action not in ("submitted", "confirmed", "rejected", "expire_warned"):
        raise StorageError(
            "E_CANDIDATE_INVALID_TRANSITION",
            "unsupported candidate action",
            details={"action": action},
        )
    row = env.conn.execute(
        "SELECT * FROM candidate_nodes WHERE candidate_id = ?", (candidate_id,)
    ).fetchone()
    if row is None:
        raise StorageError(
            "E_CANDIDATE_NOT_FOUND",
            "candidate not found",
            details={"candidate_id": candidate_id},
        )
    before = _candidate_record(row)
    status = before["status"]
    detail: dict[str, Any] = dict(op.detail or {})
    detail.setdefault("operation_id", env.ctx.operation_id)
    if op.batch_id is not None:
        detail.setdefault("batch_id", op.batch_id)
    event_action = action
    updates: dict[str, Any] = {"updated_at": env.now}
    node_id: str | None = None

    if action == "submitted":
        if status != "pending":
            raise StorageError(
                "E_CANDIDATE_INVALID_TRANSITION",
                "only pending candidates may be submitted",
                details={"candidate_id": candidate_id, "status": status, "action": action},
            )
        title = op.title if op.title is not None else before["title"]
        if not isinstance(title, str) or not title.strip():
            raise StorageError("E_CANDIDATE_INVALID", "title must be a non-empty string", details={"field": "title"})
        if len(title.strip()) > 32:
            raise StorageError(
                "E_CANDIDATE_INVALID",
                "label_submit title must be <= 32 characters",
                details={"field": "title", "max_chars": 32},
            )
        updates["title"] = title
        updates["status"] = "submitted"
        if op.type is not UNSET:
            if op.type is not None and not isinstance(op.type, str):
                raise StorageError("E_CANDIDATE_INVALID", "type must be NULL or a string", details={"field": "type"})
            updates["type"] = op.type
        if op.batch_id is not None:
            updates["batch_id"] = op.batch_id
        detail.setdefault("title", title)
        if op.type is not UNSET:
            detail.setdefault("type", op.type)
    elif action == "confirmed":
        if status != "submitted":
            raise StorageError(
                "E_CANDIDATE_INVALID_TRANSITION",
                "only submitted candidates may be confirmed",
                details={"candidate_id": candidate_id, "status": status, "action": action},
            )
        if not isinstance(op.node_id, str) or not op.node_id.strip():
            raise StorageError(
                "E_CANDIDATE_INVALID_TRANSITION",
                "confirm requires a node_id created by the write gate",
                details={"candidate_id": candidate_id, "field": "node_id"},
            )
        node_row = env.conn.execute("SELECT * FROM nodes WHERE id = ?", (op.node_id,)).fetchone()
        if node_row is None:
            raise StorageError(
                "E_CANDIDATE_INVALID_TRANSITION",
                "confirmed node does not exist",
                details={"candidate_id": candidate_id, "node_id": op.node_id},
            )
        node_id = op.node_id
        updates["status"] = "confirmed"
        updates["node_id"] = node_id
        updates["confirmed_by"] = actor_id
        updates["confirmed_at"] = env.now
        if op.reason is not None:
            updates["reason"] = op.reason
        detail.setdefault("node_id", node_id)
        if op.reason is not None:
            detail.setdefault("reason", op.reason)
    elif action == "rejected":
        if status not in ("pending", "submitted"):
            raise StorageError(
                "E_CANDIDATE_INVALID_TRANSITION",
                "only pending/submitted candidates may be rejected",
                details={"candidate_id": candidate_id, "status": status, "action": action},
            )
        updates["status"] = "rejected"
        if op.reason is not None:
            updates["reason"] = op.reason
        detail.setdefault("reason", op.reason)
    else:  # expire_warned: event only, no status change
        if status not in ("pending", "submitted"):
            raise StorageError(
                "E_CANDIDATE_INVALID_TRANSITION",
                "only active candidates may be expire-warned",
                details={"candidate_id": candidate_id, "status": status, "action": action},
            )
        prior = env.conn.execute(
            "SELECT 1 FROM candidate_events WHERE candidate_id = ? AND action = 'expire_warned' LIMIT 1",
            (candidate_id,),
        ).fetchone()
        if prior is not None:
            return OpOutcome(
                value={
                    "candidate": before,
                    "candidate_id": candidate_id,
                    "status": status,
                    "previous_status": status,
                    "event_id": None,
                    "action": action,
                    "updated": False,
                    "idempotent": True,
                },
                drafts=[],
            )

    assignments = ", ".join(f"{column} = ?" for column in updates)
    env.conn.execute(
        f"UPDATE candidate_nodes SET {assignments} WHERE candidate_id = ?",
        (*updates.values(), candidate_id),
    )
    event_id = _candidate_event(
        env,
        candidate_id=candidate_id,
        action=event_action,
        actor_id=actor_id,
        session_id=op.session_id if op.session_id is not None else before["session_id"],
        detail=detail,
    )
    after_row = env.conn.execute(
        "SELECT * FROM candidate_nodes WHERE candidate_id = ?", (candidate_id,)
    ).fetchone()
    after = _candidate_record(after_row)
    drafts = [
        StoreLogDraft(
            event_type="candidate_transition",
            object_kind="candidate",
            object_id=candidate_id,
            before={"status": status, "title": before["title"], "type": before["type"], "node_id": before["node_id"]},
            after={
                "status": after["status"],
                "title": after["title"],
                "type": after["type"],
                "node_id": after["node_id"],
                "confirmed_by": after["confirmed_by"],
            },
            extra={"event_id": event_id, "action": action, "actor_id": actor_id},
        )
    ]
    return OpOutcome(
        value={
            "candidate": after,
            "candidate_id": candidate_id,
            "status": after["status"],
            "previous_status": status,
            "event_id": event_id,
            "action": action,
            "node_id": node_id,
            "updated": True,
            "idempotent": False,
        },
        drafts=drafts,
    )


def handle_consolidation_enqueue(env: TxEnv, op: ConsolidationEnqueueOp) -> OpOutcome:
    job_id = _text_field(op.job_id, "job_id")
    idempotency_key = _text_field(op.idempotency_key, "idempotency_key")
    scene_id = _text_field(op.scene_id, "scene_id")
    session_id = _text_field(op.session_id, "session_id")
    if not isinstance(op.turns, Sequence) or isinstance(op.turns, (str, bytes)) or len(op.turns) < 1:
        raise StorageError(
            "E_CONSOLIDATION_JOB_INVALID",
            "turns must be a non-empty array",
            details={"field": "turns"},
        )
    turns = []
    for index, turn in enumerate(op.turns):
        if not isinstance(turn, Mapping):
            raise StorageError(
                "E_CONSOLIDATION_JOB_INVALID",
                "each turn must be an object",
                details={"field": f"turns[{index}]"},
            )
        if not isinstance(turn.get("text"), str):
            raise StorageError(
                "E_CONSOLIDATION_JOB_INVALID",
                "each turn requires a string text",
                details={"field": f"turns[{index}].text"},
            )
        turns.append(dict(turn))
    existing = env.conn.execute(
        "SELECT * FROM consolidation_jobs WHERE idempotency_key = ?", (idempotency_key,)
    ).fetchone()
    if existing is not None:
        record = _job_record(existing)
        return OpOutcome(
            value={
                "job": record,
                "job_id": record["job_id"],
                "status": record["status"],
                "deduplicated": True,
                "created": False,
            },
            drafts=[],
        )
    duplicate_id = env.conn.execute(
        "SELECT 1 FROM consolidation_jobs WHERE job_id = ?", (job_id,)
    ).fetchone()
    if duplicate_id is not None:
        raise StorageError(
            "E_CONSOLIDATION_JOB_INVALID",
            "job_id already exists",
            details={"field": "job_id", "job_id": job_id},
        )
    available_at = op.available_at if op.available_at is not None else env.now
    if not isinstance(available_at, str) or len(available_at) < 20:
        raise StorageError(
            "E_CONSOLIDATION_JOB_INVALID",
            "available_at must be an RFC3339 timestamp",
            details={"field": "available_at"},
        )
    env.conn.execute(
        "INSERT INTO consolidation_jobs(job_id, idempotency_key, scene_id, session_id, turns, status, attempts,"
        " available_at, created_at, updated_at, error, result)"
        " VALUES (?, ?, ?, ?, ?, 'pending', 0, ?, ?, ?, NULL, NULL)",
        (
            job_id,
            idempotency_key,
            scene_id,
            session_id,
            json_text(turns),
            available_at,
            env.now,
            env.now,
        ),
    )
    record = _job_record(
        env.conn.execute("SELECT * FROM consolidation_jobs WHERE job_id = ?", (job_id,)).fetchone()
    )
    drafts = [
        StoreLogDraft(
            event_type="consolidation_enqueue",
            object_kind="consolidation_job",
            object_id=job_id,
            before=None,
            after={
                "status": "pending",
                "scene_id": scene_id,
                "session_id": session_id,
                "turns": len(turns),
                "attempts": 0,
            },
            extra={"idempotency_key": idempotency_key},
        )
    ]
    return OpOutcome(
        value={
            "job": record,
            "job_id": job_id,
            "status": "pending",
            "deduplicated": False,
            "created": True,
        },
        drafts=drafts,
    )


def handle_consolidation_complete(env: TxEnv, op: ConsolidationCompleteOp) -> OpOutcome:
    job_id = _text_field(op.job_id, "job_id")
    if op.status not in _JOB_STATUSES:
        raise StorageError(
            "E_CONSOLIDATION_JOB_INVALID",
            "unsupported consolidation status",
            details={"status": op.status},
        )
    row = env.conn.execute(
        "SELECT * FROM consolidation_jobs WHERE job_id = ?", (job_id,)
    ).fetchone()
    if row is None:
        raise StorageError(
            "E_CONSOLIDATION_JOB_INVALID",
            "consolidation job not found",
            details={"job_id": job_id},
        )
    before = _job_record(row)
    current = before["status"]
    if op.expected_from is not None and current not in tuple(op.expected_from):
        return OpOutcome(
            value={
                "updated": False,
                "conflict": True,
                "idempotent": current == op.status,
                "job": before,
                "job_id": job_id,
                "status": current,
            },
            drafts=[],
        )
    if current == "done" and op.status not in ("done", "pending"):
        raise StorageError(
            "E_CONSOLIDATION_JOB_INVALID",
            "done jobs are terminal (only an explicit status=pending requeue is allowed)",
            details={"job_id": job_id, "status": current, "target": op.status},
        )
    if op.status == current and op.status != "pending":
        # Repeating a terminal/running transition is a no-op (idempotent completion).
        return OpOutcome(
            value={
                "updated": False,
                "conflict": False,
                "idempotent": True,
                "job": before,
                "job_id": job_id,
                "status": current,
            },
            drafts=[],
        )

    attempts = int(before["attempts"])
    if op.status == "running" and current != "running":
        attempts += 1
    if op.increment_attempts:
        attempts += 1
    available_at = op.available_at if op.available_at is not None else before["available_at"]
    if not isinstance(available_at, str) or len(available_at) < 20:
        raise StorageError(
            "E_CONSOLIDATION_JOB_INVALID",
            "available_at must be an RFC3339 timestamp",
            details={"field": "available_at"},
        )
    error = before["error"]
    result = before["result"]
    if op.status in ("running", "pending", "done"):
        error = op.error
    elif op.error is not None:
        error = op.error
    if op.result is not None:
        try:
            result = json.loads(json.dumps(dict(op.result), ensure_ascii=False))
        except (TypeError, ValueError) as exc:
            raise StorageError(
                "E_CONSOLIDATION_JOB_INVALID",
                "result must be a JSON-serialisable object",
                details={"field": "result"},
            ) from exc
    env.conn.execute(
        "UPDATE consolidation_jobs SET status = ?, attempts = ?, available_at = ?, updated_at = ?,"
        " error = ?, result = ? WHERE job_id = ?",
        (
            op.status,
            attempts,
            available_at,
            env.now,
            error,
            json_text(result) if result is not None else None,
            job_id,
        ),
    )
    after = _job_record(
        env.conn.execute("SELECT * FROM consolidation_jobs WHERE job_id = ?", (job_id,)).fetchone()
    )
    drafts = [
        StoreLogDraft(
            event_type="consolidation_transition",
            object_kind="consolidation_job",
            object_id=job_id,
            before={"status": current, "attempts": before["attempts"]},
            after={"status": after["status"], "attempts": after["attempts"]},
            extra={"error": error, "result_present": result is not None},
        )
    ]
    return OpOutcome(
        value={
            "updated": True,
            "conflict": False,
            "idempotent": False,
            "job": after,
            "job_id": job_id,
            "status": after["status"],
            "previous_status": current,
        },
        drafts=drafts,
    )


class CandidateStore:
    """Read-only lookups for the candidate queue + append-only events."""

    def __init__(self, engine: Any) -> None:
        self._engine = engine

    def get(self, candidate_id: str) -> dict[str, Any] | None:
        if not isinstance(candidate_id, str) or not candidate_id:
            return None
        with _read(self._engine) as conn:
            row = conn.execute(
                "SELECT * FROM candidate_nodes WHERE candidate_id = ?", (candidate_id,)
            ).fetchone()
        return _candidate_record(row) if row is not None else None

    def list(
        self,
        *,
        scene_id: str | None = None,
        status: str | None = None,
        statuses: Sequence[str] | None = None,
        limit: int | None = None,
        offset: int = 0,
        order: str = "asc",
    ) -> tuple[dict[str, Any], ...]:
        clauses: list[str] = []
        params: list[Any] = []
        if scene_id is not None:
            clauses.append("scene_id = ?")
            params.append(scene_id)
        selected: tuple[str, ...] = ()
        if status is not None:
            selected = (status,)
        elif statuses is not None:
            selected = tuple(statuses)
        if selected:
            placeholders = ",".join("?" for _ in selected)
            clauses.append(f"status IN ({placeholders})")
            params.extend(selected)
        where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
        direction = "DESC" if order == "desc" else "ASC"
        sql = f"SELECT * FROM candidate_nodes{where} ORDER BY created_at {direction}, candidate_id {direction}"
        if limit is not None:
            sql += " LIMIT ? OFFSET ?"
            params.extend([int(limit), int(offset)])
        with _read(self._engine) as conn:
            rows = conn.execute(sql, params).fetchall()
        return tuple(_candidate_record(row) for row in rows)

    def count(
        self,
        *,
        scene_id: str | None = None,
        status: str | None = None,
        statuses: Sequence[str] | None = None,
    ) -> int:
        clauses: list[str] = []
        params: list[Any] = []
        if scene_id is not None:
            clauses.append("scene_id = ?")
            params.append(scene_id)
        selected: tuple[str, ...] = ()
        if status is not None:
            selected = (status,)
        elif statuses is not None:
            selected = tuple(statuses)
        if selected:
            placeholders = ",".join("?" for _ in selected)
            clauses.append(f"status IN ({placeholders})")
            params.extend(selected)
        where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
        with _read(self._engine) as conn:
            row = conn.execute("SELECT COUNT(*) AS n FROM candidate_nodes" + where, params).fetchone()
        return int(row["n"])

    def count_active(self, scene_id: str | None = None) -> int:
        return self.count(scene_id=scene_id, statuses=("pending", "submitted"))

    def events(self, candidate_id: str) -> tuple[dict[str, Any], ...]:
        with _read(self._engine) as conn:
            rows = conn.execute(
                "SELECT * FROM candidate_events WHERE candidate_id = ? ORDER BY seq ASC",
                (candidate_id,),
            ).fetchall()
        return tuple(
            {
                "seq": int(row["seq"]),
                "event_id": row["event_id"],
                "candidate_id": row["candidate_id"],
                "action": row["action"],
                "actor_id": row["actor_id"],
                "session_id": row["session_id"],
                "created_at": row["created_at"],
                "detail": json.loads(row["detail"]),
            }
            for row in rows
        )

    def event_count(self, candidate_id: str | None = None) -> int:
        with _read(self._engine) as conn:
            if candidate_id is None:
                row = conn.execute("SELECT COUNT(*) AS n FROM candidate_events").fetchone()
            else:
                row = conn.execute(
                    "SELECT COUNT(*) AS n FROM candidate_events WHERE candidate_id = ?",
                    (candidate_id,),
                ).fetchone()
        return int(row["n"])


class ConsolidationQueue:
    """Read-only lookups for the persistent consolidation job queue."""

    def __init__(self, engine: Any) -> None:
        self._engine = engine

    def get(self, job_id: str) -> dict[str, Any] | None:
        if not isinstance(job_id, str) or not job_id:
            return None
        with _read(self._engine) as conn:
            row = conn.execute(
                "SELECT * FROM consolidation_jobs WHERE job_id = ?", (job_id,)
            ).fetchone()
        return _job_record(row) if row is not None else None

    def get_by_idempotency_key(self, idempotency_key: str) -> dict[str, Any] | None:
        if not isinstance(idempotency_key, str) or not idempotency_key:
            return None
        with _read(self._engine) as conn:
            row = conn.execute(
                "SELECT * FROM consolidation_jobs WHERE idempotency_key = ?",
                (idempotency_key,),
            ).fetchone()
        return _job_record(row) if row is not None else None

    def list(
        self,
        *,
        status: str | None = None,
        statuses: Sequence[str] | None = None,
        scene_id: str | None = None,
        session_id: str | None = None,
        available_before: str | None = None,
        limit: int | None = None,
        offset: int = 0,
    ) -> tuple[dict[str, Any], ...]:
        clauses: list[str] = []
        params: list[Any] = []
        if scene_id is not None:
            clauses.append("scene_id = ?")
            params.append(scene_id)
        if session_id is not None:
            clauses.append("session_id = ?")
            params.append(session_id)
        selected: tuple[str, ...] = ()
        if status is not None:
            selected = (status,)
        elif statuses is not None:
            selected = tuple(statuses)
        if selected:
            placeholders = ",".join("?" for _ in selected)
            clauses.append(f"status IN ({placeholders})")
            params.extend(selected)
        if available_before is not None:
            clauses.append("available_at <= ?")
            params.append(available_before)
        where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
        sql = f"SELECT * FROM consolidation_jobs{where} ORDER BY available_at ASC, created_at ASC, job_id ASC"
        if limit is not None:
            sql += " LIMIT ? OFFSET ?"
            params.extend([int(limit), int(offset)])
        with _read(self._engine) as conn:
            rows = conn.execute(sql, params).fetchall()
        return tuple(_job_record(row) for row in rows)

    def count(
        self,
        *,
        status: str | None = None,
        statuses: Sequence[str] | None = None,
        scene_id: str | None = None,
        session_id: str | None = None,
    ) -> int:
        clauses: list[str] = []
        params: list[Any] = []
        if scene_id is not None:
            clauses.append("scene_id = ?")
            params.append(scene_id)
        if session_id is not None:
            clauses.append("session_id = ?")
            params.append(session_id)
        selected: tuple[str, ...] = ()
        if status is not None:
            selected = (status,)
        elif statuses is not None:
            selected = tuple(statuses)
        if selected:
            placeholders = ",".join("?" for _ in selected)
            clauses.append(f"status IN ({placeholders})")
            params.extend(selected)
        where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
        with _read(self._engine) as conn:
            row = conn.execute("SELECT COUNT(*) AS n FROM consolidation_jobs" + where, params).fetchone()
        return int(row["n"])

    def pending_count(self, *, scene_id: str | None = None) -> int:
        return self.count(scene_id=scene_id, statuses=("pending", "running"))

    def stats(self) -> dict[str, int]:
        with _read(self._engine) as conn:
            rows = conn.execute(
                "SELECT status, COUNT(*) AS n FROM consolidation_jobs GROUP BY status"
            ).fetchall()
        counts = {status: 0 for status in _JOB_STATUSES}
        for row in rows:
            counts[str(row["status"])] = int(row["n"])
        counts["pending_or_running"] = counts["pending"] + counts["running"]
        return counts


__all__ = [
    "CandidateStore",
    "ConsolidationQueue",
    "handle_candidate_capture",
    "handle_candidate_transition",
    "handle_consolidation_enqueue",
    "handle_consolidation_complete",
]
