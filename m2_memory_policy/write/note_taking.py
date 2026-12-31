"""Active note-taking runtime policy: parameter snapshot, sensitive detection, write limiter.

Implements the enforceable runtime slice of KU-PRD-C-6000 (M2 policy layer):
- kill switch / trigger mode / scope / min-confidence / require-source params;
- credential & high-sensitivity detection (never stored, regardless of source);
- per-turn and per-session proactive write limits (explicit user saves bypass).

Nothing here owns defaults: values are read by key from the injected parameter source.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any, Mapping

PROACTIVE_SOURCE_KINDS = frozenset({"agent"})
NOTE_SCOPE_KEYS = (
    "preferences",
    "rules",
    "facts",
    "decisions",
    "pitfalls",
    "task_context",
    "feedback",
)
_MAX_TRACKED_TURNS = 16

_SENSITIVE_PATTERNS = (
    re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----"),
    re.compile(r"\b(?:sk|pk|rk)-[A-Za-z0-9]{16,}\b"),
    re.compile(r"\bgh[pousr]_[A-Za-z0-9]{20,}\b"),
    re.compile(r"\bAKIA[0-9A-Z]{16}\b"),
    re.compile(r"\bxox[baprs]-[A-Za-z0-9-]{10,}\b"),
    re.compile(r"(?i)\bbearer\s+[A-Za-z0-9._~+/=-]{12,}"),
    re.compile(
        r"(?i)(?:password|passwd|pwd|secret|api[_-]?key|access[_-]?token|auth[_-]?token|"
        r"private[_-]?key|密码|口令|私钥|密钥|令牌|凭据)\s*(?:is|是|为)?\s*[:=：]\s*[^\s，。;；]{4,}"
    ),
    re.compile(r"(?i)(?:password|passwd|pwd)\s*[:=：]\s*\S{4,}"),
)


class NoteTakingPolicyError(ValueError):
    """Structured runtime refusal for proactive note-taking."""

    def __init__(self, code: str, message: str, details: Mapping[str, Any]) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.details = dict(details)


@dataclass(frozen=True)
class NoteTakingSettings:
    enabled: bool
    proactivity: str
    trigger_mode: str
    scope: tuple[str, ...]
    min_confidence: float
    require_source: bool
    max_writes_per_turn: int
    max_writes_per_session: int
    default_retention: str
    sensitive_capture: str
    rule_version: int
    prompt_template_version: str

    def effective_min_confidence(self) -> float:
        if self.proactivity == "low":
            return max(self.min_confidence, 0.8)
        if self.proactivity == "high":
            return min(self.min_confidence, 0.4)
        return self.min_confidence


def safe_default_note_taking_settings() -> NoteTakingSettings:
    """Built-in PRD defaults used when the parameter source fails to load.

    A broken settings source must never relax proactive write gates; these are
    the documented KU-PRD-C-6000 defaults (enabled, balanced, full seven-type
    scope, 0.6 confidence, source required, 3/turn and 20/session limits).
    """

    return NoteTakingSettings(
        enabled=True,
        proactivity="balanced",
        trigger_mode="implicit_and_explicit",
        scope=NOTE_SCOPE_KEYS,
        min_confidence=0.6,
        require_source=True,
        max_writes_per_turn=3,
        max_writes_per_session=20,
        default_retention="long_term",
        sensitive_capture="deny",
        rule_version=1,
        prompt_template_version="note-rules-v1",
    )


def _get(source: Any, key: str) -> Any:
    getter = getattr(source, "get", None)
    if not callable(getter):
        raise TypeError("parameter source must provide get(key)")
    return getter(key)


def load_note_taking_settings(source: Any) -> NoteTakingSettings:
    """Read and validate the note_taking.* parameter snapshot (no local defaults)."""

    enabled = _get(source, "note_taking.enabled")
    proactivity = _get(source, "note_taking.proactivity")
    trigger_mode = _get(source, "note_taking.trigger_mode")
    scope_raw = _get(source, "note_taking.scope")
    min_confidence = _get(source, "note_taking.min_confidence")
    require_source = _get(source, "note_taking.require_source")
    per_turn = _get(source, "note_taking.max_writes_per_turn")
    per_session = _get(source, "note_taking.max_writes_per_session")
    retention = _get(source, "note_taking.default_retention")
    sensitive = _get(source, "note_taking.sensitive_capture")
    rule_version = _get(source, "note_taking.rule_version")
    template_version = _get(source, "note_taking.prompt_template_version")
    if not isinstance(enabled, bool) or not isinstance(require_source, bool):
        raise TypeError("note_taking booleans must be booleans")
    if proactivity not in ("low", "balanced", "high"):
        raise ValueError("invalid note_taking.proactivity")
    if trigger_mode not in ("explicit_only", "implicit_and_explicit"):
        raise ValueError("invalid note_taking.trigger_mode")
    if (
        not isinstance(scope_raw, (list, tuple))
        or not scope_raw
        or not all(isinstance(item, str) and item in NOTE_SCOPE_KEYS for item in scope_raw)
    ):
        raise ValueError("invalid note_taking.scope")
    if isinstance(min_confidence, bool) or not isinstance(min_confidence, (int, float)) or not 0 <= float(min_confidence) <= 1:
        raise ValueError("invalid note_taking.min_confidence")
    if (
        isinstance(per_turn, bool)
        or not isinstance(per_turn, int)
        or per_turn < 1
        or isinstance(per_session, bool)
        or not isinstance(per_session, int)
        or per_session < 1
    ):
        raise ValueError("invalid note_taking write limits")
    if retention not in ("long_term", "session"):
        raise ValueError("invalid note_taking.default_retention")
    if sensitive != "deny":
        raise ValueError("note_taking.sensitive_capture only supports deny")
    if isinstance(rule_version, bool) or not isinstance(rule_version, int) or rule_version < 1:
        raise ValueError("invalid note_taking.rule_version")
    if not isinstance(template_version, str) or not template_version.strip():
        raise ValueError("invalid note_taking.prompt_template_version")
    return NoteTakingSettings(
        enabled=enabled,
        proactivity=proactivity,
        trigger_mode=trigger_mode,
        scope=tuple(scope_raw),
        min_confidence=float(min_confidence),
        require_source=require_source,
        max_writes_per_turn=per_turn,
        max_writes_per_session=per_session,
        default_retention=retention,
        sensitive_capture=sensitive,
        rule_version=rule_version,
        prompt_template_version=template_version.strip(),
    )


def contains_sensitive_content(*texts: Any) -> bool:
    """Return True when any text looks like credentials / high-sensitivity secrets."""

    for text in texts:
        if not isinstance(text, str) or not text:
            continue
        for pattern in _SENSITIVE_PATTERNS:
            if pattern.search(text):
                return True
    return False


def _rate_limit_error(settings: NoteTakingSettings, *, scope: str, used: int, limit: int) -> NoteTakingPolicyError:
    return NoteTakingPolicyError(
        "E_NOTE_TAKING_RATE_LIMITED",
        f"主动记笔记达到每{'轮' if scope == 'turn' else '会话'}写入上限（{used}/{limit}）；本条未写入",
        {
            "reason_code": "note_taking_rate_limited",
            "scope": scope,
            "used": used,
            "limit": limit,
            "max_writes_per_turn": settings.max_writes_per_turn,
            "max_writes_per_session": settings.max_writes_per_session,
            "rule_version": settings.rule_version,
            "hint": "合并为更少的原子断言，或等下一轮/下一会话再写；用户明示保存（source=user_direct/user_confirmed）不受限。",
        },
    )


class NoteWriteLimiter:
    """In-memory per-session / per-turn counters for accepted proactive writes."""

    def __init__(self) -> None:
        self._sessions: dict[str, dict[str, Any]] = {}

    def _bucket(self, session_id: str) -> dict[str, Any]:
        bucket = self._sessions.get(session_id)
        if bucket is None:
            bucket = {"session_count": 0, "turns": {}}
            self._sessions[session_id] = bucket
        return bucket

    @staticmethod
    def _turn_key(turn_id: Any) -> str:
        if isinstance(turn_id, int) and not isinstance(turn_id, bool):
            return str(turn_id)
        return "untracked"

    def check(
        self,
        settings: NoteTakingSettings,
        *,
        session_id: str | None,
        turn_id: Any,
    ) -> None:
        if session_id is None or not str(session_id).strip():
            return  # no trusted session identity -> no persistent limiter bucket
        bucket = self._bucket(str(session_id))
        turn_key = self._turn_key(turn_id)
        turn_used = int(bucket["turns"].get(turn_key, 0))
        if turn_used >= settings.max_writes_per_turn:
            raise _rate_limit_error(
                settings,
                scope="turn",
                used=turn_used,
                limit=settings.max_writes_per_turn,
            )
        session_used = int(bucket["session_count"])
        if session_used >= settings.max_writes_per_session:
            raise _rate_limit_error(
                settings,
                scope="session",
                used=session_used,
                limit=settings.max_writes_per_session,
            )

    def record(self, *, session_id: str | None, turn_id: Any) -> None:
        if session_id is None or not str(session_id).strip():
            return
        bucket = self._bucket(str(session_id))
        turn_key = self._turn_key(turn_id)
        bucket["session_count"] = int(bucket["session_count"]) + 1
        bucket["turns"][turn_key] = int(bucket["turns"].get(turn_key, 0)) + 1
        while len(bucket["turns"]) > _MAX_TRACKED_TURNS:
            oldest = next(iter(bucket["turns"]))
            bucket["turns"].pop(oldest, None)

    def snapshot(self, session_id: str | None) -> dict[str, Any]:
        if session_id is None:
            return {"session_count": 0, "turns": {}}
        bucket = self._sessions.get(str(session_id))
        if bucket is None:
            return {"session_count": 0, "turns": {}}
        return {"session_count": int(bucket["session_count"]), "turns": dict(bucket["turns"])}


__all__ = [
    "NOTE_SCOPE_KEYS",
    "PROACTIVE_SOURCE_KINDS",
    "NoteTakingPolicyError",
    "NoteTakingSettings",
    "NoteWriteLimiter",
    "contains_sensitive_content",
    "load_note_taking_settings",
    "safe_default_note_taking_settings",
]
