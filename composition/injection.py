"""Composition wiring for the DSH injection service over retrieval + M1 storage ports."""

from __future__ import annotations

from dataclasses import dataclass

from m2_memory_policy.injection import (
    EngineInjectionStorageAdapter,
    InjectionService,
    RetrievalInjectionAdapter,
)

from .app import App
from .engine import CompositionEngineFacade


@dataclass(frozen=True)
class InjectionBundle:
    service: InjectionService
    retrieval: RetrievalInjectionAdapter
    storage: EngineInjectionStorageAdapter


def build_injection_service(
    app: App,
    facade: CompositionEngineFacade | None = None,
) -> InjectionBundle:
    """Wire the plugin injection pipeline to the same retrieval/write facade as MCP."""

    engine_facade = facade or CompositionEngineFacade(app)
    retrieval_adapter = RetrievalInjectionAdapter(engine_facade.retrieval, engine_facade.engine)
    storage_adapter = EngineInjectionStorageAdapter(engine_facade.engine)
    service = InjectionService(
        parameters=app.parameters,
        retrieval=retrieval_adapter,
        storage=storage_adapter,
    )
    return InjectionBundle(service=service, retrieval=retrieval_adapter, storage=storage_adapter)


__all__ = [
    "EngineInjectionStorageAdapter",
    "InjectionBundle",
    "RetrievalInjectionAdapter",
    "build_injection_service",
]
