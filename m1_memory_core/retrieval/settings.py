"""Injected retrieval policy settings (values come only from the M2 parameter source)."""

from __future__ import annotations

import math
from dataclasses import dataclass

TASK_KINDS = ("意图", "动作", "对象", "约束", "角色", "风险")


def _require_int(name: str, value: object, minimum: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < minimum:
        raise ValueError(f"{name} must be an integer >= {minimum}")
    return value


def _require_number(name: str, value: object, minimum: float, maximum: float) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(float(value)):
        raise ValueError(f"{name} must be a finite number")
    number = float(value)
    if number < minimum or number > maximum:
        raise ValueError(f"{name} must be within [{minimum}, {maximum}]")
    return number


def _require_bool(name: str, value: object) -> bool:
    if not isinstance(value, bool):
        raise ValueError(f"{name} must be a boolean")
    return value


@dataclass(frozen=True)
class RetrievalSettings:
    """Construction-injected policy values; no business default lives here."""

    # search / fusion / deletion
    semantic_enabled: bool
    result_top_k: int
    max_result_top_k: int
    candidate_top_k: int
    keyword_weight: float
    semantic_weight: float
    min_similarity: float
    query_timeout_ms: int
    embed_batch_size: int
    backfill_batch_size: int
    snippet_head_chars: int
    snippet_tail_chars: int
    action_window_seconds: int
    pending_window_seconds: int
    hint_max_pending: int
    counter_query_enabled: bool
    # reference chain
    reference_slice_max_chars: int
    prefer_natural_boundary: bool
    verify_host: bool
    host_timeout_ms: int
    rebuild_batch_size: int
    # boundary / scope
    anchor_exclusion_enabled: bool
    # model metadata (consistency key only; model layer owns download/load)
    model_id: str
    model_revision: str
    model_precision: str
    model_dim: int
    model_manifest_file: str
    embedding_failure_threshold: int
    embedding_cooldown_ms: int
    embedding_probe_interval_ms: int
    embedding_batch_timeout_ms: int
    # feedback attribution / limits
    exposure_window_seconds: int
    exposure_max_ids: int
    feedback_idempotency_window_seconds: int
    feedback_rate_limit_max_requests: int
    feedback_rate_limit_window_seconds: int
    feedback_max_ids_per_request: int
    # V1: not enabled (M2 key inactive); None means no down-weight is applied.
    cross_scene_weight_factor: float | None
    # v5.1 four retrieval modes (5758), all read from ParameterStore.
    keyword_enabled: bool
    keyword_timeout_ms: int
    time_enabled: bool
    time_window_days: int
    time_decay_per_day: float
    structural_enabled: bool
    structural_max_depth: int
    structural_max_display_paths: int
    structural_up_weight: float
    structural_down_weight: float
    time_weight: float
    structural_weight: float
    # v5.1 supersede chain search (5695/5770/5771)
    supersede_search_enabled: bool
    supersede_search_max_hops: int
    # v5.1 scene soft routing (5760)
    scene_route_enabled: bool
    scene_route_max_fused_scenes: int
    scene_route_current_session_weight: float
    scene_route_cross_scene_enabled: bool
    # v5.1 query optimization / RRF shadow (5761)
    query_opt_enabled: bool
    query_opt_observe: bool
    query_opt_extract_enabled: bool
    query_opt_max_rewrites: int
    query_opt_max_terms: int
    query_opt_per_term_top_k: int
    query_opt_task_fields: tuple[str, ...]
    rrf_k: int

    def __post_init__(self) -> None:
        for name in (
            "result_top_k",
            "max_result_top_k",
            "candidate_top_k",
            "query_timeout_ms",
            "embed_batch_size",
            "backfill_batch_size",
            "action_window_seconds",
            "pending_window_seconds",
            "hint_max_pending",
            "reference_slice_max_chars",
            "host_timeout_ms",
            "rebuild_batch_size",
            "model_dim",
            "embedding_failure_threshold",
            "embedding_cooldown_ms",
            "embedding_probe_interval_ms",
            "embedding_batch_timeout_ms",
            "exposure_window_seconds",
            "exposure_max_ids",
            "feedback_idempotency_window_seconds",
            "feedback_rate_limit_max_requests",
            "feedback_rate_limit_window_seconds",
            "feedback_max_ids_per_request",
            "keyword_timeout_ms",
            "time_window_days",
            "structural_max_depth",
            "structural_max_display_paths",
            "supersede_search_max_hops",
            "scene_route_max_fused_scenes",
            "query_opt_max_rewrites",
            "query_opt_max_terms",
            "query_opt_per_term_top_k",
            "rrf_k",
        ):
            object.__setattr__(self, name, _require_int(name, getattr(self, name), 1))
        if self.candidate_top_k < self.result_top_k:
            raise ValueError("search.candidate.top_k must be >= search.result.top_k")
        if self.max_result_top_k < self.result_top_k:
            raise ValueError("search.result.max_top_k must be >= search.result.top_k")
        for name in ("snippet_head_chars", "snippet_tail_chars"):
            value = getattr(self, name)
            if isinstance(value, bool) or not isinstance(value, int) or value < 0:
                raise ValueError(f"{name} must be an integer >= 0")
        object.__setattr__(
            self,
            "keyword_weight",
            _require_number("search.fusion.keyword_weight", self.keyword_weight, 0.0, 10.0),
        )
        object.__setattr__(
            self,
            "semantic_weight",
            _require_number("search.fusion.semantic_weight", self.semantic_weight, 0.0, 10.0),
        )
        object.__setattr__(
            self,
            "time_weight",
            _require_number("search.fusion.time_weight", self.time_weight, 0.0, 10.0),
        )
        object.__setattr__(
            self,
            "structural_weight",
            _require_number(
                "search.fusion.structural_weight", self.structural_weight, 0.0, 10.0
            ),
        )
        object.__setattr__(
            self,
            "time_decay_per_day",
            _require_number(
                "search.time.decay_per_day", self.time_decay_per_day, 0.0, 1.0
            ),
        )
        for name, label in (
            ("structural_up_weight", "edge.structural.up_weight"),
            ("structural_down_weight", "edge.structural.down_weight"),
        ):
            object.__setattr__(
                self, name, _require_number(label, getattr(self, name), 0.0, 1.0)
            )
        object.__setattr__(
            self,
            "scene_route_current_session_weight",
            _require_number(
                "scene.route.current_session_weight",
                self.scene_route_current_session_weight,
                0.0,
                10.0,
            ),
        )
        for name in (
            "keyword_enabled",
            "time_enabled",
            "structural_enabled",
            "supersede_search_enabled",
            "scene_route_enabled",
            "scene_route_cross_scene_enabled",
            "query_opt_enabled",
            "query_opt_observe",
            "query_opt_extract_enabled",
        ):
            object.__setattr__(self, name, _require_bool(name, getattr(self, name)))
        task_fields = self.query_opt_task_fields
        if isinstance(task_fields, str):
            raise ValueError("search.query_opt.task_fields must be an array of enum labels")
        try:
            normalized_fields = tuple(task_fields)
        except TypeError as exc:
            raise ValueError("search.query_opt.task_fields must be an array of enum labels") from exc
        if (
            not normalized_fields
            or len(normalized_fields) > 6
            or len(set(normalized_fields)) != len(normalized_fields)
            or any(item not in TASK_KINDS for item in normalized_fields)
        ):
            raise ValueError(
                "search.query_opt.task_fields must be 1..6 unique labels from TASK_KINDS"
            )
        object.__setattr__(self, "query_opt_task_fields", normalized_fields)
        object.__setattr__(
            self,
            "min_similarity",
            _require_number("search.semantic.min_similarity", self.min_similarity, 0.0, 1.0),
        )
        if self.cross_scene_weight_factor is not None:
            object.__setattr__(
                self,
                "cross_scene_weight_factor",
                _require_number(
                    "scene.cross_scene_weight_factor", self.cross_scene_weight_factor, 0.0, 1.0
                ),
            )
