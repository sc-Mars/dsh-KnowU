"""Deterministic text helpers: title normalization, similarity and provenance."""

from __future__ import annotations

import unicodedata
from typing import Any, Mapping

from .params import PolicyParams

_TRAILING_PUNCTUATION = "。．.!！?？;；,，、:：…"
_ASCII_FOLD = str.maketrans(
    {upper: lower for upper, lower in zip("ABCDEFGHIJKLMNOPQRSTUVWXYZ", "abcdefghijklmnopqrstuvwxyz")}
)


def view_get(node: Any, key: str, default: Any = None) -> Any:
    if isinstance(node, Mapping):
        return node.get(key, default)
    return getattr(node, key, default)


def normalize_title(raw: Any, params: PolicyParams) -> str:
    """Frozen order: NFKC -> trim -> whitespace collapse -> trailing punctuation -> ASCII casefold."""

    text = "" if raw is None else str(raw)
    if params.title_nfkc:
        text = unicodedata.normalize("NFKC", text)
    if params.title_trim:
        text = text.strip()
    if params.title_collapse_whitespace:
        text = " ".join(text.split())
    if params.title_strip_trailing_punctuation:
        text = text.rstrip(_TRAILING_PUNCTUATION)
    if params.title_case_fold_latin:
        text = text.translate(_ASCII_FOLD)
    return text


def normalize_body_exact(raw: Any) -> str:
    text = "" if raw is None else str(raw)
    return text.replace("\r\n", "\n").replace("\r", "\n").strip()


def _levenshtein(left: str, right: str) -> int:
    if len(left) < len(right):
        left, right = right, left
    previous = list(range(len(right) + 1))
    for row, char_left in enumerate(left, start=1):
        current = [row]
        for column, char_right in enumerate(right, start=1):
            insert_cost = current[column - 1] + 1
            delete_cost = previous[column] + 1
            substitute_cost = previous[column - 1] + (0 if char_left == char_right else 1)
            current.append(min(insert_cost, delete_cost, substitute_cost))
        previous = current
    return previous[-1]


def string_similarity(left: str, right: str) -> float:
    if not left and not right:
        return 1.0
    longest = max(len(left), len(right))
    if longest == 0:
        return 1.0
    return 1.0 - _levenshtein(left, right) / longest


def title_similarity(left: Any, right: Any, params: PolicyParams) -> float:
    return string_similarity(normalize_title(left, params), normalize_title(right, params))


def body_similarity(left: Any, right: Any) -> float:
    return string_similarity(normalize_body_exact(left), normalize_body_exact(right))


def is_anchor_id(node_id: Any) -> bool:
    return isinstance(node_id, str) and node_id.startswith("anchor:v1:")


def classify_provenance(node: Any) -> str:
    """Mechanical provenance category (contract §4.5); never stored as a new column."""

    kind = str(view_get(node, "source_kind", "") or "").strip().lower()
    mapping = {
        "user": "user_direct",
        "user_confirmed": "user_confirmed",
        "confirmed": "user_confirmed",
        "agent": "agent_inferred",
        "retrieval_event": "agent_inferred",
        "system": "agent_inferred",
        "session": "agent_inferred",
        "import": "external_import",
        "external_import": "external_import",
        "document": "external_import",
    }
    base = mapping.get(kind, "agent_inferred")
    evidence = view_get(node, "evidence", ()) or ()
    if isinstance(evidence, (list, tuple)):
        for item in evidence:
            if not isinstance(item, Mapping) or item.get("kind") != "event":
                continue
            event_id = item.get("event_id")
            if not isinstance(event_id, str):
                continue
            prefix = "user_confirmed:"
            if event_id.startswith(prefix) and event_id[len(prefix):].strip():
                return "user_confirmed"
    return base


def short_id(node_id: Any) -> Any:
    if isinstance(node_id, str) and node_id.startswith("node:"):
        return node_id[len("node:"):]
    return node_id
