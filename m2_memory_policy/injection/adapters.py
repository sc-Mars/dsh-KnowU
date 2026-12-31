"""Injection port adapters over the M1 retrieval service and storage engine."""

from __future__ import annotations

from typing import Any, Iterable

from m1_memory_core.retrieval import RetrievalService
from m1_memory_core.storage import MemoryEngine

from .provenance import candidate_from_node


class RetrievalInjectionAdapter:
    """InjectionRetrievalPort over the retrieval service (seed -> candidates)."""

    def __init__(self, retrieval: RetrievalService, engine: MemoryEngine) -> None:
        self._retrieval = retrieval
        self._engine = engine

    def retrieve_candidates(self, *, scene_id: str, query: str) -> Iterable[Any]:
        if not isinstance(query, str) or not query.strip():
            return []
        try:
            envelope = self._retrieval.query(scene_id, query)
        except Exception as exc:  # noqa: BLE001 - unknown scene/blank query is a quiet no-hit
            code = getattr(exc, "code", None)
            if code in ("scene_not_found", "invalid_query", "invalid_argument"):
                return []
            raise
        candidates: list[Any] = []
        for match in envelope.get("matches") or []:
            if not isinstance(match, dict):
                continue
            node_id = match.get("node_id")
            node = self._engine.nodes.get(node_id) if isinstance(node_id, str) else None
            if node is None:
                continue
            candidates.append(candidate_from_node(node, score=match.get("score")))
        return candidates


class EngineInjectionStorageAdapter:
    """InjectionStoragePort over M1 storage (identity binding + active node ids)."""

    def __init__(self, engine: MemoryEngine) -> None:
        self._engine = engine

    def scene_bind_key(self, scene_id: str) -> str | None:
        scene = self._engine.scenes.get(scene_id)
        if scene is None:
            return None
        # INJ-08: the identity line binds to the canonical (normalized) workspace path,
        # never the anchor id.
        return scene.workspace_path

    def active_node_ids(self) -> Iterable[str]:
        # INJ-09: statistics count every active node, anchors included (anchor_nodes is
        # derived by the anchor:v1: id prefix in stats_from_active_ids).
        # v5.1: derived superseded and empty-body retrieval-event term shells are
        # not effective knowledge and therefore not counted.
        return [
            node.id
            for node in self._engine.nodes.list(effective_status="active")
            if not (
                getattr(node, "source_kind", "") == "retrieval_event"
                and not str(getattr(node, "body", "") or "").strip()
            )
        ]
