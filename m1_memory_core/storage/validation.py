"""Validation helpers for contract-frozen JSON structures and field constraints."""

from __future__ import annotations

import re
from typing import Any, Mapping, Sequence

from .clock import parse_rfc3339_utc
from .pure import ANCHOR_TITLES

EVIDENCE_NOTE_MAX_CHARS = 2000
INDEX_REF_MAX_CHARS = 128
SHA256_HEX_RE = re.compile(r"^[0-9a-f]{64}$")
ANCHOR_ID_RE = re.compile(r"^anchor:v1:(scene|session|ide|global):[0-9a-f]{32}$")
ANCHOR_PREFIX = "anchor:v1:"
SOURCE_REF_KINDS = ("pointer", "uri", "event")
EVIDENCE_KINDS = ("reference_text", "observation", "citation", "event")
POLARITIES = ("positive", "negative", "neutral", "none")
NODE_STATUSES = ("active", "archived", "rejected")
EDGE_TYPES = ("related", "structural", "supersede")
EDGE_STATUSES = ("active", "archived")


class FieldValidationError(ValueError):
    def __init__(self, field: str, message: str) -> None:
        super().__init__(message)
        self.field = field


def _non_empty_str(field: str, value: Any) -> str:
    if not isinstance(value, str) or not value.strip():
        raise FieldValidationError(field, f"{field} must be a non-empty string")
    return value


def validate_original_pointer(item: Any, field: str = "original_pointer") -> Mapping[str, Any]:
    if not isinstance(item, Mapping):
        raise FieldValidationError(field, f"{field} must be an object")
    for key in ("host", "session", "turn"):
        _non_empty_str(f"{field}.{key}", item.get(key))
    offset = item.get("offset")
    if not isinstance(offset, Mapping):
        raise FieldValidationError(f"{field}.offset", "offset must be an object")
    start, end = offset.get("start"), offset.get("end")
    if isinstance(start, bool) or not isinstance(start, int) or start < 0:
        raise FieldValidationError(f"{field}.offset.start", "start must be an integer >= 0")
    if isinstance(end, bool) or not isinstance(end, int) or end <= start:
        raise FieldValidationError(f"{field}.offset.end", "end must be an integer > start")
    digest = item.get("sha256")
    if not isinstance(digest, str) or not SHA256_HEX_RE.match(digest):
        raise FieldValidationError(f"{field}.sha256", "sha256 must be 64 lowercase hex characters")
    return item


def validate_source_ref(item: Any, field: str = "source_ref") -> Mapping[str, Any]:
    if not isinstance(item, Mapping):
        raise FieldValidationError(field, f"{field} must be an object")
    kind = item.get("kind")
    if kind not in SOURCE_REF_KINDS:
        raise FieldValidationError(f"{field}.kind", f"kind must be one of {SOURCE_REF_KINDS}")
    if kind == "pointer":
        validate_original_pointer(item, field)
    elif kind == "uri":
        _non_empty_str(f"{field}.uri", item.get("uri"))
    else:
        _non_empty_str(f"{field}.event_id", item.get("event_id"))
    return item


def validate_evidence_item(
    item: Any,
    field: str = "evidence",
    *,
    node_reference_text: str | None = None,
    node_context: bool = True,
) -> Mapping[str, Any]:
    if not isinstance(item, Mapping):
        raise FieldValidationError(field, f"{field} item must be an object")
    kind = item.get("kind")
    if kind not in EVIDENCE_KINDS:
        raise FieldValidationError(f"{field}.kind", f"kind must be one of {EVIDENCE_KINDS}")
    if kind == "reference_text":
        if node_context and not (isinstance(node_reference_text, str) and node_reference_text.strip()):
            raise FieldValidationError(field, "reference_text evidence requires a non-empty node reference_text")
    elif kind == "observation":
        note = _non_empty_str(f"{field}.note", item.get("note"))
        if len(note.strip()) > EVIDENCE_NOTE_MAX_CHARS:
            raise FieldValidationError(f"{field}.note", f"note must be <= {EVIDENCE_NOTE_MAX_CHARS} characters")
    elif kind == "citation":
        validate_source_ref(item.get("source_ref"), f"{field}.source_ref")
    else:
        _non_empty_str(f"{field}.event_id", item.get("event_id"))
    return item


def validate_source_refs(items: Sequence[Any], field: str = "source_refs") -> list[Mapping[str, Any]]:
    if isinstance(items, (str, bytes)) or not isinstance(items, Sequence) or len(items) < 1:
        raise FieldValidationError(field, f"{field} must be a non-empty array")
    return [validate_source_ref(item, f"{field}[{index}]") for index, item in enumerate(items)]


def validate_evidence(
    items: Sequence[Any],
    field: str = "evidence",
    *,
    node_reference_text: str | None = None,
    node_context: bool = True,
    require_non_empty: bool = True,
) -> list[Mapping[str, Any]]:
    if isinstance(items, (str, bytes)) or not isinstance(items, Sequence):
        raise FieldValidationError(field, f"{field} must be an array")
    if require_non_empty and len(items) < 1:
        raise FieldValidationError(field, f"{field} must be non-empty")
    return [
        validate_evidence_item(
            item,
            f"{field}[{index}]",
            node_reference_text=node_reference_text,
            node_context=node_context,
        )
        for index, item in enumerate(items)
    ]


def validate_original_index_refs(items: Sequence[Any], field: str = "original_index_refs") -> list[str]:
    if isinstance(items, (str, bytes)) or not isinstance(items, Sequence):
        raise FieldValidationError(field, f"{field} must be an array")
    result: list[str] = []
    for index, item in enumerate(items):
        if not isinstance(item, str) or not item.strip() or len(item) > INDEX_REF_MAX_CHARS:
            raise FieldValidationError(
                f"{field}[{index}]", f"index ref must be a non-empty string <= {INDEX_REF_MAX_CHARS} characters"
            )
        result.append(item)
    return result


def validate_anchor_identity(node_id: str, title: str, content_tag: str | None) -> None:
    if not isinstance(node_id, str) or not node_id.strip():
        raise FieldValidationError("id", "id must be a non-empty string")
    if node_id.startswith(ANCHOR_PREFIX):
        match = ANCHOR_ID_RE.match(node_id)
        if not match:
            raise FieldValidationError("id", "anchor id must match anchor:v1:<kind>:<32 lowercase hex>")
        kind = match.group(1)
        if title != ANCHOR_TITLES[kind]:
            raise FieldValidationError("title", f"anchor title must be '{ANCHOR_TITLES[kind]}'")
        if content_tag is not None:
            raise FieldValidationError("type", "anchor content tag type must be NULL")


def validate_utc_timestamp(value: Any, field: str) -> str:
    if not isinstance(value, str):
        raise FieldValidationError(field, f"{field} must be an RFC3339 UTC string")
    try:
        parse_rfc3339_utc(value)
    except ValueError as exc:
        raise FieldValidationError(field, str(exc)) from exc
    return value


def validate_polarity(value: Any, field: str = "polarity") -> str:
    if value not in POLARITIES:
        raise FieldValidationError(field, f"polarity must be one of {POLARITIES}")
    return value
