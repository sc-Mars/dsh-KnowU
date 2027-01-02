"""Engine handler module for the explicit ``promote_concept`` tool (v5.1.2 M-F1).

To be wired by T-1869 (W1) into ``EngineFacade._handlers``; the tool schema and
generated contracts are owned by INT-1.  This module does not edit the facade,
registry, dispatcher, tool specs or generated files.

Model-facing arguments (enforced by the tool input schema with
``additionalProperties=false``) are only:

* ``name`` (required non-empty string) -- the concept name;
* ``referenced_node_ids`` (optional array of non-empty strings) -- explicit
  reference cards; omitted means auto discovery.

The scene is never a model field: the MCP layer resolves it from the trusted
host/session context and injects ``scene_id`` into the prepared arguments for
write-scene tools (the same convention as the other engine handlers).  The
handler refuses any other key (``caller``, ``host``, ``caller_context``,
``project_id``, ...), refuses a missing/blank scene without falling back to any
default scene, and never touches a store on validation failure.

Errors are mapped onto ``ToolError``: engine policy/validation failures
(``E_PARAM_INVALID_VALUE``, ``E_WRITE_REQUEST_INVALID``, other ``E_*`` codes)
become ``invalid_argument`` with the original ``details`` preserved and
``details["engine_code"]`` added; missing service or unexpected exceptions
become ``internal_error``.
"""

from __future__ import annotations

from typing import Any, Mapping

from m1_memory_core.storage import Actor

from ..mcp.errors import ToolError

TOOL_NAME = "promote_concept"
# Model-facing keys.  ``scene_id`` is NOT a model field: it is the trusted
# context-injected key filled by the MCP dispatcher after input validation, so
# it is accepted here only as the prepared context (never from the schema).
_MODEL_KEYS = frozenset({"name", "referenced_node_ids"})
_CONTEXT_KEYS = frozenset({"scene_id"})


class ConceptTools:
    """Engine-side handler for ``promote_concept`` (explicit, snapshot-based)."""

    def __init__(self, concept_promotion_service: Any, actor: Actor | None = None) -> None:
        self._promotion = concept_promotion_service
        self._actor = actor or Actor("agent", "agent:concept-tools")

    # ------------------------------------------------------------------ helpers
    def _require_service(self) -> Any:
        if self._promotion is None or not callable(
            getattr(self._promotion, "promote", None)
        ):
            raise ToolError(
                "internal_error",
                "概念升格服务尚未接入（concept_promotion service unavailable）",
                details={"capability": "concept_promotion", "tool": TOOL_NAME},
            )
        return self._promotion

    @staticmethod
    def _validate_keys(arguments: Mapping[str, Any]) -> None:
        unknown = [
            key
            for key in arguments
            if not str(key).startswith("__")
            and key not in _MODEL_KEYS
            and key not in _CONTEXT_KEYS
        ]
        if unknown:
            raise ToolError(
                "invalid_argument",
                f"{TOOL_NAME} 含未支持字段：{', '.join(sorted(str(item) for item in unknown))}；"
                "仅支持 name（必填）与 referenced_node_ids（可选）；"
                "scene 由 MCP/引擎上下文注入，caller/host 身份字段不接受",
                details={
                    "fields": sorted(str(item) for item in unknown),
                    "allowed": sorted(_MODEL_KEYS),
                    "tool": TOOL_NAME,
                },
            )

    @staticmethod
    def _scene(arguments: Mapping[str, Any]) -> str:
        raw = arguments.get("scene_id")
        if raw is None:
            raise ToolError(
                "invalid_argument",
                "缺少已解析的 scene_id（由 MCP/引擎上下文注入，无场景时不落默认场景）",
                details={"field": "scene_id", "reason": "scene_unresolved", "tool": TOOL_NAME},
            )
        if not isinstance(raw, str) or not raw.strip():
            raise ToolError(
                "invalid_argument",
                "scene_id 必须是非空字符串",
                details={"field": "scene_id", "tool": TOOL_NAME},
            )
        return raw

    @staticmethod
    def _map_error(exc: Exception) -> ToolError:
        if isinstance(exc, ToolError):
            return exc
        code = getattr(exc, "code", None)
        raw_details = getattr(exc, "details", None)
        details = dict(raw_details) if isinstance(raw_details, Mapping) else {}
        message = str(exc) or type(exc).__name__
        if not isinstance(code, str) or not code:
            return ToolError(
                "internal_error",
                f"{TOOL_NAME} 执行失败：{type(exc).__name__}",
                details={
                    "tool": TOOL_NAME,
                    "reason": message[:200],
                },
            )
        details["engine_code"] = code
        if code.startswith("E_"):
            return ToolError("invalid_argument", message, details=details)
        return ToolError("internal_error", message, details=details)

    # ------------------------------------------------------------------ promote_concept
    def promote_concept(self, arguments: Mapping[str, Any]) -> Mapping[str, Any]:
        service = self._require_service()
        if not isinstance(arguments, Mapping):
            raise ToolError(
                "invalid_argument",
                "工具 arguments 必须是 JSON 对象",
                details={"tool": TOOL_NAME},
            )
        args = dict(arguments)
        self._validate_keys(args)
        name = args.get("name")
        if not isinstance(name, str) or not name.strip():
            raise ToolError(
                "invalid_argument",
                f"{TOOL_NAME} 需要非空字符串 name",
                details={"field": "name", "tool": TOOL_NAME},
            )
        referenced_node_ids: list[str] | None = None
        if "referenced_node_ids" in args:
            raw_ids = args.get("referenced_node_ids")
            if isinstance(raw_ids, (str, bytes)) or not isinstance(
                raw_ids, (list, tuple)
            ):
                raise ToolError(
                    "invalid_argument",
                    "referenced_node_ids 必须是字符串数组",
                    details={"field": "referenced_node_ids", "tool": TOOL_NAME},
                )
            for item in raw_ids:
                if not isinstance(item, str) or not item.strip():
                    raise ToolError(
                        "invalid_argument",
                        "referenced_node_ids 只能包含非空字符串",
                        details={"field": "referenced_node_ids", "tool": TOOL_NAME},
                    )
            referenced_node_ids = list(raw_ids)
        scene_id = self._scene(args)
        try:
            result = service.promote(
                name,
                scene_id,
                referenced_node_ids=referenced_node_ids,
                actor=self._actor,
            )
        except Exception as exc:  # noqa: BLE001 - stable ToolError mapping
            raise self._map_error(exc) from exc
        if not isinstance(result, Mapping):
            raise ToolError(
                "internal_error",
                f"{TOOL_NAME} 服务返回了非对象结果",
                details={"tool": TOOL_NAME},
            )
        return dict(result)


def handler_names() -> tuple[str, ...]:
    """Names W1 may expose through engine/facade dispatch."""

    return (TOOL_NAME,)


__all__ = ["ConceptTools", "handler_names", "TOOL_NAME"]
