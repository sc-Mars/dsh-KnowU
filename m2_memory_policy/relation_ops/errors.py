"""Structured policy errors for relation operation orchestration (merge/split/rollback)."""

from __future__ import annotations

from typing import Any, Mapping

from common.diagnostics import KnowUError


class RelationOpsError(KnowUError):
    """Stable {code, message, details} error raised by RelationOpsService."""

    def __init__(self, code: str, message: str, *, details: Mapping[str, Any] | None = None) -> None:
        super().__init__(code, message, details=details)
