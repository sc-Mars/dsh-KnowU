"""Injected retrieval/storage ports consumed by InjectionService."""

from __future__ import annotations

from typing import Any, Iterable, Protocol


class InjectionRetrievalPort(Protocol):
    """Adapter over retrieval; returns candidate rows for one seed."""

    def retrieve_candidates(self, *, scene_id: str, query: str) -> Iterable[Any]: ...


class InjectionStoragePort(Protocol):
    """Read-only M1-facing port for identity binding and active node ids."""

    def scene_bind_key(self, scene_id: str) -> str | None: ...

    def active_node_ids(self) -> Iterable[str]: ...
