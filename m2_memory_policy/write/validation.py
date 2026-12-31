"""Offline structural validation of SourceRef / EvidenceItem (v5.0.0 shapes)."""

from __future__ import annotations

import re
from typing import Any, Mapping

_SHA256_HEX_RE = re.compile(r"^[0-9a-f]{64}$")


def is_non_empty_str(value: Any) -> bool:
    return isinstance(value, str) and bool(value.strip())


def is_valid_source_ref(value: Any) -> bool:
    if not isinstance(value, Mapping):
        return False
    kind = value.get("kind")
    if kind == "pointer":
        for key in ("host", "session", "turn"):
            if not is_non_empty_str(value.get(key)):
                return False
        offset = value.get("offset")
        if not isinstance(offset, Mapping):
            return False
        start = offset.get("start")
        end = offset.get("end")
        if isinstance(start, bool) or not isinstance(start, int):
            return False
        if isinstance(end, bool) or not isinstance(end, int):
            return False
        if start < 0 or end <= start:
            return False
        digest = value.get("sha256")
        return isinstance(digest, str) and bool(_SHA256_HEX_RE.match(digest))
    if kind == "uri":
        uri = value.get("uri")
        if not is_non_empty_str(uri):
            return False
        return not any(char.isspace() for char in uri.strip())
    if kind == "event":
        return is_non_empty_str(value.get("event_id"))
    return False


def is_valid_evidence_item(value: Any, reference_text: Any = None) -> bool:
    if not isinstance(value, Mapping):
        return False
    kind = value.get("kind")
    if kind == "reference_text":
        return is_non_empty_str(reference_text)
    if kind == "observation":
        # Length bound (<=2000) is enforced by the M1 storage validator at persistence time.
        return is_non_empty_str(value.get("note"))
    if kind == "citation":
        return is_valid_source_ref(value.get("source_ref"))
    if kind == "event":
        return is_non_empty_str(value.get("event_id"))
    return False


def is_valid_evidence_list(values: Any, reference_text: Any = None, *, require_non_empty: bool = True) -> bool:
    if not isinstance(values, (list, tuple)):
        return False
    if require_non_empty and len(values) < 1:
        return False
    return all(is_valid_evidence_item(item, reference_text) for item in values)


def has_event_source(source_refs: Any) -> bool:
    if not isinstance(source_refs, (list, tuple)):
        return False
    for item in source_refs:
        if isinstance(item, Mapping) and item.get("kind") == "event" and is_non_empty_str(item.get("event_id")):
            return True
    return False
