"""Structural-edge only neighbourhood queries for v5.1 (5739).

This module is deliberately parameter-source agnostic: M1 must not import the
M2 ParameterStore (module direction ``m2 -> m1``).  Callers (T-1831's loader /
RetrievalService) build :class:`StructuralSettings` from the authoritative
ParameterStore keys and inject it into :class:`StructuralQueryService`:

* ``search.structural.enabled``
* ``search.structural.max_depth``
* ``search.structural.max_display_paths``
* ``edge.structural.up_weight`` / ``edge.structural.down_weight``

Only active ``structural`` edges are traversed.  ``up`` follows the stored
direction (lower/child -> upper/parent); ``down`` walks the reverse direction
but only when explicitly requested.  Coefficients participate solely in the
query score/attenuation; nothing here writes edges, node rows or U/A/P
snapshots, so changing a coefficient can never mutate stored state.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Any, Mapping

_DIRECTIONS = ("up", "down")


@dataclass(frozen=True)
class StructuralSettings:
    """Construction-injected structural query policy (values from ParameterStore)."""

    enabled: bool
    max_depth: int
    max_display_paths: int
    up_weight: float
    down_weight: float

    def __post_init__(self) -> None:
        if not isinstance(self.enabled, bool):
            raise ValueError("search.structural.enabled must be a boolean")
        for name in ("max_depth", "max_display_paths"):
            value = getattr(self, name)
            if isinstance(value, bool) or not isinstance(value, int) or value < 1:
                raise ValueError(f"{name} must be an integer >= 1")
        for name in ("up_weight", "down_weight"):
            value = getattr(self, name)
            if (
                isinstance(value, bool)
                or not isinstance(value, (int, float))
                or not math.isfinite(float(value))
                or float(value) < 0
                or float(value) > 1
            ):
                raise ValueError(f"{name} must be a finite number within [0, 1]")


def _require_positive_int(name: str, value: Any) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise ValueError(f"{name} must be an integer >= 1")
    return value


def _require_weight(name: str, value: Any) -> float:
    if (
        isinstance(value, bool)
        or not isinstance(value, (int, float))
        or not math.isfinite(float(value))
        or float(value) < 0
        or float(value) > 1
    ):
        raise ValueError(f"{name} must be a finite number within [0, 1]")
    return float(value)


class StructuralQueryService:
    """Read-only structural traversal bound to one engine and one settings object."""

    def __init__(self, engine: Any, settings: StructuralSettings) -> None:
        if not isinstance(settings, StructuralSettings):
            raise TypeError("settings must be a StructuralSettings")
        self._engine = engine
        self._settings = settings

    @property
    def settings(self) -> StructuralSettings:
        return self._settings

    def query(
        self,
        node_id: str,
        direction: str = "up",
        depth: int | None = None,
        *,
        max_display_paths: int | None = None,
        enabled: bool | None = None,
        weight: float | None = None,
        seed_scores: Mapping[str, float] | None = None,
    ) -> dict[str, Any]:
        """Traverse active structural edges from ``node_id``.

        ``direction='up'`` follows lower->upper edges (src lower, dst upper);
        ``direction='down'`` explicitly traverses the reverse (upper->lower).
        ``seed_scores`` optionally supplies per-target relevance used in the
        score ``relevance(target) * coefficient ** hops`` (default relevance
        1.0).  The result shape is frozen in the T-1826 handoff report.
        """

        if direction not in _DIRECTIONS:
            raise ValueError("direction must be 'up' or 'down'")
        if not isinstance(node_id, str) or not node_id.strip():
            raise ValueError("node_id must be a non-empty string")
        settings = self._settings
        resolved_depth = (
            settings.max_depth if depth is None else _require_positive_int("depth", depth)
        )
        resolved_enabled = settings.enabled if enabled is None else enabled
        if not isinstance(resolved_enabled, bool):
            raise ValueError("enabled must be a boolean")
        resolved_max_paths = (
            settings.max_display_paths
            if max_display_paths is None
            else _require_positive_int("max_display_paths", max_display_paths)
        )
        if weight is None:
            coefficient = settings.up_weight if direction == "up" else settings.down_weight
        else:
            coefficient = _require_weight("weight", weight)
        coefficient = float(coefficient)
        scores: dict[str, float] = {}
        if seed_scores is not None:
            if not isinstance(seed_scores, Mapping):
                raise ValueError("seed_scores must be a mapping of node_id to number")
            for key, value in seed_scores.items():
                if (
                    isinstance(value, bool)
                    or not isinstance(value, (int, float))
                    or not math.isfinite(float(value))
                ):
                    raise ValueError("seed_scores values must be finite numbers")
                scores[str(key)] = float(value)

        result: dict[str, Any] = {
            "enabled": resolved_enabled,
            "degraded": False,
            "error": None,
            "node_id": node_id,
            "direction": direction,
            "depth": resolved_depth,
            "coefficient": coefficient,
            "max_display_paths": resolved_max_paths,
            "edges_considered": 0,
            "total_paths": 0,
            "truncated": False,
            "paths": [],
            "results": [],
        }
        if not resolved_enabled:
            return result

        try:
            edges = self._engine.edges.list(edge_type="structural", status="active")
            adjacency: dict[str, list[tuple[str, Any]]] = {}
            for edge in edges:
                if direction == "up":
                    source, target = edge.src_id, edge.dst_id
                else:
                    source, target = edge.dst_id, edge.src_id
                adjacency.setdefault(source, []).append((target, edge))
            for items in adjacency.values():
                items.sort(key=lambda pair: (pair[0], getattr(pair[1], "id", "")))
            result["edges_considered"] = len(edges)

            node_cache: dict[str, Any] = {}

            def node_record(identifier: str) -> Any:
                if identifier not in node_cache:
                    node_cache[identifier] = self._engine.nodes.get(identifier)
                return node_cache[identifier]

            start_record = node_record(node_id)
            best: dict[str, dict[str, Any]] = {}

            def visit(
                current: str,
                node_chain: tuple[str, ...],
                edge_ids: tuple[str, ...],
                visited: frozenset[str],
            ) -> None:
                if len(edge_ids) >= resolved_depth:
                    return
                for neighbor, edge in adjacency.get(current, ()):
                    if neighbor in visited:
                        continue
                    hops = len(edge_ids) + 1
                    attenuation = coefficient ** hops
                    relevance = scores.get(neighbor, 1.0)
                    score = relevance * attenuation
                    new_nodes = node_chain + (neighbor,)
                    new_edges = edge_ids + (getattr(edge, "id", ""),)
                    candidate = {
                        "node_chain": new_nodes,
                        "edge_ids": new_edges,
                        "hops": hops,
                        "coefficient": attenuation,
                        "score": score,
                    }
                    entry = best.get(neighbor)
                    if entry is None:
                        best[neighbor] = {
                            "best": candidate,
                            "via_paths_count": 1,
                            "min_hops": hops,
                        }
                    else:
                        entry["via_paths_count"] += 1
                        entry["min_hops"] = min(entry["min_hops"], hops)
                        current_best = entry["best"]
                        better = score > current_best["score"] + 1e-12 or (
                            abs(score - current_best["score"]) <= 1e-12
                            and (
                                hops < current_best["hops"]
                                or (
                                    hops == current_best["hops"]
                                    and new_nodes < current_best["node_chain"]
                                )
                            )
                        )
                        if better:
                            entry["best"] = candidate
                    visit(neighbor, new_nodes, new_edges, visited | {neighbor})

            visit(node_id, (node_id,), (), frozenset({node_id}))

            def title_of(identifier: str) -> str:
                record = node_record(identifier)
                return str(getattr(record, "title", identifier))

            results: list[dict[str, Any]] = []
            for target, entry in best.items():
                candidate = entry["best"]
                target_record = node_record(target)
                if target_record is None:
                    # Never surface dangling targets (storage FK should prevent this).
                    continue
                chain_ids = list(candidate["node_chain"])
                chain = [
                    {"node_id": identifier, "title": title_of(identifier)}
                    for identifier in chain_ids
                ]
                chain_titles = [item["title"] for item in chain]
                label = "下位→上位" if direction == "up" else "上位→下位（显式反向）"
                relation = (
                    f"structural {direction} {candidate['hops']} 跳（{label}）："
                    + " → ".join(chain_titles)
                )
                converged = entry["via_paths_count"] > 1
                if converged:
                    relation += f"（汇聚 {entry['via_paths_count']} 条结构路径，最短 {entry['min_hops']} 跳）"
                results.append(
                    {
                        "node_id": target,
                        "title": title_of(target),
                        "status": getattr(target_record, "status", None),
                        "hop_count": candidate["hops"],
                        "coefficient": candidate["coefficient"],
                        "score": candidate["score"],
                        "via_paths_count": entry["via_paths_count"],
                        "converged": converged,
                        "chain": chain,
                        "chain_titles": chain_titles,
                        "node_ids": chain_ids,
                        "edge_ids": list(candidate["edge_ids"]),
                        "relation_explanation": relation,
                    }
                )
            results.sort(
                key=lambda item: (
                    -item["score"],
                    item["hop_count"],
                    item["node_id"],
                )
            )
            result["results"] = results
            result["paths"] = results[:resolved_max_paths]
            result["total_paths"] = len(results)
            result["truncated"] = len(results) > len(result["paths"])
            result["node_found"] = start_record is not None
            return result
        except Exception as exc:  # noqa: BLE001 - retrieval must degrade, not 500
            result["degraded"] = True
            result["error"] = {
                "code": getattr(exc, "code", None) or type(exc).__name__,
                "message": str(exc)[:400],
            }
            result["paths"] = []
            result["results"] = []
            result["total_paths"] = 0
            result["truncated"] = False
            return result


def structural_query(
    engine: Any,
    node_id: str,
    direction: str = "up",
    depth: int | None = None,
    *,
    settings: StructuralSettings,
    max_display_paths: int | None = None,
    enabled: bool | None = None,
    weight: float | None = None,
    seed_scores: Mapping[str, float] | None = None,
) -> dict[str, Any]:
    """Stable functional entry point for callers that do not keep a service object."""

    return StructuralQueryService(engine, settings).query(
        node_id,
        direction,
        depth,
        max_display_paths=max_display_paths,
        enabled=enabled,
        weight=weight,
        seed_scores=seed_scores,
    )
