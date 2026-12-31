"""Engine facade implementing the frozen MCP/HTTP tool contract over explicit domain services."""

from __future__ import annotations

from pathlib import Path
from typing import Any, Callable, Mapping

from common.diagnostics import KnowUError
from m1_memory_core.retrieval import FeedbackEvent, RetrievalService
from m1_memory_core.storage import Actor, MemoryEngine
from m2_memory_policy.parameters import ParameterStore
from m2_memory_policy.write import WritePolicyService
from m3_data_governance.archive import ArchiveService
from m4_channels_hosts.mcp import ToolError

from .archive_tools import ArchiveTools
from .memory_tools import MemoryTools
from .retrieval_view import RetrievalView
from .settings_channel import SettingsService

_FEEDBACK_EVENT_KEYS = (
    "feedback_event_id",
    "scene_id",
    "query_id",
    "rcpt",
    "used",
    "unused",
    "rejected",
    "effect",
    "evidence",
    "reason",
    "confidence",
    "idempotency_key",
)
_UNSUPPORTED_HINT = (
    "已接线核心链路（query_memory/read_memory/memory_feedback/save_memory/update_memory/"
    "archive_memory/restore_memory/list_scenes/list_memory/memory_status/"
    "settings_list/settings_get/settings_history/settings_set/settings_confirm/settings_reset）；"
    "该占位工具所依赖的领域服务（labels/export/import/consolidate/relation/scene 管理等）尚未接入"
)

ToolHandler = Callable[[Mapping[str, Any]], Mapping[str, Any]]


class EngineFacade:
    """Engine facade implementation consumed by the MCP/HTTP adapters.

    Dependencies are constructed by the composition root and injected; this
    class only owns the frozen tool handlers and their response shaping.
    """

    def __init__(
        self,
        *,
        engine: MemoryEngine,
        retrieval: RetrievalService,
        write_service: WritePolicyService,
        settings_service: SettingsService,
        archive: ArchiveService | None,
        actor: Actor,
        data_root: str | Path,
        parameters: ParameterStore,
        model_controls: Any | None = None,
    ) -> None:
        self._engine = engine
        self._retrieval = retrieval
        self._write = write_service
        self._actor = actor
        self._retrieval_view = RetrievalView(engine, retrieval)
        memory_tools = MemoryTools(
            engine, write_service, actor, data_root, parameters, model_controls
        )
        archive_tools = ArchiveTools(engine, archive, actor)
        self._handlers: dict[str, ToolHandler] = {
            "list_scenes": memory_tools.list_scenes,
            "create_scene": memory_tools.create_scene,
            "settings_list": settings_service.list,
            "settings_get": settings_service.get,
            "settings_history": settings_service.history,
            "settings_set": settings_service.set,
            "settings_confirm": settings_service.confirm,
            "settings_reset": settings_service.reset,
            "list_memory": memory_tools.list_memory,
            "memory_status": memory_tools.memory_status,
            "save_memory": memory_tools.save_memory,
            "update_memory": memory_tools.update_memory,
            "restore_memory": archive_tools.restore_memory,
            "archive_memory": archive_tools.archive_memory,
        }

    @property
    def engine(self) -> MemoryEngine:
        return self._engine

    @property
    def retrieval(self) -> RetrievalService:
        return self._retrieval

    @property
    def write_service(self) -> WritePolicyService:
        return self._write

    @property
    def actor(self) -> Actor:
        return self._actor

    @property
    def handled_tools(self) -> tuple[str, ...]:
        """Frozen tool names handled by this facade (explicit, no reflective lookup)."""

        return tuple(self._handlers)

    # ------------------------------------------------------------------ workspace/scene binding
    def ensure_scene(self, workspace_path: str) -> Mapping[str, Any]:
        """Create or reuse the scene bound to one canonical workspace path."""

        canonical = str(workspace_path)
        existing = self._engine.scenes.get_by_workspace_path(canonical)
        if existing is None:
            # Legacy rows may still carry a symlink/junction spelling from before
            # canonical-path binding; reuse them when they resolve to the same
            # real directory instead of creating a duplicate scene row.
            try:
                from m4_channels_hosts.mcp.scenes import (  # local import avoids an import cycle
                    ScenePathError,
                    canonicalize_workspace_path,
                )
            except Exception:  # noqa: BLE001 - alias lookup is best effort
                canonicalize_workspace_path = None  # type: ignore[assignment]
                ScenePathError = Exception  # type: ignore[assignment,misc]
            if canonicalize_workspace_path is not None:
                for candidate in self._engine.scenes.list():
                    try:
                        if canonicalize_workspace_path(candidate.workspace_path) == canonical:
                            return {
                                "scene_id": candidate.scene_id,
                                "workspace_path": candidate.workspace_path,
                                "canonical_path": canonical,
                                "scene_anchor_id": candidate.scene_anchor_id,
                            }
                    except (ScenePathError, OSError, ValueError):
                        continue
        ctx = self._engine.issue_context(
            operation_id=self._engine.id_factory.new("op"),
            actor=self._actor,
        )
        scene = self._engine.scenes.bind_workspace(str(workspace_path), ctx)
        return {
            "scene_id": scene.scene_id,
            "workspace_path": scene.workspace_path,
            "canonical_path": scene.workspace_path,
            "scene_anchor_id": scene.scene_anchor_id,
        }

    def bind_workspace(self, workspace_path: str) -> str:
        """Bind (or reuse) the workspace scene through M1's scene registry."""
        return str(self.ensure_scene(workspace_path)["scene_id"])

    # ------------------------------------------------------------------ MemoryEnginePort
    def query(self, arguments: Mapping[str, Any]) -> Mapping[str, Any]:
        return self._retrieval_view.query(arguments)

    def read(self, arguments: Mapping[str, Any]) -> Mapping[str, Any]:
        return self._retrieval_view.read(arguments)

    def record_feedback(self, event: Mapping[str, Any]) -> Mapping[str, Any]:
        """Apply an already-attributed feedback event through the write policy."""

        payload = {key: event.get(key) for key in _FEEDBACK_EVENT_KEYS}
        result = self._write.apply_feedback(payload, actor=self._actor)
        if not isinstance(result, Mapping):
            raise KnowUError("feedback_failed", "写入策略返回了非对象反馈结果")
        output = dict(result)
        output.setdefault("ok", True)
        output.setdefault(
            "recorded",
            {
                "used": len(event.get("used") or []),
                "partial": 0,
                "unused": len(event.get("unused") or []),
                "rejected": len(event.get("rejected") or []),
            },
        )
        output.setdefault("skipped", [])
        output.setdefault("observe_only", False)
        output.setdefault("duplicate", 0)
        return output

    def invoke(self, tool_name: str, arguments: Mapping[str, Any]) -> Mapping[str, Any]:
        handler = self._handlers.get(tool_name)
        if handler is None:
            raise ToolError(
                "internal_error",
                f"引擎门面能力尚未接入：{tool_name}；{_UNSUPPORTED_HINT}",
                details={"capability": tool_name},
            )
        return handler(arguments)
