"""Load the injection policy from the single injected M2 parameter source."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Protocol

from .errors import InjectionError
from .types import SourceCategory


class ParameterSource(Protocol):
    """Structural port satisfied by ParameterStore and test doubles."""

    def get(self, key: str) -> Any: ...


class InjectionConfigurationError(InjectionError):
    """Injected parameter value is missing or malformed for injection policy."""


@dataclass(frozen=True)
class TitleNormalizeFlags:
    nfkc: bool
    trim: bool
    collapse_whitespace: bool
    strip_trailing_punctuation: bool
    case_fold_latin: bool


@dataclass(frozen=True)
class InjectionPolicy:
    max_titles: int
    source_allow: tuple[str, ...]
    visible_enabled: bool
    session_summary_enabled: bool
    anchor_exclusion_enabled: bool
    dedupe_window_scope: str
    dedupe_window_turns: int
    max_seen_ids: int
    title_normalize: TitleNormalizeFlags
    feedback_exposure_window_seconds: int

    @classmethod
    def from_parameters(cls, parameters: ParameterSource) -> "InjectionPolicy":
        return load_injection_policy(parameters)


def _require_bool(parameters: ParameterSource, key: str) -> bool:
    value = parameters.get(key)
    if not isinstance(value, bool):
        raise InjectionConfigurationError("invalid_parameter", f"参数 {key} 必须是布尔值")
    return value


def _require_int(parameters: ParameterSource, key: str) -> int:
    value = parameters.get(key)
    if not isinstance(value, int) or isinstance(value, bool):
        raise InjectionConfigurationError("invalid_parameter", f"参数 {key} 必须是整数")
    return value


def _require_str(parameters: ParameterSource, key: str) -> str:
    value = parameters.get(key)
    if not isinstance(value, str):
        raise InjectionConfigurationError("invalid_parameter", f"参数 {key} 必须是字符串")
    return value


def _require_source_allow(parameters: ParameterSource, key: str) -> tuple[str, ...]:
    value = parameters.get(key)
    if not isinstance(value, (list, tuple)):
        raise InjectionConfigurationError("invalid_parameter", f"参数 {key} 必须是来源类别数组")
    allowed = {category.value for category in SourceCategory}
    result: list[str] = []
    for item in value:
        if not isinstance(item, str) or item not in allowed:
            raise InjectionConfigurationError("invalid_parameter", f"参数 {key} 含非法来源类别：{item!r}")
        result.append(item)
    if not result or len(set(result)) != len(result):
        raise InjectionConfigurationError("invalid_parameter", f"参数 {key} 必须非空且元素唯一")
    return tuple(result)


def load_injection_policy(parameters: ParameterSource) -> InjectionPolicy:
    max_titles = _require_int(parameters, "inject.max_titles")
    window_turns = _require_int(parameters, "inject.dedupe.window_turns")
    max_seen_ids = _require_int(parameters, "inject.dedupe.max_seen_ids")
    exposure_window = _require_int(parameters, "feedback.exposure.window_seconds")
    if max_titles < 1:
        raise InjectionConfigurationError("invalid_parameter", "inject.max_titles 必须 >= 1")
    if window_turns < 1:
        raise InjectionConfigurationError("invalid_parameter", "inject.dedupe.window_turns 必须 >= 1")
    if max_seen_ids < 1:
        raise InjectionConfigurationError("invalid_parameter", "inject.dedupe.max_seen_ids 必须 >= 1")
    if exposure_window < 1:
        raise InjectionConfigurationError(
            "invalid_parameter", "feedback.exposure.window_seconds 必须 >= 1"
        )
    window_scope = _require_str(parameters, "inject.dedupe.window_scope")
    if window_scope not in ("session", "turns"):
        raise InjectionConfigurationError("invalid_parameter", "inject.dedupe.window_scope 只能是 session 或 turns")
    title_normalize = TitleNormalizeFlags(
        nfkc=_require_bool(parameters, "dedupe.title_normalize.nfkc"),
        trim=_require_bool(parameters, "dedupe.title_normalize.trim"),
        collapse_whitespace=_require_bool(parameters, "dedupe.title_normalize.collapse_whitespace"),
        strip_trailing_punctuation=_require_bool(
            parameters, "dedupe.title_normalize.strip_trailing_punctuation"
        ),
        case_fold_latin=_require_bool(parameters, "dedupe.title_normalize.case_fold_latin"),
    )
    return InjectionPolicy(
        max_titles=max_titles,
        source_allow=_require_source_allow(parameters, "inject.source_allow"),
        visible_enabled=_require_bool(parameters, "inject.visible_enabled"),
        session_summary_enabled=_require_bool(parameters, "inject.session_summary.enabled"),
        anchor_exclusion_enabled=_require_bool(parameters, "inject.anchor_exclusion_enabled"),
        dedupe_window_scope=window_scope,
        dedupe_window_turns=window_turns,
        max_seen_ids=max_seen_ids,
        title_normalize=title_normalize,
        feedback_exposure_window_seconds=exposure_window,
    )
