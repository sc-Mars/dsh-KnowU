"""Bidirectional supersede-chain traversal over the single storage truth (5695/5770/5771).

Storage keeps exactly one direction for ``supersede`` edges: old -> new.  This
module is a pure read-only traversal helper: it never writes edges, never
creates a second chain state table and returns the same view for the forward
(old -> new) and backward (new -> old) directions as well as both combined.

Semantics (frozen by the v5.1.0 specification):

* the start node is hop 0 and is not counted against ``max_hops``;
* every traversed edge adds exactly one hop;
* ``visited`` is kept per traversal side, so cycles are reported and never
  traversed twice (no exception, no unbounded loop);
* when a frontier at ``max_hops`` still has an unvisited outgoing neighbour the
  result is marked ``truncated=True``;
* only active supersede edges are traversed; archived / revoked edges are not.
* archived intermediate nodes remain part of the returned chain (explainable),
  their stored/effective status is surfaced on every node.

The M3 ``RelationChainView`` (T-1824) reads the same active supersede edges.
``m1`` cannot import ``m3`` (dependency direction), so both layers share the
same storage truth and the same frozen hop/visited semantics rather than a
second stored chain.
"""

from __future__ import annotations

from collections import deque
from typing import Any

_DIRECTIONS = ("forward", "backward", "both")


def _require_max_hops(value: Any) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 1 or value > 100:
        raise ValueError("max_hops must be an integer within 1..100")
    return value


def _active_edges(engine: Any) -> list[Any]:
    return list(engine.edges.list(edge_type="supersede", status="active"))


def _node_snapshot(engine: Any, node_id: str, cache: dict[str, dict[str, Any]]) -> dict[str, Any]:
    if node_id in cache:
        return cache[node_id]
    record = None
    effective = None
    try:
        record = engine.nodes.get(node_id)
    except Exception:  # noqa: BLE001 - read failure degrades to "missing" metadata
        record = None
    if record is not None:
        try:
            effective = engine.nodes.effective_status(node_id)
        except Exception:  # noqa: BLE001
            effective = getattr(record, "status", None)
    cache[node_id] = {
        "node_id": node_id,
        "title": getattr(record, "title", None) if record is not None else None,
        "exists": record is not None,
        "stored_status": getattr(record, "status", None) if record is not None else None,
        "effective_status": effective,
    }
    return cache[node_id]


def supersede_chain(
    engine: Any,
    node_id: str,
    direction: str = "both",
    max_hops: int = 20,
) -> dict[str, Any]:
    """Traverse the active supersede chain from ``node_id`` (read-only).

    ``direction`` is one of ``forward`` (old->new), ``backward`` (new->old) or
    ``both``.  The start node is always present with ``hop=0`` and
    ``sides=["root"]``; callers typically ignore it when merging candidates.
    """

    if not isinstance(node_id, str) or not node_id.strip():
        raise ValueError("node_id must be a non-empty string")
    if direction not in _DIRECTIONS:
        raise ValueError("direction must be forward, backward or both")
    hops_limit = _require_max_hops(max_hops)

    edges = _active_edges(engine)
    forward: dict[str, list[tuple[str, Any]]] = {}
    backward: dict[str, list[tuple[str, Any]]] = {}
    for edge in edges:
        forward.setdefault(edge.src_id, []).append((edge.dst_id, edge))
        backward.setdefault(edge.dst_id, []).append((edge.src_id, edge))
    for mapping in (forward, backward):
        for items in mapping.values():
            items.sort(key=lambda pair: (pair[0], getattr(pair[1], "id", "")))

    cache: dict[str, dict[str, Any]] = {}
    start_info = dict(_node_snapshot(engine, node_id, cache))
    start_info.update({"hop": 0, "sides": ["root"], "path": [node_id], "edge_ids": []})
    nodes: dict[str, dict[str, Any]] = {node_id: start_info}
    paths: list[dict[str, Any]] = []
    used_edges: dict[str, dict[str, Any]] = {}
    truncated = False
    cycles_detected = False

    sides: list[tuple[str, dict[str, list[tuple[str, Any]]]]] = []
    if direction in ("forward", "both"):
        sides.append(("forward", forward))
    if direction in ("backward", "both"):
        sides.append(("backward", backward))

    for side_name, adjacency in sides:
        visited = {node_id}
        queue: deque[tuple[str, list[str], list[str], int]] = deque(
            [(node_id, [node_id], [], 0)]
        )
        while queue:
            current, node_path, edge_path, hop = queue.popleft()
            neighbors = adjacency.get(current, [])
            if not neighbors:
                continue
            if hop >= hops_limit:
                for neighbor, _edge in neighbors:
                    if neighbor not in visited:
                        truncated = True
                        break
                continue
            for neighbor, edge in neighbors:
                if neighbor in visited:
                    cycles_detected = True
                    continue
                visited.add(neighbor)
                new_hop = hop + 1
                new_path = node_path + [neighbor]
                new_edges = edge_path + [getattr(edge, "id", "")]
                edge_info = used_edges.get(getattr(edge, "id", ""))
                if edge_info is None:
                    edge_info = {
                        "edge_id": getattr(edge, "id", ""),
                        "src_id": edge.src_id,
                        "dst_id": edge.dst_id,
                        "type": edge.type,
                        "state": getattr(edge, "effective_state", None)
                        or getattr(edge, "status", None),
                        "sides": [],
                    }
                    used_edges[edge_info["edge_id"]] = edge_info
                if side_name not in edge_info["sides"]:
                    edge_info["sides"].append(side_name)
                entry = nodes.get(neighbor)
                if entry is None:
                    entry = dict(_node_snapshot(engine, neighbor, cache))
                    entry.update(
                        {
                            "hop": new_hop,
                            "sides": [side_name],
                            "path": new_path,
                            "edge_ids": new_edges,
                        }
                    )
                    nodes[neighbor] = entry
                else:
                    # BFS per side visits a node first at its shortest hop.
                    if side_name not in entry["sides"]:
                        entry["sides"].append(side_name)
                    if new_hop < entry["hop"] or (
                        new_hop == entry["hop"]
                        and (len(new_path), new_path) < (len(entry["path"]), entry["path"])
                    ):
                        entry["hop"] = new_hop
                        entry["path"] = new_path
                        entry["edge_ids"] = new_edges
                paths.append(
                    {
                        "side": side_name,
                        "node_ids": new_path,
                        "edge_ids": new_edges,
                        "hops": new_hop,
                    }
                )
                queue.append((neighbor, new_path, new_edges, new_hop))

    ordered = sorted(
        (identifier for identifier in nodes if identifier != node_id),
        key=lambda identifier: (nodes[identifier]["hop"], identifier),
    )
    for entry in nodes.values():
        entry["sides"] = sorted(entry["sides"], key=lambda item: ("root", "forward", "backward").index(item))
    return {
        "start": node_id,
        "direction": direction,
        "max_hops": hops_limit,
        "nodes": {key: nodes[key] for key in sorted(nodes)},
        "ordered": ordered,
        "paths": paths,
        "edges": [used_edges[key] for key in sorted(used_edges)],
        "edge_count": len(used_edges),
        "truncated": truncated,
        "cycles_detected": cycles_detected,
    }
