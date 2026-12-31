"""Structured parameter errors (EB-PARAM-03)."""

from __future__ import annotations

from typing import Any

from common.diagnostics import KnowUError


class ParameterError(KnowUError):
    """Parameter failure carrying file/key/expected/actual diagnostics."""

    def __init__(
        self,
        code: str,
        message: str,
        *,
        file: str | None = None,
        key: str | None = None,
        expected: Any = None,
        actual: Any = None,
        action: str = "fail",
    ) -> None:
        details = {
            "file": file,
            "key": key,
            "expected": expected,
            "actual": actual,
            "action": action,
        }
        super().__init__(code, message, details=details)
        self.file = file
        self.key = key
        self.expected = expected
        self.actual = actual
        self.action = action
