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
from .candidate_tools import CandidateTools
from .concept_tools import ConceptTools
from .feedback_tools import FeedbackTools, HistoryBackfillTools
from .forgetting_tools import ForgettingTools
from .governance_tools import GovernanceTools
from .log_tools import LogSearchTools, ProvenanceTools
from .memory_tools import MemoryTools
from .relation_tools import RelationTools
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
    "tier",
    "tier_direction",
    "exposed_ids",
    "attribution_paths",
    "supersede_confirmed",
)
_UNSUPPORTED_HINT = (
    "已接线核心链路（query_memory/read_memory/memory_feedback/save_memory/update_memory/"
    "archive_memory/restore_memory/list_scenes/list_memory/memory_status/"
    "settings_list/settings_get/settings_history/settings_set/settings_confirm/settings_reset）；"
    "该占位工具所依赖的领域服务（labels/export/import/consolidate/relation/scene 管理等）尚未接入"
)

ToolHandler = Callable[[Mapping[str, Any]], Mapping[str, Any]]


class _StructuralMaintenanceAdapter:
    """Thin maintenance-op adapter over T-1826 StructuralEdgeService (wiring only)."""

    def __init__(self, service: Any) -> None:
        self._service = service

    @staticmethod
    def _params(arguments: Mapping[str, Any]) -> Mapping[str, Any]:
        params = arguments.get("params")
        return params if isinstance(params, Mapping) else {}

    def preview(self, arguments: Mapping[str, Any]) -> dict[str, Any]:
        params = self._params(arguments)
        return dict(
            self._service.preview_create(
                params.get("src_id"),
                params.get("dst_id"),
                params.get("evidence"),
                actor_id=arguments.get("confirmed_by") or params.get("actor_id"),
                reason=params.get("reason"),
            )
        )

    def apply(self, arguments: Mapping[str, Any]) -> dict[str, Any]:
        return dict(
            self._service.apply_create(
                arguments.get("confirm_token"),
                confirm=arguments.get("confirm") is True,
                confirmed_by=arguments.get("confirmed_by"),
            )
        )

    def rollback(self, arguments: Mapping[str, Any]) -> dict[str, Any]:
        raise AttributeError("structural maintenance has no batch rollback handler")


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
        relation_ops: Any | None = None,
        candidate_service: Any | None = None,
        consolidation_service: Any | None = None,
        forgetting_service: Any | None = None,
        duplicate_review: Any | None = None,
        history_backfill: Any | None = None,
        structural_edges: Any | None = None,
        log_search_service: Any | None = None,
        concept_promotion: Any | None = None,
        provenance_service: Any | None = None,
        anchor_policy: Any | None = None,
        hierarchy_summary: Any | None = None,
        hierarchy_migration: Any | None = None,
        title_patrol: Any | None = None,
        post_write_hook: Any | None = None,
        op_handlers: Mapping[str, Any] | None = None,
    ) -> None:
        self._engine = engine
        self._retrieval = retrieval
        self._write = write_service
        self._actor = actor
        self._forgetting_service = forgetting_service
        self._consolidation_service = consolidation_service
        self._anchor_policy = anchor_policy
        self._hierarchy_migration = hierarchy_migration
        self._title_patrol = title_patrol
        self._forgetting_tools = ForgettingTools(forgetting_service, actor)
        self._feedback_tools = FeedbackTools(engine, write_service, actor)
        self._log_tools = LogSearchTools(log_search_service)
        self._concept_tools = ConceptTools(concept_promotion, actor)
        self._provenance_tools = ProvenanceTools(provenance_service)
        self._retrieval_view = RetrievalView(
            engine,
            retrieval,
            forgetting_service=forgetting_service,
            hierarchy_service=hierarchy_summary,
            provenance_tools=self._provenance_tools,
        )
        memory_tools = MemoryTools(
            engine,
            write_service,
            actor,
            data_root,
            parameters,
            model_controls,
            candidate_service=candidate_service,
            post_write_hook=post_write_hook,
        )
        archive_tools = ArchiveTools(engine, archive, actor)
        relation_tools = RelationTools(engine, relation_ops, actor)
        candidate_tools = CandidateTools(
            candidate_service, consolidation_service, actor
        )
        history_tools: Any | None = None
        if history_backfill is not None:
            if isinstance(history_backfill, HistoryBackfillTools):
                history_tools = history_backfill
            else:
                history_tools = HistoryBackfillTools(history_backfill)
        combined_handlers: dict[str, Any] = dict(op_handlers or {})
        if structural_edges is not None:
            combined_handlers.setdefault(
                "structural", _StructuralMaintenanceAdapter(structural_edges)
            )
        governance_tools = GovernanceTools(
            engine,
            parameters,
            actor,
            duplicate_review=duplicate_review,
            relation_ops=relation_ops,
            history_backfill=history_tools,
            op_handlers=combined_handlers,
            data_root=data_root,
        )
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
            "memory_merge": relation_tools.memory_merge,
            "memory_split": relation_tools.memory_split,
            "memory_duplicate_check": governance_tools.memory_duplicate_check,
            "maintenance_preview": governance_tools.maintenance_preview,
            "maintenance_apply": governance_tools.maintenance_apply,
            "maintenance_rollback": governance_tools.maintenance_rollback,
            "label_pending": candidate_tools.label_pending,
            "label_submit": candidate_tools.label_submit,
            "label_confirm": candidate_tools.label_confirm,
            "consolidate": candidate_tools.consolidate,
            "log_search": self._log_tools.log_search,
            "promote_concept": self._concept_tools.promote_concept,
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

    @property
    def forgetting_tools(self) -> Any:
        return self._forgetting_tools

    @property
    def hierarchy_migration(self) -> Any:
        return self._hierarchy_migration

    @property
    def title_patrol(self) -> Any:
        return self._title_patrol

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
        ensure_scene_anchor = getattr(self._anchor_policy, "ensure_scene_anchor", None)
        if callable(ensure_scene_anchor):
            anchored = ensure_scene_anchor(canonical, actor=self._actor)
            anchored_scene_id = (
                anchored.get("scene_id") if isinstance(anchored, Mapping) else None
            )
            if isinstance(anchored_scene_id, str) and anchored_scene_id:
                anchored_scene = self._engine.scenes.get(anchored_scene_id)
                if anchored_scene is not None:
                    return {
                        "scene_id": anchored_scene.scene_id,
                        "workspace_path": anchored_scene.workspace_path,
                        "canonical_path": anchored_scene.workspace_path,
                        "scene_anchor_id": anchored_scene.scene_anchor_id,
                    }
            # Policy present but no scene resolved (e.g. temporary/test path
            # skipped): never bypass it through the legacy bind path.
            return dict(anchored) if isinstance(anchored, Mapping) else {}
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
        session_id = arguments.get("__session_id")
        scene_id = arguments.get("scene_id") or arguments.get("project_id")
        if self._anchor_policy is not None:
            if (
                isinstance(session_id, str)
                and session_id.strip()
                and isinstance(scene_id, str)
                and scene_id.strip()
            ):
                self._anchor_policy.safe_ensure_session_anchor(
                    session_id, scene_id=scene_id, actor=self._actor
                )
            self._anchor_policy.safe_ensure_host_anchors(
                arguments.get("__anchor_host_kind"),
                arguments.get("__anchor_host_instance"),
                scene_id=scene_id if isinstance(scene_id, str) and scene_id.strip() else None,
                actor=self._actor,
            )
        return self._retrieval_view.query(arguments)

    def read(self, arguments: Mapping[str, Any]) -> Mapping[str, Any]:
        return self._retrieval_view.read(arguments)

    def record_feedback(self, event: Mapping[str, Any]) -> Mapping[str, Any]:
        """Apply an already-attributed feedback event through the write policy."""

        result = self._feedback_tools.record_feedback(event)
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

    def drill_log(self, arguments: Mapping[str, Any]) -> Mapping[str, Any]:
        """Internal full-tier original-fragment drill (readback + optional 5754 P link)."""

        return self._log_tools.drill(arguments)

    def _require_log_search(self) -> Any:
        service = getattr(self._log_tools, "service", None)
        if service is None:
            raise ToolError(
                "internal_error",
                "日志检索服务尚未接入（log_search service unavailable）",
                details={"capability": "log_search"},
            )
        return service

    def log_layer_status_view(
        self, candidate_parameters_fingerprint: str | None = None
    ) -> Mapping[str, Any]:
        """Internal log-layer status view delegated to L-A LogSearchService.status."""

        service = self._require_log_search()
        return dict(
            service.status(
                candidate_parameters_fingerprint=candidate_parameters_fingerprint
            )
        )

    def sync_log_turns(
        self,
        *,
        host: str,
        generation: int,
        session: str,
        cwd: str,
        turns: Any,
    ) -> Mapping[str, Any]:
        """Internal log-layer sync delegated to L-A LogSearchService.sync_turns."""

        service = self._require_log_search()
        return dict(
            service.sync_turns(
                session=session,
                cwd=cwd,
                turns=turns,
                generation=generation,
                host=host,
            )
        )

    def purge_log_session(self, *, host: str, session: str) -> Mapping[str, Any]:
        """Internal log-layer purge delegated to L-A LogSearchService.purge_session."""

        service = self._require_log_search()
        return dict(service.purge_session(session=session, host=host))

    def index_log_pointers(self, arguments: Mapping[str, Any]) -> Mapping[str, Any]:
        """Host-side hook: index verified stable pointers when capture.log_layer is on."""

        service = getattr(self._log_tools, "service", None)
        if service is None:
            raise ToolError(
                "internal_error",
                "日志检索服务尚未接入（log_search service unavailable）",
                details={"capability": "log_search"},
            )
        pointers = arguments.get("pointers")
        if not isinstance(pointers, (list, tuple)):
            raise ToolError(
                "invalid_argument",
                "index_log_pointers 需要 pointers 数组",
                details={"field": "pointers"},
            )
        try:
            return dict(
                service.index_pointers(
                    list(pointers),
                    scene_id=arguments.get("scene_id"),
                    ts=arguments.get("ts"),
                )
            )
        except Exception as exc:  # noqa: BLE001 - stable envelope mapping
            code = getattr(exc, "code", None) or "internal_error"
            message = getattr(exc, "message", None) or str(exc) or type(exc).__name__
            details = dict(getattr(exc, "details", None) or {})
            return {"ok": False, "error": {"code": code, "message": message, "details": details}}

    def on_exit(self) -> Mapping[str, Any]:
        """Shutdown hook: persist/drain consolidation jobs (configured on_exit)."""

        hooks: list[Mapping[str, Any]] = []
        consolidation = self._consolidation_service
        if consolidation is not None and callable(getattr(consolidation, "on_exit", None)):
            try:
                hooks.append(dict(consolidation.on_exit()))
            except Exception as exc:  # noqa: BLE001 - shutdown must not fail hard
                hooks.append({"ok": False, "error": type(exc).__name__})
        return {"ok": True, "hooks": hooks}

    def invoke(self, tool_name: str, arguments: Mapping[str, Any]) -> Mapping[str, Any]:
        handler = self._handlers.get(tool_name)
        if handler is None:
            raise ToolError(
                "internal_error",
                f"引擎门面能力尚未接入：{tool_name}；{_UNSUPPORTED_HINT}",
                details={"capability": tool_name},
            )
        return handler(arguments)
