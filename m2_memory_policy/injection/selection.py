"""Pure seven-step injection selection pipeline (INJ-02 .. INJ-11)."""

from __future__ import annotations

from dataclasses import replace
from typing import Any, Iterable, Mapping

from .errors import InjectionError
from .ids import is_anchor_id
from .normalize import normalize_title
from .policy import InjectionConfigurationError, InjectionPolicy
from .provenance import coerce_candidate
from .render import format_session_summary
from .types import (
    DRILL_HINT,
    InjectionBlock,
    InjectionContext,
    InjectionResult,
    InjectionSelection,
    InjectionStats,
    SelectedCandidate,
    SessionCounts,
)


def _resolve_policy(policy: Any) -> InjectionPolicy:
    if isinstance(policy, InjectionPolicy):
        return policy
    if callable(getattr(policy, "get", None)):
        return InjectionPolicy.from_parameters(policy)
    raise InjectionConfigurationError(
        "invalid_parameter_source", "policy 必须是 InjectionPolicy 或参数源"
    )


def _context_value(context: Any, name: str, default: Any) -> Any:
    if isinstance(context, Mapping):
        return context.get(name, default)
    return getattr(context, name, default)


def _as_tuple(value: Any) -> tuple[str, ...]:
    if value is None:
        return ()
    if isinstance(value, str):
        return (value,)
    return tuple(value)


def _coerce_counts(value: Any) -> SessionCounts | None:
    if value is None:
        return None
    if isinstance(value, SessionCounts):
        return value
    if isinstance(value, Mapping):
        return SessionCounts(
            injected=int(value.get("injected", 0)),
            source_skipped=int(value.get("source_skipped", 0)),
            dedupe_skipped=int(value.get("dedupe_skipped", 0)),
        )
    return SessionCounts(
        injected=int(getattr(value, "injected")),
        source_skipped=int(getattr(value, "source_skipped")),
        dedupe_skipped=int(getattr(value, "dedupe_skipped")),
    )


def _single_line(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    cleaned = value.replace("\r", " ").replace("\n", " ").strip()
    return cleaned or None


def _suppressed_reason(*, empty: bool, candidates: int, after_anchor: int, after_source: int) -> str | None:
    if not empty:
        return None
    if candidates == 0:
        return "no_candidates"
    if after_anchor == 0:
        return "no_candidates"
    if after_source == 0:
        return "all_source_filtered"
    return "all_deduped"


def select_injection(candidates: Iterable[Any], context: Any, policy: Any) -> InjectionResult:
    """Pure contract entrypoint: returns the injection result without side effects."""

    return select_injection_with_details(candidates, context, policy).result


def select_injection_with_details(
    candidates: Iterable[Any], context: Any, policy: Any
) -> InjectionSelection:
    """Pure pipeline plus the full node ids needed by the adapter exposure ledger."""

    resolved = _resolve_policy(policy)
    injected_ids = set(_as_tuple(_context_value(context, "injected_ids", ())))
    injected_titles = {
        normalize_title(title, resolved.title_normalize)
        for title in _as_tuple(_context_value(context, "injected_titles", ()))
    }
    drilled_ids = set(_as_tuple(_context_value(context, "drilled_ids", ())))
    binding = _single_line(_context_value(context, "anchor_binding", None))
    rcpt = _context_value(context, "rcpt", None)

    coerced = [coerce_candidate(raw) for raw in list(candidates or ())]
    input_count = len(coerced)
    pool = list(coerced)
    if resolved.anchor_exclusion_enabled:
        pool = [candidate for candidate in pool if not is_anchor_id(candidate.node_id)]
    after_anchor = len(pool)
    allowed = set(resolved.source_allow)
    pool = [candidate for candidate in pool if candidate.source_category in allowed]
    after_source = len(pool)
    source_filtered = after_anchor - after_source
    # v5.1.2 KU-PRD-C-6030 (T-1866): retrieval already returns a stably tiered
    # result set (substantive cards first, term_shell last; (-score, node_id)
    # inside each tier).  Injection consumes that same ordered result set:
    # filter only, then take the first ``max_titles`` in upstream order.  It
    # must never re-sort by score (that would promote a higher-scoring shell
    # ahead of a substantive card) and must never backfill past the budget.
    top = pool[: resolved.max_titles]
    truncated = len(pool) - len(top)

    seen_ids: set[str] = set()
    seen_titles: set[str] = set()
    selected: list[SelectedCandidate] = []
    deduped = 0
    for candidate in top:
        normalized = normalize_title(candidate.title, resolved.title_normalize)
        duplicate = (
            candidate.node_id in injected_ids
            or candidate.node_id in drilled_ids
            or normalized in injected_titles
            or candidate.node_id in seen_ids
            or normalized in seen_titles
        )
        if duplicate:
            deduped += 1
            continue
        seen_ids.add(candidate.node_id)
        seen_titles.add(normalized)
        selected.append(
            SelectedCandidate(
                node_id=candidate.node_id,
                title=candidate.title,
                normalized_title=normalized,
                source_category=candidate.source_category,
                score=candidate.score,
                structure=candidate.structure,
            )
        )

    stats = InjectionStats(
        candidates=input_count,
        source_filtered=source_filtered,
        truncated_by_budget=truncated,
        deduped=deduped,
        injected=len(selected),
    )
    visible = resolved.visible_enabled
    identity_line = f"当前定位：{binding}" if visible and binding else None
    if not visible:
        hidden_stats = replace(stats, injected=0)
        summary = None
        counts = _coerce_counts(_context_value(context, "cumulative_counts", None))
        if resolved.session_summary_enabled:
            if counts is not None:
                summary = format_session_summary(
                    counts.injected, counts.source_skipped, counts.dedupe_skipped
                )
            else:
                summary = format_session_summary(
                    hidden_stats.injected,
                    hidden_stats.source_filtered,
                    hidden_stats.deduped,
                )
        result = InjectionResult(
            enabled=visible,
            items=(),
            identity_line=None,
            block=None,
            session_summary=summary,
            empty=True,
            suppressed_reason="visible_off",
            stats=hidden_stats,
        )
        return InjectionSelection(result=result, selected=tuple(selected))

    entries = tuple(candidate.to_entry() for candidate in selected)
    empty = len(entries) == 0
    suppressed = _suppressed_reason(
        empty=empty,
        candidates=input_count,
        after_anchor=after_anchor,
        after_source=after_source,
    )
    block = None
    if not empty:
        if not isinstance(rcpt, str) or not rcpt.strip():
            raise InjectionError("rcpt_required", "可见标题块必须携带非空 rcpt")
        block = InjectionBlock(rcpt=rcpt, entries=entries, drill_hint=DRILL_HINT)
    result = InjectionResult(
        enabled=visible,
        items=entries,
        identity_line=identity_line,
        block=block,
        session_summary=None,
        empty=empty,
        suppressed_reason=suppressed,
        stats=stats,
    )
    return InjectionSelection(result=result, selected=tuple(selected))
