"""Structured storage errors shared by the M1 memory engine and its callers."""

from __future__ import annotations

from typing import Any, Mapping

from common.diagnostics import KnowUError


class StorageError(KnowUError):
    """A stable engine error ``{code, message, details}`` without secrets or stack traces."""

    def __init__(self, code: str, message: str, *, details: Mapping[str, Any] | None = None) -> None:
        super().__init__(code, message, details=details)


def storage_error(code: str, message: str, **details: Any) -> StorageError:
    return StorageError(code, message, details=details)
