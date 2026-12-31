"""Value objects and enums for injection gating and rendering."""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
from typing import Any, Mapping

from .ids import short_id


class SourceCategory(str, Enum):
    """Four frozen provenance categories (INJ-05)."""

    USER_DIRECT = "user_direct"
    USER_CONFIRMED = "user_confirmed"
    AGENT_INFERRED = "agent_inferred"
    EXTERNAL_IMPORT = "external_import"


DRILL_HINT = "按 id 显式取详情（钻取）"


@dataclass(frozen=True)
class InjectionCandidate:
    """One upstream recall candidate joining node metadata and retrieval score."""

    node_id: str
    title: str
    source_category: str
    score: float | int | None = None
    structure: Any = None


@dataclass(frozen=True)
class InjectionEntry:
    """The frozen title-only entry whitelist (INJ-06)."""

    id: str
    title: str
    source_category: str
    score: float | int | None = None
    structure: Any = None

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "id": self.id,
            "title": self.title,
            "source_category": self.source_category,
        }
        if self.score is not None:
            payload["score"] = self.score
        if self.structure is not None:
            payload["structure"] = self.structure
        return payload


@dataclass(frozen=True)
class InjectionStats:
    candidates: int
    source_filtered: int
    truncated_by_budget: int
    deduped: int
    injected: int

    def to_dict(self) -> dict[str, int]:
        return {
            "candidates": self.candidates,
            "source_filtered": self.source_filtered,
            "truncated_by_budget": self.truncated_by_budget,
            "deduped": self.deduped,
            "injected": self.injected,
        }


@dataclass(frozen=True)
class InjectionBlock:
    rcpt: str
    entries: tuple[InjectionEntry, ...]
    drill_hint: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "rcpt": self.rcpt,
            "entries": [entry.to_dict() for entry in self.entries],
            "drill_hint": self.drill_hint,
        }


@dataclass(frozen=True)
class InjectionResult:
    enabled: bool
    items: tuple[InjectionEntry, ...]
    identity_line: str | None
    block: InjectionBlock | None
    session_summary: str | None
    empty: bool
    suppressed_reason: str | None
    stats: InjectionStats

    def to_dict(self) -> dict[str, Any]:
        return {
            "enabled": self.enabled,
            "items": [item.to_dict() for item in self.items],
            "identity_line": self.identity_line,
            "block": self.block.to_dict() if self.block is not None else None,
            "session_summary": self.session_summary,
            "empty": self.empty,
            "suppressed_reason": self.suppressed_reason,
            "stats": self.stats.to_dict(),
        }


@dataclass(frozen=True)
class SessionCounts:
    injected: int
    source_skipped: int
    dedupe_skipped: int


@dataclass(frozen=True)
class InjectionContext:
    injected_ids: tuple[str, ...] = ()
    injected_titles: tuple[str, ...] = ()
    drilled_ids: tuple[str, ...] = ()
    anchor_binding: str | None = None
    rcpt: str | None = None
    cumulative_counts: SessionCounts | None = None


@dataclass(frozen=True)
class SelectedCandidate:
    """Full identity of an injected candidate; kept out of the model-facing block."""

    node_id: str
    title: str
    normalized_title: str
    source_category: str
    score: float | int | None = None
    structure: Any = None

    def to_entry(self) -> InjectionEntry:
        return InjectionEntry(
            id=short_id(self.node_id),
            title=self.title,
            source_category=self.source_category,
            score=self.score,
            structure=self.structure,
        )


@dataclass(frozen=True)
class InjectionSelection:
    result: InjectionResult
    selected: tuple[SelectedCandidate, ...]


@dataclass(frozen=True)
class ExposureRecord:
    """Server-side exposure set bound to one opaque rcpt."""

    rcpt: str
    scene_id: str
    issued_at: float
    expires_at: float
    node_ids: tuple[str, ...]
    short_to_full: Mapping[str, str]

    def resolve_full(self, short_node_id: str) -> str | None:
        return self.short_to_full.get(short_node_id)
