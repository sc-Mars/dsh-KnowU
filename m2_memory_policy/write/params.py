"""Typed snapshot of M2 policy parameters resolved from the single parameter source.

No default values live here: every field is read by key from the injected
parameter source (typically ``m2_memory_policy.parameters.ParameterStore``).
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Mapping, Protocol

from m1_memory_core.storage import EdgeComposeParams

PARAMETER_KEYS = (
    "node.title.max_chars",
    "node.body.max_chars",
    "node.reference_text.max_chars",
    "write.title.min_chars",
    "write.title.generic_titles",
    "write.granularity.max_units",
    "write.granularity.min_unit_chars",
    "write.granularity.sentence_delimiters",
    "write.low_quality.min_body_chars",
    "write.low_quality.placeholder_bodies",
    "gate.write.title_specific.level",
    "gate.write.granularity.level",
    "gate.quality.body_equals_title.level",
    "gate.quality.body_too_short.level",
    "gate.quality.body_placeholder.level",
    "gate.pre_write.exact_duplicate.level",
    "gate.pre_write.same_title.level",
    "gate.pre_write.near_title.level",
    "gate.fail_open.enabled",
    "note_taking.require_source",
    "dedupe.title_normalize.nfkc",
    "dedupe.title_normalize.trim",
    "dedupe.title_normalize.collapse_whitespace",
    "dedupe.title_normalize.strip_trailing_punctuation",
    "dedupe.title_normalize.case_fold_latin",
    "dedupe.similarity_threshold",
    "dedupe.max_candidates",
    "dedupe.cross_scene_hint",
    "dedupe.body_similarity_merge_threshold",
    "edge.existence_threshold",
    "edge.edge_floor",
    "edge.create_link.enabled",
    "edge.w_cap",
    "edge.w_cap_ratio",
    "edge.channel_cap.u",
    "edge.channel_cap.a",
    "edge.channel_cap.p",
    "edge.channel_step.u",
    "edge.channel_step.a",
    "edge.channel_step.p",
    "feedback.tier.t1.magnitude",
    "feedback.tier.t2.magnitude",
    "feedback.tier.t3.magnitude",
    "feedback.tier.t4.magnitude",
    "feedback.max_edges_per_update",
    "feedback.attribution.path_decay",
    "feedback.attribution.max_hops",
    "edge.history_u_cap",
    "evo_enabled",
    "edge.evo_consecutive_n",
    "edge.evo_weaken_step",
)

_HARD_RULES = frozenset(
    {
        "write.title_present",
        "write.title_length",
        "write.body_length",
        "write.reference_text_not_body",
        "quality.empty_shell",
        "source.required",
        "source.evidence_required",
        "source.retrieval_event_required",
    }
)

_RULE_LEVEL_FIELDS = {
    "write.title_specific": "title_specific_level",
    "write.granularity": "granularity_level",
    "quality.body_equals_title": "body_equals_title_level",
    "quality.body_too_short": "body_too_short_level",
    "quality.body_placeholder": "body_placeholder_level",
    "pre_write.exact_duplicate": "exact_duplicate_level",
    "pre_write.same_title": "same_title_level",
    "pre_write.near_title": "near_title_level",
}


class ParameterSource(Protocol):
    def get(self, key: str) -> Any: ...


def _read(source: Any, key: str) -> Any:
    getter = getattr(source, "get", None)
    if not callable(getter):
        raise TypeError("parameter source must provide get(key)")
    value = getter(key)
    if value is None:
        raise ValueError(f"parameter source returned no value for {key}")
    return value


def _int(source: Any, key: str) -> int:
    value = _read(source, key)
    if isinstance(value, bool) or not isinstance(value, int):
        raise TypeError(f"{key} must be an integer")
    return value


def _num(source: Any, key: str) -> float:
    value = _read(source, key)
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise TypeError(f"{key} must be a number")
    return float(value)


def _bool(source: Any, key: str) -> bool:
    value = _read(source, key)
    if not isinstance(value, bool):
        raise TypeError(f"{key} must be a boolean")
    return value


def _level(source: Any, key: str) -> str:
    value = _read(source, key)
    if value not in ("block", "warn", "off"):
        raise ValueError(f"{key} must be block|warn|off")
    return value


def _str_tuple(source: Any, key: str) -> tuple[str, ...]:
    value = _read(source, key)
    if not isinstance(value, (list, tuple)) or not all(isinstance(item, str) for item in value):
        raise TypeError(f"{key} must be an array of strings")
    return tuple(value)


@dataclass(frozen=True)
class PolicyParams:
    """Resolved policy values injected into pure policy functions."""

    @classmethod
    def from_source(cls, source: Any) -> "PolicyParams":
        """Read every policy key from the injected parameter source (no fallback defaults)."""

        return resolve_policy_params(source)

    title_max_chars: int
    body_max_chars: int
    reference_text_max_chars: int
    title_min_chars: int
    generic_titles: tuple[str, ...]
    granularity_max_units: int
    granularity_min_unit_chars: int
    granularity_delimiters: tuple[str, ...]
    low_quality_min_body_chars: int
    placeholder_bodies: tuple[str, ...]
    title_specific_level: str
    granularity_level: str
    body_equals_title_level: str
    body_too_short_level: str
    body_placeholder_level: str
    exact_duplicate_level: str
    same_title_level: str
    near_title_level: str
    fail_open_enabled: bool
    note_taking_require_source: bool
    title_nfkc: bool
    title_trim: bool
    title_collapse_whitespace: bool
    title_strip_trailing_punctuation: bool
    title_case_fold_latin: bool
    similarity_threshold: float
    max_candidates: int
    cross_scene_hint: bool
    body_similarity_merge_threshold: float
    existence_threshold: float
    edge_floor: float
    create_link_enabled: bool
    w_cap: float
    w_cap_ratio: float
    cap_u: float
    cap_a: float
    cap_p: float
    step_u: float
    step_a: float
    step_p: float
    tier_t1: float
    tier_t2: float
    tier_t3: float
    tier_t4: float
    max_edges_per_update: int
    attribution_path_decay: float
    attribution_max_hops: int
    history_u_cap: float
    evo_enabled: bool
    evo_consecutive_n: int
    evo_weaken_step: float

    def level_for(self, rule_id: str) -> str:
        if rule_id in _HARD_RULES:
            return "block"
        field = _RULE_LEVEL_FIELDS.get(rule_id)
        if field is None:
            raise KeyError(f"unknown gate rule: {rule_id}")
        return getattr(self, field)

    def channel_cap(self, channel: str) -> float:
        caps = {"U": self.cap_u, "A": self.cap_a, "P": self.cap_p}
        if channel not in caps:
            raise KeyError(channel)
        return caps[channel]

    def channel_step(self, channel: str) -> float:
        steps = {"U": self.step_u, "A": self.step_a, "P": self.step_p}
        if channel not in steps:
            raise KeyError(channel)
        return steps[channel]

    def edge_compose_params(self) -> EdgeComposeParams:
        return EdgeComposeParams(
            w_cap=self.w_cap,
            w_cap_ratio=self.w_cap_ratio,
            cap_u=self.cap_u,
            cap_a=self.cap_a,
            cap_p=self.cap_p,
        )


def resolve_policy_params(source: Any) -> PolicyParams:
    """Read every policy key from the injected parameter source (no fallback defaults)."""

    return PolicyParams(
        title_max_chars=_int(source, "node.title.max_chars"),
        body_max_chars=_int(source, "node.body.max_chars"),
        reference_text_max_chars=_int(source, "node.reference_text.max_chars"),
        title_min_chars=_int(source, "write.title.min_chars"),
        generic_titles=_str_tuple(source, "write.title.generic_titles"),
        granularity_max_units=_int(source, "write.granularity.max_units"),
        granularity_min_unit_chars=_int(source, "write.granularity.min_unit_chars"),
        granularity_delimiters=_str_tuple(source, "write.granularity.sentence_delimiters"),
        low_quality_min_body_chars=_int(source, "write.low_quality.min_body_chars"),
        placeholder_bodies=_str_tuple(source, "write.low_quality.placeholder_bodies"),
        title_specific_level=_level(source, "gate.write.title_specific.level"),
        granularity_level=_level(source, "gate.write.granularity.level"),
        body_equals_title_level=_level(source, "gate.quality.body_equals_title.level"),
        body_too_short_level=_level(source, "gate.quality.body_too_short.level"),
        body_placeholder_level=_level(source, "gate.quality.body_placeholder.level"),
        exact_duplicate_level=_level(source, "gate.pre_write.exact_duplicate.level"),
        same_title_level=_level(source, "gate.pre_write.same_title.level"),
        near_title_level=_level(source, "gate.pre_write.near_title.level"),
        fail_open_enabled=_bool(source, "gate.fail_open.enabled"),
        note_taking_require_source=_bool(source, "note_taking.require_source"),
        title_nfkc=_bool(source, "dedupe.title_normalize.nfkc"),
        title_trim=_bool(source, "dedupe.title_normalize.trim"),
        title_collapse_whitespace=_bool(source, "dedupe.title_normalize.collapse_whitespace"),
        title_strip_trailing_punctuation=_bool(source, "dedupe.title_normalize.strip_trailing_punctuation"),
        title_case_fold_latin=_bool(source, "dedupe.title_normalize.case_fold_latin"),
        similarity_threshold=_num(source, "dedupe.similarity_threshold"),
        max_candidates=_int(source, "dedupe.max_candidates"),
        cross_scene_hint=_bool(source, "dedupe.cross_scene_hint"),
        body_similarity_merge_threshold=_num(source, "dedupe.body_similarity_merge_threshold"),
        existence_threshold=_num(source, "edge.existence_threshold"),
        edge_floor=_num(source, "edge.edge_floor"),
        create_link_enabled=_bool(source, "edge.create_link.enabled"),
        w_cap=_num(source, "edge.w_cap"),
        w_cap_ratio=_num(source, "edge.w_cap_ratio"),
        cap_u=_num(source, "edge.channel_cap.u"),
        cap_a=_num(source, "edge.channel_cap.a"),
        cap_p=_num(source, "edge.channel_cap.p"),
        step_u=_num(source, "edge.channel_step.u"),
        step_a=_num(source, "edge.channel_step.a"),
        step_p=_num(source, "edge.channel_step.p"),
        tier_t1=_num(source, "feedback.tier.t1.magnitude"),
        tier_t2=_num(source, "feedback.tier.t2.magnitude"),
        tier_t3=_num(source, "feedback.tier.t3.magnitude"),
        tier_t4=_num(source, "feedback.tier.t4.magnitude"),
        max_edges_per_update=_int(source, "feedback.max_edges_per_update"),
        attribution_path_decay=_num(source, "feedback.attribution.path_decay"),
        attribution_max_hops=_int(source, "feedback.attribution.max_hops"),
        history_u_cap=_num(source, "edge.history_u_cap"),
        evo_enabled=_bool(source, "evo_enabled"),
        evo_consecutive_n=_int(source, "edge.evo_consecutive_n"),
        evo_weaken_step=_num(source, "edge.evo_weaken_step"),
    )


def params_from_mapping(values: Mapping[str, Any]) -> PolicyParams:
    """Build PolicyParams from an explicit mapping (tests/callers with injected values)."""

    return resolve_policy_params(values)


load_policy_params = resolve_policy_params
