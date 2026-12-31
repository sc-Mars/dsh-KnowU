"""Engine handler module for feedback + history_backfill (to be wired by T-1834).

FeedbackTools.record_feedback accepts the full v5.1 event (tier/tier_direction/exposed_ids)
and delegates to the M2 FeedbackPolicyService/WritePolicyService (ledger-first, persistent
idempotency). HistoryBackfillTools exposes preview/apply/rollback for the maintenance
tools (op="history_backfill"). No facade/registry edits happen here.
"""

from __future__ import annotations

from typing import Any, Mapping

from m1_memory_core.storage import Actor

from ..mcp.errors import ToolError

_FEEDBACK_KEYS = (
    "feedback_event_id",
    "scene_id",
    "query_id",
    "rcpt",
    "session_id",
    "used",
    "unused",
    "rejected",
    "effect",
    "tier",
    "tier_direction",
    "evidence",
    "reason",
    "confidence",
    "idempotency_key",
    "exposed_ids",
    "attribution_paths",
    "supersede_confirmed",
)


class FeedbackTools:
    """memory_feedback engine-side handler (replaces the key-filtering legacy facade path)."""

    def __init__(self, engine: Any, feedback_service: Any, actor: Actor) -> None:
        self._engine = engine
        self._service = feedback_service
        self._actor = actor

    def record_feedback(self, arguments: Mapping[str, Any]) -> Mapping[str, Any]:
        if self._service is None or not callable(getattr(self._service, "apply_feedback", None)):
            raise ToolError(
                "internal_error",
                "反馈领域服务尚未接入（feedback service unavailable）",
                details={"capability": "feedback_service"},
            )
        payload = {key: arguments.get(key) for key in _FEEDBACK_KEYS if key in arguments}
        if payload.get("effect") in (None, "") and payload.get("tier") in (None, ""):
            raise ToolError("invalid_argument", "tier 与 effect 至少提供一个", details={"field": "tier|effect"})
        result = self._service.apply_feedback(payload, actor=self._actor)
        return dict(result)

    def stats(self, arguments: Mapping[str, Any] | None = None) -> Mapping[str, Any]:
        if self._service is None or not callable(getattr(self._service, "stats", None)):
            return {"events": 0, "realtime_events": 0, "backfill_rows": 0, "by_tier": {}, "latest_seq": 0}
        return dict(self._service.stats())


class HistoryBackfillTools:
    """maintenance_preview/apply/rollback handler block for op="history_backfill"."""

    def __init__(self, backfill_service: Any) -> None:
        self._service = backfill_service

    def _require_service(self) -> Any:
        if self._service is None:
            raise ToolError(
                "internal_error",
                "历史回填服务尚未接入（history_backfill service unavailable）",
                details={"capability": "history_backfill"},
            )
        return self._service

    @staticmethod
    def _params(arguments: Mapping[str, Any]) -> dict[str, Any]:
        params = arguments.get("params")
        if params is None:
            params = arguments.get("filters")
        if params is None:
            params = {}
        if not isinstance(params, Mapping):
            raise ToolError("invalid_argument", "params 必须是对象", details={"field": "params"})
        return dict(params)

    def preview(self, arguments: Mapping[str, Any]) -> Mapping[str, Any]:
        service = self._require_service()
        return service.preview(self._params(arguments))

    def apply(self, arguments: Mapping[str, Any]) -> Mapping[str, Any]:
        service = self._require_service()
        confirm = arguments.get("confirm")
        confirm_token = arguments.get("confirm_token")
        preview_id = arguments.get("preview_id")
        if confirm is not True:
            raise ToolError(
                "confirmation_required",
                "history_backfill 必须显式确认（confirm=true + preview 签发的一次性 token）",
                details={"preview_required": True},
            )
        if not confirm_token and not preview_id:
            raise ToolError(
                "confirmation_required",
                "history_backfill 需要 preview 返回的 confirm_token",
                details={"preview_required": True},
            )
        filters = self._params(arguments) if arguments.get("params") is not None or arguments.get("filters") is not None else None
        try:
            return service.apply(
                filters,
                confirm=True,
                preview_id=preview_id,
                confirm_token=confirm_token,
                batch_id=arguments.get("batch_id"),
            )
        except Exception as exc:  # noqa: BLE001 - stable tool error mapping
            code = getattr(exc, "code", None)
            if isinstance(code, str) and code in ("E_BACKFILL_PLAN_CONFLICT", "E_BACKFILL_CONFIRMATION_REQUIRED"):
                mapped = "confirmation_conflict" if code == "E_BACKFILL_PLAN_CONFLICT" else "confirm_token_invalid"
                raise ToolError(mapped, str(exc), details={"engine_code": code}) from exc
            raise

    def rollback(self, arguments: Mapping[str, Any]) -> Mapping[str, Any]:
        service = self._require_service()
        batch_id = arguments.get("batch_id") or arguments.get("batch")
        if not isinstance(batch_id, str) or not batch_id.strip():
            raise ToolError("invalid_argument", "history_backfill rollback 需要 batch_id", details={"field": "batch_id"})
        apply_changes = bool(arguments.get("apply_changes", False))
        return service.rollback(batch_id, apply_changes=apply_changes, reason=arguments.get("reason"))
