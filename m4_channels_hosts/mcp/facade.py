"""Engine facade port consumed by the MCP/HTTP adapters (no direct database access)."""

from __future__ import annotations

from typing import Any, Callable, Mapping, Protocol, runtime_checkable

from .errors import ToolError


@runtime_checkable
class MemoryEnginePort(Protocol):
    """Contract-facing engine facade.

    ``query``/``read``/``record_feedback`` correspond to the retrieval and
    feedback contracts; ``invoke`` carries every other MCP tool by its frozen
    tool name so the adapter never reaches into storage on its own.
    """

    def query(self, arguments: Mapping[str, Any]) -> Mapping[str, Any]: ...

    def read(self, arguments: Mapping[str, Any]) -> Mapping[str, Any]: ...

    def record_feedback(self, event: Mapping[str, Any]) -> Mapping[str, Any]: ...

    def invoke(self, tool_name: str, arguments: Mapping[str, Any]) -> Mapping[str, Any]: ...

    def ensure_scene(self, workspace_path: str) -> Mapping[str, Any]: ...


Handler = Callable[[Mapping[str, Any]], Mapping[str, Any]]


class CallbackFacade:
    """Explicit callback adapter; a missing capability fails visibly, never fakes success."""

    def __init__(
        self,
        *,
        query: Handler | None = None,
        read: Handler | None = None,
        record_feedback: Handler | None = None,
        ensure_scene: Handler | None = None,
        handlers: Mapping[str, Handler] | None = None,
    ) -> None:
        self._query = query
        self._read = read
        self._record_feedback = record_feedback
        self._ensure_scene = ensure_scene
        self._handlers = dict(handlers or {})

    def _require(self, callback: Handler | None, capability: str) -> Mapping[str, Any]:
        if callback is None:
            raise ToolError(
                "internal_error",
                f"引擎门面能力尚未接入：{capability}；请完成运行时装配后重试",
                details={"capability": capability},
            )
        return callback

    def query(self, arguments: Mapping[str, Any]) -> Mapping[str, Any]:
        callback = self._require(self._query, "query")
        return callback(arguments)

    def read(self, arguments: Mapping[str, Any]) -> Mapping[str, Any]:
        callback = self._require(self._read, "read")
        return callback(arguments)

    def record_feedback(self, event: Mapping[str, Any]) -> Mapping[str, Any]:
        callback = self._require(self._record_feedback, "record_feedback")
        return callback(event)

    def ensure_scene(self, workspace_path: str) -> Mapping[str, Any]:
        callback = self._require(self._ensure_scene, "ensure_scene")
        return callback({"workspace_path": workspace_path})

    def invoke(self, tool_name: str, arguments: Mapping[str, Any]) -> Mapping[str, Any]:
        callback = self._handlers.get(tool_name)
        if callback is None:
            raise ToolError(
                "internal_error",
                f"引擎门面能力尚未接入：{tool_name}；请完成运行时装配后重试",
                details={"capability": tool_name},
            )
        return callback(arguments)
