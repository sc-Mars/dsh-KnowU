"""Write handlers for the three edge kinds, ledger events, snapshots and archive segments."""

from __future__ import annotations

import math
from typing import Any, Mapping

from .errors import StorageError
from .operations import (
    EdgeArchiveOp,
    EdgeRestoreOp,
    RelatedCreateOp,
    RelatedDeltaOp,
    SegmentArchiveOp,
    SegmentRestoreOp,
    StructuralCreateOp,
    SupersedeCreateOp,
)
from .pure import compose_params_hash, compose_related_weight, state_hash
from .records import (
    ArchiveAudit,
    EdgeEvent,
    EdgeRecord,
    RelatedDeltaSpec,
    SegmentRecord,
    SnapshotView,
)
from .replay import events_hash, fold_related_events
from .rowmap import edge_from_row, event_from_row, json_text, segment_from_row, snapshot_from_row
from .store_log import StoreLogDraft
from .validation import FieldValidationError, validate_evidence
from .write_common import OpOutcome, TxEnv, archive_extra

_CHANNELS = ("U", "A", "P")


def _edge_draft(
    env: TxEnv,
    event_type: str,
    edge: EdgeRecord,
    *,
    before: Mapping[str, Any] | None,
    after: Mapping[str, Any] | None,
    extra: Mapping[str, Any],
) -> StoreLogDraft:
    return StoreLogDraft(
        event_type=event_type,
        object_kind="edge",
        object_id=edge.id,
        before=before,
        after=after,
        extra=dict(extra),
    )


def _require_edge(conn: Any, edge_id: str) -> EdgeRecord:
    row = conn.execute(
        "SELECT e.*, s.state AS state FROM edges e"
        " JOIN edge_effective_state s ON s.edge_id = e.id WHERE e.id = ?",
        (edge_id,),
    ).fetchone()
    if row is None:
        raise StorageError("E_EDGE_NOT_FOUND", "边不存在", details={"edge_id": edge_id})
    return edge_from_row(row)


def _effective_state(conn: Any, edge_id: str) -> str | None:
    row = conn.execute(
        "SELECT state FROM edge_effective_state WHERE edge_id = ?", (edge_id,)
    ).fetchone()
    return None if row is None else str(row["state"])


def _require_nodes_exist(conn: Any, *node_ids: str) -> None:
    for node_id in node_ids:
        if not isinstance(node_id, str) or not node_id.strip():
            raise StorageError("E_EDGE_VALIDATION", "node id must be non-empty", details={"field": "node_id"})
        if conn.execute("SELECT 1 FROM nodes WHERE id = ?", (node_id,)).fetchone() is None:
            raise StorageError("E_NODE_NOT_FOUND", "节点不存在", details={"node_id": node_id})


def _validated_edge_evidence(evidence: Any, *, require_non_empty: bool) -> list[dict[str, Any]]:
    try:
        items = validate_evidence(
            evidence,
            "evidence",
            node_context=False,
            require_non_empty=require_non_empty,
        )
    except FieldValidationError as exc:
        raise StorageError("E_EDGE_VALIDATION", str(exc), details={"field": exc.field}) from exc
    return [dict(item) for item in items]


def _insert_edge_row(env: TxEnv, edge: EdgeRecord) -> None:
    env.conn.execute(
        "INSERT INTO edges(id, type, src_id, dst_id, evidence, created_by, created_at, updated_at)"
        " VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        (
            edge.id,
            edge.type,
            edge.src_id,
            edge.dst_id,
            json_text(list(edge.evidence)),
            edge.created_by,
            edge.created_at,
            edge.updated_at,
        ),
    )


def _append_event(
    env: TxEnv,
    edge_id: str,
    kind: str,
    *,
    actor_kind: str | None,
    direction: str,
    magnitude: float,
    evidence: list[dict[str, Any]],
    operation_id: str | None = None,
) -> EdgeEvent:
    event_id = env.new_id("event")
    cursor = env.conn.execute(
        "INSERT INTO edge_events(event_id, edge_id, kind, actor_kind, direction, magnitude, evidence, time,"
        " operation_id) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            event_id,
            edge_id,
            kind,
            actor_kind,
            direction,
            magnitude,
            json_text(evidence),
            env.now,
            operation_id or env.ctx.operation_id,
        ),
    )
    seq = int(cursor.lastrowid)
    return EdgeEvent(
        seq=seq,
        event_id=event_id,
        edge_id=edge_id,
        kind=kind,
        actor_kind=actor_kind,
        direction=direction,
        magnitude=magnitude,
        evidence=tuple(dict(item) for item in evidence),
        time=env.now,
        operation_id=operation_id or env.ctx.operation_id,
    )


def _load_events(conn: Any, edge_id: str | None = None, *, after_seq: int | None = None) -> list[EdgeEvent]:
    clauses: list[str] = []
    params: list[Any] = []
    if edge_id is not None:
        clauses.append("edge_id = ?")
        params.append(edge_id)
    if after_seq is not None:
        clauses.append("seq > ?")
        params.append(after_seq)
    where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
    rows = conn.execute(f"SELECT * FROM edge_events{where} ORDER BY seq", params).fetchall()
    return [event_from_row(row) for row in rows]


def _load_snapshot(conn: Any, edge_id: str) -> SnapshotView | None:
    row = conn.execute("SELECT * FROM edge_snapshot WHERE edge_id = ?", (edge_id,)).fetchone()
    return snapshot_from_row(row) if row is not None else None


def _write_snapshot(
    env: TxEnv,
    *,
    edge_id: str,
    u: float,
    a: float,
    p: float,
    weight: float,
    params_hash: str,
    last_event_seq: int,
    updated_at: str,
) -> SnapshotView:
    existing = env.conn.execute("SELECT 1 FROM edge_snapshot WHERE edge_id = ?", (edge_id,)).fetchone()
    if existing is None:
        env.conn.execute(
            "INSERT INTO edge_snapshot(edge_id, u, a, p, weight, params_hash, last_event_seq, updated_at)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (edge_id, u, a, p, weight, params_hash, last_event_seq, updated_at),
        )
    else:
        env.conn.execute(
            "UPDATE edge_snapshot SET u = ?, a = ?, p = ?, weight = ?, params_hash = ?, last_event_seq = ?,"
            " updated_at = ? WHERE edge_id = ?",
            (u, a, p, weight, params_hash, last_event_seq, updated_at, edge_id),
        )
    return SnapshotView(
        edge_id=edge_id,
        u=float(u),
        a=float(a),
        p=float(p),
        weight=float(weight),
        params_hash=params_hash,
        last_event_seq=int(last_event_seq),
        updated_at=updated_at,
    )


def _validate_delta_arguments(env: TxEnv, channel: Any, direction: Any, magnitude: Any) -> float:
    if channel not in _CHANNELS:
        raise StorageError(
            "E_CHANNEL_OUT_OF_RANGE", "channel must be U, A or P", details={"channel": channel}
        )
    if direction not in ("+", "-"):
        raise StorageError(
            "E_CHANNEL_OUT_OF_RANGE", "direction must be '+' or '-'", details={"direction": direction}
        )
    if (
        isinstance(magnitude, bool)
        or not isinstance(magnitude, (int, float))
        or not math.isfinite(float(magnitude))
        or float(magnitude) <= 0
    ):
        raise StorageError(
            "E_CHANNEL_OUT_OF_RANGE",
            "magnitude must be a finite number > 0",
            details={"magnitude": magnitude},
        )
    return float(magnitude)


def _append_related_delta(
    env: TxEnv,
    edge: EdgeRecord,
    *,
    channel: str,
    direction: str,
    magnitude: float,
    evidence: Any,
    drafts: list[StoreLogDraft],
) -> SnapshotView:
    amount = _validate_delta_arguments(env, channel, direction, magnitude)
    if edge.type != "related":
        raise StorageError(
            "E_EDGE_VALIDATION",
            "related_delta requires a related edge",
            details={"edge_id": edge.id, "type": edge.type},
        )
    if edge.revoked:
        raise StorageError("E_EDGE_REVOKED", "已撤销边不可追加 related_delta", details={"edge_id": edge.id})
    if edge.status == "archived":
        raise StorageError("E_EDGE_ARCHIVED", "归档边不可追加 related_delta", details={"edge_id": edge.id})
    validated_evidence = _validated_edge_evidence(evidence, require_non_empty=False)
    current = _load_snapshot(env.conn, edge.id)
    if current is None:
        state = fold_related_events(edge.id, _load_events(env.conn, edge.id), env.params)
        current = _write_snapshot(
            env,
            edge_id=edge.id,
            u=state.u,
            a=state.a,
            p=state.p,
            weight=state.weight,
            params_hash=state.params_hash,
            last_event_seq=state.last_event_seq or 0,
            updated_at=env.now,
        )
    values = {"U": current.u, "A": current.a, "P": current.p}
    cap = env.params.channel_cap(channel)
    sign = 1.0 if direction == "+" else -1.0
    candidate = values[channel] + sign * amount
    if candidate < 0:
        next_value = 0.0
    elif candidate > cap:
        if candidate - cap <= env.storage.replay_tolerance:
            next_value = cap
        else:
            raise StorageError(
                "E_CHANNEL_CAP_EXCEEDED",
                "通道调整后将超过当前注入上限",
                details={"channel": channel, "current": values[channel], "next": candidate, "cap": cap},
            )
    else:
        next_value = candidate
    values[channel] = next_value
    event = _append_event(
        env,
        edge.id,
        "related_delta",
        actor_kind=channel,
        direction=direction,
        magnitude=amount,
        evidence=validated_evidence,
    )
    new_hash = compose_params_hash(env.params)
    weight = compose_related_weight(values["U"], values["A"], values["P"], env.params)
    snapshot = _write_snapshot(
        env,
        edge_id=edge.id,
        u=values["U"],
        a=values["A"],
        p=values["P"],
        weight=weight,
        params_hash=new_hash,
        last_event_seq=event.seq,
        updated_at=env.now,
    )
    env.conn.execute("UPDATE edges SET updated_at = ? WHERE id = ?", (env.now, edge.id))
    drafts.append(
        StoreLogDraft(
            event_type="edge_feedback",
            object_kind="edge_event",
            object_id=event.event_id,
            before={"version": current.last_event_seq, "hash": state_hash(current.to_dict())},
            after={"version": event.seq, "hash": state_hash(snapshot.to_dict())},
            extra={
                "edge_id": edge.id,
                "edge_event_seq": event.seq,
                "edge_event_id": event.event_id,
                "channel": channel,
                "direction": direction,
                "magnitude": amount,
                "evidence_count": len(validated_evidence),
            },
        )
    )
    return snapshot


def handle_related_create(env: TxEnv, op: RelatedCreateOp) -> OpOutcome:
    if op.a_id == op.b_id:
        raise StorageError("E_EDGE_VALIDATION", "self-loop is not allowed", details={"reason": "self_loop"})
    _require_nodes_exist(env.conn, op.a_id, op.b_id)
    src_id, dst_id = (op.a_id, op.b_id) if op.a_id < op.b_id else (op.b_id, op.a_id)
    row = env.conn.execute(
        "SELECT e.*, s.state AS state FROM edges e"
        " JOIN edge_effective_state s ON s.edge_id = e.id"
        " WHERE e.type = 'related' AND e.src_id = ? AND e.dst_id = ?",
        (src_id, dst_id),
    ).fetchone()
    if row is not None:
        if op.require_new:
            raise StorageError(
                "E_EDGE_ALREADY_EXISTS",
                "相关边已存在",
                details={"edge_id": row["id"]},
            )
        return OpOutcome(value=edge_from_row(row))
    edge = EdgeRecord(
        id=env.new_id("edge"),
        type="related",
        src_id=src_id,
        dst_id=dst_id,
        evidence=(),
        created_by=env.ctx.actor.id,
        created_at=env.now,
        updated_at=env.now,
        status="active",
    )
    _insert_edge_row(env, edge)
    created = _append_event(
        env,
        edge.id,
        "edge_created",
        actor_kind=None,
        direction="none",
        magnitude=0.0,
        evidence=[],
    )
    _write_snapshot(
        env,
        edge_id=edge.id,
        u=0.0,
        a=0.0,
        p=0.0,
        weight=compose_related_weight(0.0, 0.0, 0.0, env.params),
        params_hash=compose_params_hash(env.params),
        last_event_seq=created.seq,
        updated_at=env.now,
    )
    drafts = [
        _edge_draft(
            env,
            "edge_create",
            edge,
            before=None,
            after={"version": 1, "hash": edge.state_hash()},
            extra={
                "edge_type": "related",
                "src_id": src_id,
                "dst_id": dst_id,
                "edge_event_seq": created.seq,
                "edge_event_id": created.event_id,
            },
        )
    ]
    for spec in op.initial_deltas:
        if not isinstance(spec, RelatedDeltaSpec):
            raise StorageError("E_WRITE_OPERATION_INVALID", "initial_deltas must contain RelatedDeltaSpec")
        _append_related_delta(
            env,
            edge,
            channel=spec.channel,
            direction=spec.direction,
            magnitude=spec.magnitude,
            evidence=spec.evidence,
            drafts=drafts,
        )
    final_edge = _require_edge(env.conn, edge.id)
    return OpOutcome(value=final_edge, drafts=drafts)


def handle_structural_create(env: TxEnv, op: StructuralCreateOp) -> OpOutcome:
    if op.src_id == op.dst_id:
        raise StorageError("E_EDGE_VALIDATION", "self-loop is not allowed", details={"reason": "self_loop"})
    _require_nodes_exist(env.conn, op.src_id, op.dst_id)
    evidence = _validated_edge_evidence(op.evidence, require_non_empty=True)
    if not isinstance(op.created_by, str) or not op.created_by.strip():
        raise StorageError("E_EDGE_VALIDATION", "created_by must be non-empty", details={"field": "created_by"})
    row = env.conn.execute(
        "SELECT e.*, s.state AS state FROM edges e"
        " JOIN edge_effective_state s ON s.edge_id = e.id"
        " WHERE e.type = 'structural' AND e.src_id = ? AND e.dst_id = ?",
        (op.src_id, op.dst_id),
    ).fetchone()
    if row is not None:
        return OpOutcome(value=edge_from_row(row))
    edge = EdgeRecord(
        id=env.new_id("edge"),
        type="structural",
        src_id=op.src_id,
        dst_id=op.dst_id,
        evidence=tuple(evidence),
        created_by=op.created_by.strip(),
        created_at=env.now,
        updated_at=env.now,
        status="active",
    )
    _insert_edge_row(env, edge)
    created = _append_event(
        env,
        edge.id,
        "edge_created",
        actor_kind=None,
        direction="none",
        magnitude=0.0,
        evidence=evidence,
    )
    draft = _edge_draft(
        env,
        "edge_create",
        edge,
        before=None,
        after={"version": 1, "hash": edge.state_hash()},
        extra={
            "edge_type": "structural",
            "src_id": edge.src_id,
            "dst_id": edge.dst_id,
            "edge_event_seq": created.seq,
            "edge_event_id": created.event_id,
        },
    )
    return OpOutcome(value=edge, drafts=[draft])


def ensure_structural_edge_in_tx(
    env: TxEnv,
    *,
    src_id: str,
    dst_id: str,
    evidence: list[dict[str, Any]] | tuple[dict[str, Any], ...],
    created_by: str = "program:anchor-policy",
) -> tuple[EdgeRecord, list[StoreLogDraft]]:
    """Public hook helper (5738): idempotently create a structural edge inside a write transaction.

    Intended for scene-bind hooks registered via
    ``MemoryEngine.register_scene_bind_hook``. Reuses the regular structural
    handler (evidence required, no U/A/P channels, no edge_snapshot rows) and
    returns ``(edge_record, drafts)``; callers should return ``drafts`` from the
    hook so audit entries are committed with the surrounding transaction.
    """

    outcome = handle_structural_create(
        env,
        StructuralCreateOp(src_id=src_id, dst_id=dst_id, evidence=evidence, created_by=created_by),
    )
    return outcome.value, list(outcome.drafts)


def _supersede_reaches(conn: Any, start: str, target: str) -> bool:
    rows = conn.execute(
        "SELECT e.src_id, e.dst_id FROM edges e"
        " JOIN edge_effective_state s ON s.edge_id = e.id"
        " WHERE e.type = 'supersede' AND s.state = 'active'"
    ).fetchall()
    adjacency: dict[str, list[str]] = {}
    for row in rows:
        adjacency.setdefault(row["src_id"], []).append(row["dst_id"])
    seen = {start}
    stack = [start]
    while stack:
        node = stack.pop()
        if node == target:
            return True
        for neighbor in adjacency.get(node, ()):
            if neighbor not in seen:
                seen.add(neighbor)
                stack.append(neighbor)
    return False


def handle_supersede_create(env: TxEnv, op: SupersedeCreateOp) -> OpOutcome:
    if op.old_id == op.new_id:
        raise StorageError(
            "E_SUPERSEDE_CYCLE",
            "替代边不可自环",
            details={"reason": "self_loop", "node_id": op.old_id},
        )
    _require_nodes_exist(env.conn, op.old_id, op.new_id)
    evidence = _validated_edge_evidence(op.evidence, require_non_empty=True)
    if not isinstance(op.created_by, str) or not op.created_by.strip():
        raise StorageError("E_EDGE_VALIDATION", "created_by must be non-empty", details={"field": "created_by"})
    row = env.conn.execute(
        "SELECT e.*, s.state AS state FROM edges e"
        " JOIN edge_effective_state s ON s.edge_id = e.id"
        " WHERE e.type = 'supersede' AND e.src_id = ? AND e.dst_id = ?",
        (op.old_id, op.new_id),
    ).fetchone()
    if row is not None:
        existing = edge_from_row(row)
        if existing.revoked:
            raise StorageError(
                "E_EDGE_REVOKED",
                "该替代边已被撤销（永久失效），不可复用",
                details={"edge_id": existing.id, "src_id": op.old_id, "dst_id": op.new_id},
            )
        return OpOutcome(value=existing)
    if _supersede_reaches(env.conn, op.new_id, op.old_id):
        raise StorageError(
            "E_SUPERSEDE_CYCLE",
            "替代边会形成有向环",
            details={"src_id": op.old_id, "dst_id": op.new_id},
        )
    edge = EdgeRecord(
        id=env.new_id("edge"),
        type="supersede",
        src_id=op.old_id,
        dst_id=op.new_id,
        evidence=tuple(evidence),
        created_by=op.created_by.strip(),
        created_at=env.now,
        updated_at=env.now,
        status="active",
    )
    _insert_edge_row(env, edge)
    created = _append_event(
        env,
        edge.id,
        "edge_created",
        actor_kind=None,
        direction="none",
        magnitude=0.0,
        evidence=evidence,
    )
    draft = _edge_draft(
        env,
        "edge_create",
        edge,
        before=None,
        after={"version": 1, "hash": edge.state_hash()},
        extra={
            "edge_type": "supersede",
            "src_id": edge.src_id,
            "dst_id": edge.dst_id,
            "edge_event_seq": created.seq,
            "edge_event_id": created.event_id,
        },
    )
    return OpOutcome(value=edge, drafts=[draft])


def handle_related_delta(env: TxEnv, op: RelatedDeltaOp) -> OpOutcome:
    edge = _require_edge(env.conn, op.edge_id)
    if edge.type != "related":
        raise StorageError(
            "E_EDGE_VALIDATION", "related_delta requires a related edge", details={"edge_id": edge.id}
        )
    drafts: list[StoreLogDraft] = []
    snapshot = _append_related_delta(
        env,
        edge,
        channel=op.channel,
        direction=op.direction,
        magnitude=op.magnitude,
        evidence=op.evidence,
        drafts=drafts,
    )
    return OpOutcome(value=snapshot, drafts=drafts)


def _audit_for_edge(ctx_actor: Any, audit: ArchiveAudit | None, ctx: Any) -> ArchiveAudit:
    if audit is None:
        return ArchiveAudit(batch_id=ctx.batch_id or ctx.operation_id, operation_id=ctx.operation_id)
    if audit.operation_id != ctx.operation_id:
        raise StorageError("E_WRITE_CONTEXT_INVALID", "archive audit operation_id 与写入上下文不一致")
    return audit


def _with_audit_evidence(
    evidence: list[dict[str, Any]], audit: ArchiveAudit
) -> list[dict[str, Any]]:
    """Append audit references (batch / confirmation / reason) without copying raw tokens."""

    enriched = list(evidence)
    existing = {
        str(item.get("event_id"))
        for item in enriched
        if isinstance(item, Mapping) and item.get("kind") == "event"
    }
    references: list[str] = []
    if audit.batch_id:
        references.append(f"batch:{audit.batch_id}")
    if audit.confirmation_ref is not None:
        token_ref = audit.confirmation_ref.get("token_ref")
        if token_ref:
            references.append(f"confirmation:{token_ref}")
    if audit.reason_code:
        references.append(f"reason:{audit.reason_code}")
    for value in references:
        if value not in existing:
            enriched.append({"kind": "event", "event_id": value})
    return enriched


def handle_edge_archive(env: TxEnv, op: EdgeArchiveOp) -> OpOutcome:
    edge = _require_edge(env.conn, op.edge_id)
    if env.ctx.actor.kind not in ("program", "migration"):
        raise StorageError(
            "E_ARCHIVE_FORBIDDEN",
            "边归档仅允许受控维护/治理路径（program/migration）",
            details={"actor_kind": env.ctx.actor.kind},
        )
    audit = _audit_for_edge(env.ctx.actor, op.audit, env.ctx)
    evidence = _with_audit_evidence(
        _validated_edge_evidence(op.evidence, require_non_empty=True), audit
    )
    if edge.revoked:
        raise StorageError(
            "E_EDGE_REVOKED",
            "已撤销边为终态，不可归档",
            details={"edge_id": edge.id},
        )
    if edge.status == "archived":
        return OpOutcome(value=edge)
    previous_seq_row = env.conn.execute(
        "SELECT COALESCE(MAX(seq), 0) AS seq FROM edge_events WHERE edge_id = ?", (edge.id,)
    ).fetchone()
    previous_seq = int(previous_seq_row["seq"])
    event = _append_event(
        env,
        edge.id,
        "edge_archive",
        actor_kind=None,
        direction="none",
        magnitude=0.0,
        evidence=evidence,
    )
    env.conn.execute("UPDATE edges SET updated_at = ? WHERE id = ?", (env.now, edge.id))
    if edge.type == "related":
        _write_snapshot(
            env,
            edge_id=edge.id,
            u=0.0,
            a=0.0,
            p=0.0,
            weight=0.0,
            params_hash=compose_params_hash(env.params),
            last_event_seq=event.seq,
            updated_at=env.now,
        )
    updated = _require_edge(env.conn, edge.id)
    draft = _edge_draft(
        env,
        "edge_archive",
        updated,
        before={"version": previous_seq, "hash": edge.state_hash()},
        after={"version": event.seq, "hash": updated.state_hash()},
        extra={
            "edge_event_seq": event.seq,
            "edge_event_id": event.event_id,
            "archive": archive_extra(
                env.ctx, audit, action="archive", state_before="active", state_after="archived"
            ),
        },
    )
    return OpOutcome(value=updated, drafts=[draft])


def handle_edge_restore(env: TxEnv, op: EdgeRestoreOp) -> OpOutcome:
    edge = _require_edge(env.conn, op.edge_id)
    audit = _audit_for_edge(env.ctx.actor, op.audit, env.ctx)
    evidence = _with_audit_evidence(
        _validated_edge_evidence(op.evidence, require_non_empty=True), audit
    )
    if edge.revoked:
        raise StorageError(
            "E_EDGE_REVOKED",
            "已撤销边为终态，不可恢复",
            details={"edge_id": edge.id},
        )
    if edge.status == "active":
        return OpOutcome(value=edge)
    previous_seq_row = env.conn.execute(
        "SELECT COALESCE(MAX(seq), 0) AS seq FROM edge_events WHERE edge_id = ?", (edge.id,)
    ).fetchone()
    previous_seq = int(previous_seq_row["seq"])
    event = _append_event(
        env,
        edge.id,
        "edge_restore",
        actor_kind=None,
        direction="none",
        magnitude=0.0,
        evidence=evidence,
    )
    env.conn.execute("UPDATE edges SET updated_at = ? WHERE id = ?", (env.now, edge.id))
    if edge.type == "related":
        state = fold_related_events(edge.id, _load_events(env.conn, edge.id), env.params)
        _write_snapshot(
            env,
            edge_id=edge.id,
            u=state.accum_u,
            a=state.accum_a,
            p=state.accum_p,
            weight=state.weight,
            params_hash=state.params_hash,
            last_event_seq=state.last_event_seq or event.seq,
            updated_at=env.now,
        )
    updated = _require_edge(env.conn, edge.id)
    draft = _edge_draft(
        env,
        "edge_restore",
        updated,
        before={"version": previous_seq, "hash": edge.state_hash()},
        after={"version": event.seq, "hash": updated.state_hash()},
        extra={
            "edge_event_seq": event.seq,
            "edge_event_id": event.event_id,
            "archive": archive_extra(
                env.ctx, audit, action="restore", state_before="archived", state_after="active"
            ),
        },
    )
    return OpOutcome(value=updated, drafts=[draft])


def _segment_draft(record: SegmentRecord) -> StoreLogDraft:
    return StoreLogDraft(
        event_type="migration",
        object_kind="edge_event",
        object_id=record.segment_id,
        before=None,
        after={"version": record.record_seq, "hash": state_hash(record.to_dict())},
        extra={"segment": record.to_dict()},
    )


def _segment_events(env: TxEnv, seq_from: Any, seq_to: Any, event_count: Any) -> list[EdgeEvent]:
    """Load and validate a complete contiguous event interval for segment records."""

    if (
        isinstance(seq_from, bool)
        or isinstance(seq_to, bool)
        or isinstance(event_count, bool)
        or not isinstance(seq_from, int)
        or not isinstance(seq_to, int)
        or not isinstance(event_count, int)
        or seq_from < 1
        or seq_to < seq_from
        or event_count < 1
        or event_count != seq_to - seq_from + 1
    ):
        raise StorageError(
            "E_EDGE_EVENT_RANGE_INVALID",
            "invalid seq range or event_count",
            details={"seq_from": seq_from, "seq_to": seq_to, "event_count": event_count},
        )
    rows = env.conn.execute(
        "SELECT * FROM edge_events WHERE seq BETWEEN ? AND ? ORDER BY seq", (seq_from, seq_to)
    ).fetchall()
    events = [event_from_row(row) for row in rows]
    if (
        len(events) != event_count
        or not events
        or events[0].seq != seq_from
        or events[-1].seq != seq_to
    ):
        raise StorageError(
            "E_EDGE_EVENT_RANGE_INVALID",
            "range must be a contiguous complete existing seq interval",
            details={
                "seq_from": seq_from,
                "seq_to": seq_to,
                "event_count": event_count,
                "rows": len(events),
            },
        )
    return events


def _verify_segment_archive_hash(env: TxEnv, archive: SegmentRecord) -> None:
    """Recompute the interval hash and reject tampered archive segment records."""

    events = _segment_events(env, archive.seq_from, archive.seq_to, archive.event_count)
    actual = events_hash(events)
    if actual != archive.events_hash:
        raise StorageError(
            "E_EDGE_EVENT_HASH_MISMATCH",
            "events_hash 与区间事件实际哈希不符",
            details={
                "segment_id": archive.segment_id,
                "seq_from": archive.seq_from,
                "seq_to": archive.seq_to,
                "expected": archive.events_hash,
                "actual": actual,
            },
        )


def handle_segment_archive(env: TxEnv, op: SegmentArchiveOp) -> OpOutcome:
    if env.ctx.actor.kind not in ("program", "migration"):
        raise StorageError(
            "E_ARCHIVE_FORBIDDEN",
            "边事件归档段仅允许 program/migration",
            details={"actor_kind": env.ctx.actor.kind},
        )
    if not isinstance(op.batch_id, str) or not op.batch_id.strip():
        raise StorageError("E_EDGE_EVENT_RANGE_INVALID", "batch_id must be non-empty")
    if (
        isinstance(op.seq_from, bool)
        or isinstance(op.seq_to, bool)
        or not isinstance(op.seq_from, int)
        or not isinstance(op.seq_to, int)
        or op.seq_from < 1
        or op.seq_to < op.seq_from
    ):
        raise StorageError(
            "E_EDGE_EVENT_RANGE_INVALID",
            "invalid seq range",
            details={"seq_from": op.seq_from, "seq_to": op.seq_to},
        )
    expected_count = op.seq_to - op.seq_from + 1
    events = _segment_events(env, op.seq_from, op.seq_to, expected_count)
    overlaps = env.conn.execute(
        "SELECT s.seq_from, s.seq_to FROM edge_event_segments s WHERE s.record_kind = 'archive'"
        " AND NOT EXISTS (SELECT 1 FROM edge_event_segments r WHERE r.segment_id = s.segment_id"
        " AND r.record_kind = 'restore') AND NOT (? < s.seq_from OR ? > s.seq_to)",
        (op.seq_to, op.seq_from),
    ).fetchall()
    if overlaps:
        raise StorageError(
            "E_EDGE_EVENT_SEGMENT_OVERLAP",
            "归档段与当前已归档段区间重叠",
            details={"seq_from": op.seq_from, "seq_to": op.seq_to},
        )
    digest = events_hash(events)
    segment_id = env.new_id("segment")
    cursor = env.conn.execute(
        "INSERT INTO edge_event_segments(segment_id, record_kind, batch_id, rollback_of_batch_id, seq_from,"
        " seq_to, event_count, events_hash, actor_kind, actor_id, at, operation_id)"
        " VALUES (?, 'archive', ?, NULL, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            segment_id,
            op.batch_id,
            op.seq_from,
            op.seq_to,
            expected_count,
            digest,
            env.ctx.actor.kind,
            env.ctx.actor.id,
            env.now,
            env.ctx.operation_id,
        ),
    )
    record = segment_from_row(
        env.conn.execute(
            "SELECT * FROM edge_event_segments WHERE record_seq = ?", (int(cursor.lastrowid),)
        ).fetchone()
    )
    return OpOutcome(value=record, drafts=[_segment_draft(record)])


def handle_segment_restore(env: TxEnv, op: SegmentRestoreOp) -> OpOutcome:
    if env.ctx.actor.kind not in ("user", "program", "migration"):
        raise StorageError(
            "E_ARCHIVE_FORBIDDEN",
            "边事件归档段恢复仅允许 user/program/migration",
            details={"actor_kind": env.ctx.actor.kind},
        )
    if not isinstance(op.batch_id, str) or not op.batch_id.strip():
        raise StorageError("E_EDGE_EVENT_RANGE_INVALID", "batch_id must be non-empty")
    if op.rollback_of_batch_id is not None and (
        not isinstance(op.rollback_of_batch_id, str) or not op.rollback_of_batch_id.strip()
    ):
        raise StorageError("E_EDGE_EVENT_RANGE_INVALID", "rollback_of_batch_id must be null or non-empty")
    archive_row = env.conn.execute(
        "SELECT * FROM edge_event_segments WHERE segment_id = ? AND record_kind = 'archive'",
        (op.segment_id,),
    ).fetchone()
    if archive_row is None:
        raise StorageError(
            "E_EDGE_EVENT_RANGE_INVALID",
            "segment archive record does not exist",
            details={"segment_id": op.segment_id},
        )
    archive = segment_from_row(archive_row)
    _verify_segment_archive_hash(env, archive)
    existing_restore = env.conn.execute(
        "SELECT * FROM edge_event_segments WHERE segment_id = ? AND record_kind = 'restore'",
        (op.segment_id,),
    ).fetchone()
    if existing_restore is not None:
        return OpOutcome(value=segment_from_row(existing_restore))
    cursor = env.conn.execute(
        "INSERT INTO edge_event_segments(segment_id, record_kind, batch_id, rollback_of_batch_id, seq_from,"
        " seq_to, event_count, events_hash, actor_kind, actor_id, at, operation_id)"
        " VALUES (?, 'restore', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            archive.segment_id,
            op.batch_id,
            op.rollback_of_batch_id,
            archive.seq_from,
            archive.seq_to,
            archive.event_count,
            archive.events_hash,
            env.ctx.actor.kind,
            env.ctx.actor.id,
            env.now,
            env.ctx.operation_id,
        ),
    )
    record = segment_from_row(
        env.conn.execute(
            "SELECT * FROM edge_event_segments WHERE record_seq = ?", (int(cursor.lastrowid),)
        ).fetchone()
    )
    return OpOutcome(value=record, drafts=[_segment_draft(record)])
