"""Feedback policy domain package: T1–T7 tiers, ledger-first application, replay and backfill.

component_id: m2_memory_policy.feedback
change_reason: 承载 v5.1 反馈闭环：T1–T7 分级、U/A/P 统一策略、先账后改账本、确定性回放、P 六来源与历史弱 U 回填。
"""

from .backfill import HistoryBackfillService
from .correction import (
    apply_confirmed_supersede,
    build_merge_supersede_request,
    build_save_supersede_decision,
    correction_candidates,
)
from .p_links import (
    DEFAULT_P_SOURCE,
    P_SOURCE_DESCRIPTIONS,
    P_SOURCES,
    apply_cooccurrence_p_links,
    apply_p_links,
    apply_strongest_path_p_links,
    apply_strongest_result_p_links,
    apply_term_extraction_p_links,
    p_link_evidence,
)
from .policy import plan_feedback
from .replay import rebuild_exposure_state, replay_feedback_ledger
from .service import FeedbackPolicyService, feedback_stats
from .stats import compute_g_t, feedback_coverage
from .tiers import (
    EFFECT_VALUES,
    LEGACY_EFFECT_TO_TIER,
    TIER_DEFAULT_EFFECT,
    TIER_DEFAULT_DIRECTION,
    TIER_DIRECTIONS,
    TIER_LABELS,
    TIER_VALUES,
    resolve_feedback_tier,
)

__all__ = [
    "DEFAULT_P_SOURCE",
    "EFFECT_VALUES",
    "HistoryBackfillService",
    "LEGACY_EFFECT_TO_TIER",
    "P_SOURCES",
    "P_SOURCE_DESCRIPTIONS",
    "TIER_DEFAULT_EFFECT",
    "TIER_DEFAULT_DIRECTION",
    "TIER_DIRECTIONS",
    "TIER_LABELS",
    "TIER_VALUES",
    "FeedbackPolicyService",
    "apply_confirmed_supersede",
    "apply_cooccurrence_p_links",
    "apply_p_links",
    "apply_strongest_path_p_links",
    "apply_strongest_result_p_links",
    "apply_term_extraction_p_links",
    "build_merge_supersede_request",
    "build_save_supersede_decision",
    "compute_g_t",
    "correction_candidates",
    "feedback_coverage",
    "feedback_stats",
    "p_link_evidence",
    "plan_feedback",
    "rebuild_exposure_state",
    "replay_feedback_ledger",
    "resolve_feedback_tier",
]
