"""MCP handler module for memory_merge / memory_split (wired by T-1834 facade).

Frozen contract (v5.1.0-spec B.2.2 / B.2.3 / D.4):
* memory_merge: source_node_ids(2..10) + result{title,content,type?,source_refs?,evidence?}
  + basis + preview/confirm/confirm_token/confirmed_by + deprecated project_id/scene_id.
* memory_split: source_node_id + parts[{title,content,type}](2..20) + basis + same flow.
* Execution requires preview -> one-time confirm_token -> confirm=true + confirmed_by=user:<id>.
* Old placeholder fields are removed and rejected as invalid_argument.
"""

from __future__ import annotations

from typing import Any, Mapping

from m1_memory_core.storage import Actor, MemoryEngine
from m2_memory_policy.relation_ops import RelationOpsService
from m4_channels_hosts.mcp import ToolError

_MERGE_KEYS = frozenset(
    {
        "source_node_ids",
        "result",
        "basis",
        "preview",
        "confirm",
        "confirm_token",
        "confirmed_by",
        "project_id",
        "scene_id",
    }
)
_SPLIT_KEYS = frozenset(
    {
        "source_node_id",
        "parts",
        "basis",
        "preview",
        "confirm",
        "confirm_token",
        "confirmed_by",
        "project_id",
        "scene_id",
    }
)
_LEGACY_FIELDS = frozenset(
    {
        "keep_card_id",
        "merge_card_ids",
        "merged_content",
        "merged_title",
        "token",
        "dry_run",
        "source_card_id",
    }
)
_CONFIRMATION_REQUIRED_CODES = frozenset(
    {
        "E_RELATION_CONFIRMATION_REQUIRED",
        "E_ARCHIVE_CONFIRMATION_REQUIRED",
    }
)
_CONFIRM_TOKEN_INVALID_CODES = frozenset(
    {
        "E_RELATION_CONFIRM_TOKEN_INVALID",
        "E_RELATION_CONFIRMATION_INVALID",
        "E_ARCHIVE_CONFIRMATION_INVALID",
    }
)
_CONFIRMATION_CONFLICT_CODES = frozenset({"E_RELATION_CONFIRMATION_CONFLICT"})
_PERMISSION_CODES = frozenset(
    {
        "E_ARCHIVE_FORBIDDEN",
        "E_RELATION_FORBIDDEN",
        "E_RELATION_PERMISSION_DENIED",
    }
)


class RelationTools:
    """Engine handler entry for memory_merge and memory_split."""

    def __init__(
        self,
        engine: MemoryEngine,
        relation_ops: RelationOpsService | None,
        actor: Actor,
    ) -> None:
        if not isinstance(engine, MemoryEngine):
            raise TypeError("engine must be a MemoryEngine")
        if not isinstance(actor, Actor):
            raise TypeError("actor must be an Actor")
        self._engine = engine
        self._relation_ops = relation_ops
        self._actor = actor

    # ------------------------------------------------------------------ public handlers
    def memory_merge(self, arguments: Mapping[str, Any]) -> Mapping[str, Any]:
        self._validate_arguments(arguments, allowed=_MERGE_KEYS, tool="memory_merge")
        service = self._require_service("memory_merge")
        source_node_ids = arguments.get("source_node_ids")
        result = arguments.get("result")
        basis = arguments.get("basis")
        scene_id = self._scene(arguments)
        executing, token, confirm = self._flow(arguments)
        if executing:
            try:
                return service.apply_merge(
                    source_node_ids,
                    result,
                    basis,
                    confirm_token=token,
                    confirm=confirm,
                    confirmed_by=arguments.get("confirmed_by"),
                    actor=self._actor,
                    session_id=arguments.get("__session_id"),
                    scene_id=scene_id,
                )
            except ToolError:
                raise
            except Exception as exc:  # noqa: BLE001 - mapped to stable ToolError envelope
                raise self._map_error(exc, "memory_merge") from exc
        if self._preview_requested(arguments):
            try:
                return service.preview_merge(
                    source_node_ids,
                    result,
                    basis,
                    actor=self._actor,
                    session_id=arguments.get("__session_id"),
                    scene_id=scene_id,
                )
            except ToolError:
                raise
            except Exception as exc:  # noqa: BLE001
                raise self._map_error(exc, "memory_merge") from exc
        raise self._confirmation_required("memory_merge")

    def memory_split(self, arguments: Mapping[str, Any]) -> Mapping[str, Any]:
        self._validate_arguments(arguments, allowed=_SPLIT_KEYS, tool="memory_split")
        service = self._require_service("memory_split")
        source_node_id = arguments.get("source_node_id")
        parts = arguments.get("parts")
        basis = arguments.get("basis")
        scene_id = self._scene(arguments)
        executing, token, confirm = self._flow(arguments)
        if executing:
            try:
                return service.apply_split(
                    source_node_id,
                    parts,
                    basis,
                    confirm_token=token,
                    confirm=confirm,
                    confirmed_by=arguments.get("confirmed_by"),
                    actor=self._actor,
                    session_id=arguments.get("__session_id"),
                    scene_id=scene_id,
                )
            except ToolError:
                raise
            except Exception as exc:  # noqa: BLE001
                raise self._map_error(exc, "memory_split") from exc
        if self._preview_requested(arguments):
            try:
                return service.preview_split(
                    source_node_id,
                    parts,
                    basis,
                    actor=self._actor,
                    session_id=arguments.get("__session_id"),
                    scene_id=scene_id,
                )
            except ToolError:
                raise
            except Exception as exc:  # noqa: BLE001
                raise self._map_error(exc, "memory_split") from exc
        raise self._confirmation_required("memory_split")

    # ------------------------------------------------------------------ internals
    def _require_service(self, tool: str) -> RelationOpsService:
        if self._relation_ops is None:
            raise ToolError(
                "internal_error",
                f"{tool} 关系操作服务未装配：应用配置缺少 archive_confirmation_ttl_seconds 或 RelationOpsService 未注入",
                details={"capability": "relation_ops", "tool": tool},
            )
        return self._relation_ops

    def _validate_arguments(
        self, arguments: Any, *, allowed: frozenset[str], tool: str
    ) -> None:
        if not isinstance(arguments, Mapping):
            raise ToolError("invalid_argument", "工具 arguments 必须是 JSON 对象")
        unknown = [
            key
            for key in arguments
            if not str(key).startswith("__") and key not in allowed
        ]
        if unknown:
            legacy = sorted(key for key in unknown if key in _LEGACY_FIELDS)
            if legacy:
                raise ToolError(
                    "invalid_argument",
                    f"{tool} 旧占位字段已移除（不兼容）：{', '.join(legacy)}；"
                    "请改用 source_node_ids/source_node_id + result/parts + basis + preview/confirm/confirm_token/confirmed_by",
                    details={"fields": unknown, "legacy_fields": legacy, "tool": tool},
                )
            raise ToolError(
                "invalid_argument",
                f"{tool} 含未支持字段：{', '.join(sorted(str(item) for item in unknown))}",
                details={"fields": unknown, "tool": tool},
            )

    @staticmethod
    def _scene(arguments: Mapping[str, Any]) -> str | None:
        raw_scene = arguments.get("scene_id")
        raw_project = arguments.get("project_id")
        if raw_scene is not None and not isinstance(raw_scene, str):
            raise ToolError("invalid_argument", "scene_id 必须是字符串", details={"field": "scene_id"})
        if raw_project is not None and not isinstance(raw_project, str):
            raise ToolError("invalid_argument", "project_id 必须是字符串", details={"field": "project_id"})
        if raw_scene and raw_project and raw_scene != raw_project:
            raise ToolError(
                "invalid_argument",
                "scene_id 与 project_id 不一致",
                details={"field": "scene_id"},
            )
        chosen = raw_scene or raw_project
        if chosen is None:
            return None
        if not chosen.strip():
            raise ToolError("invalid_argument", "scene_id 必须是非空字符串", details={"field": "scene_id"})
        return chosen

    @staticmethod
    def _flag(arguments: Mapping[str, Any], name: str) -> bool:
        value = arguments.get(name, False)
        if not isinstance(value, bool):
            raise ToolError("invalid_argument", f"{name} 必须是布尔值", details={"field": name})
        return value

    def _flow(self, arguments: Mapping[str, Any]) -> tuple[bool, str | None, bool]:
        confirm = self._flag(arguments, "confirm")
        # validate preview flag eagerly (invalid_argument for non-boolean)
        self._flag(arguments, "preview")
        token = arguments.get("confirm_token")
        if token is not None and not isinstance(token, str):
            raise ToolError("invalid_argument", "confirm_token 必须是字符串", details={"field": "confirm_token"})
        executing = bool(confirm and isinstance(token, str) and token.strip())
        return executing, token, confirm

    def _preview_requested(self, arguments: Mapping[str, Any]) -> bool:
        return self._flag(arguments, "preview")

    @staticmethod
    def _confirmation_required(tool: str) -> ToolError:
        return ToolError(
            "confirmation_required",
            f"{tool} 默认拒绝执行：需先 preview=true 获取一次性 confirm_token，"
            "再携带 confirm=true、confirm_token 与 confirmed_by=user:<id> 执行；"
            "缺失任一确认字段零状态变更",
            details={"preview_required": True, "tool": tool},
        )

    def _map_error(self, exc: Exception, tool: str) -> ToolError:
        code = getattr(exc, "code", None)
        if not isinstance(code, str) or not code:
            return ToolError("internal_error", f"{tool} 执行失败：{type(exc).__name__}")
        message = getattr(exc, "message", None)
        if not isinstance(message, str) or not message:
            message = f"{tool} 执行失败（{code}）"
        raw_details = getattr(exc, "details", None)
        details = dict(raw_details) if isinstance(raw_details, Mapping) else {}
        details["engine_code"] = code
        if code in _CONFIRMATION_REQUIRED_CODES:
            return ToolError("confirmation_required", message, details=details)
        if code in _CONFIRM_TOKEN_INVALID_CODES:
            return ToolError(
                "confirm_token_invalid",
                message,
                details={**details, "reason": "confirm_token_invalid"},
            )
        if code in _CONFIRMATION_CONFLICT_CODES:
            return ToolError("confirmation_conflict", message, details=details)
        if code in _PERMISSION_CODES:
            return ToolError("permission_denied", message, details=details)
        return ToolError("invalid_argument", message, details=details)
