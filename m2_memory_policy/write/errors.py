"""Structured errors raised by the M2 write/edge policy component."""

from __future__ import annotations

from typing import Any, Mapping, Sequence

GATE_BLOCKED_CODE = "E_CARD_GATE_BLOCKED"
GATE_UNAVAILABLE_CODE = "E_GATE_UNAVAILABLE"
CHANNEL_EVIDENCE_REQUIRED_CODE = "E_CHANNEL_EVIDENCE_REQUIRED"
WRITE_REQUEST_INVALID_CODE = "E_WRITE_REQUEST_INVALID"
NODE_NOT_FOUND_CODE = "E_NODE_NOT_FOUND"
EDGE_VALIDATION_CODE = "E_EDGE_VALIDATION"
FEEDBACK_EVENT_INVALID_CODE = "E_FEEDBACK_EVENT_INVALID"


class PolicyError(Exception):
    """Structured policy-layer error (code/message/details are JSON-serialisable)."""

    def __init__(self, code: str, message: str, *, details: Mapping[str, Any] | None = None) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.details = dict(details or {})

    def to_dict(self) -> dict[str, Any]:
        return {"code": self.code, "message": self.message, "details": dict(self.details)}


class GateEvaluationError(Exception):
    """A gate-internal fault (not a business block) used by injected evaluators/tests."""

    def __init__(
        self,
        message: str,
        *,
        failed_stages: Sequence[str] = ("write_gate",),
        code: str = "GATE_INTERNAL_ERROR",
    ) -> None:
        super().__init__(message)
        self.failed_stages = tuple(failed_stages)
        self.code = code
