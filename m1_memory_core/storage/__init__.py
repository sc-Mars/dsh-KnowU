"""M1 memory storage engine: unified nodes, three edge kinds, migration, sidecar, log and replay.

component_id: m1_memory_core.storage
change_reason: 承载记忆库存储引擎：统一节点/三类边、唯一写入口、schema 迁移、sidecar、存储日志与账本快照重放。
"""

from .archive_types import (
    ArchiveItemReceipt,
    ArchivePreview,
    ArchiveReceipt,
    ArchiveRequest,
    BatchRollbackItem,
    BatchRollbackReceipt,
    ConfirmationRef,
    RestoreReceipt,
)
from .clock import Clock, SystemClock, parse_rfc3339_utc, to_rfc3339_millis
from .engine import MemoryEngine
from .errors import StorageError, storage_error
from .id_factory import IdFactory, UuidIdFactory
from .migrations import LATEST_SCHEMA_VERSION, Migration, load_migrations
from .migrator import MigrationReport, RollbackReport, SchemaMigrator
from .operations import NodeArchiveOp, NodeRestoreOp
from .pure import (
    ANCHOR_TITLES,
    GENESIS_PREV_HASH,
    anchor_id,
    canonical_json,
    compose_params_hash,
    compose_related_weight,
    normalize_workspace_path,
    params_hash,
    sha256_hex,
    state_hash,
)
from .records import (
    UNSET,
    Actor,
    ArchiveAudit,
    ChannelState,
    EdgeEvent,
    EdgeRecord,
    NodeCreate,
    NodePatch,
    NodeRecord,
    ReplayReport,
    RelatedDeltaSpec,
    SceneRecord,
    SegmentRecord,
    SnapshotRebuildReport,
    SnapshotView,
    WriteContext,
    WriteResult,
)
from .replay import events_hash, fold_related_events
from .runtime import StorageRuntime
from .settings import BankSettings, EdgeComposeParams, NodeLimits, StorageLimits
from .sidecar import (
    EdgeMetaResolved,
    EdgeMetaWrite,
    NodeMetaResolved,
    NodeMetaWrite,
    SidecarRebuildReport,
)
from .store_log import LogVerificationReport, StoreLog, StoreLogDraft, StoreLogEntry
from .stores import EdgeLedger, EdgeStore, NodeStore, SceneRegistry, SidecarStore

__all__ = [
    "ANCHOR_TITLES",
    "Actor",
    "ArchiveAudit",
    "ArchiveItemReceipt",
    "ArchivePreview",
    "ArchiveReceipt",
    "ArchiveRequest",
    "BankSettings",
    "BatchRollbackItem",
    "BatchRollbackReceipt",
    "ChannelState",
    "Clock",
    "ConfirmationRef",
    "EdgeComposeParams",
    "EdgeEvent",
    "EdgeLedger",
    "EdgeMetaResolved",
    "EdgeMetaWrite",
    "EdgeRecord",
    "EdgeStore",
    "GENESIS_PREV_HASH",
    "IdFactory",
    "LATEST_SCHEMA_VERSION",
    "LogVerificationReport",
    "MemoryEngine",
    "Migration",
    "MigrationReport",
    "NodeCreate",
    "NodeArchiveOp",
    "NodeLimits",
    "NodeMetaResolved",
    "NodeMetaWrite",
    "NodePatch",
    "NodeRecord",
    "NodeRestoreOp",
    "NodeStore",
    "RelatedDeltaSpec",
    "ReplayReport",
    "RestoreReceipt",
    "RollbackReport",
    "SceneRecord",
    "SceneRegistry",
    "SchemaMigrator",
    "SegmentRecord",
    "SidecarRebuildReport",
    "SidecarStore",
    "SnapshotRebuildReport",
    "SnapshotView",
    "StorageError",
    "StorageLimits",
    "StorageRuntime",
    "StoreLog",
    "StoreLogDraft",
    "StoreLogEntry",
    "SystemClock",
    "UNSET",
    "UuidIdFactory",
    "WriteContext",
    "WriteResult",
    "anchor_id",
    "canonical_json",
    "compose_params_hash",
    "compose_related_weight",
    "events_hash",
    "fold_related_events",
    "load_migrations",
    "normalize_workspace_path",
    "params_hash",
    "parse_rfc3339_utc",
    "sha256_hex",
    "state_hash",
    "storage_error",
    "to_rfc3339_millis",
]
