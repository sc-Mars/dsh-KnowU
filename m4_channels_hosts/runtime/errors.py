"""Structured runtime channel errors (stable snake_case codes, actionable messages)."""

from __future__ import annotations

from typing import Any, Mapping

from common.diagnostics import KnowUError


class RuntimeChannelError(KnowUError):
    """Runtime/transport error carrying a stable snake_case code."""

    def __init__(self, code: str, message: str, *, details: Mapping[str, Any] | None = None) -> None:
        super().__init__(code, message, details=details)

    def to_envelope(self) -> dict[str, Any]:
        error: dict[str, Any] = {"code": self.code, "message": self.message}
        if self.details:
            error["details"] = dict(self.details)
        return {"ok": False, "error": error}
