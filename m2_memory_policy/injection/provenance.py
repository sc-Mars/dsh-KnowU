"""Provenance classification and candidate coercion (INJ-05)."""

from __future__ import annotations

from typing import Any

from .accessors import field_of
from .errors import InjectionError
from .types import InjectionCandidate, SourceCategory

_CONFIRM_PREFIX = "user_confirmed:"
_SOURCE_KIND_CATEGORIES = {
    "user": SourceCategory.USER_DIRECT,
    "user_confirmed": SourceCategory.USER_CONFIRMED,
    "confirmed": SourceCategory.USER_CONFIRMED,
    "agent": SourceCategory.AGENT_INFERRED,
    "retrieval_event": SourceCategory.AGENT_INFERRED,
    "system": SourceCategory.AGENT_INFERRED,
    "session": SourceCategory.AGENT_INFERRED,
    "import": SourceCategory.EXTERNAL_IMPORT,
    "external_import": SourceCategory.EXTERNAL_IMPORT,
    "document": SourceCategory.EXTERNAL_IMPORT,
}


def classify_provenance(node: Any) -> SourceCategory:
    """Mechanical four-category classification based on existing node fields."""

    raw_kind = field_of(node, "source_kind")
    kind = str(raw_kind).strip().lower() if raw_kind is not None else ""
    evidence = field_of(node, "evidence")
    if isinstance(evidence, (list, tuple)):
        for item in evidence:
            if field_of(item, "kind") == "event":
                event_id = field_of(item, "event_id")
                if (
                    isinstance(event_id, str)
                    and event_id.startswith(_CONFIRM_PREFIX)
                    and len(event_id) > len(_CONFIRM_PREFIX)
                ):
                    return SourceCategory.USER_CONFIRMED
    return _SOURCE_KIND_CATEGORIES.get(kind, SourceCategory.AGENT_INFERRED)


def _normalize_category(value: Any) -> str | None:
    if isinstance(value, SourceCategory):
        return value.value
    if isinstance(value, str) and value.strip():
        return value
    return None


def coerce_candidate(raw: Any) -> InjectionCandidate:
    if isinstance(raw, InjectionCandidate):
        node_id = raw.node_id
        title = raw.title
        category = raw.source_category
        score = raw.score
        structure = raw.structure
    else:
        node_id = field_of(raw, "node_id") or field_of(raw, "id")
        title = field_of(raw, "title")
        category = field_of(raw, "source_category")
        score = field_of(raw, "score")
        structure = field_of(raw, "structure")
    if not isinstance(node_id, str) or not node_id.strip():
        raise InjectionError("candidate_node_id_required", "注入候选缺少非空 node_id")
    if not isinstance(title, str) or not title.strip():
        raise InjectionError("candidate_title_required", "注入候选缺少非空 title")
    category_value = _normalize_category(category)
    if category_value is None:
        category_value = classify_provenance(raw).value
    score_value = score if isinstance(score, (int, float)) and not isinstance(score, bool) else None
    return InjectionCandidate(
        node_id=node_id,
        title=title,
        source_category=category_value,
        score=score_value,
        structure=structure,
    )


def candidate_from_node(
    node: Any,
    *,
    score: float | int | None = None,
    structure: Any = None,
) -> InjectionCandidate:
    """Join an M1 node read model into an injection candidate."""

    node_id = field_of(node, "node_id") or field_of(node, "id")
    title = field_of(node, "title")
    return InjectionCandidate(
        node_id=node_id if isinstance(node_id, str) else "",
        title=title if isinstance(title, str) else "",
        source_category=classify_provenance(node).value,
        score=score,
        structure=structure,
    )
