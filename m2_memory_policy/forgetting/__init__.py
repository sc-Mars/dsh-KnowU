"""Forgetting / silence / recovery policy package (v5.1.0, T-1830).

Public entry points:

* :class:`ForgettingService` — drop-in ledger-first feedback service that appends
  silent-zero transitions to the same atomic transaction as T1–T7 channel actions.
* :func:`resolve_forgetting_params` / :class:`ForgettingParams` — typed view of the
  forgetting-related registry keys (no defaults live in code).
* pure helpers re-exported from :mod:`.policy` for tests and observability callers.

component_id: m2_memory_policy.forgetting
change_reason: 承载 v5.1 遗忘与静默：弱化后静默置零、低权审计、正向恢复与同事务账本轨迹。
"""

from .policy import (
    CHANNELS,
    SIGNAL_ADOPTION,
    SIGNAL_EXPOSURE_UNADOPTED,
    SIGNAL_NOOP,
    SIGNAL_STRONG_NEGATIVE,
    SIGNAL_UNEXPOSED_SILENCE,
    ForgettingParams,
    classify_signal,
    compose_forgetting_weight,
    exists_at_weight,
    restore_candidates,
    resolve_forgetting_params,
    retrieval_candidate_at_weight,
    silence_candidates,
    silence_deltas,
    silent_boundary_met,
    weakening_deltas,
)
from .service import ForgettingService

__all__ = [
    "CHANNELS",
    "ForgettingParams",
    "ForgettingService",
    "SIGNAL_ADOPTION",
    "SIGNAL_EXPOSURE_UNADOPTED",
    "SIGNAL_NOOP",
    "SIGNAL_STRONG_NEGATIVE",
    "SIGNAL_UNEXPOSED_SILENCE",
    "classify_signal",
    "compose_forgetting_weight",
    "exists_at_weight",
    "resolve_forgetting_params",
    "restore_candidates",
    "retrieval_candidate_at_weight",
    "silence_candidates",
    "silence_deltas",
    "silent_boundary_met",
    "weakening_deltas",
]
