"""Engine handler module for forgetting / silent-zero observability (to be wired by T-1834).

No facade/registry edits happen here. The injected service is duck-typed (the M2
``ForgettingService`` satisfies it) so this module stays free of cross-component imports.

Handlers:

* ``feedback(arguments)`` — drop-in ``memory_feedback`` target for a ForgettingService so
  silent-zero conversion runs inside the same feedback transaction.
* ``status(arguments)`` — forgetting parameters/counts/exposure/low-weight edges.
* ``low_weight(arguments)`` — ``query_memory(include_low_weight=true)`` backend list.
* ``edge_history(arguments)`` — recovery/silence trajectory for one edge.
* ``apply_silence(arguments)`` — explicit sweep (dry_run default false at service level;
  this handler requires ``confirm=true`` for a real write, otherwise previews via dry_run).
"""

from __future__ import annotations

from typing import Any, Mapping

from m1_memory_core.storage import Actor

from ..mcp.errors import ToolError

FEEDBACK_KEYS = (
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


class ForgettingTools:
    """Engine-side handlers for forgetting, silence audit and low-weight visibility."""

    def __init__(self, forgetting_service: Any, actor: Actor | None = None) -> None:
        self._service = forgetting_service
        self._actor = actor or Actor("agent", "agent:forgetting-tools")

    def _require_service(self) -> Any:
        if self._service is None:
            raise ToolError(
                "internal_error",
                "遗忘策略服务尚未接入（forgetting service unavailable）",
                details={"capability": "forgetting_service"},
            )
        return self._service

    def feedback(self, arguments: Mapping[str, Any]) -> Mapping[str, Any]:
        service = self._require_service()
        if not callable(getattr(service, "apply_feedback", None)):
            raise ToolError(
                "internal_error",
                "注入的服务不支持 apply_feedback",
                details={"capability": "forgetting_service"},
            )
        payload = {key: arguments.get(key) for key in FEEDBACK_KEYS if key in arguments}
        if payload.get("effect") in (None, "") and payload.get("tier") in (None, ""):
            raise ToolError("invalid_argument", "tier 与 effect 至少提供一个", details={"field": "tier|effect"})
        return dict(service.apply_feedback(payload, actor=self._actor))

    def status(self, arguments: Mapping[str, Any] | None = None) -> Mapping[str, Any]:
        service = self._require_service()
        args = dict(arguments or {})
        return dict(service.get_status(scene_id=args.get("scene_id")))

    def low_weight(self, arguments: Mapping[str, Any] | None = None) -> Mapping[str, Any]:
        service = self._require_service()
        args = dict(arguments or {})
        kwargs: dict[str, Any] = {}
        if args.get("scene_id") is not None:
            kwargs["scene_id"] = args.get("scene_id")
        if args.get("include_silent") is not None:
            kwargs["include_silent"] = bool(args.get("include_silent"))
        if args.get("limit") is not None:
            kwargs["limit"] = int(args.get("limit"))
        if args.get("edge_ids") is not None:
            kwargs["edge_ids"] = list(args.get("edge_ids") or [])
        return dict(service.low_weight_report(**kwargs))

    def edge_history(self, arguments: Mapping[str, Any]) -> Mapping[str, Any]:
        service = self._require_service()
        edge_id = arguments.get("edge_id")
        if not isinstance(edge_id, str) or not edge_id.strip():
            raise ToolError("invalid_argument", "edge_history 需要 edge_id", details={"field": "edge_id"})
        return dict(service.edge_history(edge_id))

    def restore_trajectory(self, arguments: Mapping[str, Any]) -> Mapping[str, Any]:
        service = self._require_service()
        edge_id = arguments.get("edge_id")
        if not isinstance(edge_id, str) or not edge_id.strip():
            raise ToolError("invalid_argument", "restore_trajectory 需要 edge_id", details={"field": "edge_id"})
        return dict(service.restore_trajectory(edge_id))

    def apply_silence(self, arguments: Mapping[str, Any]) -> Mapping[str, Any]:
        service = self._require_service()
        edge_ids = arguments.get("edge_ids")
        if edge_ids is not None and (
            not isinstance(edge_ids, (list, tuple)) or not all(isinstance(item, str) for item in edge_ids)
        ):
            raise ToolError("invalid_argument", "edge_ids 必须是字符串数组", details={"field": "edge_ids"})
        dry_run = bool(arguments.get("dry_run", False))
        confirm = arguments.get("confirm")
        if not dry_run and confirm is not True:
            # Safe default for an unwired maintenance path: preview only.
            dry_run = True
        result = service.apply_silence(
            list(edge_ids) if edge_ids is not None else None,
            actor=self._actor,
            reason=arguments.get("reason"),
            event_id=arguments.get("event_id"),
            idempotency_key=arguments.get("idempotency_key"),
            dry_run=dry_run,
        )
        return dict(result)


def handler_names() -> tuple[str, ...]:
    """Names T-1834 may expose through engine/facade dispatch."""

    return ("feedback", "status", "low_weight", "edge_history", "restore_trajectory", "apply_silence")


__all__ = ["ForgettingTools", "FEEDBACK_KEYS", "handler_names"]
