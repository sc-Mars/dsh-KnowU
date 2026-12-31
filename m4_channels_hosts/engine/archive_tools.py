"""Frozen MCP archive tools: user-confirmed archive_memory (archive, restorable) and restore_memory."""

from __future__ import annotations

from typing import Any, Mapping

from m1_memory_core.storage import Actor, ArchiveRequest, MemoryEngine
from m3_data_governance.archive import ArchiveService
from m4_channels_hosts.mcp import ToolError

_ARCHIVE_CODE_MAP = {
    "E_ARCHIVE_CONFIRMATION_REQUIRED": "confirmation_required",
    "E_ARCHIVE_CONFIRMATION_INVALID": "confirmation_required",
    "E_ARCHIVE_FORBIDDEN": "forbidden",
    "E_NODE_NOT_FOUND": "node_not_found",
    "E_NODE_STATUS_CONFLICT": "conflict",
    "E_NODE_VALIDATION": "invalid_argument",
    "E_ARCHIVE_IDEMPOTENCY_CONFLICT": "conflict",
    "E_ARCHIVE_BATCH_NOT_FOUND": "conflict",
    "E_ARCHIVE_BATCH_CONFLICT": "conflict",
}
_USER_PREFIX = "user:"


class ArchiveTools:
    """MCP-level confirmation flow over the M3 ArchiveService public entry."""

    def __init__(self, engine: MemoryEngine, archive: ArchiveService | None, actor: Actor) -> None:
        self._engine = engine
        self._archive = archive
        self._actor = actor
        # Preview bindings issued by this facade instance: preview_id -> target node id.
        # Confirmation refs are cached so a retry never re-confirms the same preview
        # in-process (the confirmation ledger still enforces expiry/single-use).
        self._archive_preview_targets: dict[str, str] = {}
        self._archive_confirmations: dict[str, Any] = {}

    # ------------------------------------------------------------------ restore (AR-API-03)
    def _require_archive(self) -> ArchiveService:
        if self._archive is None:
            raise ToolError(
                "internal_error",
                "归档服务未装配：应用配置缺少 archive_confirmation_ttl_seconds（外置配置项）",
                details={"capability": "archive", "config_key": "archive_confirmation_ttl_seconds"},
            )
        return self._archive

    def _archive_error(self, exc: Exception, tool_name: str) -> ToolError:
        code = getattr(exc, "code", None)
        if not isinstance(code, str) or not code:
            return ToolError("internal_error", f"{tool_name} 执行失败：{type(exc).__name__}")
        message = getattr(exc, "message", None)
        if not isinstance(message, str) or not message:
            message = f"{tool_name} 执行失败（{code}）"
        raw_details = getattr(exc, "details", None)
        details = dict(raw_details) if isinstance(raw_details, Mapping) else {}
        details["engine_code"] = code
        mapped = _ARCHIVE_CODE_MAP.get(code, "internal_error")
        return ToolError(mapped, message, details=details)

    def restore_memory(self, arguments: Mapping[str, Any]) -> Mapping[str, Any]:
        card_id = arguments.get("card_id") or arguments.get("node_id")
        if not isinstance(card_id, str) or not card_id.strip():
            raise ToolError("invalid_argument", "restore_memory 需要 card_id（节点 id）")
        archive = self._require_archive()
        operation_id = self._engine.id_factory.new("op")
        ctx = self._engine.issue_context(operation_id=operation_id, actor=self._actor)
        try:
            receipt = archive.restore("node", [card_id], operation_id, operation_id, ctx)
        except Exception as exc:  # noqa: BLE001 - archive/M1 errors map to a stable envelope
            raise self._archive_error(exc, "restore_memory") from exc
        node = self._engine.nodes.get(card_id)
        result = receipt.to_dict()
        result["card_id"] = card_id
        result["status"] = receipt.status or (node.status if node is not None else "active")
        return result

    # ------------------------------------------------------------------ archive
    def archive_memory(self, arguments: Mapping[str, Any]) -> Mapping[str, Any]:
        """archive_memory = node archive (restorable, not physical delete), user-confirmed only.

        * default call (no preview, no confirmed token) -> confirmation_required, zero change
        * preview=true -> read-only preview + one-time preview-bound confirm_token
        * confirm=true + confirm_token + confirmed_by=user:<id> -> confirm + archive
        """

        card_id = arguments.get("card_id") or arguments.get("node_id")
        if not isinstance(card_id, str) or not card_id.strip():
            raise ToolError(
                "invalid_argument",
                "archive_memory 需要 card_id（节点 id；本工具只做归档，可恢复、非物理删除）",
            )
        archive = self._require_archive()
        preview_flag = bool(arguments.get("preview"))
        confirm_flag = bool(arguments.get("confirm"))
        token = arguments.get("confirm_token")
        has_token = isinstance(token, str) and bool(token)
        executing = confirm_flag and has_token
        if preview_flag and not executing:
            return self._archive_preview(archive, card_id)
        if not executing:
            raise ToolError(
                "confirmation_required",
                "archive_memory 默认拒绝执行：本工具只做归档（可恢复、非物理删除），需走用户确认流程；"
                "先以 preview=true 获取预览与一次性 confirm_token，再携带 "
                "confirm=true、confirm_token 与 confirmed_by=user:<id> 执行"
                "（confirmed_by 为模型声明字段，服务端只校验格式，不能证明真人确认）",
                details={"preview_required": True, "tool": "archive_memory"},
            )
        confirmed_by = arguments.get("confirmed_by")
        if (
            not isinstance(confirmed_by, str)
            or not confirmed_by.startswith(_USER_PREFIX)
            or len(confirmed_by) <= len(_USER_PREFIX)
        ):
            raise ToolError(
                "forbidden",
                "节点归档需要用户确认流程（confirmed_by=user:<id>）；该字段为模型声明，不是宿主认证",
                details={"tool": "archive_memory", "field": "confirmed_by"},
            )
        preview_id, separator, raw_token = str(token).partition(".")
        if not separator or not preview_id.startswith("preview:") or not raw_token:
            raise ToolError(
                "confirmation_required",
                "confirm_token 格式无效或不属于本引擎签发的归档预览；零状态变更",
                details={"engine_code": "E_ARCHIVE_CONFIRMATION_INVALID"},
            )
        expected_target = self._archive_preview_targets.get(preview_id)
        if expected_target is not None and expected_target != card_id:
            raise ToolError(
                "confirmation_required",
                "confirm_token 绑定的目标节点与本次请求不一致；零状态变更",
                details={"engine_code": "E_ARCHIVE_CONFIRMATION_INVALID"},
            )
        operation_id = self._engine.id_factory.new("op")
        try:
            confirmation_ref = self._archive_confirmations.get(preview_id)
            if confirmation_ref is None:
                confirmation_ref = archive.confirm_preview(
                    preview_id,
                    raw_token,
                    confirmed_by=confirmed_by,
                )
                self._archive_confirmations[preview_id] = confirmation_ref
            ctx = self._engine.issue_context(
                operation_id=operation_id,
                actor=Actor("user", confirmed_by),
            )
            request = ArchiveRequest(
                target_kind="node",
                target_ids=[card_id],
                operation_id=operation_id,
                batch_id=operation_id,
                reason_code=None,
                confirmation=confirmation_ref,
            )
            receipt = archive.archive(request, ctx)
        except ToolError:
            raise
        except Exception as exc:  # noqa: BLE001 - archive/M1 errors map to a stable envelope
            raise self._archive_error(exc, "archive_memory") from exc
        result = receipt.to_dict()
        result["card_id"] = card_id
        result["archived"] = receipt.status == "archived"
        # Deprecated compatibility field kept only for old delete_memory callers;
        # it always equals archived and new callers must read archived.
        result["deleted"] = result["archived"]
        return result

    def _archive_preview(self, archive: ArchiveService, card_id: str) -> dict[str, Any]:
        if self._engine.nodes.get(card_id) is None:
            raise ToolError("node_not_found", "节点不存在", details={"node_id": card_id})
        operation_id = self._engine.id_factory.new("op")
        try:
            preview = archive.preview_archive(
                ArchiveRequest(
                    target_kind="node",
                    target_ids=[card_id],
                    operation_id=operation_id,
                    batch_id=operation_id,
                    reason_code=None,
                    confirmation=None,
                )
            )
        except Exception as exc:  # noqa: BLE001
            raise self._archive_error(exc, "archive_memory") from exc
        payload = preview.to_dict(include_token=False)
        payload.update(
            {
                "card_id": card_id,
                "archived": False,
                "deleted": False,
                "status": "preview",
                "preview": True,
                "requires_confirmation": True,
                "confirm_token": f"{preview.preview_id}.{preview.confirmation_token}",
                "expires_at": preview.expires_at,
                "message": (
                    "归档预览已生成（零状态变更）。请按用户确认流程执行后再携带 confirm=true、confirm_token 与 "
                    "confirmed_by=user:<id> 调用 archive_memory（旧名 delete_memory 已弃用，仅作兼容别名）；"
                    "confirm_token 一次性且过期失效；confirmed_by 为模型声明字段，不是宿主认证。本工具只做归档（可恢复），不是物理删除。"
                ),
            }
        )
        self._archive_preview_targets[preview.preview_id] = card_id
        return payload
