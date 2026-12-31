"""Extension ports for v5.1 related expansion / damping (T-1832 integration).

T-1831 only defines the ports and consumes their results; damping diffusion,
related seeds and L0–L3 cascade live in T-1832 (``assoc.py`` / ``seeds.py``).
Keeping the calls behind a port means this slice can be verified in isolation
and T-1832 can plug in without concurrent edits to ``service.py``.

Two boundaries are deliberately separated:

* **recall boundary** – anchor content is excluded from knowledge recall when
  ``inject.anchor_exclusion_enabled`` is true (the only switch; PRD literal
  ``anchor.exclude_from_recall`` is a documentation alias only).
* **graph boundary** – propagation / edge evolution must still see anchors as
  ordinary graph nodes so energy can travel through them and related edges can
  keep receiving P/U feedback.  ``split_recall_and_graph`` returns both views.
"""

from __future__ import annotations

from typing import Any, Iterable, Mapping, Protocol, Sequence, runtime_checkable

ANCHOR_PREFIX = "anchor:v1:"


def is_anchor_node(node_or_id: Any) -> bool:
    identifier = node_or_id if isinstance(node_or_id, str) else getattr(node_or_id, "id", "")
    return isinstance(identifier, str) and identifier.startswith(ANCHOR_PREFIX)


def split_recall_and_graph(
    nodes: Iterable[Any], *, anchor_exclusion_enabled: bool
) -> tuple[list[Any], list[Any]]:
    """Return ``(recall_nodes, graph_nodes)``.

    ``graph_nodes`` always contains every active node (anchors included);
    ``recall_nodes`` removes anchor content only when the single switch is on.
    """

    graph_nodes = [node for node in nodes if getattr(node, "status", None) == "active"]
    if not anchor_exclusion_enabled:
        return list(graph_nodes), list(graph_nodes)
    recall_nodes = [node for node in graph_nodes if not is_anchor_node(node)]
    return recall_nodes, graph_nodes


@runtime_checkable
class RelatedExpansionPort(Protocol):
    """Port implemented by T-1832's related propagation / damping cascade.

    ``propagate`` receives the trusted query text, seed scores, the full graph
    node view (anchors included, regardless of recall exclusion) and the
    anchor-exclusion flag so the implementation can decide recall filtering
    itself.  It must not write edges or node state during retrieval.
    """

    def propagate(
        self,
        *,
        query: str,
        seeds: Mapping[str, float],
        graph_nodes: Sequence[Any],
        anchor_exclusion_enabled: bool,
        query_id: str,
    ) -> Mapping[str, Any]:  # pragma: no cover - protocol declaration
        ...


def normalize_expansion_result(result: Mapping[str, Any] | None) -> dict[str, Any]:
    """Normalise a port response into the additive retrieval metadata schema."""

    if not isinstance(result, Mapping):
        return {
            "candidates": [],
            "degraded": False,
            "degraded_level": "L0",
            "assoc": None,
            "modes_used": [],
            "strongest_paths": [],
        }
    candidates: list[dict[str, Any]] = []
    for item in result.get("candidates") or ():
        if not isinstance(item, Mapping):
            continue
        node_id = item.get("node_id")
        if not isinstance(node_id, str) or not node_id:
            continue
        score = item.get("score", 0.0)
        try:
            numeric = float(score)
        except (TypeError, ValueError):
            numeric = 0.0
        candidates.append(
            {
                "node_id": node_id,
                "score": numeric,
                "channels": list(item.get("channels") or ["related"]),
                "sources": list(item.get("sources") or ()),
            }
        )
    level = result.get("degraded_level")
    if level not in ("L0", "L1", "L2", "L3"):
        level = "L1" if result.get("degraded") else "L0"
    strongest_paths: list[Any] = []
    for path in result.get("strongest_paths") or ():
        if isinstance(path, Mapping):
            nodes = path.get("nodes")
            if isinstance(nodes, (list, tuple)) and len(nodes) >= 2:
                strongest_paths.append(dict(path))
        elif isinstance(path, (list, tuple)) and len(path) >= 2:
            strongest_paths.append(list(path))
    return {
        "candidates": candidates,
        "degraded": bool(result.get("degraded")),
        "degraded_level": level,
        "assoc": result.get("assoc") if isinstance(result.get("assoc"), Mapping) else None,
        "modes_used": ["related"] if candidates else [],
        "strongest_paths": strongest_paths,
    }
