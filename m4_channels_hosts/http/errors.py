"""Internal HTTP error shape and ToolError -> HTTP status mapping (contract H-05)."""

from __future__ import annotations

from typing import Any, Mapping

from m4_channels_hosts.mcp import ToolError
from m4_channels_hosts.runtime import (
    HTTP_BAD_REQUEST,
    HTTP_CONFLICT,
    HTTP_FORBIDDEN,
    HTTP_INTERNAL_ERROR,
    HTTP_METHOD_NOT_ALLOWED,
    HTTP_NOT_FOUND,
    HTTP_SERVICE_UNAVAILABLE,
    HTTP_TOO_MANY_REQUESTS,
    HttpResponse,
)

_BAD_REQUEST_CODES = frozenset(
    {
        "invalid_argument",
        "bad_request",
        "feedback_scene_required",
        "feedback_ids_required",
        "feedback_ids_too_many",
        "feedback_unattributed",
        "feedback_receipt_mismatch",
        "feedback_evidence_required",
    }
)
_FORBIDDEN_CODES = frozenset({"confirmation_required", "forbidden"})
_NOT_FOUND_CODES = frozenset({"query_id_not_found", "query_id_expired", "node_not_found", "scene_not_found"})
_CONFLICT_CODES = frozenset({"conflict"})
_UNAVAILABLE_CODES = frozenset({"service_unavailable", "connection_unavailable", "wake_timeout"})
_RATE_LIMITED_CODES = frozenset({"feedback_rate_limited", "rate_limited"})


def error_response(
    status: int,
    code: str,
    message: str,
    details: Mapping[str, Any] | None = None,
    *,
    headers: Mapping[str, str] | None = None,
) -> HttpResponse:
    error: dict[str, Any] = {"code": code, "message": message}
    if details:
        error["details"] = dict(details)
    return HttpResponse.json(status, {"ok": False, "error": error}, headers=headers)


class HttpError(Exception):
    """Structured internal HTTP error; carries the status and stable snake_case code."""

    def __init__(
        self,
        status: int,
        code: str,
        message: str,
        *,
        details: Mapping[str, Any] | None = None,
        headers: Mapping[str, str] | None = None,
    ) -> None:
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message
        self.details = dict(details or {})
        self.headers = dict(headers or {})

    def to_response(self) -> HttpResponse:
        return error_response(self.status, self.code, self.message, self.details, headers=self.headers)


def status_for_tool_error(code: str) -> int:
    if code in _BAD_REQUEST_CODES:
        return HTTP_BAD_REQUEST
    if code in _FORBIDDEN_CODES:
        return HTTP_FORBIDDEN
    if code in _NOT_FOUND_CODES:
        return HTTP_NOT_FOUND
    if code in _CONFLICT_CODES:
        return HTTP_CONFLICT
    if code in _RATE_LIMITED_CODES:
        return HTTP_TOO_MANY_REQUESTS
    if code in _UNAVAILABLE_CODES:
        return HTTP_SERVICE_UNAVAILABLE
    return HTTP_INTERNAL_ERROR


def tool_error_response(error: ToolError) -> HttpResponse:
    """Map a structured tool error onto the internal HTTP envelope without leaking internals."""

    status = status_for_tool_error(error.code)
    details = dict(error.details)
    headers: dict[str, str] = {}
    if status == HTTP_TOO_MANY_REQUESTS and "retry_after_s" in details:
        headers["Retry-After"] = str(details["retry_after_s"])
    return error_response(status, error.code, error.message, details, headers=headers)


__all__ = [
    "HTTP_BAD_REQUEST",
    "HTTP_METHOD_NOT_ALLOWED",
    "HttpError",
    "error_response",
    "status_for_tool_error",
    "tool_error_response",
]
