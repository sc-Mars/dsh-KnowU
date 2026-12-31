"""Read-only relation chain view (5788) and append-only operation record view (5789)."""

from __future__ import annotations

from typing import Any, Mapping, Sequence

from m1_memory_core.storage import MemoryEngine, NodeRelationOpRecord, StorageError


class RelationChainView:
    """Bidirectional supersede chain query over active supersede edges only.

    * forward  : old -> new (successors)
    * backward : new -> old (predecessors / history)
    * both     : union of both traversals from the start node
    Traversal is cycle-safe (visited-per-path) and bounded by ``max_hops``;
    a frontier at the hop limit sets ``truncated=True``.  Archived / revoked /
    archived-node state is surfaced on every node for explainability but never
    used to traverse.
    """

    def __init__(self, engine: MemoryEngine, *, parameters: Any | None = None) -> None:
        if not isinstance(engine, MemoryEngine):
            raise TypeError("engine must be a MemoryEngine")
        self._engine = engine
        self._parameters = parameters
        self._default_max_hops = 20
        if parameters is not None:
            try:
                value = parameters.get("supersede_search.max_hops")
            except Exception:  # noqa: BLE001 - optional parameter source
                value = None
            if isinstance(value, int) and not isinstance(value, bool) and value > 0:
                self._default_max_hops = value

    @property
    def default_max_hops(self) -> int:
        return self._default_max_hops

    def _resolve_max_hops(self, max_hops: Any) -> int:
        if max_hops is None:
            return self._default_max_hops
        if isinstance(max_hops, bool) or not isinstance(max_hops, int) or max_hops < 0 or max_hops > 1000:
            raise StorageError("E_QUERY_INVALID", "max_hops must be an integer in 0..1000")
        return max_hops

    def _node_view(self, node_id: str) -> dict[str, Any]:
        node = self._engine.nodes.get(node_id)
        effective = self._engine.nodes.effective_status(node_id)
        return {
            "node_id": node_id,
            "title": node.title if node is not None else None,
            "stored_status": node.status if node is not None else None,
            "effective_status": effective,
            "exists": node is not None,
            "hop": None,
            "sides": [],
        }

    def _active_edges(self) -> list[Any]:
        return list(self._engine.edges.list(edge_type="supersede", status="active"))

    def chain(
        self,
        node_id: str,
        *,
        direction: str = "both",
        max_hops: int | None = None,
        max_paths: int = 200,
    ) -> dict[str, Any]:
        if not isinstance(node_id, str) or not node_id.strip():
            raise StorageError("E_QUERY_INVALID", "node_id must be non-empty")
        if direction not in ("forward", "backward", "both"):
            raise StorageError("E_QUERY_INVALID", "direction must be forward, backward or both")
        hops = self._resolve_max_hops(max_hops)
        if isinstance(max_paths, bool) or not isinstance(max_paths, int) or max_paths < 1:
            raise StorageError("E_QUERY_INVALID", "max_paths must be a positive integer")
        edges = self._active_edges()
        forward: dict[str, list[tuple[str, Any]]] = {}
        backward: dict[str, list[tuple[str, Any]]] = {}
        side_of_edge: dict[str, list[str]] = {}
        for edge in edges:
            forward.setdefault(edge.src_id, []).append((edge.dst_id, edge))
            backward.setdefault(edge.dst_id, []).append((edge.src_id, edge))
            side_of_edge[edge.id] = []
        for mapping in (forward, backward):
            for node in mapping:
                mapping[node].sort(key=lambda item: (item[0], item[1].id))
        nodes: dict[str, dict[str, Any]] = {node_id: self._node_view(node_id)}
        nodes[node_id]["hop"] = 0
        nodes[node_id]["sides"] = ["root"]
        paths: list[dict[str, Any]] = []
        used_edges: dict[str, dict[str, Any]] = {}
        truncated = False
        cycles = False
        sides = []
        if direction in ("forward", "both"):
            sides.append(("forward", forward))
        if direction in ("backward", "both"):
            sides.append(("backward", backward))
        for side_name, adjacency in sides:
            stack: list[tuple[list[str], list[str], int]] = [([node_id], [], 0)]
            while stack:
                node_path, edge_path, hop = stack.pop()
                current = node_path[-1]
                neighbors = adjacency.get(current, [])
                if not neighbors:
                    continue
                if hop >= hops:
                    truncated = True
                    continue
                for neighbor, edge in neighbors:
                    entry = nodes.get(neighbor)
                    if entry is None:
                        entry = self._node_view(neighbor)
                        entry["sides"] = []
                        nodes[neighbor] = entry
                    new_hop = hop + 1
                    if entry["hop"] is None or new_hop < entry["hop"]:
                        entry["hop"] = new_hop
                    if side_name not in entry["sides"]:
                        entry["sides"].append(side_name)
                    edge_info = used_edges.get(edge.id)
                    if edge_info is None:
                        edge_info = {
                            "edge_id": edge.id,
                            "src_id": edge.src_id,
                            "dst_id": edge.dst_id,
                            "type": edge.type,
                            "state": edge.effective_state,
                            "sides": [],
                        }
                        used_edges[edge.id] = edge_info
                    if side_name not in edge_info["sides"]:
                        edge_info["sides"].append(side_name)
                    if neighbor in node_path:
                        cycles = True
                        continue
                    new_nodes = node_path + [neighbor]
                    new_edges = edge_path + [edge.id]
                    paths.append(
                        {
                            "side": side_name,
                            "node_ids": new_nodes,
                            "edge_ids": new_edges,
                            "hops": new_hop,
                        }
                    )
                    if len(paths) >= max_paths:
                        truncated = True
                        stack.clear()
                        break
                    stack.append((new_nodes, new_edges, new_hop))
        for entry in nodes.values():
            if entry["hop"] is None:
                entry["hop"] = None
        return {
            "start": node_id,
            "direction": direction,
            "max_hops": hops,
            "nodes": {key: nodes[key] for key in sorted(nodes)},
            "node_count": len(nodes),
            "paths": paths,
            "edges": [used_edges[key] for key in sorted(used_edges)],
            "edge_count": len(used_edges),
            "truncated": truncated,
            "cycles_detected": cycles,
            "generated_at": self._engine.now_rfc3339(),
        }

    def forward(self, node_id: str, *, max_hops: int | None = None) -> dict[str, Any]:
        return self.chain(node_id, direction="forward", max_hops=max_hops)

    def backward(self, node_id: str, *, max_hops: int | None = None) -> dict[str, Any]:
        return self.chain(node_id, direction="backward", max_hops=max_hops)

    def both(self, node_id: str, *, max_hops: int | None = None) -> dict[str, Any]:
        return self.chain(node_id, direction="both", max_hops=max_hops)


class RelationOpsRecordView:
    """Append-only read view over node_relation_ops (5789)."""

    def __init__(self, engine: MemoryEngine) -> None:
        if not isinstance(engine, MemoryEngine):
            raise TypeError("engine must be a MemoryEngine")
        self._engine = engine

    @staticmethod
    def _dict(record: NodeRelationOpRecord) -> dict[str, Any]:
        data = record.to_dict()
        data["is_correction"] = bool(record.metadata.get("correction_of"))
        return data

    def get(self, op_id: str) -> dict[str, Any] | None:
        record = self._engine.relation_ops.get(op_id)
        return self._dict(record) if record is not None else None

    def list(
        self,
        *,
        action: str | None = None,
        batch_id: str | None = None,
        rollback_of_op_id: str | None = None,
        node_id: str | None = None,
        limit: int | None = None,
        offset: int = 0,
    ) -> list[dict[str, Any]]:
        if isinstance(offset, bool) or not isinstance(offset, int) or offset < 0:
            raise StorageError("E_QUERY_INVALID", "offset must be an integer >= 0")
        if limit is not None and (isinstance(limit, bool) or not isinstance(limit, int) or limit < 0):
            raise StorageError("E_QUERY_INVALID", "limit must be None or an integer >= 0")
        records = self._engine.relation_ops.list(
            action=action, batch_id=batch_id, rollback_of_op_id=rollback_of_op_id
        )
        if node_id is not None:
            records = tuple(
                record
                for record in records
                if node_id in record.source_node_ids or node_id in record.target_node_ids
            )
        items = [self._dict(record) for record in records]
        if offset:
            items = items[offset:]
        if limit is not None:
            items = items[:limit]
        return items

    def history_for_node(
        self, node_id: str, *, limit: int | None = None
    ) -> list[dict[str, Any]]:
        if not isinstance(node_id, str) or not node_id.strip():
            raise StorageError("E_QUERY_INVALID", "node_id must be non-empty")
        return self.list(node_id=node_id, limit=limit)

    def corrections_of(self, op_id: str) -> list[dict[str, Any]]:
        if not isinstance(op_id, str) or not op_id.strip():
            raise StorageError("E_QUERY_INVALID", "op_id must be non-empty")
        result = []
        for record in self._engine.relation_ops.list():
            if record.rollback_of_op_id == op_id or record.metadata.get("correction_of") == op_id:
                result.append(self._dict(record))
        return result

    def rollback_of(self, op_id: str) -> dict[str, Any] | None:
        record = self._engine.relation_ops.latest_rollback_of(op_id)
        return self._dict(record) if record is not None else None

    def chain(self, node_id: str, **kwargs: Any) -> dict[str, Any]:
        return RelationChainView(self._engine).chain(node_id, **kwargs)
