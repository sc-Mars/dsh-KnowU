"""Injected retrieval policy settings (values come only from the M2 parameter source)."""

from __future__ import annotations

import math
from dataclasses import dataclass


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
