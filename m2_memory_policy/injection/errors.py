"""Structured errors raised by the M2 injection component."""

from __future__ import annotations


class InjectionError(ValueError):
    """Injection-domain validation or configuration failure with a stable code."""

    def __init__(self, code: str, message: str | None = None) -> None:
        super().__init__(message if message is not None else code)
        self.code = code
