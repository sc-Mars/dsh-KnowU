"""Shared environment and small helpers for write-operation handlers."""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass, field
from typing import Any, Callable, Mapping

from .errors import StorageError
from .records import Actor, ArchiveAudit, WriteContext
from .sidecar import SidecarFiles
from .store_log import StoreLogDraft


@dataclass
class PostCommitOutcome:
    warnings: list[dict[str, Any]] = field(default_factory=list)
    log_drafts: list[StoreLogDraft] = field(default_factory=list)


@dataclass
class OpOutcome:
    value: Any
    drafts: list[StoreLogDraft] = field(default_factory=list)
    post_commit: list[Callable[[], PostCommitOutcome]] = field(default_factory=list)


@dataclass
class TxEnv:
    engine: Any
    conn: sqlite3.Connection
    ctx: WriteContext
    tx_id: str
    now: str
    now_dt: Any

    @property
    def params(self) -> Any:
        return self.engine.edge_params

    @property
    def limits(self) -> Any:
        return self.engine.node_limits

    @property
    def storage(self) -> Any:
        return self.engine.storage_limits

    @property
    def sidecar_files(self) -> SidecarFiles:
        return self.engine.sidecar_files

    def new_id(self, prefix: str) -> str:
        return self.engine.id_factory.new(prefix)


def archive_extra(
    ctx: WriteContext,
    audit: ArchiveAudit | None,
    *,
    action: str,
    state_before: str,
    state_after: str,
) -> dict[str, Any]:
    if audit is None:
        audit = ArchiveAudit(batch_id=ctx.batch_id or ctx.operation_id, operation_id=ctx.operation_id)
    if audit.operation_id != ctx.operation_id:
        raise StorageError(
            "E_WRITE_CONTEXT_INVALID",
            "archive audit operation_id 与写入上下文不一致",
            details={"expected": ctx.operation_id, "actual": audit.operation_id},
        )
    if audit.confirmation_ref is not None and not isinstance(audit.confirmation_ref, Mapping):
        raise StorageError("E_WRITE_CONTEXT_INVALID", "confirmation_ref 必须是对象或 null")
    merged = ArchiveAudit(
        batch_id=audit.batch_id,
        operation_id=audit.operation_id,
        reason_code=audit.reason_code,
        confirmation_ref=dict(audit.confirmation_ref) if audit.confirmation_ref is not None else None,
        rollback_of_batch_id=audit.rollback_of_batch_id,
        payload_hash=audit.payload_hash,
        state_before=state_before,
        state_after=state_after,
    )
    return merged.to_dict(action=action)


def require_confirmed_user_archive(ctx: WriteContext, audit: ArchiveAudit | None) -> ArchiveAudit:
    if ctx.actor.kind == "migration":
        if audit is None or not audit.reason_code or not audit.reason_code.strip():
            raise StorageError("E_ARCHIVE_FORBIDDEN", "迁移归档必须携带 reason_code")
        if audit.confirmation_ref is not None:
            raise StorageError("E_ARCHIVE_FORBIDDEN", "迁移归档不得携带用户确认凭证")
        return audit
    if ctx.actor.kind != "user":
        raise StorageError(
            "E_ARCHIVE_FORBIDDEN",
            "需 user 角色确认流程（confirmed_by 由调用者声明，非宿主认证）或迁移清理可归档节点/锚点",
            details={"actor_kind": ctx.actor.kind},
        )
    if audit is None or not isinstance(audit.confirmation_ref, Mapping) or not audit.confirmation_ref:
        raise StorageError("E_ARCHIVE_CONFIRMATION_REQUIRED", "节点/锚点人工归档需要引擎确认凭证")
    required = ("preview_id", "confirmed_by", "confirmed_at", "token_ref")
    if any(not audit.confirmation_ref.get(key) for key in required):
        raise StorageError("E_ARCHIVE_CONFIRMATION_REQUIRED", "确认凭证字段不完整")
    confirmed_by = audit.confirmation_ref.get("confirmed_by")
    if confirmed_by != ctx.actor.id and confirmed_by != f"user:{ctx.actor.id}":
        raise StorageError(
            "E_ARCHIVE_CONFIRMATION_INVALID",
            "确认凭证的 confirmed_by 与用户 actor 不一致",
        )
    return audit


def normalize_actor_or_none(actor: Actor | None, ctx: WriteContext) -> Actor:
    return actor if actor is not None else ctx.actor
