"""Value objects shared by the retrieval service and its injected ports."""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class EmbeddingStatus:
    """Normalized embedding model state (RR-SEM-06)."""

    state: str
    reason_code: str | None = None
    verified_files: int | None = None
    total_files: int | None = None


@dataclass(frozen=True)
class FullTierLinkRequest:
    """P-link request submitted only after a successful full-tier drill-down."""

    query_id: str
    scene_id: str
    source_text_node_id: str
    keyword_terms: tuple[str, ...] = ()


@dataclass(frozen=True)
class FeedbackEvent:
    """Attributed feedback event handed to the write/edge channel owner."""

    feedback_event_id: str
    scene_id: str
    query_id: str | None
    rcpt: str | None
    used: tuple[str, ...]
    unused: tuple[str, ...]
    rejected: tuple[str, ...]
    effect: str
    evidence: str | None
    reason: str | None
    confidence: float | None
    idempotency_key: str | None
    client_session_id: str | None
    server_session_id: str | None
