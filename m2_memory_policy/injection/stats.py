"""Status statistics split into knowledge nodes and anchor nodes (INJ-09)."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Iterable, Mapping

from .accessors import field_of
from .ids import is_anchor_id


@dataclass(frozen=True)
class StatusStats:
    knowledge_nodes: int
    anchor_nodes: int
    active_total: int

    def to_dict(self) -> dict[str, int]:
        return {
            "knowledge_nodes": self.knowledge_nodes,
            "anchor_nodes": self.anchor_nodes,
            "active_total": self.active_total,
        }


def compute_status_stats(nodes: Iterable[Any]) -> StatusStats:
    """Count stored active nodes; anchors are recognised by id prefix, never type."""

    active_total = 0
    anchor_nodes = 0
    for node in nodes:
        if field_of(node, "status") != "active":
            continue
        active_total += 1
        if is_anchor_id(field_of(node, "id") or field_of(node, "node_id")):
            anchor_nodes += 1
    return StatusStats(
        knowledge_nodes=active_total - anchor_nodes,
        anchor_nodes=anchor_nodes,
        active_total=active_total,
    )


def stats_from_active_ids(node_ids: Iterable[str]) -> StatusStats:
    values = tuple(str(node_id) for node_id in node_ids)
    anchor_nodes = len([node_id for node_id in values if is_anchor_id(node_id)])
    active_total = len(values)
    return StatusStats(
        knowledge_nodes=active_total - anchor_nodes,
        anchor_nodes=anchor_nodes,
        active_total=active_total,
    )


def with_status_stats(payload: Mapping[str, Any], stats: StatusStats) -> dict[str, Any]:
    merged = dict(payload)
    merged.update(stats.to_dict())
    return merged
