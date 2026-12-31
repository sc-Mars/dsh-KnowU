"""Structured errors for the V1 retrieval and reference chain."""

from __future__ import annotations

from typing import Any, Mapping


class RetrievalError(Exception):
    """A frozen snake_case error code plus metadata-only details (never raw content)."""

    def __init__(self, code: str, message: str, details: Mapping[str, Any] | None = None) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.details: dict[str, Any] = dict(details or {})

    def to_error(self) -> dict[str, Any]:
        return {"code": self.code, "message": self.message, "details": dict(self.details)}
