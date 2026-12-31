"""Structured errors raised by the artifact download and verification pipeline."""

from __future__ import annotations

from common.diagnostics import KnowUError


class DownloadError(KnowUError):
    """Stable download/verification error with details; ``retryable`` drives bounded retry."""

    def __init__(self, code: str, message: str, *, details: dict | None = None, retryable: bool = False) -> None:
        super().__init__(code, message, details=details)
        self.retryable = bool(retryable)
