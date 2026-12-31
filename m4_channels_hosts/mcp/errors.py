"""MCP tool error envelope (isError=true text JSON per contract M-41)."""

from __future__ import annotations

import json
from typing import Any, Mapping

from common.diagnostics import KnowUError


class ToolError(KnowUError):
    """Tool-level structured error; always rendered as an isError envelope."""

    def __init__(self, code: str, message: str, *, details: Mapping[str, Any] | None = None) -> None:
        super().__init__(code, message, details=details)

    def envelope(self) -> dict[str, Any]:
        error: dict[str, Any] = {"code": self.code, "message": self.message}
        if self.details:
            error["details"] = dict(self.details)
        return {"error": error}

    def to_mcp_result(self) -> dict[str, Any]:
        return {
            "content": [
                {
                    "type": "text",
                    "text": json.dumps(self.envelope(), ensure_ascii=False, separators=(",", ":")),
                }
            ],
            "isError": True,
        }


def error_envelope(code: str, message: str, details: Mapping[str, Any] | None = None) -> dict[str, Any]:
    error: dict[str, Any] = {"code": code, "message": message}
    if details:
        error["details"] = dict(details)
    return {"error": error}


def success_result(payload: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "content": [
            {
                "type": "text",
                "text": json.dumps(dict(payload), ensure_ascii=False, separators=(",", ":")),
            }
        ],
        "isError": False,
    }
