"""MemoryEngine: single write port, schema bootstrap, stores and maintenance facades."""

from __future__ import annotations

import os
import secrets
import sqlite3
import threading
import uuid
from concurrent.futures import Future
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Sequence

from .clock import Clock, SystemClock, to_rfc3339_millis
from .coordinator import WriteCoordinator
from .db import open_write_connection
from .errors import StorageError
from .id_factory import IdFactory, UuidIdFactory
from .migrator import SchemaMigrator
from .operations import (
    CandidateCaptureOp,
    CandidateTransitionOp,
    ConsolidationCompleteOp,
    ConsolidationEnqueueOp,
    CreateBackupOp,
    EdgeArchiveOp,
    EdgeRevokeOp,
    EdgeRestoreOp,
    FeedbackApplyOp,
    FeedbackExposureSyncOp,
    NodeArchiveOp,
    NodeCreateOp,
    NodeRestoreOp,
    NodeUpdateOp,
    RebuildSidecarOp,
    RebuildSnapshotsOp,
    ReferenceAttachOp,
    RefreshSnapshotParamsOp,
    RelatedCreateOp,
    RelatedDeltaOp,
    RetrievalPLinkOp,
    RelationMergeOp,
    RelationOpRecordOp,
    RelationOpAppendOp,
    RelationOpCorrectionOp,
    RelationRollbackOp,
    RelationSplitOp,
    SceneBindOp,
    SegmentArchiveOp,
    SegmentRestoreOp,
    SidecarEdgeMetaOp,
    SidecarNodeMetaOp,
    StructuralCreateOp,
    SupersedeCreateOp,
    TermUpsertOp,
)
from .pure import compose_params_hash, compose_related_weight
from .records import Actor, WriteContext, WriteResult
from .rowmap import snapshot_from_row
from .settings import BankSettings, EdgeComposeParams, NodeLimits, StorageLimits
from .sidecar import SidecarFiles
from .store_log import StoreLog, StoreLogDraft
from .write_common import PostCommitOutcome, TxEnv
from .write_edges import (
    handle_edge_archive,
    handle_edge_restore,
    handle_related_create,
    handle_related_delta,
    handle_segment_archive,
    handle_segment_restore,
    handle_structural_create,
    handle_supersede_create,
)
from .write_p_links import handle_retrieval_p_link
from .write_feedback import (
    FeedbackLedgerStore,
    handle_feedback_apply,
    handle_feedback_exposure_sync,
)
from .write_maintenance import (
    handle_create_backup,
    handle_rebuild_sidecar,
    handle_rebuild_snapshots,
    handle_refresh_snapshot_params,
    handle_sidecar_edge_meta,
    handle_sidecar_node_meta,
)
from .write_nodes import (
    handle_node_archive,
    handle_node_create,
    handle_node_restore,
    handle_node_update,
    handle_reference_attach,
    handle_scene_bind,
)
from .write_relations import (
    handle_edge_revoke,
    handle_relation_merge,
    handle_relation_op_record,
    handle_relation_op_append,
    handle_relation_op_correction,
    handle_relation_rollback,
    handle_relation_split,
)
from .write_terms import TermKeyStore, handle_term_upsert
from .write_candidates import (
    CandidateStore,
    ConsolidationQueue,
    handle_candidate_capture,
    handle_candidate_transition,
    handle_consolidation_complete,
    handle_consolidation_enqueue,
)

_HANDLERS = {
    CreateBackupOp: handle_create_backup,
    NodeCreateOp: handle_node_create,
    NodeUpdateOp: handle_node_update,
    ReferenceAttachOp: handle_reference_attach,
    SceneBindOp: handle_scene_bind,
    NodeArchiveOp: handle_node_archive,
    NodeRestoreOp: handle_node_restore,
    RelatedCreateOp: handle_related_create,
    RelatedDeltaOp: handle_related_delta,
    RetrievalPLinkOp: handle_retrieval_p_link,
    StructuralCreateOp: handle_structural_create,
    SupersedeCreateOp: handle_supersede_create,
    EdgeArchiveOp: handle_edge_archive,
    EdgeRestoreOp: handle_edge_restore,
    SegmentArchiveOp: handle_segment_archive,
    SegmentRestoreOp: handle_segment_restore,
    SidecarNodeMetaOp: handle_sidecar_node_meta,
    SidecarEdgeMetaOp: handle_sidecar_edge_meta,
    RefreshSnapshotParamsOp: handle_refresh_snapshot_params,
    RebuildSnapshotsOp: handle_rebuild_snapshots,
    RebuildSidecarOp: handle_rebuild_sidecar,
    RelationMergeOp: handle_relation_merge,
    RelationSplitOp: handle_relation_split,
    RelationRollbackOp: handle_relation_rollback,
    EdgeRevokeOp: handle_edge_revoke,
    RelationOpRecordOp: handle_relation_op_record,
    RelationOpAppendOp: handle_relation_op_append,
    RelationOpCorrectionOp: handle_relation_op_correction,
    FeedbackApplyOp: handle_feedback_apply,
    FeedbackExposureSyncOp: handle_feedback_exposure_sync,
    TermUpsertOp: handle_term_upsert,
    CandidateCaptureOp: handle_candidate_capture,
    CandidateTransitionOp: handle_candidate_transition,
    ConsolidationEnqueueOp: handle_consolidation_enqueue,
    ConsolidationCompleteOp: handle_consolidation_complete,
}


@dataclass
class _WriteJob:
    tx_id: str
    operations: tuple[Any, ...]
    ctx: WriteContext
    future: Future[Any]


class MemoryEngine:
    """One SQLite memory bank with a single serialized writer and independent read connections."""

    def __init__(
        self,
        *,
        bank_id: str,
        settings: BankSettings,
        storage_limits: StorageLimits,
        node_limits: NodeLimits,
        edge_params: EdgeComposeParams,
        clock: Clock | None = None,
        id_factory: IdFactory | None = None,
    ) -> None:
        if not isinstance(settings, BankSettings):
            raise TypeError("settings must be BankSettings")
        if not isinstance(storage_limits, StorageLimits):
            raise TypeError("storage_limits must be StorageLimits")
        if not isinstance(node_limits, NodeLimits):
            raise TypeError("node_limits must be NodeLimits")
        if not isinstance(edge_params, EdgeComposeParams):
            raise TypeError("edge_params must be EdgeComposeParams")
        self._bank_id = bank_id
        self._settings = settings
        self._storage_limits = storage_limits
        self._node_limits = node_limits
        self._edge_params = edge_params
        self._clock = clock or SystemClock()
        self.id_factory = id_factory or UuidIdFactory()
        self._bank_dir = settings.bank_dir(bank_id)
        self._db_path = self._bank_dir / settings.bank_file_name
        self._sidecar_dir = self._bank_dir / "sidecar"
        self._logs_dir = self._bank_dir / "logs"
        self._backups_dir = self._bank_dir / "backups"
        self._reports_dir = self._bank_dir / "reports"
        self._quarantine_dir = self._bank_dir / "quarantine"
        for directory in (
            self._bank_dir,
            self._sidecar_dir,
            self._logs_dir,
            self._backups_dir,
            self._reports_dir,
        ):
            directory.mkdir(parents=True, exist_ok=True)
        self._migrator = SchemaMigrator(
            self._db_path,
            self._bank_dir,
            busy_timeout_ms=storage_limits.busy_timeout_ms,
            clock=self._clock,
        )
        report = self._migrator.migrate()
        if report.status != "success":
            raise StorageError(
                "E_MIGRATION_FAILED",
                "记忆库 schema 迁移失败",
                details={"status": report.status, "report": report.to_dict()},
            )
        self._store_log = StoreLog(
            self._logs_dir,
            segment_max_bytes=storage_limits.log_segment_max_bytes,
            clock=self._clock,
        )
        self._sidecar_files = SidecarFiles(
            self._sidecar_dir,
            scope_max_chars=node_limits.scope_max_chars,
            clock=self._clock,
        )
        self._refresh_stale_snapshots_on_open()
        self._write_conn: sqlite3.Connection | None = None
        self._pending_log: list[tuple[StoreLogDraft, str, str, str, str, str]] = []
        self._contexts: dict[str, WriteContext] = {}
        self._context_lock = threading.RLock()
        self._closed = False
        self._scene_bind_hooks: list[Any] = []
        self._coordinator = WriteCoordinator(
            self._process_job,
            max_queue=storage_limits.write_queue_max,
            on_close=self._close_write_connection,
            thread_name=f"knowu-writer-{bank_id}",
        )
        from .stores import (
            EdgeLedger,
            EdgeStore,
            NodeStore,
            RelationOpsStore,
            SceneRegistry,
            SidecarStore,
        )

        self.nodes = NodeStore(self)
        self.scenes = SceneRegistry(self)
        self.edges = EdgeStore(self)
        self.ledger = EdgeLedger(self)
        self.sidecar = SidecarStore(self)
        self.relation_ops = RelationOpsStore(self)
        self.feedback = FeedbackLedgerStore(self)
        self.term_keys = TermKeyStore(self)
        self.candidates = CandidateStore(self)
        self.consolidation_jobs = ConsolidationQueue(self)

    # ------------------------------------------------------------------ properties
    @property
    def bank_id(self) -> str:
        return self._bank_id

    @property
    def bank_dir(self) -> Path:
        return self._bank_dir

    @property
    def db_path(self) -> Path:
        return self._db_path

    @property
    def sidecar_dir(self) -> Path:
        return self._sidecar_dir

    @property
    def logs_dir(self) -> Path:
        return self._logs_dir

    @property
    def backups_dir(self) -> Path:
        return self._backups_dir

    @property
    def reports_dir(self) -> Path:
        return self._reports_dir

    @property
    def quarantine_dir(self) -> Path:
        return self._quarantine_dir

    @property
    def storage_limits(self) -> StorageLimits:
        return self._storage_limits

    @property
    def node_limits(self) -> NodeLimits:
        return self._node_limits

    @property
    def edge_params(self) -> EdgeComposeParams:
        return self._edge_params

    @property
    def store_log(self) -> StoreLog:
        return self._store_log

    @property
    def sidecar_files(self) -> SidecarFiles:
        return self._sidecar_files

    @property
    def migrator(self) -> SchemaMigrator:
        return self._migrator

    # ------------------------------------------------------------------ contexts + writes
    def issue_context(
        self,
        *,
        operation_id: str,
        actor: Actor,
        batch_id: str | None = None,
    ) -> WriteContext:
        if not isinstance(actor, Actor):
            raise StorageError("E_WRITE_CONTEXT_REQUIRED", "actor must be an Actor")
        token = secrets.token_hex(16)
        ctx = WriteContext(operation_id=operation_id, actor=actor, batch_id=batch_id, _token=token)
        with self._context_lock:
            if self._closed:
                raise StorageError("E_ENGINE_CLOSED", "memory engine is closed")
            self._contexts[token] = ctx
        return ctx

    def submit(self, operation: Any, ctx: WriteContext) -> WriteResult:
        return self._submit_operations((operation,), ctx)

    def submit_batch(self, operations: Sequence[Any], ctx: WriteContext) -> WriteResult:
        ops = tuple(operations)
        if not ops:
            raise StorageError("E_WRITE_OPERATION_INVALID", "operation batch must not be empty")
        if len(ops) > self._storage_limits.tx_batch_max:
            raise StorageError(
                "E_TX_BATCH_TOO_LARGE",
                "写事务批量条数超过当前注入上限",
                details={"count": len(ops), "max": self._storage_limits.tx_batch_max},
            )
        return self._submit_operations(ops, ctx)

    def _submit_operations(self, operations: tuple[Any, ...], ctx: WriteContext) -> WriteResult:
        for operation in operations:
            if type(operation) not in _HANDLERS:
                raise StorageError(
                    "E_WRITE_OPERATION_INVALID",
                    "unsupported write operation",
                    details={"operation": type(operation).__name__},
                )
        if not isinstance(ctx, WriteContext):
            raise StorageError("E_WRITE_CONTEXT_REQUIRED", "write methods require a WriteContext issued by the engine")
        with self._context_lock:
            if self._closed:
                raise StorageError("E_ENGINE_CLOSED", "memory engine is closed")
            stored = self._contexts.get(ctx._token)
            if stored is None:
                raise StorageError("E_WRITE_CONTEXT_INVALID", "write context is invalid, forged or already consumed")
            if (
                stored.operation_id != ctx.operation_id
                or stored.actor != ctx.actor
                or stored.batch_id != ctx.batch_id
            ):
                raise StorageError("E_WRITE_CONTEXT_INVALID", "write context fields do not match the issued context")
            job = _WriteJob(
                tx_id=f"tx:{uuid.uuid4().hex}",
                operations=operations,
                ctx=stored,
                future=Future(),
            )
            self._coordinator.enqueue(job)
            self._contexts.pop(ctx._token, None)
        return job.future.result()

    # ------------------------------------------------------------------ reports
    def write_report(self, prefix: str, payload: Any) -> str:
        """Write a JSON report atomically under the bank's reports dir (no memory rows touched)."""

        moment = self._clock.now().astimezone(timezone.utc)
        stamp = moment.strftime("%Y%m%dT%H%M%S%fZ")
        self._reports_dir.mkdir(parents=True, exist_ok=True)
        name = f"{prefix}-{stamp}.json"
        path = self._reports_dir / name
        suffix = 1
        while path.exists():
            name = f"{prefix}-{stamp}-{suffix}.json"
            path = self._reports_dir / name
            suffix += 1
        import json

        temp = self._reports_dir / f".{name}.{uuid.uuid4().hex}.tmp"
        data = json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
        with open(temp, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp, path)
        return f"reports/{name}"

    def now_rfc3339(self) -> str:
        """Current injectable-clock time in canonical UTC millisecond form."""

        return to_rfc3339_millis(self._clock.now())

    # ------------------------------------------------------------------ extension hooks
    def register_scene_bind_hook(self, callback: Any) -> None:
        """Register a post-bind callback executed inside the scene-bind write transaction.

        T-1826 (5738) uses this hook to create the automatic session→scene anchor
        structural edge without editing write_nodes.py.  The callback receives
        ``(env, scene_record, anchor_record)`` and may return an iterable of
        StoreLogDraft objects (or mutate through ``env.conn`` in the same
        transaction).  Each callback runs under its own SAVEPOINT: failures are
        rolled back to the savepoint and recorded as a degraded store-log draft,
        never blocking the scene binding itself.
        """

        if not callable(callback):
            raise TypeError("scene bind hook must be callable")
        self._scene_bind_hooks.append(callback)

    def clear_scene_bind_hooks(self) -> None:
        self._scene_bind_hooks.clear()

    @property
    def scene_bind_hooks(self) -> tuple[Any, ...]:
        return tuple(self._scene_bind_hooks)

    def backup_bank(self, destination: str | None = None) -> dict[str, Any]:
        """Create a consistent whole-bank backup (WAL DB + sidecar + logs + reports)."""

        ctx = self.issue_context(
            operation_id=self.id_factory.new("op"),
            actor=Actor("program", "program:backup"),
        )
        return self.submit(CreateBackupOp(destination), ctx).first

    # ------------------------------------------------------------------ lifecycle
    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        self._coordinator.close()

    def __enter__(self) -> "MemoryEngine":
        return self

    def __exit__(self, exc_type: Any, exc: Any, traceback: Any) -> None:
        self.close()

    # ------------------------------------------------------------------ worker internals
    def _ensure_write_connection(self) -> sqlite3.Connection:
        if self._write_conn is None:
            self._write_conn = open_write_connection(self._db_path, self._storage_limits)
        return self._write_conn

    def _close_write_connection(self) -> None:
        if self._pending_log:
            remaining = list(self._pending_log)
            self._pending_log = []
            for index, entry in enumerate(remaining):
                draft, op_id, tx_id, at, actor_kind, actor_id = entry
                try:
                    self._store_log.append_draft(
                        draft,
                        op_id=op_id,
                        tx_id=tx_id,
                        at=at,
                        actor_kind=actor_kind,
                        actor_id=actor_id,
                    )
                except OSError:
                    self._pending_log = remaining[index:]
                    break
        if self._write_conn is not None:
            self._write_conn.close()
            self._write_conn = None

    def _process_job(self, job: _WriteJob) -> WriteResult:
        conn = self._ensure_write_connection()
        moment: datetime = self._clock.now().astimezone(timezone.utc)
        now = to_rfc3339_millis(moment)
        env = TxEnv(engine=self, conn=conn, ctx=job.ctx, tx_id=job.tx_id, now=now, now_dt=moment)
        results: list[Any] = []
        drafts: list[StoreLogDraft] = []
        post_actions: list[Any] = []
        conn.execute("BEGIN IMMEDIATE")
        try:
            for operation in job.operations:
                handler = _HANDLERS[type(operation)]
                outcome = handler(env, operation)
                results.append(outcome.value)
                drafts.extend(outcome.drafts or [])
                post_actions.extend(outcome.post_commit or [])
            conn.execute("COMMIT")
        except StorageError:
            conn.execute("ROLLBACK")
            raise
        except sqlite3.Error as exc:
            conn.execute("ROLLBACK")
            raise StorageError(
                "E_STORAGE_CONSTRAINT",
                "SQLite rejected the write (constraint or trigger)",
                details={"sqlite_error": str(exc)[:400]},
            ) from exc
        except Exception:
            conn.execute("ROLLBACK")
            raise
        warnings: list[dict[str, Any]] = []
        for action in post_actions:
            try:
                outcome: PostCommitOutcome = action()
            except Exception as exc:  # noqa: BLE001 - post-commit side effects become warnings
                warnings.append(
                    {
                        "code": "post_commit_failed",
                        "message": "post-commit side effect failed after the database commit",
                        "details": {"reason": type(exc).__name__},
                    }
                )
                continue
            warnings.extend(outcome.warnings)
            drafts.extend(outcome.log_drafts)
        self._append_log_entries(job, now, drafts, warnings)
        return WriteResult(
            operation_id=job.ctx.operation_id,
            tx_id=job.tx_id,
            results=tuple(results),
            warnings=tuple(warnings),
        )

    def _append_log_entries(
        self,
        job: _WriteJob,
        at: str,
        drafts: list[StoreLogDraft],
        warnings: list[dict[str, Any]],
    ) -> None:
        entries = list(self._pending_log)
        entries.extend(
            (draft, job.ctx.operation_id, job.tx_id, at, job.ctx.actor.kind, job.ctx.actor.id) for draft in drafts
        )
        self._pending_log = []
        for index, entry in enumerate(entries):
            draft, op_id, tx_id, entry_at, actor_kind, actor_id = entry
            try:
                self._store_log.append_draft(
                    draft,
                    op_id=op_id,
                    tx_id=tx_id,
                    at=entry_at,
                    actor_kind=actor_kind,
                    actor_id=actor_id,
                )
            except OSError as exc:
                self._pending_log = entries[index:]
                warnings.append(
                    {
                        "code": "store_log_pending",
                        "message": "数据库已提交，但 store_log 追加失败，待后续重试补齐",
                        "details": {
                            "event_type": draft.event_type,
                            "object_id": draft.object_id,
                            "pending": len(self._pending_log),
                            "reason": type(exc).__name__,
                        },
                    }
                )
                break

    def _refresh_stale_snapshots_on_open(self) -> None:
        conn = open_write_connection(self._db_path, self._storage_limits)
        changed = 0
        try:
            conn.execute("BEGIN IMMEDIATE")
            new_hash = compose_params_hash(self._edge_params)
            rows = conn.execute(
                "SELECT s.* FROM edge_snapshot s JOIN edges e ON e.id = s.edge_id WHERE e.type = 'related'"
            ).fetchall()
            for row in rows:
                snapshot = snapshot_from_row(row)
                weight = compose_related_weight(snapshot.u, snapshot.a, snapshot.p, self._edge_params)
                if snapshot.params_hash != new_hash or snapshot.weight != weight:
                    conn.execute(
                        "UPDATE edge_snapshot SET weight = ?, params_hash = ? WHERE edge_id = ?",
                        (weight, new_hash, snapshot.edge_id),
                    )
                    changed += 1
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()
