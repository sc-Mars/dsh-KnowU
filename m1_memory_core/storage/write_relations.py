"""Write handlers for relation merge/split/rollback, append-only op records and edge revocation."""

from __future__ import annotations

import json
from typing import Any, Mapping, Sequence

from .errors import StorageError
from .operations import (
    EdgeRevokeOp,
    NodeCreateOp,
    RelationMergeOp,
    RelationOpRecordOp,
    RelationOpAppendOp,
    RelationOpCorrectionOp,
    RelationRollbackOp,
    RelationSplitOp,
    SupersedeCreateOp,
)
from .pure import state_hash
from .records import (
    ArchiveAudit,
    EdgeRevocationRecord,
    NodeCreate,
    NodeRecord,
    NodeRelationOpRecord,
    RelationApplyReceipt,
    RelationRollbackReceipt,
)
from .rowmap import (
    edge_from_row,
    json_text,
    node_from_row,
    relation_op_from_row,
    revocation_from_row,
)
from .store_log import StoreLogDraft
from .validation import FieldValidationError, validate_evidence
from .write_common import OpOutcome, TxEnv, archive_extra
from .write_edges import (
    _effective_state,
    _require_edge,
    _validated_edge_evidence,
    handle_supersede_create,
)
from .write_nodes import _load_node, _require_node, handle_node_create

_SUPERSEDE_ACTIONS = ("supersede", "merge", "split")
_CORRECTION_ACTIONS = ("supersede", "merge", "split", "keep", "review")
_SNAPSHOT_FIELDS = (
    "title",
    "body",
    "source_kind",
    "source_refs",
    "evidence",
    "reference_text",
    "reference_pointers",
    "original_index_refs",
    "type",
    "status",
    "revision",
    "updated_at",
)
_SNAPSHOT_NODE_FIELDS = (
    "scene_id",
    "title",
    "body",
    "source_kind",
    "source_refs",
    "evidence",
    "reference_text",
    "reference_pointers",
    "original_index_refs",
    "type",
    "status",
    "revision",
    "updated_at",
)


# --------------------------------------------------------------------------- helpers
def _invalid(message: str, **details: Any) -> StorageError:
    return StorageError("E_WRITE_OPERATION_INVALID", message, details=details)


def _non_empty_str(value: Any, field: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise _invalid(f"{field} must be a non-empty string", field=field)
    return value


def _require_basis(basis: Any, action: str, *, max_chars: int = 500) -> str:
    if not isinstance(basis, str) or not basis.strip():
        raise StorageError(
            "E_RELATION_REVIEW_FIELDS_REQUIRED",
            f"{action} 记录必须提供非空 basis",
            details={"field": "basis", "action": action},
        )
    if len(basis) > max_chars:
        raise _invalid(f"basis must be <= {max_chars} characters", field="basis")
    return basis


def _string_list(value: Any, field: str) -> list[str]:
    if isinstance(value, (str, bytes)) or not isinstance(value, Sequence):
        raise _invalid(f"{field} must be an array of node ids", field=field)
    result: list[str] = []
    for item in value:
        if not isinstance(item, str) or not item.strip():
            raise _invalid(f"{field} items must be non-empty strings", field=field)
        result.append(item)
    return result


def _object_snapshot(value: Any, field: str) -> dict[str, Any]:
    if isinstance(value, Mapping):
        return dict(value)
    raise _invalid(f"{field} must be an object", field=field)


def _validated_op_evidence(evidence: Any) -> list[dict[str, Any]]:
    try:
        items = validate_evidence(evidence, "evidence", node_context=False, require_non_empty=True)
    except FieldValidationError as exc:
        raise _invalid(str(exc), field=exc.field) from exc
    return [dict(item) for item in items]


def _validate_reviewer_fields(
    action: str,
    *,
    basis: Any,
    reviewer_kind: Any,
    confidence: Any,
    batch_id: Any,
) -> None:
    if reviewer_kind is not None and reviewer_kind not in ("llm", "human", "rule"):
        raise _invalid("reviewer_kind must be llm, human or rule", field="reviewer_kind")
    if confidence is not None:
        if isinstance(confidence, bool) or not isinstance(confidence, (int, float)) or not (0 <= float(confidence) <= 1):
            raise _invalid("confidence must be a number in [0, 1]", field="confidence")
    if action == "review":
        if (
            not isinstance(basis, str)
            or not basis.strip()
            or reviewer_kind is None
            or confidence is None
        ):
            raise StorageError(
                "E_RELATION_REVIEW_FIELDS_REQUIRED",
                "review 记录必须包含 basis、reviewer_kind 与 confidence",
                details={"action": "review"},
            )
    elif action in ("merge", "split"):
        _require_basis(basis, action)
    elif action == "keep":
        if batch_id is not None:
            _require_basis(basis, action)
    elif action == "promote":
        if (
            not isinstance(basis, str)
            or not basis.strip()
            or reviewer_kind is None
        ):
            raise StorageError(
                "E_RELATION_REVIEW_FIELDS_REQUIRED",
                "promote 记录必须包含 basis 与 reviewer_kind",
                details={"action": "promote"},
            )
    elif action == "history_backfill":
        if (
            not isinstance(batch_id, str)
            or not batch_id.strip()
            or not isinstance(basis, str)
            or not basis.strip()
        ):
            raise _invalid(
                "history_backfill 记录必须包含 batch_id 与 basis",
                action="history_backfill",
            )


def _validate_relation_confirmation(
    env: TxEnv, confirmed_by: Any, confirmation_ref: Any
) -> dict[str, Any]:
    if (
        not isinstance(confirmed_by, str)
        or not confirmed_by.startswith("user:")
        or len(confirmed_by.strip()) <= len("user:")
    ):
        raise StorageError(
            "E_RELATION_CONFIRMATION_REQUIRED",
            "关系合并/拆分需要用户显式确认（confirmed_by=user:<id>）",
            details={"field": "confirmed_by"},
        )
    actor = env.ctx.actor
    actor_id = actor.id if actor.id.startswith("user:") else f"user:{actor.id}"
    if actor.kind != "user" or actor_id != confirmed_by:
        raise StorageError(
            "E_RELATION_CONFIRMATION_INVALID",
            "用户确认身份与写入上下文 actor 不一致",
            details={"actor_kind": actor.kind},
        )
    if not isinstance(confirmation_ref, Mapping):
        raise StorageError(
            "E_RELATION_CONFIRMATION_REQUIRED",
            "关系操作缺少确认凭证（preview/token_ref/confirmed_by/confirmed_at）",
            details={"field": "confirmation_ref"},
        )
    required = ("preview_id", "token_ref", "confirmed_by", "confirmed_at")
    missing = [key for key in required if not confirmation_ref.get(key)]
    if missing:
        raise StorageError(
            "E_RELATION_CONFIRMATION_REQUIRED",
            "确认凭证字段不完整",
            details={"missing": missing},
        )
    if confirmation_ref.get("confirmed_by") != confirmed_by:
        raise StorageError(
            "E_RELATION_CONFIRMATION_INVALID",
            "确认凭证的 confirmed_by 与本次请求不一致",
        )
    return dict(confirmation_ref)


def _snapshot_node(node: NodeRecord) -> dict[str, Any]:
    return {
        "scene_id": node.scene_id,
        "title": node.title,
        "body": node.body,
        "source_kind": node.source_kind,
        "source_refs": [dict(item) for item in node.source_refs],
        "evidence": [dict(item) for item in node.evidence],
        "reference_text": node.reference_text,
        "reference_pointers": [dict(item) for item in node.reference_pointers],
        "original_index_refs": list(node.original_index_refs),
        "type": node.type,
        "status": node.status,
        "revision": node.revision,
        "updated_at": node.updated_at,
    }


def _effective_status_of(conn: Any, node_id: str) -> str | None:
    row = conn.execute("SELECT status FROM nodes WHERE id = ?", (node_id,)).fetchone()
    if row is None:
        return None
    stored = str(row["status"])
    if stored != "active":
        return stored
    superseded = conn.execute(
        "SELECT 1 FROM edges e JOIN edge_effective_state s ON s.edge_id = e.id"
        " WHERE e.type = 'supersede' AND e.src_id = ? AND s.state = 'active' LIMIT 1",
        (node_id,),
    ).fetchone()
    return "superseded" if superseded is not None else "active"


def _load_source_nodes(conn: Any, source_ids: Sequence[str], expected_scene: str | None) -> list[NodeRecord]:
    nodes: list[NodeRecord] = []
    scenes: set[str | None] = set()
    for node_id in source_ids:
        row = conn.execute("SELECT * FROM nodes WHERE id = ?", (node_id,)).fetchone()
        if row is None:
            raise StorageError(
                "E_MERGE_SOURCE_NOT_ACTIVE",
                "合并/拆分源节点不存在",
                details={"node_id": node_id, "status": "missing"},
            )
        node = node_from_row(row)
        effective = _effective_status_of(conn, node_id)
        if effective != "active":
            raise StorageError(
                "E_MERGE_SOURCE_NOT_ACTIVE",
                "合并/拆分源节点必须为 effective active",
                details={"node_id": node_id, "status": effective},
            )
        nodes.append(node)
        scenes.add(node.scene_id)
    if len(scenes) > 1:
        raise StorageError(
            "E_RELATION_SCENE_MISMATCH",
            "关系操作的源节点必须属于同一 scene",
            details={"scene_ids": sorted(str(item) for item in scenes)},
        )
    scene = next(iter(scenes)) if scenes else None
    if expected_scene is not None and expected_scene != scene:
        raise StorageError(
            "E_RELATION_SCENE_MISMATCH",
            "关系操作声明的 scene 与源节点 scene 不一致",
            details={"expected_scene_id": expected_scene, "actual_scene_id": scene},
        )
    return nodes


def _existing_edges_snapshot(conn: Any, node_ids: Sequence[str]) -> list[dict[str, Any]]:
    if not node_ids:
        return []
    placeholders = ",".join("?" for _ in node_ids)
    rows = conn.execute(
        "SELECT e.*, s.state AS state FROM edges e"
        " JOIN edge_effective_state s ON s.edge_id = e.id"
        f" WHERE e.src_id IN ({placeholders}) OR e.dst_id IN ({placeholders})"
        " ORDER BY e.created_at, e.id",
        tuple(node_ids) + tuple(node_ids),
    ).fetchall()
    result = []
    for row in rows:
        edge = edge_from_row(row)
        result.append(
            {
                "edge_id": edge.id,
                "type": edge.type,
                "src_id": edge.src_id,
                "dst_id": edge.dst_id,
                "state": edge.effective_state,
            }
        )
    return result


def _relation_op_evidence(op_id: str) -> list[dict[str, Any]]:
    return [
        {"kind": "event", "event_id": f"user_confirmed:{op_id}"},
        {"kind": "event", "event_id": f"relation_op:{op_id}"},
    ]


def _relation_edge_evidence(op_id: str) -> list[dict[str, Any]]:
    return [
        {"kind": "event", "event_id": f"relation_op:{op_id}"},
        {"kind": "event", "event_id": f"user_confirmed:{op_id}"},
    ]


def _relation_metadata(
    base: Mapping[str, Any] | None,
    *,
    confirmed_by: str | None = None,
    confirmation: Mapping[str, Any] | None = None,
    invoked_by: str | None = None,
    session_id: str | None = None,
    scene_id: str | None = None,
) -> dict[str, Any]:
    metadata = dict(base or {})
    if confirmed_by is not None:
        metadata["confirmed_by"] = confirmed_by
    if confirmation is not None:
        metadata["confirmation"] = dict(confirmation)
        metadata["preview_id"] = confirmation.get("preview_id")
        metadata["token_ref"] = confirmation.get("token_ref")
    if invoked_by is not None:
        metadata["invoked_by"] = invoked_by
    if session_id is not None:
        metadata["session_id"] = session_id
    if scene_id is not None:
        metadata["scene_id"] = scene_id
    return metadata


def _insert_relation_op(
    env: TxEnv,
    *,
    op_id: str,
    action: str,
    actor_id: str,
    source_ids: Sequence[str],
    target_ids: Sequence[str],
    basis: str | None,
    reviewer_kind: str | None,
    reviewer: str | None,
    confidence: float | None,
    batch_id: str | None,
    manifest_ref: str | None,
    before_snapshot: Mapping[str, Any],
    after_snapshot: Mapping[str, Any],
    evidence: Sequence[Mapping[str, Any]],
    rollback_of_op_id: str | None,
    metadata: Mapping[str, Any],
) -> NodeRelationOpRecord:
    if not isinstance(op_id, str) or not op_id.strip():
        raise _invalid("op_id must be non-empty", field="op_id")
    validated_evidence = _validated_op_evidence(evidence)
    env.conn.execute(
        "INSERT INTO node_relation_ops(op_id, action, actor_id, created_at, operation_id,"
        " source_node_ids, target_node_ids, basis, reviewer_kind, reviewer, confidence, batch_id,"
        " manifest_ref, before_snapshot, after_snapshot, evidence, rollback_of_op_id, metadata)"
        " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            op_id,
            action,
            actor_id,
            env.now,
            env.ctx.operation_id,
            json_text(list(source_ids)),
            json_text(list(target_ids)),
            basis,
            reviewer_kind,
            reviewer,
            confidence,
            batch_id,
            manifest_ref,
            json_text(dict(before_snapshot)),
            json_text(dict(after_snapshot)),
            json_text(validated_evidence),
            rollback_of_op_id,
            json_text(dict(metadata)),
        ),
    )
    row = env.conn.execute("SELECT * FROM node_relation_ops WHERE op_id = ?", (op_id,)).fetchone()
    return relation_op_from_row(row)


def _relation_draft(
    op_id: str,
    action: str,
    source_ids: Sequence[str],
    target_ids: Sequence[str],
    *,
    rollback_of_op_id: str | None = None,
) -> StoreLogDraft:
    summary = {
        "op_id": op_id,
        "action": action,
        "source_node_ids": list(source_ids),
        "target_node_ids": list(target_ids),
        "rollback_of_op_id": rollback_of_op_id,
    }
    return StoreLogDraft(
        event_type="relation_op",
        object_kind="node_relation_op",
        object_id=op_id,
        before=None,
        after={"version": 1, "hash": state_hash(summary)},
        extra=summary,
    )


def _create_result_node(
    env: TxEnv,
    spec: Any,
    *,
    scene_id: str | None,
    op_id: str,
    drafts: list[StoreLogDraft],
) -> NodeRecord:
    title = getattr(spec, "title", None)
    body = getattr(spec, "body", None)
    content_tag = getattr(spec, "type", None)
    extra_source_refs = getattr(spec, "source_refs", ()) or ()
    extra_evidence = getattr(spec, "evidence", ()) or ()
    for name, items in (("source_refs", extra_source_refs), ("evidence", extra_evidence)):
        if isinstance(items, (str, bytes)) or not isinstance(items, Sequence):
            raise _invalid(f"result.{name} must be an array", field=f"result.{name}")
        for item in items:
            if not isinstance(item, Mapping):
                raise _invalid(f"result.{name} items must be objects", field=f"result.{name}")
    source_refs = [{"kind": "event", "event_id": f"relation_op:{op_id}"}] + [
        dict(item) for item in extra_source_refs
    ]
    evidence = _relation_op_evidence(op_id) + [dict(item) for item in extra_evidence]
    node = NodeCreate(
        title=title,
        body=body,
        source_kind="user_confirmed",
        source_refs=source_refs,
        evidence=evidence,
        scene_id=scene_id,
        id=getattr(spec, "node_id", None),
        reference_text=None,
        reference_pointers=(),
        original_index_refs=(),
        type=content_tag,
        status="active",
    )
    outcome = handle_node_create(env, NodeCreateOp(node))
    drafts.extend(outcome.drafts)
    return outcome.value


def _archive_node_row(
    env: TxEnv,
    node: NodeRecord,
    *,
    reason_code: str,
    op_id: str,
    drafts: list[StoreLogDraft],
) -> NodeRecord:
    if node.status == "rejected":
        raise StorageError(
            "E_NODE_STATUS_CONFLICT",
            "rejected 节点不可归档",
            details={"node_id": node.id, "status": node.status},
        )
    if node.status == "archived":
        return node
    updated = NodeRecord(
        id=node.id,
        scene_id=node.scene_id,
        title=node.title,
        body=node.body,
        source_kind=node.source_kind,
        source_refs=node.source_refs,
        evidence=node.evidence,
        reference_text=node.reference_text,
        reference_pointers=node.reference_pointers,
        original_index_refs=node.original_index_refs,
        type=node.type,
        status="archived",
        created_at=node.created_at,
        updated_at=env.now,
        revision=node.revision + 1,
    )
    cursor = env.conn.execute(
        "UPDATE nodes SET status = 'archived', revision = ?, updated_at = ? WHERE id = ? AND revision = ?",
        (updated.revision, updated.updated_at, updated.id, node.revision),
    )
    if cursor.rowcount != 1:
        raise StorageError(
            "E_NODE_REVISION_CONFLICT",
            "节点 revision 不匹配",
            details={"node_id": node.id, "expected_revision": node.revision},
        )
    audit = ArchiveAudit(
        batch_id=env.ctx.batch_id or env.ctx.operation_id,
        operation_id=env.ctx.operation_id,
        reason_code=reason_code,
    )
    drafts.append(
        StoreLogDraft(
            event_type="node_archive",
            object_kind="node",
            object_id=node.id,
            before={"version": node.revision, "hash": node.state_hash()},
            after={"version": updated.revision, "hash": updated.state_hash()},
            extra={
                "archive": archive_extra(
                    env.ctx, audit, action="archive", state_before="active", state_after="archived"
                ),
                "relation_op_id": op_id,
            },
        )
    )
    return updated


def _validate_node_snapshot(snapshot: Any, node_id: str) -> dict[str, Any]:
    if not isinstance(snapshot, Mapping):
        raise StorageError(
            "E_ROLLBACK_CONFLICT",
            "回滚快照缺少旧节点字段",
            details={"node_id": node_id, "reason": "snapshot_missing"},
        )
    missing = [field for field in _SNAPSHOT_FIELDS if field not in snapshot]
    if missing:
        raise StorageError(
            "E_ROLLBACK_CONFLICT",
            "回滚快照字段不完整",
            details={"node_id": node_id, "missing": missing},
        )
    return dict(snapshot)


def _restore_node_snapshot(
    env: TxEnv,
    node: NodeRecord,
    snapshot: Mapping[str, Any],
    *,
    op_id: str,
    drafts: list[StoreLogDraft],
) -> NodeRecord:
    values = _validate_node_snapshot(snapshot, node.id)
    title = str(values["title"])
    body = str(values["body"])
    source_kind = str(values["source_kind"])
    source_refs = [dict(item) for item in (values["source_refs"] or [])]
    evidence = [dict(item) for item in (values["evidence"] or [])]
    reference_text = values["reference_text"]
    reference_pointers = [dict(item) for item in (values["reference_pointers"] or [])]
    original_index_refs = [str(item) for item in (values["original_index_refs"] or [])]
    content_tag = values["type"]
    status = str(values["status"])
    revision = values["revision"]
    updated_at = str(values["updated_at"])
    if isinstance(revision, bool) or not isinstance(revision, int) or revision < 0:
        raise StorageError("E_ROLLBACK_CONFLICT", "回滚快照 revision 非法", details={"node_id": node.id})
    if status not in ("active", "archived", "rejected"):
        raise StorageError("E_ROLLBACK_CONFLICT", "回滚快照 status 非法", details={"node_id": node.id})
    scene_id = values.get("scene_id", node.scene_id)
    env.conn.execute(
        "UPDATE nodes SET scene_id = ?, title = ?, body = ?, source_kind = ?, source_refs = ?,"
        " evidence = ?, reference_text = ?, reference_pointers = ?, original_index_refs = ?, type = ?,"
        " status = ?, updated_at = ?, revision = ? WHERE id = ?",
        (
            scene_id,
            title,
            body,
            source_kind,
            json_text(source_refs),
            json_text(evidence),
            reference_text,
            json_text(reference_pointers),
            json_text(original_index_refs),
            content_tag,
            status,
            updated_at,
            revision,
            node.id,
        ),
    )
    restored = _require_node(env.conn, node.id)
    drafts.append(
        StoreLogDraft(
            event_type="node_restore",
            object_kind="node",
            object_id=node.id,
            before={"version": node.revision, "hash": node.state_hash()},
            after={"version": restored.revision, "hash": restored.state_hash()},
            extra={
                "relation_op_id": op_id,
                "restored_from_snapshot": True,
                "restored_fields": list(_SNAPSHOT_NODE_FIELDS),
            },
        )
    )
    return restored


def _revoke_edge_in_tx(
    env: TxEnv,
    *,
    edge_id: str,
    created_by_op_id: str,
    rollback_op_id: str,
    evidence: Sequence[Mapping[str, Any]],
    drafts: list[StoreLogDraft],
) -> tuple[EdgeRevocationRecord, bool]:
    edge = _require_edge(env.conn, edge_id)
    if edge.type != "supersede":
        raise StorageError(
            "E_EDGE_REVOKE_NOT_SUPERSEDE",
            "edge_revocations 仅允许 supersede 边",
            details={"edge_id": edge_id, "type": edge.type},
        )
    validated = _validated_op_evidence(evidence)
    existing = env.conn.execute(
        "SELECT * FROM edge_revocations WHERE edge_id = ?", (edge_id,)
    ).fetchone()
    if existing is not None:
        return revocation_from_row(existing), False
    state = _effective_state(env.conn, edge_id)
    previous_seq_row = env.conn.execute(
        "SELECT COALESCE(MAX(seq), 0) AS seq FROM edge_events WHERE edge_id = ?", (edge_id,)
    ).fetchone()
    previous_seq = int(previous_seq_row["seq"])
    if state == "archived":
        # B.1.5: 回滚路径遇到已归档的本次替代边，先在同一事务追加 edge_restore，
        # 再写 revocation，最终派生状态为 revoked。
        from .write_edges import _append_event

        _append_event(
            env,
            edge_id,
            "edge_restore",
            actor_kind=None,
            direction="none",
            magnitude=0.0,
            evidence=validated,
        )
    elif state != "active":
        raise StorageError(
            "E_ROLLBACK_CONFLICT",
            "替代边当前状态不可撤销",
            details={"edge_id": edge_id, "state": state},
        )
    env.conn.execute(
        "INSERT INTO edge_revocations(edge_id, created_by_op_id, rollback_op_id, actor_id, evidence, created_at)"
        " VALUES (?, ?, ?, ?, ?, ?)",
        (edge_id, created_by_op_id, rollback_op_id, env.ctx.actor.id, json_text(validated), env.now),
    )
    env.conn.execute("UPDATE edges SET updated_at = ? WHERE id = ?", (env.now, edge_id))
    record = revocation_from_row(
        env.conn.execute("SELECT * FROM edge_revocations WHERE edge_id = ?", (edge_id,)).fetchone()
    )
    updated = _require_edge(env.conn, edge_id)
    latest_seq_row = env.conn.execute(
        "SELECT COALESCE(MAX(seq), 0) AS seq FROM edge_events WHERE edge_id = ?", (edge_id,)
    ).fetchone()
    drafts.append(
        StoreLogDraft(
            event_type="edge_revoke",
            object_kind="edge",
            object_id=edge_id,
            before={"version": previous_seq, "hash": edge.state_hash()},
            after={"version": int(latest_seq_row["seq"]), "hash": updated.state_hash()},
            extra={
                "edge_id": edge_id,
                "created_by_op_id": created_by_op_id,
                "rollback_op_id": rollback_op_id,
                "state_before": state,
                "state_after": "revoked",
            },
        )
    )
    return record, True


def _metadata_of_row(row: Any) -> dict[str, Any]:
    try:
        value = json.loads(row["metadata"]) if isinstance(row["metadata"], str) else row["metadata"]
    except (TypeError, ValueError):
        return {}
    return dict(value) if isinstance(value, Mapping) else {}


def _edge_referenced_by_other_op(conn: Any, edge_id: str, target_op_id: str) -> bool:
    rows = conn.execute(
        "SELECT op_id, before_snapshot, after_snapshot, metadata FROM node_relation_ops WHERE op_id <> ?",
        (target_op_id,),
    ).fetchall()
    for row in rows:
        if _metadata_of_row(row).get("correction_of"):
            continue
        for column in ("before_snapshot", "after_snapshot"):
            try:
                snapshot = json.loads(row[column])
            except (TypeError, ValueError):
                continue
            if not isinstance(snapshot, Mapping):
                continue
            edges = snapshot.get("edges")
            if not isinstance(edges, list):
                continue
            for item in edges:
                if isinstance(item, Mapping) and item.get("edge_id") == edge_id:
                    return True
    return False


def _node_is_later_source(conn: Any, node_id: str, target_op_id: str) -> bool:
    rows = conn.execute(
        "SELECT op_id, action, source_node_ids, metadata FROM node_relation_ops"
        " WHERE op_id <> ? AND action IN ('supersede','merge','split')",
        (target_op_id,),
    ).fetchall()
    for row in rows:
        if _metadata_of_row(row).get("correction_of"):
            continue
        try:
            sources = json.loads(row["source_node_ids"])
        except (TypeError, ValueError):
            continue
        if isinstance(sources, list) and node_id in [str(item) for item in sources]:
            return True
    return False


# --------------------------------------------------------------------------- handlers
def handle_relation_merge(env: TxEnv, op: RelationMergeOp) -> OpOutcome:
    confirmation = _validate_relation_confirmation(env, op.confirmed_by, op.confirmation_ref)
    basis = _require_basis(op.basis, "merge")
    source_ids = _string_list(op.source_node_ids, "source_node_ids")
    minimum_sources = 1 if bool(getattr(op, "allow_single_source", False)) else 2
    if not (minimum_sources <= len(source_ids) <= 10):
        raise _invalid(
            f"merge requires {minimum_sources}..10 source_node_ids",
            field="source_node_ids",
        )
    if len(set(source_ids)) != len(source_ids):
        raise _invalid("source_node_ids must be unique", field="source_node_ids")
    nodes = _load_source_nodes(env.conn, source_ids, op.scene_id)
    scene_id = nodes[0].scene_id
    op_id = env.new_id("relation_op")
    drafts: list[StoreLogDraft] = []
    before_snapshot = {
        "nodes": {node.id: _snapshot_node(node) for node in nodes},
        "edges": _existing_edges_snapshot(env.conn, source_ids),
    }
    metadata = _relation_metadata(
        op.metadata,
        confirmed_by=op.confirmed_by,
        confirmation=confirmation,
        invoked_by=op.invoked_by,
        session_id=op.session_id,
        scene_id=scene_id,
    )
    result = _create_result_node(
        env, op.result, scene_id=scene_id, op_id=op_id, drafts=drafts
    )
    edge_evidence = _relation_edge_evidence(op_id)
    edges: list[tuple[str, str, str]] = []
    for source_id in source_ids:
        outcome = handle_supersede_create(
            env,
            SupersedeCreateOp(source_id, result.id, edge_evidence, env.ctx.actor.id),
        )
        drafts.extend(outcome.drafts)
        edge = outcome.value
        edges.append((edge.id, source_id, result.id))
    archived_nodes: dict[str, Any] = {}
    for node in nodes:
        updated = _archive_node_row(
            env, node, reason_code="relation_merge", op_id=op_id, drafts=drafts
        )
        archived_nodes[node.id] = {
            "status": updated.status,
            "revision": updated.revision,
            "updated_at": updated.updated_at,
        }
    after_snapshot = {
        "nodes": {**archived_nodes, result.id: _snapshot_node(result)},
        "edges": [
            {
                "edge_id": edge_id,
                "src_id": src_id,
                "dst_id": dst_id,
                "type": "supersede",
                "state": "active",
            }
            for edge_id, src_id, dst_id in edges
        ],
    }
    _insert_relation_op(
        env,
        op_id=op_id,
        action="merge",
        actor_id=env.ctx.actor.id,
        source_ids=source_ids,
        target_ids=[result.id],
        basis=basis,
        reviewer_kind="human",
        reviewer=op.confirmed_by,
        confidence=None,
        batch_id=op.batch_id,
        manifest_ref=op.manifest_ref,
        before_snapshot=before_snapshot,
        after_snapshot=after_snapshot,
        evidence=_relation_op_evidence(op_id),
        rollback_of_op_id=None,
        metadata=metadata,
    )
    drafts.append(_relation_draft(op_id, "merge", source_ids, [result.id]))
    receipt = RelationApplyReceipt(
        op_id=op_id,
        action="merge",
        operation_id=env.ctx.operation_id,
        created_at=env.now,
        source_node_ids=tuple(source_ids),
        result_node_ids=(result.id,),
        archived_node_ids=tuple(source_ids),
        supersede_edges=tuple(edges),
    )
    return OpOutcome(value=receipt, drafts=drafts)


def _check_split_duplicates(
    env: TxEnv, scene_id: str | None, specs: Sequence[Any]
) -> None:
    titles = [str(getattr(spec, "title", "")).strip() for spec in specs]
    if len(set(titles)) != len(titles):
        raise StorageError(
            "E_RELATION_DUPLICATE_RESULT",
            "split parts 存在重复标题",
            details={"titles": titles},
        )
    for spec in specs:
        title = str(getattr(spec, "title", ""))
        body = str(getattr(spec, "body", ""))
        if scene_id is None:
            rows = env.conn.execute(
                "SELECT id, body FROM nodes WHERE scene_id IS NULL AND title = ?", (title,)
            ).fetchall()
        else:
            rows = env.conn.execute(
                "SELECT id, body FROM nodes WHERE scene_id = ? AND title = ?", (scene_id, title)
            ).fetchall()
        for row in rows:
            if str(row["id"]).startswith("anchor:v1:"):
                continue
            if _effective_status_of(env.conn, str(row["id"])) != "active":
                continue
            if str(row["body"]) != body:
                raise StorageError(
                    "E_RELATION_DUPLICATE_RESULT",
                    "split 结果标题与同 scene 已有节点重复（异内容）",
                    details={"title": title, "existing_node_id": str(row["id"])},
                )


def handle_relation_split(env: TxEnv, op: RelationSplitOp) -> OpOutcome:
    confirmation = _validate_relation_confirmation(env, op.confirmed_by, op.confirmation_ref)
    basis = _require_basis(op.basis, "split")
    if not isinstance(op.source_node_id, str) or not op.source_node_id.strip():
        raise _invalid("source_node_id must be non-empty", field="source_node_id")
    parts = list(op.parts)
    if not (2 <= len(parts) <= 20):
        raise _invalid("split requires 2..20 parts", field="parts")
    nodes = _load_source_nodes(env.conn, [op.source_node_id], op.scene_id)
    source = nodes[0]
    scene_id = source.scene_id
    _check_split_duplicates(env, scene_id, parts)
    op_id = env.new_id("relation_op")
    drafts: list[StoreLogDraft] = []
    before_snapshot = {
        "nodes": {source.id: _snapshot_node(source)},
        "edges": _existing_edges_snapshot(env.conn, [source.id]),
    }
    metadata = _relation_metadata(
        op.metadata,
        confirmed_by=op.confirmed_by,
        confirmation=confirmation,
        invoked_by=op.invoked_by,
        session_id=op.session_id,
        scene_id=scene_id,
    )
    results: list[NodeRecord] = []
    for spec in parts:
        results.append(
            _create_result_node(env, spec, scene_id=scene_id, op_id=op_id, drafts=drafts)
        )
    edge_evidence = _relation_edge_evidence(op_id)
    edges: list[tuple[str, str, str]] = []
    for result in results:
        outcome = handle_supersede_create(
            env,
            SupersedeCreateOp(source.id, result.id, edge_evidence, env.ctx.actor.id),
        )
        drafts.extend(outcome.drafts)
        edge = outcome.value
        edges.append((edge.id, source.id, result.id))
    archived = _archive_node_row(
        env, source, reason_code="relation_split", op_id=op_id, drafts=drafts
    )
    after_snapshot = {
        "nodes": {
            source.id: {
                "status": archived.status,
                "revision": archived.revision,
                "updated_at": archived.updated_at,
            },
            **{result.id: _snapshot_node(result) for result in results},
        },
        "edges": [
            {
                "edge_id": edge_id,
                "src_id": src_id,
                "dst_id": dst_id,
                "type": "supersede",
                "state": "active",
            }
            for edge_id, src_id, dst_id in edges
        ],
    }
    result_ids = [result.id for result in results]
    _insert_relation_op(
        env,
        op_id=op_id,
        action="split",
        actor_id=env.ctx.actor.id,
        source_ids=[source.id],
        target_ids=result_ids,
        basis=basis,
        reviewer_kind="human",
        reviewer=op.confirmed_by,
        confidence=None,
        batch_id=op.batch_id,
        manifest_ref=op.manifest_ref,
        before_snapshot=before_snapshot,
        after_snapshot=after_snapshot,
        evidence=_relation_op_evidence(op_id),
        rollback_of_op_id=None,
        metadata=metadata,
    )
    drafts.append(_relation_draft(op_id, "split", [source.id], result_ids))
    receipt = RelationApplyReceipt(
        op_id=op_id,
        action="split",
        operation_id=env.ctx.operation_id,
        created_at=env.now,
        source_node_ids=(source.id,),
        result_node_ids=tuple(result_ids),
        archived_node_ids=(source.id,),
        supersede_edges=tuple(edges),
    )
    return OpOutcome(value=receipt, drafts=drafts)


def handle_relation_rollback(env: TxEnv, op: RelationRollbackOp) -> OpOutcome:
    if not isinstance(op.op_id, str) or not op.op_id.strip():
        raise _invalid("op_id must be non-empty", field="op_id")
    if not isinstance(op.rollback_of_op_id, str) or not op.rollback_of_op_id.strip():
        raise _invalid("rollback_of_op_id must be non-empty", field="rollback_of_op_id")
    target_row = env.conn.execute(
        "SELECT * FROM node_relation_ops WHERE op_id = ?", (op.rollback_of_op_id,)
    ).fetchone()
    if target_row is None:
        raise StorageError(
            "E_RELATION_OP_NOT_FOUND",
            "关系操作记录不存在",
            details={"op_id": op.rollback_of_op_id},
        )
    target = relation_op_from_row(target_row)
    if target.action not in _SUPERSEDE_ACTIONS:
        raise StorageError(
            "E_ROLLBACK_CONFLICT",
            "仅 supersede/merge/split 操作可回滚",
            details={"op_id": target.op_id, "action": target.action},
        )
    if env.conn.execute(
        "SELECT 1 FROM node_relation_ops WHERE action = 'rollback' AND rollback_of_op_id = ? LIMIT 1",
        (target.op_id,),
    ).fetchone() is not None:
        raise StorageError(
            "E_ROLLBACK_CONFLICT",
            "该关系操作已回滚过",
            details={"op_id": target.op_id, "reason": "already_rolled_back"},
        )
    if env.conn.execute(
        "SELECT 1 FROM node_relation_ops WHERE op_id = ?", (op.op_id,)
    ).fetchone() is not None:
        raise StorageError(
            "E_ROLLBACK_CONFLICT",
            "回滚操作 id 已存在",
            details={"op_id": op.op_id},
        )
    result_ids = list(target.target_node_ids)
    old_ids = list(target.source_node_ids)
    if not result_ids or not old_ids:
        raise StorageError(
            "E_ROLLBACK_CONFLICT",
            "目标操作缺少 source/target 节点集合",
            details={"op_id": target.op_id},
        )
    after_nodes = target.after_snapshot.get("nodes")
    before_nodes = target.before_snapshot.get("nodes")
    if not isinstance(after_nodes, Mapping) or not isinstance(before_nodes, Mapping):
        raise StorageError(
            "E_ROLLBACK_CONFLICT",
            "目标操作快照缺节点信息",
            details={"op_id": target.op_id},
        )
    result_nodes: list[NodeRecord] = []
    for result_id in result_ids:
        node = _load_node(env.conn, result_id)
        if node is None:
            raise StorageError(
                "E_ROLLBACK_CONFLICT",
                "回滚目标结果节点不存在",
                details={"node_id": result_id, "reason": "result_missing"},
            )
        expected = after_nodes.get(result_id)
        if not isinstance(expected, Mapping):
            raise StorageError(
                "E_ROLLBACK_CONFLICT",
                "目标操作 after_snapshot 缺少结果节点",
                details={"node_id": result_id},
            )
        expected_revision = expected.get("revision")
        if (
            isinstance(expected_revision, bool)
            or not isinstance(expected_revision, int)
            or node.revision != expected_revision
        ):
            raise StorageError(
                "E_ROLLBACK_CONFLICT",
                "结果节点 revision 已被后续修改",
                details={
                    "node_id": result_id,
                    "expected_revision": expected_revision,
                    "actual_revision": node.revision,
                },
            )
        if node.status != "active" or expected.get("status") not in (None, "active"):
            raise StorageError(
                "E_ROLLBACK_CONFLICT",
                "结果节点状态已被后续修改",
                details={"node_id": result_id, "status": node.status},
            )
        if _node_is_later_source(env.conn, result_id, target.op_id):
            raise StorageError(
                "E_ROLLBACK_CONFLICT",
                "结果节点已作为后续替代操作源节点",
                details={"node_id": result_id, "reason": "result_used_as_source"},
            )
        if env.conn.execute(
            "SELECT 1 FROM edges WHERE type = 'supersede' AND src_id = ? LIMIT 1",
            (result_id,),
        ).fetchone() is not None:
            raise StorageError(
                "E_ROLLBACK_CONFLICT",
                "结果节点已存在后续替代边",
                details={"node_id": result_id, "reason": "result_has_supersede_out_edge"},
            )
        result_nodes.append(node)
    target_edges = target.after_snapshot.get("edges")
    if not isinstance(target_edges, list) or not target_edges:
        raise StorageError(
            "E_ROLLBACK_CONFLICT",
            "目标操作快照缺少替代边列表",
            details={"op_id": target.op_id},
        )
    edge_ids: list[str] = []
    for item in target_edges:
        if not isinstance(item, Mapping) or not item.get("edge_id"):
            raise StorageError(
                "E_ROLLBACK_CONFLICT",
                "目标操作快照边项非法",
                details={"op_id": target.op_id},
            )
        edge_id = str(item["edge_id"])
        if edge_id in edge_ids:
            continue
        edge_row = env.conn.execute(
            "SELECT e.*, s.state AS state FROM edges e"
            " JOIN edge_effective_state s ON s.edge_id = e.id WHERE e.id = ?",
            (edge_id,),
        ).fetchone()
        if edge_row is None:
            raise StorageError(
                "E_ROLLBACK_CONFLICT",
                "目标操作创建的替代边不存在",
                details={"edge_id": edge_id},
            )
        edge = edge_from_row(edge_row)
        if edge.type != "supersede":
            raise StorageError(
                "E_ROLLBACK_CONFLICT",
                "目标操作关联边不是 supersede",
                details={"edge_id": edge_id, "type": edge.type},
            )
        if env.conn.execute(
            "SELECT 1 FROM edge_revocations WHERE edge_id = ?", (edge_id,)
        ).fetchone() is not None:
            raise StorageError(
                "E_ROLLBACK_CONFLICT",
                "目标替代边已被撤销",
                details={"edge_id": edge_id, "reason": "edge_already_revoked"},
            )
        if _edge_referenced_by_other_op(env.conn, edge_id, target.op_id):
            raise StorageError(
                "E_ROLLBACK_CONFLICT",
                "目标替代边已被其他操作引用",
                details={"edge_id": edge_id, "reason": "edge_used_by_other_op"},
            )
        edge_ids.append(edge_id)
    old_snapshots: dict[str, dict[str, Any]] = {}
    for old_id in old_ids:
        node = _load_node(env.conn, old_id)
        if node is None:
            raise StorageError(
                "E_ROLLBACK_CONFLICT",
                "回滚目标旧节点不存在",
                details={"node_id": old_id, "reason": "source_missing"},
            )
        if node.status == "rejected":
            raise StorageError(
                "E_ROLLBACK_CONFLICT",
                "rejected 旧节点不可恢复",
                details={"node_id": old_id, "status": node.status},
            )
        old_snapshots[old_id] = _validate_node_snapshot(before_nodes.get(old_id), old_id)
    before_nodes_state: dict[str, Any] = {}
    for node in result_nodes:
        before_nodes_state[node.id] = _snapshot_node(node)
    for old_id in old_ids:
        before_nodes_state[old_id] = _snapshot_node(_require_node(env.conn, old_id))
    before_edges_state = []
    for edge_id in edge_ids:
        edge = _require_edge(env.conn, edge_id)
        before_edges_state.append(
            {
                "edge_id": edge_id,
                "src_id": edge.src_id,
                "dst_id": edge.dst_id,
                "type": edge.type,
                "state": edge.effective_state,
            }
        )
    after_nodes_state: dict[str, Any] = {}
    for node in result_nodes:
        after_nodes_state[node.id] = {
            "status": "archived",
            "revision": node.revision + 1,
            "updated_at": env.now,
        }
    for old_id in old_ids:
        after_nodes_state[old_id] = dict(old_snapshots[old_id])
    after_edges_state = [
        {
            "edge_id": edge_id,
            "src_id": _require_edge(env.conn, edge_id).src_id,
            "dst_id": _require_edge(env.conn, edge_id).dst_id,
            "type": "supersede",
            "state": "revoked",
        }
        for edge_id in edge_ids
    ]
    metadata = _relation_metadata(
        op.metadata,
        invoked_by=op.invoked_by,
        session_id=op.session_id,
    )
    metadata.setdefault("rollback_action", target.action)
    evidence = _relation_op_evidence(op.op_id) + [
        {"kind": "event", "event_id": f"rollback_of:{target.op_id}"}
    ]
    _insert_relation_op(
        env,
        op_id=op.op_id,
        action="rollback",
        actor_id=env.ctx.actor.id,
        source_ids=result_ids,
        target_ids=old_ids,
        basis=op.basis or f"rollback:{target.op_id}",
        reviewer_kind="human",
        reviewer=env.ctx.actor.id,
        confidence=None,
        batch_id=op.batch_id,
        manifest_ref=op.manifest_ref,
        before_snapshot={"nodes": before_nodes_state, "edges": before_edges_state},
        after_snapshot={
            "nodes": after_nodes_state,
            "edges": after_edges_state,
            "rollback_of": target.op_id,
        },
        evidence=evidence,
        rollback_of_op_id=target.op_id,
        metadata=metadata,
    )
    drafts: list[StoreLogDraft] = []
    for node in result_nodes:
        _archive_node_row(
            env, node, reason_code="relation_rollback", op_id=op.op_id, drafts=drafts
        )
    for old_id in old_ids:
        current = _require_node(env.conn, old_id)
        _restore_node_snapshot(
            env, current, old_snapshots[old_id], op_id=op.op_id, drafts=drafts
        )
    for edge_id in edge_ids:
        _revoke_edge_in_tx(
            env,
            edge_id=edge_id,
            created_by_op_id=target.op_id,
            rollback_op_id=op.op_id,
            evidence=[
                {"kind": "event", "event_id": f"relation_rollback:{op.op_id}"},
                {"kind": "event", "event_id": f"rollback_of:{target.op_id}"},
            ],
            drafts=drafts,
        )
    drafts.append(
        _relation_draft(
            op.op_id, "rollback", result_ids, old_ids, rollback_of_op_id=target.op_id
        )
    )
    receipt = RelationRollbackReceipt(
        op_id=op.op_id,
        rollback_of_op_id=target.op_id,
        action=target.action,
        operation_id=env.ctx.operation_id,
        created_at=env.now,
        archived_node_ids=tuple(result_ids),
        restored_node_ids=tuple(old_ids),
        revoked_edge_ids=tuple(edge_ids),
    )
    return OpOutcome(value=receipt, drafts=drafts)


def handle_edge_revoke(env: TxEnv, op: EdgeRevokeOp) -> OpOutcome:
    edge = _require_edge(env.conn, op.edge_id)
    if edge.type != "supersede":
        raise StorageError(
            "E_EDGE_REVOKE_NOT_SUPERSEDE",
            "edge_revocations 仅允许 supersede 边",
            details={"edge_id": op.edge_id, "type": edge.type},
        )
    creator_row = env.conn.execute(
        "SELECT * FROM node_relation_ops WHERE op_id = ?", (op.created_by_op_id,)
    ).fetchone()
    if creator_row is None:
        raise StorageError(
            "E_RELATION_OP_NOT_FOUND",
            "创建该替代边的操作记录不存在",
            details={"op_id": op.created_by_op_id},
        )
    creator = relation_op_from_row(creator_row)
    if creator.action not in _SUPERSEDE_ACTIONS:
        raise StorageError(
            "E_ROLLBACK_CONFLICT",
            "替代边创建操作不是 supersede/merge/split",
            details={"op_id": creator.op_id, "action": creator.action},
        )
    rollback_row = env.conn.execute(
        "SELECT * FROM node_relation_ops WHERE op_id = ?", (op.rollback_op_id,)
    ).fetchone()
    if rollback_row is None:
        raise StorageError(
            "E_ROLLBACK_CONFLICT",
            "撤销必须属于已登记的 rollback 操作",
            details={"rollback_op_id": op.rollback_op_id},
        )
    rollback_op = relation_op_from_row(rollback_row)
    if rollback_op.action != "rollback" or rollback_op.rollback_of_op_id != creator.op_id:
        raise StorageError(
            "E_ROLLBACK_CONFLICT",
            "撤销记录的 rollback 操作不匹配目标替代操作",
            details={
                "rollback_op_id": op.rollback_op_id,
                "created_by_op_id": op.created_by_op_id,
                "rollback_of_op_id": rollback_op.rollback_of_op_id,
            },
        )
    belongs = any(
        isinstance(item, Mapping) and item.get("edge_id") == edge.id
        for item in (creator.after_snapshot.get("edges") or [])
    )
    if not belongs:
        raise StorageError(
            "E_ROLLBACK_CONFLICT",
            "待撤销边不属于创建该边的关系操作",
            details={"edge_id": edge.id, "created_by_op_id": creator.op_id},
        )
    drafts: list[StoreLogDraft] = []
    record, _changed = _revoke_edge_in_tx(
        env,
        edge_id=edge.id,
        created_by_op_id=creator.op_id,
        rollback_op_id=rollback_op.op_id,
        evidence=op.evidence,
        drafts=drafts,
    )
    return OpOutcome(value=record, drafts=drafts)


def handle_relation_op_append(env: TxEnv, op: RelationOpAppendOp) -> OpOutcome:
    if op.action not in ("promote", "history_backfill"):
        raise _invalid(
            "RelationOpAppendOp action must be promote or history_backfill",
            field="action",
            action=op.action,
        )
    if op.operation_id != env.ctx.operation_id:
        raise StorageError(
            "E_WRITE_CONTEXT_INVALID",
            "operation_id 必须与写入上下文一致",
            details={"expected": env.ctx.operation_id, "actual": op.operation_id},
        )
    actor_id = _non_empty_str(op.actor_id, "actor_id")
    _validate_reviewer_fields(
        op.action,
        basis=op.basis,
        reviewer_kind=op.reviewer_kind,
        confidence=op.confidence,
        batch_id=op.batch_id,
    )
    source_ids = _string_list(op.source_node_ids, "source_node_ids")
    target_ids = _string_list(op.target_node_ids, "target_node_ids")
    before_snapshot = _object_snapshot(op.before_snapshot, "before_snapshot")
    after_snapshot = _object_snapshot(op.after_snapshot, "after_snapshot")
    metadata = _object_snapshot(op.metadata if op.metadata is not None else {}, "metadata")
    evidence = _validated_op_evidence(op.evidence)
    op_id = op.op_id or env.new_id("relation_op")
    if env.conn.execute("SELECT 1 FROM node_relation_ops WHERE op_id = ?", (op_id,)).fetchone() is not None:
        raise _invalid("op_id already exists", field="op_id", op_id=op_id)
    _insert_relation_op(
        env,
        op_id=op_id,
        action=op.action,
        actor_id=actor_id,
        source_ids=source_ids,
        target_ids=target_ids,
        basis=op.basis,
        reviewer_kind=op.reviewer_kind,
        reviewer=op.reviewer,
        confidence=None if op.confidence is None else float(op.confidence),
        batch_id=op.batch_id,
        manifest_ref=op.manifest_ref,
        before_snapshot=before_snapshot,
        after_snapshot=after_snapshot,
        evidence=evidence,
        rollback_of_op_id=None,
        metadata=metadata,
    )
    return OpOutcome(
        value=op_id,
        drafts=[_relation_draft(op_id, op.action, source_ids, target_ids)],
    )


def handle_relation_op_correction(env: TxEnv, op: RelationOpCorrectionOp) -> OpOutcome:
    if op.operation_id != env.ctx.operation_id:
        raise StorageError(
            "E_WRITE_CONTEXT_INVALID",
            "operation_id 必须与写入上下文一致",
            details={"expected": env.ctx.operation_id, "actual": op.operation_id},
        )
    if not isinstance(op.original_op_id, str) or not op.original_op_id.strip():
        raise _invalid("original_op_id must be non-empty", field="original_op_id")
    if op.action not in _CORRECTION_ACTIONS:
        raise _invalid(
            "correction action must be supersede/merge/split/keep/review",
            field="action",
            action=op.action,
        )
    original_row = env.conn.execute(
        "SELECT * FROM node_relation_ops WHERE op_id = ?", (op.original_op_id,)
    ).fetchone()
    if original_row is None:
        raise StorageError(
            "E_RELATION_OP_NOT_FOUND",
            "被更正的关系操作记录不存在",
            details={"op_id": op.original_op_id},
        )
    original = relation_op_from_row(original_row)
    if original.action != op.action:
        raise _invalid(
            "correction action must match the original record",
            field="action",
            original_action=original.action,
        )
    actor_id = _non_empty_str(op.actor_id, "actor_id")
    _validate_reviewer_fields(
        op.action,
        basis=op.basis,
        reviewer_kind=op.reviewer_kind,
        confidence=op.confidence,
        batch_id=op.batch_id,
    )
    source_ids = _string_list(op.source_node_ids, "source_node_ids")
    target_ids = _string_list(op.target_node_ids, "target_node_ids")
    before_snapshot = _object_snapshot(op.before_snapshot, "before_snapshot")
    after_snapshot = _object_snapshot(op.after_snapshot, "after_snapshot")
    metadata = _object_snapshot(op.metadata if op.metadata is not None else {}, "metadata")
    metadata["correction_of"] = original.op_id
    evidence = _validated_op_evidence(op.evidence)
    op_id = op.op_id or env.new_id("relation_op")
    if env.conn.execute("SELECT 1 FROM node_relation_ops WHERE op_id = ?", (op_id,)).fetchone() is not None:
        raise _invalid("op_id already exists", field="op_id", op_id=op_id)
    _insert_relation_op(
        env,
        op_id=op_id,
        action=op.action,
        actor_id=actor_id,
        source_ids=source_ids,
        target_ids=target_ids,
        basis=op.basis,
        reviewer_kind=op.reviewer_kind,
        reviewer=op.reviewer,
        confidence=None if op.confidence is None else float(op.confidence),
        batch_id=op.batch_id,
        manifest_ref=op.manifest_ref,
        before_snapshot=before_snapshot,
        after_snapshot=after_snapshot,
        evidence=evidence,
        rollback_of_op_id=original.op_id,
        metadata=metadata,
    )
    return OpOutcome(
        value=op_id,
        drafts=[
            _relation_draft(
                op_id, op.action, source_ids, target_ids, rollback_of_op_id=original.op_id
            )
        ],
    )


_RECORD_ACTIONS = ("keep", "review", "supersede", "rollback")


def handle_relation_op_record(env: TxEnv, op: RelationOpRecordOp) -> OpOutcome:
    """Append one keep/review/supersede/rollback relation record (no node/edge mutations)."""

    if op.operation_id != env.ctx.operation_id:
        raise StorageError(
            "E_WRITE_CONTEXT_INVALID",
            "operation_id 必须与写入上下文一致",
            details={"expected": env.ctx.operation_id, "actual": op.operation_id},
        )
    if op.action not in _RECORD_ACTIONS:
        raise _invalid(
            "RelationOpRecordOp action must be keep/review/supersede/rollback",
            field="action",
            action=op.action,
        )
    actor_id = _non_empty_str(op.actor_id, "actor_id")
    _validate_reviewer_fields(
        op.action,
        basis=op.basis,
        reviewer_kind=op.reviewer_kind,
        confidence=op.confidence,
        batch_id=op.batch_id,
    )
    if op.action == "keep":
        # KU-PRD-C-5746: keep is not a no-op; it always records the explicit basis.
        _require_basis(op.basis, "keep")
    rollback_of_op_id = op.rollback_of_op_id
    if op.action == "rollback":
        if not isinstance(rollback_of_op_id, str) or not rollback_of_op_id.strip():
            raise _invalid(
                "rollback record requires rollback_of_op_id",
                field="rollback_of_op_id",
            )
        if env.conn.execute(
            "SELECT 1 FROM node_relation_ops WHERE op_id = ?", (rollback_of_op_id,)
        ).fetchone() is None:
            raise StorageError(
                "E_RELATION_OP_NOT_FOUND",
                "被回滚的关系操作记录不存在",
                details={"op_id": rollback_of_op_id},
            )
    elif rollback_of_op_id is not None:
        raise _invalid(
            "rollback_of_op_id is only allowed for action=rollback",
            field="rollback_of_op_id",
        )
    source_ids = _string_list(op.source_node_ids, "source_node_ids")
    target_ids = _string_list(op.target_node_ids, "target_node_ids")
    before_snapshot = _object_snapshot(op.before_snapshot, "before_snapshot")
    after_snapshot = _object_snapshot(op.after_snapshot, "after_snapshot")
    metadata = _object_snapshot(op.metadata if op.metadata is not None else {}, "metadata")
    evidence = _validated_op_evidence(op.evidence)
    op_id = op.op_id or env.new_id("relation_op")
    if env.conn.execute("SELECT 1 FROM node_relation_ops WHERE op_id = ?", (op_id,)).fetchone() is not None:
        raise _invalid("op_id already exists", field="op_id", op_id=op_id)
    _insert_relation_op(
        env,
        op_id=op_id,
        action=op.action,
        actor_id=actor_id,
        source_ids=source_ids,
        target_ids=target_ids,
        basis=op.basis,
        reviewer_kind=op.reviewer_kind,
        reviewer=op.reviewer,
        confidence=None if op.confidence is None else float(op.confidence),
        batch_id=op.batch_id,
        manifest_ref=op.manifest_ref,
        before_snapshot=before_snapshot,
        after_snapshot=after_snapshot,
        evidence=evidence,
        rollback_of_op_id=rollback_of_op_id,
        metadata=metadata,
    )
    return OpOutcome(
        value=op_id,
        drafts=[
            _relation_draft(
                op_id,
                op.action,
                source_ids,
                target_ids,
                rollback_of_op_id=rollback_of_op_id,
            )
        ],
    )
