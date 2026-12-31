"""Four-object archive orchestration: permissions, confirmation, batch rollback and audit."""

from __future__ import annotations

import threading
from pathlib import Path
from typing import Any, Mapping, Sequence

from m1_memory_core.storage import (
    Actor,
    ArchiveAudit,
    ArchiveItemReceipt,
    ArchivePreview,
    ArchiveReceipt,
    ArchiveRequest,
    BatchRollbackItem,
    BatchRollbackReceipt,
    Clock,
    ConfirmationRef,
    MemoryEngine,
    NodeArchiveOp,
    NodeRestoreOp,
    StorageError,
    SystemClock,
    WriteContext,
    canonical_json,
    sha256_hex,
    to_rfc3339_millis,
)

from .confirmation import ConfirmationAuthority
from .idempotency import OperationLedger

_EFFECTS = (
    "归档后移出常规召回与默认视图（逻辑删除，可恢复）",
    "恢复后回到 active 状态并重新满足常规召回条件",
    "不物理删除：节点行、关系、来源/证据/参考原文均保留",
    "不自动联动归档入边、出边或相邻节点",
)
_UNCHANGED = (
    "标题、正文、来源、证据、参考原文、内容标签与场景绑定",
    "所有入边/出边与相邻节点",
    "替代边与被替代派生状态（superseded 的唯一真源不变）",
)
_RESTORE_HINT = "通过 restore_memory（旧名 restore_card 为 deprecated 别名）/ ArchiveService.restore 按对象 id 恢复；恢复幂等且再次留痕"


def _payload_hash(
    action: str,
    target_kind: str,
    target_ids: Sequence[str],
    batch_id: str,
    reason_code: str | None,
) -> str:
    return sha256_hex(
        canonical_json(
            {
                "action": action,
                "target_kind": target_kind,
                "target_ids": sorted({str(item) for item in target_ids}),
                "batch_id": batch_id,
                "reason_code": reason_code,
            }
        )
    )


def _kind_for_id(node_id: str) -> str:
    return "anchor" if node_id.startswith("anchor:v1:") else "node"


class ArchiveService:
    """Engine-level archive facade for nodes, anchors, edges and edge-event segments."""

    def __init__(
        self,
        engine: MemoryEngine,
        confirmations: ConfirmationAuthority,
        *,
        clock: Clock | None = None,
    ) -> None:
        if not isinstance(engine, MemoryEngine):
            raise TypeError("engine must be a MemoryEngine")
        if not isinstance(confirmations, ConfirmationAuthority):
            raise TypeError("confirmations must be a ConfirmationAuthority")
        self._engine = engine
        self._confirmations = confirmations
        self._clock = clock or SystemClock()
        self._ops = OperationLedger(engine.bank_dir)
        self._lock = threading.RLock()

    # ------------------------------------------------------------------ preview
    def preview_archive(self, request: ArchiveRequest) -> ArchivePreview:
        target_kind, target_ids = self._validate_targets(request.target_kind, request.target_ids)
        targets: list[dict[str, Any]] = []
        for node_id in target_ids:
            node = self._engine.nodes.get(node_id)
            targets.append(
                {
                    "object_kind": target_kind,
                    "object_id": node_id,
                    "exists": node is not None,
                    "status": node.status if node is not None else None,
                    "eligible": node is not None and node.status == "active",
                }
            )
        preview_id, raw_token, expires_at = self._confirmations.create_preview(
            action="archive", target_kind=target_kind, target_ids=target_ids
        )
        return ArchivePreview(
            preview_id=preview_id,
            action="archive",
            target_kind=target_kind,
            targets=tuple(targets),
            target_ids=tuple(sorted(set(target_ids))),
            reversible=True,
            effects=_EFFECTS,
            restore_hint=_RESTORE_HINT,
            unchanged=_UNCHANGED,
            expires_at=expires_at,
            confirmation_token=raw_token,
            confirmation_token_ref=None,
        )

    def confirm_preview(
        self,
        preview_id: str,
        raw_token: str,
        *,
        confirmed_by: str,
        confirmed_at: str | None = None,
    ) -> ConfirmationRef:
        return self._confirmations.confirm(
            preview_id, raw_token, confirmed_by, confirmed_at=confirmed_at
        )

    # ------------------------------------------------------------------ archive / restore
    def archive(self, request: ArchiveRequest, ctx: WriteContext) -> ArchiveReceipt:
        target_kind, target_ids = self._validate_targets(request.target_kind, request.target_ids)
        if request.operation_id != ctx.operation_id:
            raise StorageError("E_WRITE_CONTEXT_INVALID", "request operation_id must match the write context")
        batch_id = request.batch_id or ctx.batch_id or request.operation_id
        if not isinstance(batch_id, str) or not batch_id.strip():
            raise StorageError("E_ARCHIVE_IDEMPOTENCY_CONFLICT", "batch_id must be non-empty")
        payload_hash = _payload_hash("archive", target_kind, target_ids, batch_id, request.reason_code)
        with self._lock:
            prior = self._ops.get(request.operation_id)
            if prior is not None:
                if prior.get("action") != "archive" or prior.get("payload_hash") != payload_hash:
                    raise StorageError(
                        "E_ARCHIVE_IDEMPOTENCY_CONFLICT",
                        "operation_id was already used with a different archive payload",
                        details={"operation_id": request.operation_id},
                    )
                return self._receipt_from_record(prior["receipt"], idempotent=True)
            statuses = self._validate_archive_targets(target_kind, target_ids)
            confirmation_dict: dict[str, Any] | None = None
            actor = ctx.actor
            if actor.kind == "user":
                ref = request.confirmation_ref()
                if ref is None:
                    raise StorageError("E_ARCHIVE_CONFIRMATION_REQUIRED", "人工归档需要用户确认凭证")
                self._confirmations.verify_and_consume(
                    ref,
                    action="archive",
                    target_kind=target_kind,
                    target_ids=target_ids,
                    actor=actor,
                )
                confirmation_dict = ref.to_dict()
            elif actor.kind == "migration":
                if request.confirmation is not None:
                    raise StorageError("E_ARCHIVE_FORBIDDEN", "迁移归档不得携带用户确认凭证")
                if not request.reason_code or not request.reason_code.strip():
                    raise StorageError("E_ARCHIVE_FORBIDDEN", "迁移归档必须携带 reason_code")
            else:
                raise StorageError(
                    "E_ARCHIVE_FORBIDDEN",
                    "需 user 角色确认流程（confirmed_by 由调用者声明，非宿主认证）或迁移清理可归档节点/锚点",
                    details={"actor_kind": actor.kind},
                )
            audit = ArchiveAudit(
                batch_id=batch_id,
                operation_id=request.operation_id,
                reason_code=request.reason_code,
                confirmation_ref=confirmation_dict,
                payload_hash=payload_hash,
            )
            result = self._engine.submit_batch(
                [
                    _node_archive_op(node_id, audit)
                    for node_id in target_ids
                ],
                ctx,
            )
            items = []
            for node_id, record in zip(target_ids, result.results):
                items.append(
                    ArchiveItemReceipt(
                        object_kind=target_kind,
                        object_id=node_id,
                        status=record.status,
                        idempotent=statuses[node_id] == "archived",
                    )
                )
            receipt = ArchiveReceipt(
                object_kind=target_kind,
                object_id=target_ids[0] if len(target_ids) == 1 else None,
                status=items[0].status if len(items) == 1 else None,
                batch_id=batch_id,
                operation_id=request.operation_id,
                idempotent=all(item.idempotent for item in items),
                warnings=result.warnings,
                items=tuple(items),
            )
            self._ops.append(
                operation_id=request.operation_id,
                action="archive",
                payload_hash=payload_hash,
                receipt=receipt.to_dict(),
                at=to_rfc3339_millis(self._clock.now()),
            )
            return receipt

    def restore(
        self,
        target_kind: str,
        target_ids: Sequence[str],
        operation_id: str,
        batch_id: str,
        ctx: WriteContext,
        *,
        rollback_of_batch_id: str | None = None,
    ) -> ArchiveReceipt:
        kind, ids = self._validate_targets(target_kind, target_ids)
        if operation_id != ctx.operation_id:
            raise StorageError("E_WRITE_CONTEXT_INVALID", "operation_id must match the write context")
        effective_batch = batch_id or ctx.batch_id or operation_id
        if not isinstance(effective_batch, str) or not effective_batch.strip():
            raise StorageError("E_ARCHIVE_IDEMPOTENCY_CONFLICT", "batch_id must be non-empty")
        payload_hash = _payload_hash("restore", kind, ids, effective_batch, None)
        with self._lock:
            prior = self._ops.get(operation_id)
            if prior is not None:
                if prior.get("action") != "restore" or prior.get("payload_hash") != payload_hash:
                    raise StorageError(
                        "E_ARCHIVE_IDEMPOTENCY_CONFLICT",
                        "operation_id was already used with a different restore payload",
                        details={"operation_id": operation_id},
                    )
                return self._receipt_from_record(prior["receipt"], idempotent=True)
            statuses = self._validate_restore_targets(kind, ids)
            audit = ArchiveAudit(
                batch_id=effective_batch,
                operation_id=operation_id,
                reason_code=None,
                confirmation_ref=None,
                rollback_of_batch_id=rollback_of_batch_id,
                payload_hash=payload_hash,
            )
            result = self._engine.submit_batch([_node_restore_op(node_id, audit) for node_id in ids], ctx)
            items = [
                ArchiveItemReceipt(
                    object_kind=kind,
                    object_id=node_id,
                    status=record.status,
                    idempotent=statuses[node_id] == "active",
                )
                for node_id, record in zip(ids, result.results)
            ]
            receipt = ArchiveReceipt(
                object_kind=kind,
                object_id=ids[0] if len(ids) == 1 else None,
                status=items[0].status if len(items) == 1 else None,
                batch_id=effective_batch,
                operation_id=operation_id,
                idempotent=all(item.idempotent for item in items),
                warnings=result.warnings,
                items=tuple(items),
            )
            self._ops.append(
                operation_id=operation_id,
                action="restore",
                payload_hash=payload_hash,
                receipt=receipt.to_dict(),
                at=to_rfc3339_millis(self._clock.now()),
            )
            return receipt

    # ------------------------------------------------------------------ batch rollback
    def rollback_batch(
        self,
        batch_id: str,
        rollback_batch_id: str,
        ctx: WriteContext,
        *,
        confirmation: ConfirmationRef | Mapping[str, Any] | None = None,
    ) -> BatchRollbackReceipt:
        if not isinstance(batch_id, str) or not batch_id.strip():
            raise StorageError("E_ARCHIVE_BATCH_NOT_FOUND", "batch_id must be non-empty")
        if not isinstance(rollback_batch_id, str) or not rollback_batch_id.strip():
            raise StorageError("E_ARCHIVE_BATCH_NOT_FOUND", "rollback_batch_id must be non-empty")
        if ctx.actor.kind not in ("user", "program", "migration"):
            raise StorageError(
                "E_ARCHIVE_FORBIDDEN",
                "批量回滚仅允许 user/program/migration",
                details={"actor_kind": ctx.actor.kind},
            )
        with self._lock:
            targets = self._discover_batch(batch_id)
            if not targets:
                raise StorageError(
                    "E_ARCHIVE_BATCH_NOT_FOUND", "archive batch not found", details={"batch_id": batch_id}
                )
            latest_ops = self._latest_object_operations()
            latest_segments = self._latest_segment_records()
            outcomes = []
            for target in targets:
                rollback_action = "restore" if target["action"] == "archive" else "archive"
                outcomes.append(
                    self._rollback_state(
                        target, rollback_action, batch_id, rollback_batch_id, latest_ops, latest_segments
                    )
                )
            pending_rearchive = [
                target
                for index, target in enumerate(targets)
                if outcomes[index] == "execute"
                and target["action"] == "restore"
                and target["object_kind"] in ("node", "anchor")
            ]
            confirmation_by_kind: dict[str, dict[str, Any]] = {}
            if pending_rearchive and ctx.actor.kind == "user":
                if confirmation is None:
                    raise StorageError(
                        "E_ARCHIVE_CONFIRMATION_REQUIRED",
                        "回滚恢复批次会重新归档节点/锚点，需要用户确认凭证",
                    )
                ref = (
                    confirmation
                    if isinstance(confirmation, ConfirmationRef)
                    else ConfirmationRef.from_dict(confirmation)
                )
                grouped: dict[str, list[str]] = {}
                for target in pending_rearchive:
                    grouped.setdefault(target["object_kind"], []).append(target["object_id"])
                if len(grouped) > 1:
                    raise StorageError(
                        "E_ARCHIVE_CONFIRMATION_INVALID",
                        "同一确认凭证只能覆盖一种 target_kind；混合节点/锚点请分批或使用 migration 维护身份",
                    )
                for kind, ids in grouped.items():
                    self._confirmations.verify_and_consume(
                        ref,
                        action="archive",
                        target_kind=kind,
                        target_ids=sorted(ids),
                        actor=ctx.actor,
                    )
                    confirmation_by_kind[kind] = ref.to_dict()
            items: list[BatchRollbackItem] = []
            counts = {"restored": 0, "rearchived": 0, "skipped": 0, "conflict": 0, "failed": 0}
            for index, target in enumerate(targets):
                object_kind = target["object_kind"]
                object_id = target["object_id"]
                rollback_action = "restore" if target["action"] == "archive" else "archive"
                outcome = outcomes[index]
                if outcome in ("skipped", "conflict"):
                    items.append(BatchRollbackItem(object_kind, object_id, outcome))
                    counts[outcome] += 1
                    continue
                operation_id = f"{ctx.operation_id}:{index}"
                new_ctx = self._engine.issue_context(
                    operation_id=operation_id, actor=ctx.actor, batch_id=rollback_batch_id
                )
                try:
                    confirmation_dict = (
                        confirmation_by_kind.get(object_kind)
                        if object_kind in ("node", "anchor") and rollback_action == "archive"
                        else None
                    )
                    reason_code = "batch_rollback"
                    audit = ArchiveAudit(
                        batch_id=rollback_batch_id,
                        operation_id=operation_id,
                        reason_code=reason_code,
                        confirmation_ref=confirmation_dict,
                        rollback_of_batch_id=batch_id,
                    )
                    self._execute_rollback(
                        target,
                        rollback_action,
                        batch_id,
                        rollback_batch_id,
                        operation_id,
                        new_ctx,
                        audit,
                    )
                except StorageError as exc:
                    items.append(
                        BatchRollbackItem(
                            object_kind, object_id, "failed", {"code": exc.code, "message": exc.message}
                        )
                    )
                    counts["failed"] += 1
                    continue
                result_name = "restored" if rollback_action == "restore" else "rearchived"
                items.append(BatchRollbackItem(object_kind, object_id, result_name))
                counts[result_name] += 1
            receipt = BatchRollbackReceipt(
                batch_id=batch_id,
                rollback_batch_id=rollback_batch_id,
                rollback_of_batch_id=batch_id,
                items=tuple(items),
                counts=counts,
                warnings=(),
            )
            self._engine.write_report("archive-rollback", receipt.to_dict())
            return receipt

    # ------------------------------------------------------------------ internals
    def _validate_targets(self, target_kind: str, target_ids: Sequence[str]) -> tuple[str, list[str]]:
        if target_kind not in ("node", "anchor"):
            raise StorageError("E_NODE_VALIDATION", "target_kind must be node or anchor")
        if isinstance(target_ids, (str, bytes)) or not isinstance(target_ids, Sequence):
            raise StorageError("E_NODE_VALIDATION", "target_ids must be a sequence")
        ids = [str(item) for item in target_ids]
        if not ids or any(not item.strip() for item in ids):
            raise StorageError("E_NODE_VALIDATION", "target_ids must contain at least one non-empty id")
        if len(set(ids)) != len(ids):
            raise StorageError("E_NODE_VALIDATION", "target_ids must not contain duplicates")
        for node_id in ids:
            is_anchor = node_id.startswith("anchor:v1:")
            if target_kind == "anchor" and not is_anchor:
                raise StorageError(
                    "E_NODE_VALIDATION", "target_kind='anchor' requires anchor:v1: ids", details={"node_id": node_id}
                )
            if target_kind == "node" and is_anchor:
                raise StorageError(
                    "E_NODE_VALIDATION", "anchor ids must use target_kind='anchor'", details={"node_id": node_id}
                )
        return target_kind, ids

    def _validate_archive_targets(self, target_kind: str, target_ids: Sequence[str]) -> dict[str, str]:
        statuses: dict[str, str] = {}
        for node_id in target_ids:
            node = self._engine.nodes.get(node_id)
            if node is None:
                raise StorageError("E_NODE_NOT_FOUND", "节点不存在", details={"node_id": node_id})
            if node.status == "rejected":
                raise StorageError(
                    "E_NODE_STATUS_CONFLICT",
                    "rejected 节点不可归档",
                    details={"node_id": node_id, "status": node.status},
                )
            statuses[node_id] = node.status
        return statuses

    def _validate_restore_targets(self, target_kind: str, target_ids: Sequence[str]) -> dict[str, str]:
        statuses: dict[str, str] = {}
        for node_id in target_ids:
            node = self._engine.nodes.get(node_id)
            if node is None:
                raise StorageError("E_NODE_NOT_FOUND", "节点不存在", details={"node_id": node_id})
            if node.status == "rejected":
                raise StorageError(
                    "E_NODE_STATUS_CONFLICT",
                    "rejected 节点不可恢复",
                    details={"node_id": node_id, "status": node.status},
                )
            statuses[node_id] = node.status
        return statuses

    def _receipt_from_record(self, record: Mapping[str, Any], *, idempotent: bool) -> ArchiveReceipt:
        items = tuple(
            ArchiveItemReceipt(
                object_kind=str(item.get("object_kind")),
                object_id=str(item.get("object_id")),
                status=str(item.get("status")),
                idempotent=True,
                warnings=tuple(item.get("warnings") or ()),
            )
            for item in record.get("items", [])
        )
        return ArchiveReceipt(
            object_kind=str(record.get("object_kind")),
            object_id=record.get("object_id"),
            status=record.get("status"),
            batch_id=str(record.get("batch_id")),
            operation_id=str(record.get("operation_id")),
            idempotent=idempotent,
            warnings=tuple(record.get("warnings") or ()),
            items=items,
        )

    def _discover_batch(self, batch_id: str) -> list[dict[str, Any]]:
        grouped: dict[tuple[str, str], dict[str, Any]] = {}
        for entry in self._engine.store_log.read_all():
            if entry.event_type not in ("node_archive", "node_restore", "edge_archive", "edge_restore"):
                continue
            archive = entry.extra.get("archive")
            if not isinstance(archive, Mapping) or archive.get("batch_id") != batch_id:
                continue
            action = "archive" if entry.event_type.endswith("_archive") else "restore"
            if entry.object_kind == "node":
                object_kind = _kind_for_id(entry.object_id)
            elif entry.object_kind == "edge":
                object_kind = "edge"
            else:
                continue
            key = (object_kind, entry.object_id)
            current = grouped.get(key)
            if current is None or entry.seq > current["seq"]:
                grouped[key] = {
                    "object_kind": object_kind,
                    "object_id": entry.object_id,
                    "action": action,
                    "seq": entry.seq,
                }
        for segment in self._engine.ledger.event_segments():
            if segment.batch_id != batch_id:
                continue
            key = ("edge_event_segment", segment.segment_id)
            current = grouped.get(key)
            if current is None or segment.record_seq > current["seq"]:
                grouped[key] = {
                    "object_kind": "edge_event_segment",
                    "object_id": segment.segment_id,
                    "action": segment.record_kind,
                    "seq": segment.record_seq,
                    "seq_from": segment.seq_from,
                    "seq_to": segment.seq_to,
                }
        return [grouped[key] for key in sorted(grouped)]

    def _latest_object_operations(self) -> dict[tuple[str, str], dict[str, Any]]:
        latest: dict[tuple[str, str], dict[str, Any]] = {}
        for entry in self._engine.store_log.read_all():
            if entry.event_type not in ("node_archive", "node_restore", "edge_archive", "edge_restore"):
                continue
            archive = entry.extra.get("archive")
            if not isinstance(archive, Mapping):
                continue
            if entry.object_kind == "node":
                kind = _kind_for_id(entry.object_id)
            elif entry.object_kind == "edge":
                kind = "edge"
            else:
                continue
            action = "archive" if entry.event_type.endswith("_archive") else "restore"
            key = (kind, entry.object_id)
            current = latest.get(key)
            if current is None or entry.seq > current["seq"]:
                latest[key] = {
                    "seq": entry.seq,
                    "action": action,
                    "batch_id": archive.get("batch_id"),
                    "rollback_of_batch_id": archive.get("rollback_of_batch_id"),
                }
        return latest

    def _latest_segment_records(self) -> dict[str, dict[str, Any]]:
        latest: dict[str, dict[str, Any]] = {}
        for segment in self._engine.ledger.event_segments():
            current = latest.get(segment.segment_id)
            if current is None or segment.record_seq > current["record_seq"]:
                latest[segment.segment_id] = {
                    "record_seq": segment.record_seq,
                    "record_kind": segment.record_kind,
                    "batch_id": segment.batch_id,
                    "rollback_of_batch_id": segment.rollback_of_batch_id,
                    "seq_from": segment.seq_from,
                    "seq_to": segment.seq_to,
                }
        return latest

    def _already_rolled_back(
        self,
        targets: Sequence[Mapping[str, Any]],
        latest_ops: Mapping[tuple[str, str], Mapping[str, Any]],
        latest_segments: Mapping[str, Mapping[str, Any]],
        batch_id: str,
        rollback_batch_id: str,
    ) -> bool:
        for target in targets:
            if target["action"] != "restore" or target["object_kind"] not in ("node", "anchor"):
                continue
            latest = latest_ops.get((target["object_kind"], target["object_id"]))
            if latest is None:
                return False
            if latest.get("batch_id") != rollback_batch_id and latest.get("rollback_of_batch_id") != batch_id:
                return False
        return True

    def _rollback_state(
        self,
        target: Mapping[str, Any],
        rollback_action: str,
        batch_id: str,
        rollback_batch_id: str,
        latest_ops: Mapping[tuple[str, str], Mapping[str, Any]],
        latest_segments: Mapping[str, Mapping[str, Any]],
    ) -> str:
        object_kind = target["object_kind"]
        object_id = target["object_id"]
        if object_kind in ("node", "anchor"):
            node = self._engine.nodes.get(object_id)
            if node is None:
                return "failed"
            current = node.status
            latest = latest_ops.get((object_kind, object_id))
            produced = "archived" if target["action"] == "archive" else "active"
            desired = "active" if rollback_action == "restore" else "archived"
            if latest is None:
                return "conflict"
            if latest.get("batch_id") == batch_id and latest.get("action") == target["action"]:
                if current != produced:
                    return "conflict"
                return "execute"
            if latest.get("rollback_of_batch_id") == batch_id or latest.get("batch_id") == rollback_batch_id:
                return "skipped" if current == desired else "conflict"
            return "conflict"
        if object_kind == "edge":
            edge = self._engine.edges.get(object_id)
            if edge is None:
                return "failed"
            current = edge.status
            latest = latest_ops.get((object_kind, object_id))
            produced = "archived" if target["action"] == "archive" else "active"
            desired = "active" if rollback_action == "restore" else "archived"
            if latest is None:
                return "conflict"
            if latest.get("batch_id") == batch_id and latest.get("action") == target["action"]:
                if current != produced:
                    return "conflict"
                return "execute"
            if latest.get("rollback_of_batch_id") == batch_id or latest.get("batch_id") == rollback_batch_id:
                return "skipped" if current == desired else "conflict"
            return "conflict"
        segment = latest_segments.get(object_id)
        if segment is None:
            return "failed"
        current = "archived" if segment["record_kind"] == "archive" else "restored"
        produced = "archived" if target["action"] == "archive" else "restored"
        desired = "restored" if rollback_action == "restore" else "archived"
        if segment.get("batch_id") == batch_id and segment.get("record_kind") == target["action"]:
            if current != produced:
                return "conflict"
            return "execute"
        if segment.get("rollback_of_batch_id") == batch_id or segment.get("batch_id") == rollback_batch_id:
            return "skipped" if current == desired else "conflict"
        return "conflict"

    def _execute_rollback(
        self,
        target: Mapping[str, Any],
        rollback_action: str,
        batch_id: str,
        rollback_batch_id: str,
        operation_id: str,
        ctx: WriteContext,
        audit: ArchiveAudit,
    ) -> None:
        object_kind = target["object_kind"]
        object_id = target["object_id"]
        evidence = [{"kind": "event", "event_id": f"batch_rollback:{batch_id}"}]
        if object_kind in ("node", "anchor"):
            if rollback_action == "restore":
                self._engine.nodes.restore(object_id, ctx, audit)
            else:
                self._engine.nodes.archive(object_id, ctx, audit)
            return
        if object_kind == "edge":
            if rollback_action == "restore":
                self._engine.edges.restore_edge(object_id, evidence, ctx, audit)
            else:
                self._engine.edges.archive_edge(object_id, evidence, ctx, audit)
            return
        if rollback_action == "restore":
            self._engine.ledger.restore_event_segment(
                object_id,
                rollback_batch_id,
                operation_id,
                ctx.actor,
                ctx,
                rollback_of_batch_id=batch_id,
            )
        else:
            self._engine.ledger.archive_event_segment(
                int(target["seq_from"]),
                int(target["seq_to"]),
                rollback_batch_id,
                operation_id,
                ctx.actor,
                ctx,
            )


def _node_archive_op(node_id: str, audit: ArchiveAudit) -> Any:
    return NodeArchiveOp(node_id, audit)


def _node_restore_op(node_id: str, audit: ArchiveAudit) -> Any:
    return NodeRestoreOp(node_id, audit)
