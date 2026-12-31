"""Value objects for structured, JSON-serialisable diagnostics."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Mapping

_ALLOWED_SEVERITIES = ("info", "warning", "error")


@dataclass(frozen=True)
class Diagnostic:
    """A structured, reviewable diagnostic message."""

    code: str
    message: str
    severity: str = "error"
    details: Mapping[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if not isinstance(self.code, str) or not self.code:
            raise ValueError("Diagnostic.code must be a non-empty string")
        if not isinstance(self.message, str):
            raise ValueError("Diagnostic.message must be a string")
        if self.severity not in _ALLOWED_SEVERITIES:
            raise ValueError(f"Diagnostic.severity must be one of {_ALLOWED_SEVERITIES}")
        if not isinstance(self.details, Mapping):
            raise ValueError("Diagnostic.details must be a mapping")
        object.__setattr__(self, "details", dict(self.details))

    def to_dict(self) -> dict[str, Any]:
        return {
            "code": self.code,
            "message": self.message,
            "severity": self.severity,
            "details": dict(self.details),
        }


class KnowUError(Exception):
    """Base error carrying a stable code plus structured details."""

    def __init__(self, code: str, message: str, *, details: Mapping[str, Any] | None = None) -> None:
        if not isinstance(code, str) or not code:
            raise ValueError("KnowUError.code must be a non-empty string")
        super().__init__(message)
        self.code = code
        self.message = message
        self.details = dict(details or {})

    def to_diagnostic(self) -> Diagnostic:
        return Diagnostic(code=self.code, message=self.message, severity="error", details=self.details)

    def to_dict(self) -> dict[str, Any]:
        return {"code": self.code, "message": self.message, "details": dict(self.details)}
