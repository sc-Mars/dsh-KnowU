"""Trusted caller context carried by host adapters (never by model tool arguments).

The context is transported as a base64url-encoded JSON header
``x-knowu-caller-context``. The HTTP layer only trusts it when the request also
carries a valid internal adapter token (``x-knowu-internal``), or when the
route itself is an authenticated internal route.
"""

from __future__ import annotations

import base64
import binascii
import json
from dataclasses import dataclass
from typing import Any, Mapping

CALLER_CONTEXT_HEADER = "x-knowu-caller-context"
_MAX_ROOTS = 64
_MAX_PATH_CHARS = 4096


class CallerContextError(ValueError):
    """The trusted caller-context header is missing or malformed."""

    def __init__(self, reason: str, message: str) -> None:
        super().__init__(message)
        self.reason = reason


def _clean_string(value: Any, field: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise CallerContextError("caller_identity_missing", f"{field} must be a non-empty string")
    if len(value) > _MAX_PATH_CHARS:
        raise CallerContextError("caller_context_too_large", f"{field} exceeds the length limit")
    return value.strip()


@dataclass(frozen=True)
class CallerContext:
    """Identity facts supplied by a trusted host adapter for one tool call."""

    agent_id: str
    session_id: str
    workspace_roots: tuple[str, ...]
    current_workspace: str | None = None
    source: str = "host-adapter"
    turn_id: int | None = None

    def to_payload(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "v": 1,
            "agent_id": self.agent_id,
            "session_id": self.session_id,
            "workspace_roots": list(self.workspace_roots),
            "current_workspace": self.current_workspace,
        }
        if self.turn_id is not None:
            payload["turn_id"] = self.turn_id
        return payload

    def encode(self) -> str:
        raw = json.dumps(
            self.to_payload(), ensure_ascii=False, separators=(",", ":"), sort_keys=True
        ).encode("utf-8")
        return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")

    @classmethod
    def decode(cls, value: str) -> "CallerContext":
        if not isinstance(value, str) or not value.strip():
            raise CallerContextError("caller_context_missing", "caller context header is empty")
        token = value.strip()
        if len(token) > 65536:
            raise CallerContextError("caller_context_too_large", "caller context header is too large")
        try:
            padded = token + "=" * (-len(token) % 4)
            raw = base64.urlsafe_b64decode(padded.encode("ascii"))
            payload = json.loads(raw.decode("utf-8"))
        except (binascii.Error, UnicodeDecodeError, json.JSONDecodeError, ValueError) as exc:
            raise CallerContextError(
                "caller_context_malformed", "caller context header is not valid base64url JSON"
            ) from exc
        if not isinstance(payload, Mapping) or payload.get("v") != 1:
            raise CallerContextError("caller_context_malformed", "caller context version is invalid")
        agent_id = _clean_string(payload.get("agent_id"), "agent_id")
        session_id = _clean_string(payload.get("session_id"), "session_id")
        raw_roots = payload.get("workspace_roots")
        if not isinstance(raw_roots, list) or not raw_roots:
            raise CallerContextError("workspace_missing", "workspace_roots must be a non-empty array")
        if len(raw_roots) > _MAX_ROOTS:
            raise CallerContextError("caller_context_too_large", "workspace_roots has too many entries")
        roots: list[str] = []
        for item in raw_roots:
            roots.append(_clean_string(item, "workspace_roots[]"))
        raw_current = payload.get("current_workspace")
        current = None
        if raw_current is not None:
            current = _clean_string(raw_current, "current_workspace")
        raw_turn = payload.get("turn_id")
        turn_id = None
        if raw_turn is not None:
            if isinstance(raw_turn, bool) or not isinstance(raw_turn, int) or raw_turn < 0:
                raise CallerContextError("caller_context_malformed", "turn_id must be a non-negative integer")
            turn_id = raw_turn
        return cls(
            agent_id=agent_id,
            session_id=session_id,
            workspace_roots=tuple(roots),
            current_workspace=current,
            turn_id=turn_id,
        )

    @classmethod
    def from_header(cls, headers: Mapping[str, str]) -> "CallerContext | None":
        value = headers.get(CALLER_CONTEXT_HEADER)
        if not value:
            return None
        try:
            return cls.decode(value)
        except CallerContextError:
            return None
