"""Typed value objects for nodes, scenes, edges, events, snapshots and replay."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Mapping, Sequence

from .clock import to_rfc3339_millis
from .pure import canonical_json, state_hash

UNSET = object()


@dataclass(frozen=True)
class Actor:
    """Operator identity recorded in audit entries (kind is a closed contract set)."""

    kind: str
    id: str

    def __post_init__(self) -> None:
        if self.kind not in ("user", "agent", "program", "migration"):
            raise ValueError("actor.kind must be user|agent|program|migration")
        if not isinstance(self.id, str) or not self.id.strip():
            raise ValueError("actor.id must be a non-empty string")
        object.__setattr__(self, "id", self.id.strip())


@dataclass(frozen=True)
class WriteContext:
    """Single-use write context issued by the engine's write port."""

    operation_id: str
    actor: Actor
    batch_id: str | None = None
    _token: str = field(default="", repr=False, compare=False)

    def __post_init__(self) -> None:
        if not isinstance(self.operation_id, str) or not self.operation_id.strip():
            raise ValueError("operation_id must be a non-empty string")
        if not isinstance(self.actor, Actor):
            raise ValueError("actor must be an Actor")
        if self.batch_id is not None and (not isinstance(self.batch_id, str) or not self.batch_id.strip()):
            raise ValueError("batch_id must be None or a non-empty string")


@dataclass(frozen=True)
class ArchiveAudit:
    """Audit fields attached to archive/restore operations (no raw tokens, no content)."""

    batch_id: str
    operation_id: str
    reason_code: str | None = None
    confirmation_ref: Mapping[str, Any] | None = None
    rollback_of_batch_id: str | None = None
    payload_hash: str | None = None
    state_before: str | None = None
    state_after: str | None = None

    def to_dict(self, *, action: str | None = None) -> dict[str, Any]:
        result: dict[str, Any] = {
            "batch_id": self.batch_id,
            "operation_id": self.operation_id,
            "reason_code": self.reason_code,
            "confirmation": dict(self.confirmation_ref) if self.confirmation_ref is not None else None,
            "rollback_of_batch_id": self.rollback_of_batch_id,
        }
        if action is not None:
            result["action"] = action
        if self.payload_hash is not None:
            result["payload_hash"] = self.payload_hash
        if self.state_before is not None:
            result["state_before"] = self.state_before
        if self.state_after is not None:
            result["state_after"] = self.state_after
        return result


@dataclass(frozen=True)
class NodeCreate:
    title: str
    body: str
    source_kind: str
    source_refs: Sequence[Mapping[str, Any]]
    evidence: Sequence[Mapping[str, Any]]
    scene_id: str | None = None
    id: str | None = None
    reference_text: str | None = None
    reference_pointers: Sequence[Mapping[str, Any]] = ()
    original_index_refs: Sequence[str] = ()
    type: str | None = None
    status: str = "active"


@dataclass(frozen=True)
class NodePatch:
    title: Any = UNSET
    body: Any = UNSET
    source_kind: Any = UNSET
    source_refs: Any = UNSET
    evidence: Any = UNSET
    type: Any = UNSET


@dataclass(frozen=True)
class NodeRecord:
    id: str
    scene_id: str | None
    title: str
    body: str
    source_kind: str
    source_refs: tuple[dict[str, Any], ...]
    evidence: tuple[dict[str, Any], ...]
    reference_text: str | None
    reference_pointers: tuple[dict[str, Any], ...]
    original_index_refs: tuple[str, ...]
    type: str | None
    status: str
    created_at: str
    updated_at: str
    revision: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "scene_id": self.scene_id,
            "title": self.title,
            "body": self.body,
            "source_kind": self.source_kind,
            "source_refs": [dict(item) for item in self.source_refs],
            "evidence": [dict(item) for item in self.evidence],
            "reference_text": self.reference_text,
            "reference_pointers": [dict(item) for item in self.reference_pointers],
            "original_index_refs": list(self.original_index_refs),
            "type": self.type,
            "status": self.status,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "revision": self.revision,
        }

    def state_hash(self) -> str:
        return state_hash(self.to_dict())


@dataclass(frozen=True)
class SceneRecord:
    scene_id: str
    workspace_path: str
    scene_anchor_id: str
    created_at: str
    updated_at: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "scene_id": self.scene_id,
            "workspace_path": self.workspace_path,
            "scene_anchor_id": self.scene_anchor_id,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
        }


@dataclass(frozen=True)
class EdgeRecord:
    id: str
    type: str
    src_id: str
    dst_id: str
    evidence: tuple[dict[str, Any], ...]
    created_by: str
    created_at: str
    updated_at: str
    status: str
    revoked: bool = False

    @property
    def effective_state(self) -> str:
        """Read-time derived lifecycle state (active / archived / revoked)."""

        if self.revoked:
            return "revoked"
        return "active" if self.status == "active" else "archived"

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "type": self.type,
            "src_id": self.src_id,
            "dst_id": self.dst_id,
            "evidence": [dict(item) for item in self.evidence],
            "created_by": self.created_by,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "status": self.status,
        }

    def state_hash(self) -> str:
        return state_hash(self.to_dict())


@dataclass(frozen=True)
class EdgeEvent:
    seq: int
    event_id: str
    edge_id: str
    kind: str
    actor_kind: str | None
    direction: str
    magnitude: float
    evidence: tuple[dict[str, Any], ...]
    time: str
    operation_id: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "seq": self.seq,
            "event_id": self.event_id,
            "edge_id": self.edge_id,
            "kind": self.kind,
            "actor_kind": self.actor_kind,
            "direction": self.direction,
            "magnitude": self.magnitude,
            "evidence": [dict(item) for item in self.evidence],
            "time": self.time,
            "operation_id": self.operation_id,
        }

    def hash_dict(self) -> dict[str, Any]:
        """Canonical event object used by the edge-event segment hash rule."""

        return {
            "seq": self.seq,
            "event_id": self.event_id,
            "edge_id": self.edge_id,
            "kind": self.kind,
            "actor_kind": self.actor_kind,
            "direction": self.direction,
            "magnitude": self.magnitude,
            "evidence": [dict(item) for item in self.evidence],
            "time": self.time,
            "operation_id": self.operation_id,
        }


@dataclass(frozen=True)
class ChannelState:
    edge_id: str
    u: float
    a: float
    p: float
    accum_u: float
    accum_a: float
    accum_p: float
    archived: bool
    weight: float
    last_event_seq: int | None
    params_hash: str

    @property
    def channels(self) -> tuple[float, float, float]:
        return (self.u, self.a, self.p)


@dataclass(frozen=True)
class SnapshotView:
    edge_id: str
    u: float
    a: float
    p: float
    weight: float
    params_hash: str
    last_event_seq: int
    updated_at: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "edge_id": self.edge_id,
            "u": self.u,
            "a": self.a,
            "p": self.p,
            "weight": self.weight,
            "params_hash": self.params_hash,
            "last_event_seq": self.last_event_seq,
            "updated_at": self.updated_at,
        }


@dataclass(frozen=True)
class RelatedDeltaSpec:
    channel: str
    direction: str
    magnitude: float
    evidence: Sequence[Mapping[str, Any]] = ()


@dataclass(frozen=True)
class SegmentRecord:
    record_seq: int
    segment_id: str
    record_kind: str
    batch_id: str
    rollback_of_batch_id: str | None
    seq_from: int
    seq_to: int
    event_count: int
    events_hash: str
    actor_kind: str
    actor_id: str
    at: str
    operation_id: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "record_seq": self.record_seq,
            "segment_id": self.segment_id,
            "record_kind": self.record_kind,
            "batch_id": self.batch_id,
            "rollback_of_batch_id": self.rollback_of_batch_id,
            "seq_from": self.seq_from,
            "seq_to": self.seq_to,
            "event_count": self.event_count,
            "events_hash": self.events_hash,
            "actor_kind": self.actor_kind,
            "actor_id": self.actor_id,
            "at": self.at,
            "operation_id": self.operation_id,
        }


@dataclass(frozen=True)
class ReplayReport:
    report_id: str
    mode: str
    generated_at: str
    events_replayed: int
    related_edges: int
    snapshot_rows: int
    max_abs_diff_channels: float
    max_abs_diff_weight: float
    tolerance: float
    mismatched_edges: tuple[str, ...]
    verdict: str
    params_hash: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "report_id": self.report_id,
            "mode": self.mode,
            "generated_at": self.generated_at,
            "events_replayed": self.events_replayed,
            "related_edges": self.related_edges,
            "snapshot_rows": self.snapshot_rows,
            "max_abs_diff_channels": self.max_abs_diff_channels,
            "max_abs_diff_weight": self.max_abs_diff_weight,
            "tolerance": self.tolerance,
            "mismatched_edges": list(self.mismatched_edges),
            "verdict": self.verdict,
            "params_hash": self.params_hash,
        }


SnapshotRebuildReport = ReplayReport


@dataclass(frozen=True)
class NodeRelationOpRecord:
    op_id: str
    action: str
    actor_id: str
    created_at: str
    operation_id: str
    source_node_ids: tuple[str, ...]
    target_node_ids: tuple[str, ...]
    basis: str | None
    reviewer_kind: str | None
    reviewer: str | None
    confidence: float | None
    batch_id: str | None
    manifest_ref: str | None
    before_snapshot: dict[str, Any]
    after_snapshot: dict[str, Any]
    evidence: tuple[dict[str, Any], ...]
    rollback_of_op_id: str | None
    metadata: dict[str, Any]

    def to_dict(self) -> dict[str, Any]:
        return {
            "op_id": self.op_id,
            "action": self.action,
            "actor_id": self.actor_id,
            "created_at": self.created_at,
            "operation_id": self.operation_id,
            "source_node_ids": list(self.source_node_ids),
            "target_node_ids": list(self.target_node_ids),
            "basis": self.basis,
            "reviewer_kind": self.reviewer_kind,
            "reviewer": self.reviewer,
            "confidence": self.confidence,
            "batch_id": self.batch_id,
            "manifest_ref": self.manifest_ref,
            "before_snapshot": dict(self.before_snapshot),
            "after_snapshot": dict(self.after_snapshot),
            "evidence": [dict(item) for item in self.evidence],
            "rollback_of_op_id": self.rollback_of_op_id,
            "metadata": dict(self.metadata),
        }


@dataclass(frozen=True)
class EdgeRevocationRecord:
    edge_id: str
    created_by_op_id: str
    rollback_op_id: str
    actor_id: str
    evidence: tuple[dict[str, Any], ...]
    created_at: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "edge_id": self.edge_id,
            "created_by_op_id": self.created_by_op_id,
            "rollback_op_id": self.rollback_op_id,
            "actor_id": self.actor_id,
            "evidence": [dict(item) for item in self.evidence],
            "created_at": self.created_at,
        }


@dataclass(frozen=True)
class RelationApplyReceipt:
    op_id: str
    action: str
    operation_id: str
    created_at: str
    source_node_ids: tuple[str, ...]
    result_node_ids: tuple[str, ...]
    archived_node_ids: tuple[str, ...]
    supersede_edges: tuple[tuple[str, str, str], ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "op_id": self.op_id,
            "action": self.action,
            "operation_id": self.operation_id,
            "created_at": self.created_at,
            "source_node_ids": list(self.source_node_ids),
            "result_node_ids": list(self.result_node_ids),
            "archived_node_ids": list(self.archived_node_ids),
            "supersede_edges": [
                {"edge_id": edge_id, "from": src_id, "to": dst_id}
                for edge_id, src_id, dst_id in self.supersede_edges
            ],
        }


@dataclass(frozen=True)
class RelationRollbackReceipt:
    op_id: str
    rollback_of_op_id: str
    action: str
    operation_id: str
    created_at: str
    archived_node_ids: tuple[str, ...]
    restored_node_ids: tuple[str, ...]
    revoked_edge_ids: tuple[str, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "op_id": self.op_id,
            "rollback_of_op_id": self.rollback_of_op_id,
            "action": self.action,
            "operation_id": self.operation_id,
            "created_at": self.created_at,
            "archived_node_ids": list(self.archived_node_ids),
            "restored_node_ids": list(self.restored_node_ids),
            "revoked_edge_ids": list(self.revoked_edge_ids),
        }


@dataclass(frozen=True)
class WriteResult:
    operation_id: str
    tx_id: str
    results: tuple[Any, ...] = ()
    warnings: tuple[dict[str, Any], ...] = ()

    @property
    def first(self) -> Any:
        return self.results[0] if self.results else None
