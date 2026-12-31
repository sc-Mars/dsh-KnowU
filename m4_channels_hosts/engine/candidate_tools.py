"""Engine handler module for candidate labelling/admission and consolidation (T-1827).

To be wired by T-1834 into ``EngineFacade._handlers`` / registry / tool_specs.
This module does not edit the facade, registry or tool specs.  The injected
services are duck-typed (``CandidateService`` / ``ConsolidationService``).

Handlers:

* ``label_pending(arguments)`` -- candidate queue read (never formal node bodies)
* ``label_submit(arguments)`` -- refine title/type + pending -> submitted (1..batch_submit_max)
* ``label_confirm(arguments)`` -- decision confirm/reject; confirm needs user_confirmed=true
* ``consolidate(arguments)`` -- durable enqueue + process (session_id + non-empty turns)

Scene resolution is owned by the MCP layer (T-1834 adds these tools to the
scene-injected tool sets): the handler receives the trusted ``scene_id`` as an
argument and rejects candidate items belonging to a different scene.
"""

from __future__ import annotations

from typing import Any, Mapping

from m1_memory_core.storage import Actor

from ..mcp.errors import ToolError

_LABEL_PENDING_KEYS = ("limit", "cursor", "status")
_LABEL_CONFIRM_KEYS = (
    "candidate_ids",
    "decision",
    "reason",
    "user_confirmed",
    "tier",
    "batch_id",
)


class CandidateTools:
    """Engine-side handlers for label_pending / label_submit / label_confirm / consolidate."""

    def __init__(
        self,
        candidate_service: Any,
        consolidation_service: Any = None,
        actor: Actor | None = None,
    ) -> None:
        self._candidates = candidate_service
        self._consolidation = consolidation_service
        self._actor = actor or Actor("agent", "agent:candidate-tools")

    # ------------------------------------------------------------------ helpers
    def _require(self, service: Any, capability: str) -> Any:
        if service is None:
            raise ToolError(
                "internal_error",
                f"{capability} 服务尚未接入",
                details={"capability": capability},
            )
        return service

    @staticmethod
    def _scene(arguments: Mapping[str, Any], *, required: bool = True) -> str | None:
        raw = arguments.get("scene_id")
        if raw is None:
            raw = arguments.get("project_id")
        if raw is None:
            if required:
                raise ToolError("invalid_argument", "缺少已解析的 scene_id", details={"field": "scene_id"})
            return None
        if not isinstance(raw, str) or not raw.strip():
            raise ToolError("invalid_argument", "scene_id 必须是非空字符串", details={"field": "scene_id"})
        return raw

    @staticmethod
    def _session(arguments: Mapping[str, Any]) -> str | None:
        raw = arguments.get("__session_id")
        if raw is None:
            raw = arguments.get("session_id")
        if raw is None:
            return None
        if not isinstance(raw, str):
            raise ToolError("invalid_argument", "session_id 必须是字符串", details={"field": "session_id"})
        return raw

    @staticmethod
    def _map(exc: Exception) -> ToolError:
        if isinstance(exc, ToolError):
            return exc
        code = getattr(exc, "code", None)
        details = dict(getattr(exc, "details", None) or {})
        message = str(exc) or type(exc).__name__
        if not code:
            return ToolError("internal_error", f"工具执行失败：{type(exc).__name__}", details={"reason": message[:200]})
        details["engine_code"] = str(code)
        if code == "E_CANDIDATE_CONFIRMATION_REQUIRED":
            return ToolError("confirmation_required", message, details=details)
        if code == "E_SCENE_MISMATCH":
            return ToolError("invalid_argument", message, details=details)
        if str(code).startswith("E_"):
            return ToolError("invalid_argument", message, details=details)
        return ToolError("internal_error", message, details=details)

    # ------------------------------------------------------------------ label_pending
    def label_pending(self, arguments: Mapping[str, Any]) -> Mapping[str, Any]:
        service = self._require(self._candidates, "candidate_service")
        args = dict(arguments or {})
        scene_id = self._scene(args, required=False)
        limit = args.get("limit", 10)
        cursor = args.get("cursor", 0)
        status = args.get("status", "active")
        if isinstance(limit, bool) or not isinstance(limit, int):
            raise ToolError("invalid_argument", "limit 必须是整数", details={"field": "limit"})
        if isinstance(cursor, bool) or not isinstance(cursor, int):
            raise ToolError("invalid_argument", "cursor 必须是整数", details={"field": "cursor"})
        if not isinstance(status, str):
            raise ToolError("invalid_argument", "status 必须是字符串", details={"field": "status"})
        try:
            result = service.label_pending(
                scene_id=scene_id,
                limit=limit,
                cursor=cursor,
                status=status,
            )
        except Exception as exc:  # noqa: BLE001
            raise self._map(exc) from exc
        return dict(result)

    # ------------------------------------------------------------------ label_submit
    def label_submit(self, arguments: Mapping[str, Any]) -> Mapping[str, Any]:
        service = self._require(self._candidates, "candidate_service")
        args = dict(arguments or {})
        scene_id = self._scene(args, required=True)
        items = args.get("items")
        if not isinstance(items, (list, tuple)):
            raise ToolError("invalid_argument", "items 必须是数组", details={"field": "items"})
        batch_id = args.get("batch_id")
        if batch_id is not None and not isinstance(batch_id, str):
            raise ToolError("invalid_argument", "batch_id 必须是字符串", details={"field": "batch_id"})
        try:
            result = service.label_submit(
                list(items),
                actor=self._actor,
                session_id=self._session(args),
                batch_id=batch_id,
                scene_id=scene_id,
            )
        except Exception as exc:  # noqa: BLE001
            raise self._map(exc) from exc
        return dict(result)

    # ------------------------------------------------------------------ label_confirm
    def label_confirm(self, arguments: Mapping[str, Any]) -> Mapping[str, Any]:
        service = self._require(self._candidates, "candidate_service")
        args = dict(arguments or {})
        scene_id = self._scene(args, required=True)
        candidate_ids = args.get("candidate_ids")
        if not isinstance(candidate_ids, (list, tuple)):
            raise ToolError("invalid_argument", "candidate_ids 必须是数组", details={"field": "candidate_ids"})
        decision = args.get("decision", "confirm")
        if decision not in ("confirm", "reject"):
            raise ToolError("invalid_argument", "decision 只能是 confirm 或 reject", details={"field": "decision"})
        reason = args.get("reason")
        if reason is not None and not isinstance(reason, str):
            raise ToolError("invalid_argument", "reason 必须是字符串", details={"field": "reason"})
        user_confirmed = args.get("user_confirmed")
        if user_confirmed is not None and not isinstance(user_confirmed, bool):
            raise ToolError("invalid_argument", "user_confirmed 必须是布尔值", details={"field": "user_confirmed"})
        tier = args.get("tier")
        if tier is not None and not isinstance(tier, str):
            raise ToolError("invalid_argument", "tier 必须是字符串", details={"field": "tier"})
        batch_id = args.get("batch_id")
        if batch_id is not None and not isinstance(batch_id, str):
            raise ToolError("invalid_argument", "batch_id 必须是字符串", details={"field": "batch_id"})
        try:
            result = service.label_confirm(
                list(candidate_ids),
                actor=self._actor,
                decision=decision,
                user_confirmed=user_confirmed,
                reason=reason,
                session_id=self._session(args),
                batch_id=batch_id,
                tier=tier,
                scene_id=scene_id,
            )
        except Exception as exc:  # noqa: BLE001
            raise self._map(exc) from exc
        return dict(result)

    # ------------------------------------------------------------------ consolidate
    def consolidate(self, arguments: Mapping[str, Any]) -> Mapping[str, Any]:
        service = self._require(self._consolidation, "consolidation_service")
        args = dict(arguments or {})
        scene_id = self._scene(args, required=True)
        session_id = args.get("session_id")
        if not isinstance(session_id, str) or not session_id.strip():
            raise ToolError("invalid_argument", "consolidate 需要非空 session_id", details={"field": "session_id"})
        turns = args.get("turns")
        if not isinstance(turns, (list, tuple)):
            raise ToolError("invalid_argument", "turns 必须是数组", details={"field": "turns"})
        session_end = args.get("session_end", False)
        if not isinstance(session_end, bool):
            raise ToolError("invalid_argument", "session_end 必须是布尔值", details={"field": "session_end"})
        try:
            result = service.consolidate(
                turns=list(turns),
                session_id=session_id,
                scene_id=scene_id,
                session_end=session_end,
                actor=self._actor,
            )
        except Exception as exc:  # noqa: BLE001
            raise self._map(exc) from exc
        return dict(result)

    # ------------------------------------------------------------------ misc
    def on_exit(self) -> Mapping[str, Any]:
        """Optional shutdown hook backend for composition (T-1834)."""

        service = self._require(self._consolidation, "consolidation_service")
        try:
            return dict(service.on_exit())
        except Exception as exc:  # noqa: BLE001
            raise self._map(exc) from exc


def handler_names() -> tuple[str, ...]:
    """Names T-1834 may expose through engine/facade dispatch."""

    return ("label_pending", "label_submit", "label_confirm", "consolidate")


__all__ = ["CandidateTools", "handler_names"]
