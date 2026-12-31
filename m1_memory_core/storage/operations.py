"""Closed union of write operations accepted by the engine write port."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Mapping, Sequence

from .records import (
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


WriteOperation = (
    NodeCreateOp
    | NodeUpdateOp
    | ReferenceAttachOp
    | SceneBindOp
    | NodeArchiveOp
    | NodeRestoreOp
    | RelatedCreateOp
    | RelatedDeltaOp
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
)
