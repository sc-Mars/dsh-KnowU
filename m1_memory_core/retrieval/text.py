"""Pure text helpers: code-point snippets, FTS terms, pointer/index-ref and slice rules."""

from __future__ import annotations

import re
import unicodedata
from typing import Any, Mapping

from ..storage import canonical_json, sha256_hex
from .errors import RetrievalError

_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
_HEX32_PREFIX_RE = re.compile(r"^[0-9a-f]{32}")
_ELLIPSIS = "\u2026"
_SOURCE_PRIORITY = ("reference_text", "body", "title")
_FTS_COLUMNS = {
    "title": "title_idx",
    "body": "body_idx",
    "reference_text": "ref_idx",
}
_MODE_LABELS = {
    "keyword": "关键词检索",
    "semantic": "语义检索",
    "keyword+semantic": "关键词+语义检索",
}


def _is_cjk(ch: str) -> bool:
    return ch.isalnum() and unicodedata.east_asian_width(ch) in ("W", "F")


def segment_text(text: str) -> str:
    """Prepare FTS input: separate wide/CJK characters so unicode61 yields per-char tokens."""

    pieces: list[str] = []
    for ch in text:
        if _is_cjk(ch):
            pieces.append(" ")
            pieces.append(ch)
            pieces.append(" ")
        else:
            pieces.append(ch)
    return "".join(pieces)


def _segment_tokens(segment: str) -> list[str]:
    tokens: list[str] = []
    word: list[str] = []

    def flush() -> None:
        if word:
            tokens.append("".join(word))
            word.clear()

    for ch in segment:
        if _is_cjk(ch):
            flush()
            tokens.append(ch)
        elif ch.isalnum():
            word.append(ch)
        else:
            flush()
    flush()
    return tokens


def extract_query_phrases(query: str) -> list[str]:
    phrases: list[str] = []
    for segment in query.split():
        tokens = _segment_tokens(segment)
        if tokens:
            phrases.append(" ".join(tokens))
    return phrases


def build_match_expr(query: str) -> str:
    phrases = extract_query_phrases(query)
    if not phrases:
        return ""
    return " AND ".join(f'"{phrase}"' for phrase in phrases)


def extract_terms(query: str) -> tuple[str, ...]:
    """Query-side keyword forms (whitespace segments) used only for full-tier P-link B ends."""

    seen: set[str] = set()
    ordered: list[str] = []
    for segment in query.split():
        term = segment.strip()
        if term and any(ch.isalnum() for ch in term) and term not in seen:
            seen.add(term)
            ordered.append(term)
    return tuple(ordered)


def column_match_expr(column: str, query: str) -> str:
    expr = build_match_expr(query)
    if not expr:
        return ""
    return f"{column} : ({expr})"


def fts_column(field: str) -> str:
    return _FTS_COLUMNS[field]


def render_preview(text: str, head: int, tail: int) -> str:
    """RR-TIER-05 frozen truncation over Unicode code points."""

    if isinstance(head, bool) or not isinstance(head, int) or head < 0:
        raise ValueError("head must be an integer >= 0")
    if isinstance(tail, bool) or not isinstance(tail, int) or tail < 0:
        raise ValueError("tail must be an integer >= 0")
    length = len(text)
    if length <= head + tail:
        return text
    if head == 0:
        if tail == 0:
            return ""
        return text[length - tail :]
    if tail == 0:
        return text[:head]
    return text[:head] + _ELLIPSIS + text[length - tail :]


def mode_for_channels(channels: list[str] | tuple[str, ...]) -> tuple[str, str]:
    has_keyword = "keyword" in channels
    has_semantic = "semantic" in channels
    if has_keyword and has_semantic:
        mode = "keyword+semantic"
    elif has_semantic:
        mode = "semantic"
    else:
        mode = "keyword"
    return mode, _MODE_LABELS[mode]


def source_field_priority() -> tuple[str, ...]:
    return _SOURCE_PRIORITY


def build_simple_tier(
    *,
    text: str,
    source_field: str,
    channels: list[str] | tuple[str, ...],
    head: int,
    tail: int,
) -> dict[str, Any]:
    mode, label = mode_for_channels(channels)
    preview = render_preview(text, head, tail)
    return {
        "retrieval_mode": mode,
        "retrieval_mode_label": label,
        "source_field": source_field,
        "preview": preview,
        "rendered": f"{label}：{preview}",
    }


def validate_pointer(pointer: Any) -> dict[str, Any]:
    """Validate an OriginalPointer and return a normalized copy (extra keys preserved)."""

    if not isinstance(pointer, Mapping):
        raise RetrievalError("reference_pointer_invalid", "reference pointer must be an object")
    for key in ("host", "session", "turn"):
        value = pointer.get(key)
        if not isinstance(value, str) or not value.strip():
            raise RetrievalError(
                "reference_pointer_invalid", f"pointer.{key} must be a non-empty string"
            )
    offset = pointer.get("offset")
    if not isinstance(offset, Mapping):
        raise RetrievalError("reference_pointer_invalid", "pointer.offset must be an object")
    start, end = offset.get("start"), offset.get("end")
    if isinstance(start, bool) or not isinstance(start, int) or start < 0:
        raise RetrievalError("reference_pointer_invalid", "pointer.offset.start must be an integer >= 0")
    if isinstance(end, bool) or not isinstance(end, int) or end <= start:
        raise RetrievalError(
            "reference_pointer_invalid", "pointer.offset.end must be an integer > start"
        )
    digest = pointer.get("sha256")
    if not isinstance(digest, str) or not _SHA256_RE.match(digest):
        raise RetrievalError(
            "reference_pointer_invalid", "pointer.sha256 must be 64 lowercase hex characters"
        )
    normalized = dict(pointer)
    normalized["offset"] = {"start": start, "end": end}
    return normalized


def canonical_pointer(pointer: Mapping[str, Any]) -> dict[str, Any]:
    validated = validate_pointer(pointer)
    return {
        "host": validated["host"],
        "session": validated["session"],
        "turn": validated["turn"],
        "offset": {
            "start": validated["offset"]["start"],
            "end": validated["offset"]["end"],
        },
        "sha256": validated["sha256"],
    }


def build_original_index_ref(pointer: Mapping[str, Any]) -> str:
    """Deterministic node-level reference index id: orig:v1:<32 lowercase hex>."""

    digest = sha256_hex(canonical_json(canonical_pointer(pointer)))
    match = _HEX32_PREFIX_RE.match(digest)
    if match is None:
        raise RetrievalError("reference_pointer_invalid", "could not derive reference index id")
    return "orig:v1:" + match.group(0)


def plan_reference_slice(
    host_text: str,
    *,
    start: int,
    max_chars: int,
    prefer_natural_boundary: bool,
) -> dict[str, Any]:
    """Slice one hit span in code points before creating the pointer (RR-REF-04)."""

    if not isinstance(host_text, str):
        raise ValueError("host_text must be a string")
    if isinstance(start, bool) or not isinstance(start, int) or start < 0:
        raise ValueError("start must be an integer >= 0")
    if isinstance(max_chars, bool) or not isinstance(max_chars, int) or max_chars < 1:
        raise ValueError("max_chars must be an integer >= 1")
    remaining = host_text[start:]
    if len(remaining) <= max_chars:
        chosen = remaining
    else:
        window = remaining[:max_chars]
        chosen = window
        if prefer_natural_boundary:
            boundary = window.rfind("\n")
            if boundary > 0:
                chosen = window[: boundary + 1]
    return {
        "text": chosen,
        "offset": {"start": start, "end": start + len(chosen)},
        "sha256": sha256_hex(chosen),
    }
