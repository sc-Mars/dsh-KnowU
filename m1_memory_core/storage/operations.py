"""Closed union of write operations accepted by the engine write port."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Mapping, Sequence

from .records import (
    UNSET,
    ArchiveAudit,
    NodeCreate,
    NodePatch,
    RelatedDeltaSpec,
)
from .settings import EdgeComposeParams
from .sidecar import EdgeMetaWrite, NodeMetaWrite


@dataclass(frozen=True)
class NodeCreateOp:
    node: NodeCreate


@dataclass(frozen=True)
class NodeUpdateOp:
    node_id: str
    patch: NodePatch
    expected_revision: int
    keep_previous_body: bool = False


@dataclass(frozen=True)
class ReferenceAttachOp:
    node_id: str
    text: str
    pointers: Sequence[Mapping[str, Any]]
    index_refs: Sequence[str]
    expected_revision: int


@dataclass(frozen=True)
class SceneBindOp:
    workspace_path: str


@dataclass(frozen=True)
class NodeArchiveOp:
    node_id: str
    audit: ArchiveAudit | None = None


@dataclass(frozen=True)
class NodeRestoreOp:
    node_id: str
    audit: ArchiveAudit | None = None


@dataclass(frozen=True)
class RelatedCreateOp:
    a_id: str
    b_id: str
    initial_deltas: Sequence[RelatedDeltaSpec] = ()
    require_new: bool = False


@dataclass(frozen=True)
class RelatedDeltaOp:
    edge_id: str
    channel: str
    direction: str
    magnitude: float
    evidence: Sequence[Mapping[str, Any]] = ()


@dataclass(frozen=True)
class RetrievalPLinkOp:
    """Atomic retrieval P-link: same-round check + edge get/create + P append.

    Handled inside one engine write transaction; the check reads the
    ``edge_events`` ledger, so dedupe is persistent across cache clears,
    restarts and independent processes.  ``query_round_id=None`` keeps the
    legacy no-round behaviour (no round dedupe, only the per-call pair set).
    """

    a_id: str
    b_id: str
    query_id: str
    query_round_id: str | None
    evidence: Sequence[Mapping[str, Any]]
    step: float


@dataclass(frozen=True)
class StructuralCreateOp:
    src_id: str
    dst_id: str
    evidence: Sequence[Mapping[str, Any]]
    created_by: str


@dataclass(frozen=True)
class SupersedeCreateOp:
    old_id: str
    new_id: str
    evidence: Sequence[Mapping[str, Any]]
    created_by: str


@dataclass(frozen=True)
class EdgeArchiveOp:
    edge_id: str
    evidence: Sequence[Mapping[str, Any]]
    audit: ArchiveAudit | None = None


@dataclass(frozen=True)
class EdgeRestoreOp:
    edge_id: str
    evidence: Sequence[Mapping[str, Any]]
    audit: ArchiveAudit | None = None


@dataclass(frozen=True)
class SegmentArchiveOp:
    seq_from: int
    seq_to: int
    batch_id: str


@dataclass(frozen=True)
class SegmentRestoreOp:
    segment_id: str
    batch_id: str
    rollback_of_batch_id: str | None = None


@dataclass(frozen=True)
class SidecarNodeMetaOp:
    record: NodeMetaWrite


@dataclass(frozen=True)
class SidecarEdgeMetaOp:
    record: EdgeMetaWrite


@dataclass(frozen=True)
class RefreshSnapshotParamsOp:
    params: EdgeComposeParams


@dataclass(frozen=True)
class RebuildSnapshotsOp:
    mode: str
    params: EdgeComposeParams
    batch_events: int
    tolerance: float


@dataclass(frozen=True)
class RebuildSidecarOp:
    pass


@dataclass(frozen=True)
class CreateBackupOp:
    destination: str | None = None


@dataclass(frozen=True)
class RelationResultSpec:
    """One result node specification for relation merge/split (new node only)."""

    title: str
    body: str
    type: str | None = None
    source_refs: Sequence[Mapping[str, Any]] = ()
    evidence: Sequence[Mapping[str, Any]] = ()
    node_id: str | None = None


@dataclass(frozen=True)
class RelationMergeOp:
    source_node_ids: Sequence[str]
    result: RelationResultSpec
    basis: str
    confirmed_by: str
    confirmation_ref: Mapping[str, Any] | None = None
    invoked_by: str | None = None
    session_id: str | None = None
    scene_id: str | None = None
    metadata: Mapping[str, Any] = field(default_factory=dict)
    batch_id: str | None = None
    manifest_ref: str | None = None
    allow_single_source: bool = False


@dataclass(frozen=True)
class RelationSplitOp:
    source_node_id: str
    parts: Sequence[RelationResultSpec]
    basis: str
    confirmed_by: str
    confirmation_ref: Mapping[str, Any] | None = None
    invoked_by: str | None = None
    session_id: str | None = None
    scene_id: str | None = None
    metadata: Mapping[str, Any] = field(default_factory=dict)
    batch_id: str | None = None
    manifest_ref: str | None = None


@dataclass(frozen=True)
class RelationRollbackOp:
    op_id: str
    rollback_of_op_id: str
    basis: str | None = None
    invoked_by: str | None = None
    session_id: str | None = None
    metadata: Mapping[str, Any] = field(default_factory=dict)
    batch_id: str | None = None
    manifest_ref: str | None = None


@dataclass(frozen=True)
class EdgeRevokeOp:
    edge_id: str
    created_by_op_id: str
    rollback_op_id: str
    evidence: Sequence[Mapping[str, Any]]


@dataclass(frozen=True)
class RelationOpAppendOp:
    action: str
    actor_id: str
    source_node_ids: Sequence[str]
    target_node_ids: Sequence[str]
    before_snapshot: Mapping[str, Any]
    after_snapshot: Mapping[str, Any]
    evidence: Sequence[Mapping[str, Any]]
    operation_id: str
    basis: str | None = None
    reviewer_kind: str | None = None
    reviewer: str | None = None
    confidence: float | None = None
    batch_id: str | None = None
    manifest_ref: str | None = None
    metadata: Mapping[str, Any] = field(default_factory=dict)
    op_id: str | None = None


@dataclass(frozen=True)
class RelationOpCorrectionOp:
    original_op_id: str
    action: str
    actor_id: str
    source_node_ids: Sequence[str]
    target_node_ids: Sequence[str]
    before_snapshot: Mapping[str, Any]
    after_snapshot: Mapping[str, Any]
    evidence: Sequence[Mapping[str, Any]]
    operation_id: str
    basis: str | None = None
    reviewer_kind: str | None = None
    reviewer: str | None = None
    confidence: float | None = None
    batch_id: str | None = None
    manifest_ref: str | None = None
    metadata: Mapping[str, Any] = field(default_factory=dict)
    op_id: str | None = None


@dataclass(frozen=True)
class RelationOpRecordOp:
    """Append-only relation record for keep/review/supersede (and batch rollback) decisions.

    T-1825 minimal storage increment: ``action`` accepts keep/review/supersede/rollback
    and writes one append-only ``node_relation_ops`` row; it never mutates nodes or edges.
    """

    action: str
    actor_id: str
    source_node_ids: Sequence[str]
    target_node_ids: Sequence[str]
    before_snapshot: Mapping[str, Any]
    after_snapshot: Mapping[str, Any]
    evidence: Sequence[Mapping[str, Any]]
    operation_id: str
    basis: str | None = None
    reviewer_kind: str | None = None
    reviewer: str | None = None
    confidence: float | None = None
    batch_id: str | None = None
    manifest_ref: str | None = None
    metadata: Mapping[str, Any] = field(default_factory=dict)
    rollback_of_op_id: str | None = None
    op_id: str | None = None


@dataclass(frozen=True)
class FeedbackDeltaSpec:
    """One planned U/A/P channel delta for a FeedbackApplyOp (ledger-first atomic feedback)."""

    edge_id: str
    channel: str
    direction: str
    magnitude: float
    before: float
    after: float
    evidence: Sequence[Mapping[str, Any]] = ()


@dataclass(frozen=True)
class FeedbackExposureUpdate:
    """One derived exposure-counter update inside the feedback transaction."""

    edge_id: str
    action: str


@dataclass(frozen=True)
class FeedbackApplyOp:
    """Append-only feedback ledger row + edge deltas + exposure counters in one transaction.

    The handler inserts the ``feedback_events`` row first and then applies the planned
    deltas through the existing related-delta write path; any failure rolls back everything.
    A duplicate idempotency_key/event_id returns the stored row and performs zero writes.
    """

    ledger: Mapping[str, Any]
    deltas: Sequence[FeedbackDeltaSpec] = ()
    exposure_updates: Sequence[FeedbackExposureUpdate] = ()
    tolerance: float = 1e-9


@dataclass(frozen=True)
class FeedbackExposureSyncOp:
    """Upsert-only rebuild of the derived edge_exposure_state cache (no DELETE)."""

    states: Sequence[Mapping[str, Any]] = ()


@dataclass(frozen=True)
class TermUpsertOp:
    """Atomic get-or-create of an ordinary word/concept node keyed by term_keys (v5.1, 5767).

    ``scene_id`` + ``normalized_title`` is the derived term_keys key.  Inside the single
    writer transaction the handler looks up the key, falls back to an active
    ``preferred_node_id`` (an already existing ordinary node with the same normalized
    title), and only creates a new node when neither exists.  New nodes are ordinary
    ``nodes`` rows (no new type/table); source references are appended to reused nodes
    without touching their title/body/type/source_kind.
    """

    scene_id: str
    normalized_title: str
    node: NodeCreate
    preferred_node_id: str | None = None


@dataclass(frozen=True)
class CandidateCaptureOp:
    """Create one pending candidate row + its append-only ``captured`` event.

    Candidates live only in ``candidate_nodes`` (never in ``nodes``) until a
    separate confirm writes a real node through the write gate and then
    transitions the candidate to ``confirmed`` with that ``node_id`` in a
    separate statement batch (not a single cross-operation transaction).
    """

    candidate_id: str
    scene_id: str
    title: str
    body: str
    source_kind: str
    source_refs: Sequence[Mapping[str, Any]]
    evidence: Sequence[Mapping[str, Any]]
    actor_id: str
    type: str | None = None
    session_id: str | None = None
    batch_id: str | None = None
    queue_max: int | None = None


@dataclass(frozen=True)
class CandidateTransitionOp:
    """Validated candidate state transition + append-only candidate event.

    ``action='submitted'`` applies the label (title/type) and requires pending;
    ``confirmed`` requires submitted + the node_id written by the confirm write
    gate; ``rejected`` allows pending/submitted; ``expire_warned`` only appends
    an audit event (never deletes or changes status).
    """

    candidate_id: str
    action: str
    actor_id: str
    session_id: str | None = None
    node_id: str | None = None
    reason: str | None = None
    batch_id: str | None = None
    title: str | None = None
    type: Any = UNSET
    detail: Mapping[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class ConsolidationEnqueueOp:
    """Persist one consolidation job; duplicate idempotency_key returns existing row."""

    job_id: str
    idempotency_key: str
    scene_id: str
    session_id: str
    turns: Sequence[Mapping[str, Any]]
    available_at: str | None = None


@dataclass(frozen=True)
class ConsolidationCompleteOp:
    """Queue status transition (claim/retry/complete/fail/skip) with guard."""

    job_id: str
    status: str
    expected_from: Sequence[str] | None = None
    result: Mapping[str, Any] | None = None
    error: str | None = None
    increment_attempts: bool = False
    available_at: str | None = None


WriteOperation = (
    NodeCreateOp
    | NodeUpdateOp
    | ReferenceAttachOp
    | SceneBindOp
    | NodeArchiveOp
    | NodeRestoreOp
    | RelatedCreateOp
    | RelatedDeltaOp
    | RetrievalPLinkOp
    | StructuralCreateOp
    | SupersedeCreateOp
    | EdgeArchiveOp
    | EdgeRestoreOp
    | SegmentArchiveOp
    | SegmentRestoreOp
    | SidecarNodeMetaOp
    | SidecarEdgeMetaOp
    | RefreshSnapshotParamsOp
    | RebuildSnapshotsOp
    | RebuildSidecarOp
    | CreateBackupOp
    | RelationMergeOp
    | RelationSplitOp
    | RelationRollbackOp
    | EdgeRevokeOp
    | RelationOpAppendOp
    | RelationOpRecordOp
    | RelationOpCorrectionOp
    | FeedbackApplyOp
    | FeedbackExposureSyncOp
    | TermUpsertOp
    | CandidateCaptureOp
    | CandidateTransitionOp
    | ConsolidationEnqueueOp
    | ConsolidationCompleteOp
)
