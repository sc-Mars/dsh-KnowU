"""Unified ``term_shell`` predicate (v5.1.2, KU-PRD-C-6030).

A ``term_shell`` is an **active non-anchor ordinary node** whose body is empty
after normalization *and* whose ``source_kind`` is ``"retrieval_event"``.
Every layer that needs to know whether a node is a vocabulary shell rather
than substantive knowledge (duplicate classification, write gate, term reuse,
MCP list/status filtering, history/legacy checks) must use this single
predicate so the layer stays consistent.

Everything else (non-empty body, or empty body with another source kind) is a
substantive candidate and must **not** be exempted.
"""

from __future__ import annotations

from typing import Any, Callable, Iterable, Mapping

TERM_SHELL_SOURCE_KIND = "retrieval_event"
ANCHOR_ID_PREFIX = "anchor:v1:"

_FIELD_MISSING = object()


def _field(node: Any, key: str, default: Any = None) -> Any:
    if isinstance(node, Mapping):
        return node.get(key, default)
    return getattr(node, key, default)


def _body_is_empty(body: Any) -> bool:
    text = "" if body is None else str(body)
    return not text.strip()


def is_term_shell(node: Any) -> bool:
    """Return True only for the frozen ``term_shell`` definition."""

    if node is None:
        return False
    node_id = _field(node, "id", _FIELD_MISSING)
    if node_id is _FIELD_MISSING:
        node_id = _field(node, "card_id", None)
    if isinstance(node_id, str) and node_id.startswith(ANCHOR_ID_PREFIX):
        return False
    status = _field(node, "status", "active")
    if not isinstance(status, str) or status.strip().lower() != "active":
        return False
    source_kind = _field(node, "source_kind", "")
    if str(source_kind or "").strip().lower() != TERM_SHELL_SOURCE_KIND:
        return False
    return _body_is_empty(_field(node, "body", ""))


def is_substantive_node(node: Any) -> bool:
    """Any node that is not a ``term_shell`` (content-bearing candidate)."""

    return node is not None and not is_term_shell(node)


def active_same_title_shell_ids(
    existing: Iterable[Any] | None,
    *,
    scene_id: Any,
    normalized_title: str,
    normalize_title: Callable[[Any], str],
) -> list[str]:
    """Ids of all active same-scene same-title shells (skipping derived superseded).

    ``existing`` may contain node records or mapping views.  Only ``term_shell``
    nodes are ever returned; substantive cards are never touched.
    """

    ids: list[str] = []
    for node in existing or ():
        if node is None or not is_term_shell(node):
            continue
        if _field(node, "scene_id") != scene_id:
            continue
        if _field(node, "derived_status") == "superseded" or bool(_field(node, "superseded")):
            continue
        try:
            title_norm = normalize_title(_field(node, "title", ""))
        except TypeError:
            continue
        if title_norm != normalized_title:
            continue
        node_id = _field(node, "id", None)
        if not isinstance(node_id, str) or not node_id:
            node_id = _field(node, "card_id", None)
        if isinstance(node_id, str) and node_id and node_id not in ids:
            ids.append(node_id)
    return ids


__all__ = [
    "ANCHOR_ID_PREFIX",
    "TERM_SHELL_SOURCE_KIND",
    "active_same_title_shell_ids",
    "is_substantive_node",
    "is_term_shell",
]
