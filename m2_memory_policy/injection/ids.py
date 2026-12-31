"""Anchor identity, short node ids and knowledge-result anchor filtering."""

from __future__ import annotations

from typing import Any, Iterable

from m1_memory_core.model import ANCHOR_ID_PREFIX

_NODE_ID_PREFIX = "node:"


def short_id(node_id: str) -> str:
    """Return the opaque short id used by the title-only injection block."""

    return node_id.removeprefix(_NODE_ID_PREFIX)


def is_anchor_id(node_id: Any) -> bool:
    return isinstance(node_id, str) and node_id.startswith(ANCHOR_ID_PREFIX)


def filter_knowledge_node_ids(
    node_ids: Iterable[str], *, anchor_exclusion_enabled: bool
) -> tuple[str, ...]:
    """Apply the anchor-exclusion switch only to the returned knowledge list."""

    values = tuple(node_ids)
    if anchor_exclusion_enabled:
        return tuple(node_id for node_id in values if not is_anchor_id(node_id))
    return values
