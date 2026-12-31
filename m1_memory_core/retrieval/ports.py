"""Injected ports (no downloads, no host SDKs, no network code in M1)."""

from __future__ import annotations

from typing import Any, Mapping, Protocol, Sequence

from .models import EmbeddingStatus, FeedbackEvent, FullTierLinkRequest


class EmbeddingPort(Protocol):
    """Embedding model layer (status + lazy inference)."""

    def status(self) -> EmbeddingStatus | Mapping[str, Any] | str: ...

    def embed_documents(self, texts: Sequence[str]) -> Sequence[Sequence[float]]: ...

    def embed_query(self, text: str) -> Sequence[float]: ...


class HostOriginalReader(Protocol):
    """Host transcript reader; reads only the exact pointer slice on demand."""

    def read_slice(self, pointer: Mapping[str, Any]) -> str: ...


class FeedbackPort(Protocol):
    """Feedback/edge-channel write owner; retrieval never writes edges."""

    def apply_feedback(self, event: FeedbackEvent) -> Mapping[str, Any]: ...


class FullTierLinkPort(Protocol):
    """Full-tier P-link owner; failures are observations, never blockers."""

    def request_p_link(self, request: FullTierLinkRequest) -> Any: ...
