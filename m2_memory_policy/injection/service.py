"""Stateful injection facade for DSH plugin and MCP adapters."""

from __future__ import annotations

from dataclasses import replace
from typing import Any, Callable, Iterable

from .errors import InjectionError
from .policy import InjectionPolicy, ParameterSource
from .ports import InjectionRetrievalPort, InjectionStoragePort
from .render import format_session_summary
from .selection import select_injection_with_details
from .state import ExposureRegistry, InMemorySessionStateStore, SessionStateStore
from .stats import StatusStats, stats_from_active_ids
from .types import InjectionBlock, InjectionContext, InjectionResult

_PENDING_RCPT = "rcpt:_pending_"


class InjectionService:
    """Owns session dedupe, exposure binding and parameter reloads around the pure pipeline."""

    def __init__(
        self,
        *,
        parameters: ParameterSource,
        retrieval: InjectionRetrievalPort | None = None,
        storage: InjectionStoragePort | None = None,
        sessions: SessionStateStore | None = None,
        exposure: ExposureRegistry | None = None,
        clock: Callable[[], float] | None = None,
        rcpt_factory: Callable[[], str] | None = None,
        on_failure: Callable[[Exception], None] | None = None,
    ) -> None:
        self._parameters = parameters
        self._retrieval = retrieval
        self._storage = storage
        self._sessions: SessionStateStore = sessions if sessions is not None else InMemorySessionStateStore()
        self._exposure = exposure if exposure is not None else ExposureRegistry(clock=clock, rcpt_factory=rcpt_factory)
        self._on_failure = on_failure
        self._failure_count = 0

    @property
    def parameters(self) -> ParameterSource:
        return self._parameters

    @property
    def exposure(self) -> ExposureRegistry:
        return self._exposure

    @property
    def failure_count(self) -> int:
        return self._failure_count

    def current_policy(self) -> InjectionPolicy:
        return InjectionPolicy.from_parameters(self._parameters)

    def inject(
        self,
        *,
        session_id: str,
        scene_id: str,
        candidates: Iterable[Any] | None = None,
        seed: str | None = None,
        anchor_binding: str | None = None,
        turn: int | None = None,
    ) -> InjectionResult:
        policy = self.current_policy()
        state = self._sessions.get(session_id)
        state.advance_turn(turn)
        if candidates is None:
            if self._retrieval is None:
                raise InjectionError("retrieval_port_required", "未提供候选集时必须注入检索端口")
            raw_candidates = list(
                self._retrieval.retrieve_candidates(scene_id=scene_id, query=seed or "")
            )
        else:
            raw_candidates = list(candidates)
        binding = anchor_binding
        if binding is None and self._storage is not None:
            binding = self._storage.scene_bind_key(scene_id)
        seen = state.snapshot(
            current_turn=state.current_turn,
            window_scope=policy.dedupe_window_scope,
            window_turns=policy.dedupe_window_turns,
            max_seen_ids=policy.max_seen_ids,
        )
        rcpt = _PENDING_RCPT if policy.visible_enabled else None
        context = InjectionContext(
            injected_ids=seen.injected_ids,
            injected_titles=seen.injected_titles,
            drilled_ids=seen.drilled_ids,
            anchor_binding=binding,
            rcpt=rcpt,
            cumulative_counts=None,
        )
        selection = select_injection_with_details(raw_candidates, context, policy)
        result = selection.result
        if result.block is not None:
            issued = self._exposure.issue_token()
            result = replace(
                result,
                block=InjectionBlock(
                    rcpt=issued,
                    entries=result.block.entries,
                    drill_hint=result.block.drill_hint,
                ),
            )
            self._exposure.bind(
                rcpt=issued,
                scene_id=scene_id,
                selected=selection.selected,
                retention_seconds=policy.feedback_exposure_window_seconds,
            )
            state.record_injected(
                node_ids=[item.node_id for item in selection.selected],
                normalized_titles=[item.normalized_title for item in selection.selected],
                turn=state.current_turn,
                max_seen_ids=policy.max_seen_ids,
            )
        counts = state.add_counts(
            injected=result.stats.injected,
            source_skipped=result.stats.source_filtered,
            dedupe_skipped=result.stats.deduped,
        )
        if not policy.visible_enabled:
            summary = None
            if policy.session_summary_enabled:
                summary = format_session_summary(
                    counts.injected, counts.source_skipped, counts.dedupe_skipped
                )
            result = replace(result, session_summary=summary)
        return result

    def auto_inject(self, **kwargs: Any) -> InjectionResult | None:
        try:
            return self.inject(**kwargs)
        except Exception as exc:
            self._failure_count += 1
            if self._on_failure is not None:
                self._on_failure(exc)
            return None

    def mark_drilled(
        self, session_id: str, node_ids: Iterable[str], *, turn: int | None = None
    ) -> None:
        policy = self.current_policy()
        state = self._sessions.get(session_id)
        state.advance_turn(turn)
        state.record_drilled(node_ids, turn=state.current_turn, max_seen_ids=policy.max_seen_ids)

    def resolve_short_id(self, rcpt: str, short_node_id: str) -> str | None:
        return self._exposure.resolve_full(rcpt, short_node_id)

    def drill(
        self,
        session_id: str,
        rcpt: str,
        short_node_id: str,
        *,
        turn: int | None = None,
    ) -> str | None:
        full_node_id = self.resolve_short_id(rcpt, short_node_id)
        if full_node_id is None:
            return None
        self.mark_drilled(session_id, (full_node_id,), turn=turn)
        return full_node_id

    def finish_session(self, session_id: str) -> str | None:
        policy = self.current_policy()
        if policy.visible_enabled:
            return None
        if not policy.session_summary_enabled:
            return None
        counts = self._sessions.get(session_id).counts
        return format_session_summary(
            counts.injected, counts.source_skipped, counts.dedupe_skipped
        )

    def status_stats(self) -> StatusStats:
        if self._storage is None:
            raise InjectionError("storage_port_required", "状态统计需要注入存储端口")
        return stats_from_active_ids(self._storage.active_node_ids())
