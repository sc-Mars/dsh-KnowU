"""Engine wiring: construct M1/M2/M3 services and inject the M4 engine facade.

No tool handlers, policy rules or response shaping live here. This module only
builds the domain services from external configuration/parameters and hands
them to ``m4_channels_hosts.engine.EngineFacade``.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from m1_memory_core.retrieval import FailClosedHostOriginalReader, RetrievalService
from m1_memory_core.storage import Actor, MemoryEngine
from m2_memory_policy.parameters import ParameterStore
from m2_memory_policy.retrieval import load_retrieval_settings
from m2_memory_policy.write import FullTierLinkPort, WriteFeedbackPort, WritePolicyService
from m3_data_governance.archive import ArchiveService
from m4_channels_hosts.engine import EngineFacade, SettingsService
from m5_platform.model import ModelManagerEmbeddingPort

from .app import App

_BANK_ID = "main"
_ACTOR = Actor("agent", "mcp:knowu")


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
    write = WritePolicyService(engine, parameters)
    settings_service = SettingsService(
        parameters,
        audit_path=Path(app.config.data_root) / "connect" / "settings-audit.jsonl",
    )
    try:
        archive: ArchiveService | None = app.open_archive(bank_id)
    except RuntimeError:
        # archive_confirmation_ttl_seconds is an optional external config;
        # archive tools fail truthfully when it is not configured.
        archive = None
    retrieval = RetrievalService(
        engine,
        load_retrieval_settings(parameters),
        embedder=embedder,
        host_reader=host_reader if host_reader is not None else FailClosedHostOriginalReader(),
        feedback_port=WriteFeedbackPort(write, actor),
        link_port=FullTierLinkPort(write, actor),
    )
    return {
        "engine": engine,
        "retrieval": retrieval,
        "write_service": write,
        "settings_service": settings_service,
        "archive": archive,
        "actor": actor,
        "data_root": app.config.data_root,
        "parameters": parameters,
        "model_controls": model_controls,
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
