"""Per-session dedupe ledger and opaque rcpt exposure registry."""

from __future__ import annotations

import secrets
import time
from collections import OrderedDict
from dataclasses import dataclass
from typing import Callable, Iterable, Mapping, Protocol, Sequence

from .errors import InjectionError
from .ids import short_id
from .types import ExposureRecord, SelectedCandidate, SessionCounts

@dataclass(frozen=True)
class _SeenNode:
    node_id: str
    normalized_title: str | None
    injected_turn: int | None
    drilled_turn: int | None


@dataclass(frozen=True)
class SessionSeen:
    injected_ids: tuple[str, ...]
    injected_titles: tuple[str, ...]
    drilled_ids: tuple[str, ...]


class SessionState:
    """Per-session LRU dedupe ledger plus cumulative session counters."""

    def __init__(self) -> None:
        self.current_turn = 0
        self._records: "OrderedDict[str, _SeenNode]" = OrderedDict()
        self._counts = SessionCounts(injected=0, source_skipped=0, dedupe_skipped=0)

    @property
    def counts(self) -> SessionCounts:
        return self._counts

    def advance_turn(self, turn: int | None) -> int:
        if turn is not None and turn > self.current_turn:
            self.current_turn = turn
        return self.current_turn

    def record_injected(
        self,
        node_ids: Sequence[str],
        normalized_titles: Sequence[str],
        *,
        turn: int,
        max_seen_ids: int,
    ) -> None:
        for node_id, title in zip(node_ids, normalized_titles):
            existing = self._records.get(node_id)
            self._records[node_id] = _SeenNode(
                node_id=node_id,
                normalized_title=title,
                injected_turn=turn,
                drilled_turn=existing.drilled_turn if existing is not None else None,
            )
            self._records.move_to_end(node_id)
        self._trim(max_seen_ids)

    def record_drilled(self, node_ids: Iterable[str], *, turn: int, max_seen_ids: int) -> None:
        for node_id in node_ids:
            existing = self._records.get(node_id)
            if existing is None:
                self._records[node_id] = _SeenNode(
                    node_id=node_id,
                    normalized_title=None,
                    injected_turn=None,
                    drilled_turn=turn,
                )
            else:
                self._records[node_id] = _SeenNode(
                    node_id=node_id,
                    normalized_title=existing.normalized_title,
                    injected_turn=existing.injected_turn,
                    drilled_turn=turn,
                )
            self._records.move_to_end(node_id)
        self._trim(max_seen_ids)

    def snapshot(
        self,
        *,
        current_turn: int,
        window_scope: str,
        window_turns: int,
        max_seen_ids: int,
    ) -> SessionSeen:
        self._trim(max_seen_ids)
        injected_ids: list[str] = []
        injected_titles: list[str] = []
        drilled_ids: list[str] = []
        for record in self._records.values():
            if self._within(record.injected_turn, current_turn, window_scope, window_turns):
                injected_ids.append(record.node_id)
                if record.normalized_title is not None:
                    injected_titles.append(record.normalized_title)
            if self._within(record.drilled_turn, current_turn, window_scope, window_turns):
                drilled_ids.append(record.node_id)
        return SessionSeen(
            injected_ids=tuple(injected_ids),
            injected_titles=tuple(injected_titles),
            drilled_ids=tuple(drilled_ids),
        )

    def add_counts(
        self, *, injected: int, source_skipped: int, dedupe_skipped: int
    ) -> SessionCounts:
        self._counts = SessionCounts(
            injected=self._counts.injected + injected,
            source_skipped=self._counts.source_skipped + source_skipped,
            dedupe_skipped=self._counts.dedupe_skipped + dedupe_skipped,
        )
        return self._counts

    def _trim(self, max_seen_ids: int) -> None:
        while len(self._records) > max_seen_ids:
            self._records.popitem(last=False)

    @staticmethod
    def _within(
        turn: int | None, current_turn: int, window_scope: str, window_turns: int
    ) -> bool:
        if turn is None:
            return False
        if window_scope == "turns" and current_turn - turn >= window_turns:
            return False
        return True


class SessionStateStore(Protocol):
    def get(self, session_id: str) -> SessionState: ...


class InMemorySessionStateStore:
    def __init__(self) -> None:
        self._sessions: dict[str, SessionState] = {}

    def get(self, session_id: str) -> SessionState:
        state = self._sessions.get(session_id)
        if state is None:
            state = SessionState()
            self._sessions[session_id] = state
        return state


def _new_rcpt() -> str:
    return "rcpt_" + secrets.token_urlsafe()


class ExposureRegistry:
    """Issue opaque rcpt tokens and bind them to the injected exposure set."""

    def __init__(
        self,
        *,
        clock: Callable[[], float] | None = None,
        rcpt_factory: Callable[[], str] | None = None,
    ) -> None:
        self._clock: Callable[[], float] = clock if clock is not None else time.time
        self._rcpt_factory: Callable[[], str] = rcpt_factory if rcpt_factory is not None else _new_rcpt
        self._records: dict[str, ExposureRecord] = {}

    def issue_token(self) -> str:
        token = self._rcpt_factory()
        if not isinstance(token, str) or not token.strip():
            raise InjectionError("rcpt_factory_invalid", "rcpt 工厂必须返回非空字符串")
        if token in self._records:
            raise InjectionError("rcpt_duplicate", "rcpt 已存在")
        return token

    def bind(
        self,
        *,
        rcpt: str,
        scene_id: str,
        selected: Sequence[SelectedCandidate],
        retention_seconds: int,
    ) -> ExposureRecord:
        if not isinstance(rcpt, str) or not rcpt.strip():
            raise InjectionError("rcpt_required", "曝光登记需要非空 rcpt")
        if rcpt in self._records:
            raise InjectionError("rcpt_duplicate", "rcpt 已存在")
        short_to_full: dict[str, str] = {}
        node_ids: list[str] = []
        for item in selected:
            short = short_id(item.node_id)
            existing = short_to_full.get(short)
            if existing is not None and existing != item.node_id:
                raise InjectionError("short_id_collision", "short id 无法唯一映射回完整节点 id")
            short_to_full[short] = item.node_id
            node_ids.append(item.node_id)
        now = float(self._clock())
        record = ExposureRecord(
            rcpt=rcpt,
            scene_id=scene_id,
            issued_at=now,
            expires_at=now + float(retention_seconds),
            node_ids=tuple(node_ids),
            short_to_full=short_to_full,
        )
        self._records[rcpt] = record
        return record

    def register(
        self,
        *,
        scene_id: str,
        selected: Sequence[SelectedCandidate],
        retention_seconds: int,
    ) -> ExposureRecord:
        return self.bind(
            rcpt=self.issue_token(),
            scene_id=scene_id,
            selected=selected,
            retention_seconds=retention_seconds,
        )

    def resolve(self, rcpt: str, *, now: float | None = None) -> ExposureRecord | None:
        record = self._records.get(rcpt)
        if record is None:
            return None
        current = float(self._clock()) if now is None else float(now)
        if current > record.expires_at:
            self._records.pop(rcpt, None)
            return None
        return record

    def resolve_full(
        self, rcpt: str, short_node_id: str, *, now: float | None = None
    ) -> str | None:
        record = self.resolve(rcpt, now=now)
        if record is None:
            return None
        return record.resolve_full(short_node_id)
