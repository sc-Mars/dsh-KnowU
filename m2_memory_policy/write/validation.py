"""Offline structural validation of SourceRef / EvidenceItem (v5.0.0 shapes).

v5.1.2 (KU-PRD-C-6031): validation now returns field-level *issues* with a
machine-readable ``code`` and JSON ``path`` (plus ``index``/``allowed``/
``expected`` where relevant) so the write gate can report why an evidence list
was rejected.  The legacy boolean helpers are kept as thin wrappers.
"""

from __future__ import annotations

import re
from typing import Any, Mapping

_SHA256_HEX_RE = re.compile(r"^[0-9a-f]{64}$")
EVIDENCE_KINDS: tuple[str, ...] = ("observation", "citation", "event", "reference_text")
_SOURCE_REF_KINDS: tuple[str, ...] = ("pointer", "uri", "event")


def is_non_empty_str(value: Any) -> bool:
    return isinstance(value, str) and bool(value.strip())


def _issue(code: str, path: str, message: str, **extra: Any) -> dict[str, Any]:
    issue: dict[str, Any] = {"code": code, "path": path, "message": message}
    if "index" in extra:
        issue["index"] = extra.pop("index")
    issue.update(extra)
    return issue


def _required_str_issue(
    value: Any, *, path: str, label: str, index: int | None = None
) -> dict[str, Any] | None:
    extra = {"index": index} if index is not None else {}
    if value is None or (isinstance(value, str) and not value.strip()):
        return _issue(
            "missing_required_field",
            path,
            f"{path} 缺失或为空白（{label} 必填）",
            **extra,
        )
    if not isinstance(value, str):
        return _issue(
            "invalid_type",
            path,
            f"{path} 类型非法（{label} 需为字符串）",
            expected="string",
            **extra,
        )
    return None


def validate_source_ref(value: Any, path: str = "source_ref") -> list[dict[str, Any]]:
    """Field-level SourceRef diagnostics (``pointer`` / ``uri`` / ``event``)."""

    if not isinstance(value, Mapping):
        return [_issue("invalid_type", path, f"{path} 不是对象（需为对象）", expected="object")]
    kind = value.get("kind")
    if kind not in _SOURCE_REF_KINDS:
        if kind is None or (isinstance(kind, str) and not kind.strip()):
            return [
                _issue(
                    "missing_required_field",
                    f"{path}.kind",
                    f"{path}.kind 缺失或为空白（允许 {'/'.join(_SOURCE_REF_KINDS)}）",
                    allowed=list(_SOURCE_REF_KINDS),
                )
            ]
        return [
            _issue(
                "invalid_value",
                f"{path}.kind",
                f"{path}.kind 非法：{kind!r}（允许 {'/'.join(_SOURCE_REF_KINDS)}）",
                allowed=list(_SOURCE_REF_KINDS),
            )
        ]
    if kind == "pointer":
        issues: list[dict[str, Any]] = []
        for key in ("host", "session", "turn"):
            problem = _required_str_issue(
                value.get(key), path=f"{path}.{key}", label=key
            )
            if problem is not None:
                issues.append(problem)
        offset = value.get("offset")
        if offset is None:
            issues.append(
                _issue(
                    "missing_required_field",
                    f"{path}.offset",
                    f"{path}.offset 缺失或为空白（pointer 需提供 offset.start/end）",
                )
            )
        elif not isinstance(offset, Mapping):
            issues.append(
                _issue(
                    "invalid_type",
                    f"{path}.offset",
                    f"{path}.offset 类型非法（需为对象）",
                    expected="object",
                )
            )
        else:
            start = offset.get("start")
            end = offset.get("end")
            offsets_valid = True
            for key, val in (("start", start), ("end", end)):
                field_path = f"{path}.offset.{key}"
                if val is None:
                    offsets_valid = False
                    issues.append(
                        _issue(
                            "missing_required_field",
                            field_path,
                            f"{field_path} 缺失或为空白（需为整数）",
                            expected="integer",
                        )
                    )
                elif isinstance(val, bool) or not isinstance(val, int):
                    offsets_valid = False
                    issues.append(
                        _issue(
                            "invalid_type",
                            field_path,
                            f"{field_path} 类型非法（需为整数）",
                            expected="integer",
                        )
                    )
            if offsets_valid and (start < 0 or end <= start):
                issues.append(
                    _issue(
                        "offset_range_invalid",
                        f"{path}.offset",
                        f"{path}.offset 范围非法（start={start} 须 >=0 且 end={end} > start）",
                        start=start,
                        end=end,
                    )
                )
        digest = value.get("sha256")
        if digest is None or (isinstance(digest, str) and not digest.strip()):
            issues.append(
                _issue(
                    "missing_required_field",
                    f"{path}.sha256",
                    f"{path}.sha256 缺失或为空白（需为 64 位十六进制）",
                )
            )
        elif not isinstance(digest, str):
            issues.append(
                _issue(
                    "invalid_type",
                    f"{path}.sha256",
                    f"{path}.sha256 类型非法（需为字符串）",
                    expected="string",
                )
            )
        elif not _SHA256_HEX_RE.match(digest):
            issues.append(
                _issue(
                    "invalid_format",
                    f"{path}.sha256",
                    f"{path}.sha256 格式非法（需为 64 位小写十六进制）",
                    expected="sha256_hex",
                )
            )
        return issues
    if kind == "uri":
        uri = value.get("uri")
        problem = _required_str_issue(uri, path=f"{path}.uri", label="uri")
        if problem is not None:
            return [problem]
        if any(char.isspace() for char in uri.strip()):
            return [
                _issue(
                    "uri_contains_whitespace",
                    f"{path}.uri",
                    f"{path}.uri 含空白字符",
                )
            ]
        return []
    # kind == "event"
    problem = _required_str_issue(
        value.get("event_id"), path=f"{path}.event_id", label="event_id"
    )
    return [problem] if problem is not None else []


def validate_evidence_item(
    value: Any,
    path: str = "evidence",
    index: int | None = None,
    reference_text: Any = None,
) -> list[dict[str, Any]]:
    """Field-level EvidenceItem diagnostics with a precise JSON path."""

    extra = {"index": index} if index is not None else {}
    if not isinstance(value, Mapping):
        return [
            _issue(
                "not_an_object",
                path,
                f"{path} 不是对象（需为对象）",
                expected="object",
                **extra,
            )
        ]
    kind = value.get("kind")
    if kind not in EVIDENCE_KINDS:
        if kind is None or (isinstance(kind, str) and not kind.strip()):
            return [
                _issue(
                    "unknown_kind",
                    f"{path}.kind",
                    f"{path}.kind 缺失（允许：{'、'.join(EVIDENCE_KINDS)}）",
                    allowed=list(EVIDENCE_KINDS),
                    **extra,
                )
            ]
        return [
            _issue(
                "unknown_kind",
                f"{path}.kind",
                f"{path}.kind 未知：{kind!r}（允许：{'、'.join(EVIDENCE_KINDS)}）",
                allowed=list(EVIDENCE_KINDS),
                **extra,
            )
        ]
    if kind == "reference_text":
        if not is_non_empty_str(reference_text):
            return [
                _issue(
                    "reference_text_unavailable",
                    path,
                    f"{path} 引用原文不可用（卡片缺少 reference_text）",
                    **extra,
                )
            ]
        return []
    if kind == "observation":
        note = value.get("note")
        if note is None or (isinstance(note, str) and not note.strip()):
            return [
                _issue(
                    "observation.note_missing_or_blank",
                    f"{path}.note",
                    f"{path}.note 缺失或为空白（observation 需要非空 note）",
                    **extra,
                )
            ]
        if not isinstance(note, str):
            return [
                _issue(
                    "invalid_type",
                    f"{path}.note",
                    f"{path}.note 类型非法（需为字符串）",
                    expected="string",
                    **extra,
                )
            ]
        return []
    if kind == "citation":
        issues = validate_source_ref(value.get("source_ref"), f"{path}.source_ref")
        if index is not None:
            for item in issues:
                item["index"] = index
        return issues
    # kind == "event"
    event_id = value.get("event_id")
    if event_id is None or (isinstance(event_id, str) and not event_id.strip()):
        return [
            _issue(
                "event_id_missing_or_blank",
                f"{path}.event_id",
                f"{path}.event_id 缺失或为空白（event 需要非空 event_id）",
                **extra,
            )
        ]
    if not isinstance(event_id, str):
        return [
            _issue(
                "invalid_type",
                f"{path}.event_id",
                f"{path}.event_id 类型非法（需为字符串）",
                expected="string",
                **extra,
            )
        ]
    return []


def _first_message(issues: list[dict[str, Any]], fallback: str) -> str:
    for item in issues:
        message = item.get("message")
        if isinstance(message, str) and message.strip():
            return message
    return fallback


def validate_evidence_list(
    values: Any,
    reference_text: Any = None,
    *,
    provided: bool = True,
) -> dict[str, Any]:
    """List-level evidence validation returning ``state`` + ``issues``.

    ``state`` is one of ``missing`` (not provided or empty array),
    ``invalid`` (explicit non-array or any invalid item) or ``ok``.
    """

    if not provided:
        issue = _issue(
            "missing_or_empty",
            "evidence",
            "缺少证据 evidence：evidence 缺失或为空数组",
        )
        return {"state": "missing", "issues": [issue], "message": issue["message"]}
    if not isinstance(values, (list, tuple)):
        issue = _issue(
            "not_an_array",
            "evidence",
            "evidence 不是数组（需为数组；显式非数组按 evidence_invalid 处理）",
            expected="array",
        )
        return {"state": "invalid", "issues": [issue], "message": issue["message"]}
    if len(values) == 0:
        issue = _issue(
            "missing_or_empty",
            "evidence",
            "缺少证据 evidence：evidence 缺失或为空数组",
        )
        return {"state": "missing", "issues": [issue], "message": issue["message"]}
    issues: list[dict[str, Any]] = []
    for index, item in enumerate(values):
        issues.extend(validate_evidence_item(item, f"evidence[{index}]", index, reference_text))
    if issues:
        return {
            "state": "invalid",
            "issues": issues,
            "message": _first_message(issues, "证据不可解析"),
        }
    return {"state": "ok", "issues": [], "message": ""}


def is_valid_source_ref(value: Any) -> bool:
    return not validate_source_ref(value)


def is_valid_evidence_item(value: Any, reference_text: Any = None) -> bool:
    return not validate_evidence_item(value, "evidence", 0, reference_text)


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


__all__ = [
    "EVIDENCE_KINDS",
    "has_event_source",
    "is_non_empty_str",
    "is_valid_evidence_item",
    "is_valid_evidence_list",
    "is_valid_source_ref",
    "validate_evidence_item",
    "validate_evidence_list",
    "validate_source_ref",
]
