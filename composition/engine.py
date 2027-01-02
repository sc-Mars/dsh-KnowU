"""Engine wiring: construct M1/M2/M3 services and inject the M4 engine facade.

No tool handlers, policy rules or response shaping live here. This module only
builds the domain services from external configuration/parameters and hands
them to ``m4_channels_hosts.engine.EngineFacade``.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Mapping

from m1_memory_core.retrieval import (
    FailClosedHostOriginalReader,
    LogSearchService,
    RelatedExpansionAdapter,
    RetrievalService,
    SeedCollector,
)
from m1_memory_core.storage import Actor, MemoryEngine
from m2_memory_policy.candidates import CandidateService
from m2_memory_policy.concepts import ConceptPromotionService
from m2_memory_policy.consolidation import ConsolidationService
from m2_memory_policy.duplicates import DuplicateReviewService, TitlePatrolService
from m2_memory_policy.feedback import (
    HistoryBackfillService,
    apply_p_links,
    apply_strongest_path_p_links,
)
from m2_memory_policy.forgetting import ForgettingService
from m2_memory_policy.parameters import ParameterStore
from m2_memory_policy.relation_ops import RelationOpsService
from m2_memory_policy.retrieval import (
    AnchorPolicyService,
    StructuralEdgeService,
    load_retrieval_settings,
    register_anchor_policy_hooks,
)
from m2_memory_policy.terms import TermWritebackPort
from m2_memory_policy.write import WriteFeedbackPort, WritePolicyService
from m3_data_governance.archive import ArchiveService
from m3_data_governance.hierarchy import HierarchySummaryService, LegacyHierarchyMigration
from m3_data_governance.provenance import ProvenanceService
from m4_channels_hosts.engine import (
    EngineFacade,
    PLinkPortAdapter,
    SettingsService,
    build_original_chain_link_port,
)
from m5_platform.model import ModelManagerEmbeddingPort

from .app import App

_BANK_ID = "main"
_ACTOR = Actor("agent", "mcp:knowu")


def migrate_legacy_anchor_overflow(settings_service: SettingsService) -> dict[str, Any]:
    """Delegate legacy anchor overflow migration to the public SettingsService API."""

    return settings_service.migrate_legacy_anchor_overflow()


class _StrongestPathLinkPort:
    """Adapter: retrieval strongest paths -> T-1829 source-5 P links."""

    def __init__(self, write_service: Any, actor: Actor, apply_fn: Any) -> None:
        self._write = write_service
        self._actor = actor
        self._apply = apply_fn

    def apply_strongest_paths(
        self,
        *,
        query_id: str,
        paths: Any,
        query_term_node_ids: Any,
        result_node_ids: Any = None,
    ) -> Mapping[str, Any]:
        return self._apply(
            self._write,
            query_id,
            paths=paths,
            query_term_node_ids=query_term_node_ids,
            result_node_ids=result_node_ids,
            actor=self._actor,
        )


def _wire_engine_services(
    app: App,
    *,
    bank_id: str,
    embedder: Any | None,
    host_reader: Any | None,
    write_actor: Actor | None,
    model_controls: Any | None = None,
) -> dict[str, Any]:
    """Construct the engine facade dependencies from external config + M2 parameters."""

    engine: MemoryEngine = app.open_bank(bank_id)
    parameters: ParameterStore = app.parameters
    actor = write_actor or _ACTOR
    ttl = app.config.archive_confirmation_ttl_seconds
    relation_ops: RelationOpsService | None = None
    if ttl is not None:
        relation_ops = RelationOpsService(
            engine, ttl_seconds=float(ttl), parameters=parameters
        )
    write = WritePolicyService(engine, parameters, relation_ops=relation_ops)
    concept_promotion = ConceptPromotionService(engine, parameters, write_service=write)
    settings_service = SettingsService(
        parameters,
        audit_path=Path(app.config.data_root) / "connect" / "settings-audit.jsonl",
    )
    try:
        migrate_legacy_anchor_overflow(settings_service)
    except Exception:  # noqa: BLE001 - legacy migration must not block startup
        pass
    try:
        archive: ArchiveService | None = app.open_archive(bank_id)
    except RuntimeError:
        # archive_confirmation_ttl_seconds is an optional external config;
        # archive tools fail truthfully when it is not configured.
        archive = None
    effective_host_reader = (
        host_reader if host_reader is not None else FailClosedHostOriginalReader()
    )
    retrieval_settings = load_retrieval_settings(parameters)
    terms_port = TermWritebackPort(write, actor, parameter_source=parameters)
    link_port = build_original_chain_link_port(
        engine,
        terms_port=terms_port,
        write_service=write,
        apply_p_links_fn=apply_p_links,
        actor=actor,
    )
    p_link_adapter = PLinkPortAdapter(write, actor, apply_p_links_fn=apply_p_links)
    retrieval = RetrievalService(
        engine,
        retrieval_settings,
        embedder=embedder,
        host_reader=effective_host_reader,
        feedback_port=WriteFeedbackPort(write, actor),
        link_port=link_port,
        related_port=RelatedExpansionAdapter(engine, parameters),
        terms_port=terms_port,
        seed_port=SeedCollector(engine, retrieval_settings, embedder=embedder),
        p_link_port=_StrongestPathLinkPort(write, actor, apply_strongest_path_p_links),
    )
    anchor_policy = register_anchor_policy_hooks(
        engine,
        AnchorPolicyService(engine, parameters=parameters),
        parameters=parameters,
    )
    try:
        anchor_policy.reconcile_anchor_bindings()
    except Exception:  # noqa: BLE001 - startup binding repair must not block startup
        pass
    structural_edges = StructuralEdgeService(
        engine,
        parameters=parameters,
        ttl_seconds=float(ttl) if ttl is not None else 600.0,
    )
    duplicate_review = DuplicateReviewService(
        engine,
        parameters,
        relation_ops=relation_ops,
        data_root=app.config.data_root,
        ttl_seconds=float(ttl) if ttl is not None else 900.0,
    )
    title_patrol = TitlePatrolService(
        engine,
        parameters,
        data_root=app.config.data_root,
        duplicate_review=duplicate_review,
    )
    candidate_service = CandidateService(engine, parameters, write_service=write)
    consolidation = ConsolidationService(engine, parameters, write_service=write)
    forgetting = ForgettingService(engine, parameters)
    history_backfill = HistoryBackfillService(engine, parameters)
    log_search = LogSearchService(
        engine,
        retrieval_settings,
        retrieval,
        host_reader=effective_host_reader,
        embedder=embedder,
        parameter_source=parameters,
        terms_port=terms_port,
        p_link_port=p_link_adapter,
        actor=actor,
    )
    provenance = ProvenanceService(
        engine,
        effective_host_reader,
        timeout_ms=retrieval_settings.host_timeout_ms,
    )
    hierarchy_summary = HierarchySummaryService(engine, parameters=parameters)
    hierarchy_migration = LegacyHierarchyMigration(engine, parameters=parameters)

    def _post_write_hook(
        arguments: Mapping[str, Any], request: Mapping[str, Any], receipt: Mapping[str, Any]
    ) -> None:
        """v5.1 write-after hook: enqueue the saved statement for downstream consolidation."""

        session_id = arguments.get("__session_id")
        if not isinstance(session_id, str) or not session_id.strip():
            return
        scene_id = request.get("scene_id")
        if not isinstance(scene_id, str) or not scene_id.strip():
            return
        body = str(request.get("body") or "")
        title = str(receipt.get("title") or request.get("title") or "")
        text = (title + "\n" + body).strip()
        if not text:
            return
        consolidation.enqueue(
            turns=[{"turn_id": 0, "text": text}],
            session_id=session_id.strip(),
            scene_id=scene_id,
            session_end=False,
            actor=actor,
        )

    return {
        "engine": engine,
        "retrieval": retrieval,
        "write_service": write,
        "concept_promotion": concept_promotion,
        "settings_service": settings_service,
        "archive": archive,
        "actor": actor,
        "data_root": app.config.data_root,
        "parameters": parameters,
        "model_controls": model_controls,
        "relation_ops": relation_ops,
        "candidate_service": candidate_service,
        "consolidation_service": consolidation,
        "forgetting_service": forgetting,
        "duplicate_review": duplicate_review,
        "history_backfill": history_backfill,
        "structural_edges": structural_edges,
        "log_search_service": log_search,
        "provenance_service": provenance,
        "anchor_policy": anchor_policy,
        "hierarchy_summary": hierarchy_summary,
        "hierarchy_migration": hierarchy_migration,
        "title_patrol": title_patrol,
        "post_write_hook": _post_write_hook,
    }


def build_engine_facade(
    app: App,
    *,
    bank_id: str = _BANK_ID,
    embedder: Any | None = None,
    host_reader: Any | None = None,
    write_actor: Actor | None = None,
    model_controls: Any | None = None,
) -> EngineFacade:
    """Build the M4 engine facade over freshly wired M1/M2/M3 services."""

    return EngineFacade(
        **_wire_engine_services(
            app,
            bank_id=bank_id,
            embedder=embedder,
            host_reader=host_reader,
            write_actor=write_actor,
            model_controls=model_controls,
        )
    )


class CompositionEngineFacade(EngineFacade):
    """Compatibility entry: composition-level wiring over the M4 engine facade.

    The class carries no tool logic; it only expands ``App`` into the explicit
    dependencies required by ``EngineFacade``.
    """

    def __init__(
        self,
        app: App,
        *,
        bank_id: str = _BANK_ID,
        embedder: Any | None = None,
        host_reader: Any | None = None,
        write_actor: Actor | None = None,
        model_controls: Any | None = None,
    ) -> None:
        super().__init__(
            **_wire_engine_services(
                app,
                bank_id=bank_id,
                embedder=embedder,
                host_reader=host_reader,
                write_actor=write_actor,
                model_controls=model_controls,
            )
        )


__all__ = [
    "CompositionEngineFacade",
    "FailClosedHostOriginalReader",
    "ModelManagerEmbeddingPort",
    "build_engine_facade",
]
