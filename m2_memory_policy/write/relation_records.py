"""Append-only relation operation records for keep/review/supersede (T-1825).

Only M1 public storage APIs are used.  The minimal ``RelationOpsStore.record``
entry (backed by the append-only ``RelationOpRecordOp``) is part of the
T-1825 storage increment; when it is absent the recorder fails closed with
``E_RELATION_OP_RECORD_UNAVAILABLE`` instead of bypassing storage.
"""

from __future__ import annotations

from typing import Any, Mapping, Sequence

from m1_memory_core.storage import Actor

from .errors import PolicyError

RELATION_OP_RECORD_UNAVAILABLE_CODE = "E_RELATION_OP_RECORD_UNAVAILABLE"


def node_snapshot(node: Any) -> dict[str, Any]:
    """Field snapshot compatible with RelationRollbackOp before/after snapshots."""

    return {
        "scene_id": getattr(node, "scene_id", None),
        "title": getattr(node, "title", ""),
        "body": getattr(node, "body", ""),
        "source_kind": getattr(node, "source_kind", ""),
        "source_refs": [dict(item) for item in (getattr(node, "source_refs", ()) or ())],
        "evidence": [dict(item) for item in (getattr(node, "evidence", ()) or ())],
        "reference_text": getattr(node, "reference_text", None),
        "reference_pointers": [dict(item) for item in (getattr(node, "reference_pointers", ()) or ())],
        "original_index_refs": list(getattr(node, "original_index_refs", ()) or ()),
        "type": getattr(node, "type", None),
        "status": getattr(node, "status", "active"),
        "revision": getattr(node, "revision", 1),
        "updated_at": getattr(node, "updated_at", ""),
    }


class RelationOpRecorder:
    """Thin wrapper over the append-only relation-record public API."""

    def __init__(self, engine: Any) -> None:
        self._engine = engine

    @property
    def available(self) -> bool:
        store = getattr(self._engine, "relation_ops", None)
        return callable(getattr(store, "record", None))

    def record(
        self,
        *,
        action: str,
        actor_id: str,
        source_node_ids: Sequence[str],
        target_node_ids: Sequence[str],
        before_snapshot: Mapping[str, Any],
        after_snapshot: Mapping[str, Any],
        operation_id: str,
        evidence: Sequence[Mapping[str, Any]] | None = None,
        basis: str | None = None,
        reviewer_kind: str | None = None,
        reviewer: str | None = None,
        confidence: float | None = None,
        batch_id: str | None = None,
        manifest_ref: str | None = None,
        metadata: Mapping[str, Any] | None = None,
        rollback_of_op_id: str | None = None,
        op_id: str | None = None,
        actor: Actor | None = None,
    ) -> str:
        store = getattr(self._engine, "relation_ops", None)
        method = getattr(store, "record", None)
        if not callable(method):
            raise PolicyError(
                RELATION_OP_RECORD_UNAVAILABLE_CODE,
                "关系操作记录写入接口不可用：需要 T-1825 最小 M1 增量 RelationOpsStore.record",
                details={"action": action, "required_op": "RelationOpRecordOp"},
            )
        chosen_evidence = list(evidence or ())
        if not chosen_evidence:
            chosen_evidence = [{"kind": "event", "event_id": f"relation_record:{operation_id}"}]
        context_actor = actor or Actor("program", "program:relation-records")
        return method(
            action=action,
            actor_id=actor_id,
            source_node_ids=list(source_node_ids),
            target_node_ids=list(target_node_ids),
            before_snapshot=dict(before_snapshot),
            after_snapshot=dict(after_snapshot),
            evidence=chosen_evidence,
            operation_id=operation_id,
            basis=basis,
            reviewer_kind=reviewer_kind,
            reviewer=reviewer,
            confidence=confidence,
            batch_id=batch_id,
            manifest_ref=manifest_ref,
            metadata=dict(metadata or {}),
            rollback_of_op_id=rollback_of_op_id,
            op_id=op_id,
            actor=context_actor,
        )
