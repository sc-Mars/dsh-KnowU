"""Engine handler module for duplicate check and maintenance governance tools.

Wired by T-1834 into ``EngineFacade._handlers``.  This module implements real
services only (no placeholder success):

* ``memory_duplicate_check`` — read-only same-title/near-title suggestion report
  from the same classifier used by the save gate (KU-PRD-C-5745).
* ``maintenance_preview(op="duplicate_review")`` — read-only judgment draft or
  preview+token for an explicit judgment (KU-PRD-C-5748).
* ``maintenance_preview(op="duplicates")`` — read-only duplicate scan.
* ``maintenance_preview/apply(op="rollback")`` — T-1824 RelationOpsService rollback.
* ``maintenance_rollback(op in {"duplicate_review","rollback"})`` — batch
  rollback/RelationRollbackOp driven by a rollback jsonl file.
* ``op="history_backfill"`` — delegates to the injected T-1829 handler.
* other ops — delegated to registered handlers (``op_handlers``) or fail with a
  truthful capability error when the composition root has not wired them.
"""

from __future__ import annotations

import dataclasses
from typing import Any, Mapping

from m1_memory_core.storage import Actor, MemoryEngine
from m2_memory_policy.duplicates import DuplicateReviewError, DuplicateReviewService
from m2_memory_policy.write import duplicate_check_report, resolve_policy_params
from m4_channels_hosts.mcp import ToolError

MAINTENANCE_OPS = (
    "anchors",
    "duplicates",
    "types",
    "coretrieval",
    "structural",
    "zombie_edges",
    "duplicate_review",
    "evo",
    "retitle",
    "archive",
    "rollback",
    "history_backfill",
)

_DUPLICATE_CHECK_KEYS = frozenset(
    {"title", "content", "similarity", "limit", "scene_id", "project_id"}
)
_MAINTENANCE_KEYS = frozenset(
    {
        "op",
        "params",
        "confirm",
        "confirm_token",
        "confirmed_by",
        "preview_id",
        "batch_id",
        "rollback_file",
        "manifest_file",
        "apply_changes",
        "reason",
        "filters",
    }
)


class GovernanceTools:
    """Engine-side handlers for memory_duplicate_check and maintenance_* tools."""

    def __init__(
        self,
        engine: MemoryEngine,
        parameters: Any,
        actor: Actor,
        *,
        duplicate_review: DuplicateReviewService | None = None,
        relation_ops: Any | None = None,
        history_backfill: Any | None = None,
        op_handlers: Mapping[str, Any] | None = None,
        data_root: Any | None = None,
    ) -> None:
        if not isinstance(engine, MemoryEngine):
            raise TypeError("engine must be a MemoryEngine")
        if not isinstance(actor, Actor):
            raise TypeError("actor must be an Actor")
        self._engine = engine
        self._parameters = parameters
        self._actor = actor
        self._duplicate_review = duplicate_review
        self._relation_ops = relation_ops
        self._history_backfill = history_backfill
        self._op_handlers: dict[str, Any] = dict(op_handlers or {})
        self._data_root = data_root

    # ------------------------------------------------------------------ helpers
    def _require_duplicate_review(self, tool: str) -> DuplicateReviewService:
        if self._duplicate_review is None:
            raise ToolError(
                "internal_error",
                f"{tool} 需要 DuplicateReviewService（由 composition 注入，含 RelationOpsService / 输出目录）",
                details={"capability": "duplicate_review", "tool": tool},
            )
        return self._duplicate_review

    def _require_relation_ops(self, tool: str) -> Any:
        if self._relation_ops is None:
            raise ToolError(
                "internal_error",
                f"{tool} 需要 RelationOpsService（由 composition 注入）",
                details={"capability": "relation_ops", "tool": tool},
            )
        return self._relation_ops

    def _validate_arguments(
        self, arguments: Any, *, allowed: frozenset[str], tool: str
    ) -> Mapping[str, Any]:
        if not isinstance(arguments, Mapping):
            raise ToolError("invalid_argument", f"{tool} 的 arguments 必须是 JSON 对象")
        unknown = [key for key in arguments if not str(key).startswith("__") and key not in allowed]
        if unknown:
            raise ToolError(
                "invalid_argument",
                f"{tool} 含未支持字段：{', '.join(sorted(str(item) for item in unknown))}",
                details={"fields": unknown, "tool": tool},
            )
        return arguments

    @staticmethod
    def _params(arguments: Mapping[str, Any]) -> dict[str, Any]:
        params = arguments.get("params")
        if params is None:
            params = {}
        if not isinstance(params, Mapping):
            raise ToolError("invalid_argument", "params 必须是对象", details={"field": "params"})
        return dict(params)

    @staticmethod
    def _op(arguments: Mapping[str, Any], tool: str) -> str:
        op = arguments.get("op")
        if not isinstance(op, str) or op not in MAINTENANCE_OPS:
            raise ToolError(
                "invalid_argument",
                f"{tool} 需要 op ∈ {list(MAINTENANCE_OPS)}",
                details={"field": "op", "allowed": list(MAINTENANCE_OPS), "actual": op},
            )
        return op

    def _existing_views(self) -> list[dict[str, Any]]:
        superseded = {
            edge.src_id
            for edge in self._engine.edges.list(edge_type="supersede", status="active")
        }
        views: list[dict[str, Any]] = []
        for node in self._engine.nodes.list(status="active", exclude_anchors=True):
            views.append(
                {
                    "id": node.id,
                    "scene_id": node.scene_id,
                    "title": node.title,
                    "body": node.body,
                    "source_kind": node.source_kind,
                    "status": node.status,
                    "derived_status": "superseded" if node.id in superseded else None,
                }
            )
        return views

    def _map_error(self, exc: BaseException, tool: str) -> ToolError:
        if isinstance(exc, ToolError):
            return exc
        code = getattr(exc, "code", None)
        if not isinstance(code, str) or not code:
            return ToolError("internal_error", f"{tool} 执行失败：{type(exc).__name__}")
        message = getattr(exc, "message", None) or str(exc) or f"{tool} 执行失败（{code}）"
        raw_details = getattr(exc, "details", None)
        details = dict(raw_details) if isinstance(raw_details, Mapping) else {}
        details["engine_code"] = code
        if code in ("E_RELATION_CONFIRMATION_REQUIRED", "E_STRUCTURAL_CONFIRMATION_REQUIRED"):
            return ToolError("confirmation_required", str(message), details=details)
        if code in (
            "E_RELATION_CONFIRM_TOKEN_INVALID",
            "E_RELATION_CONFIRMATION_INVALID",
            "E_STRUCTURAL_TOKEN_INVALID",
            "E_STRUCTURAL_TOKEN_EXPIRED",
        ):
            return ToolError(
                "confirm_token_invalid",
                str(message),
                details={**details, "reason": "confirm_token_invalid"},
            )
        if code in ("E_RELATION_CONFIRMATION_CONFLICT", "E_STRUCTURAL_CONFIRMATION_CONFLICT"):
            return ToolError("confirmation_conflict", str(message), details=details)
        if code in (
            "E_JUDGMENT_INVALID",
            "E_JUDGMENT_REQUIRED",
            "E_RELATION_REVIEW_FIELDS_REQUIRED",
            "E_REVIEW_SAMPLE_INVALID",
            "E_ROLLBACK_FILE_REQUIRED",
            "E_ROLLBACK_FILE_INVALID",
            "E_RELATION_OP_NOT_FOUND",
            "E_ROLLBACK_CONFLICT",
        ):
            return ToolError("invalid_argument", str(message), details=details)
        return ToolError("invalid_argument", str(message), details=details)

    # ------------------------------------------------------------------ memory_duplicate_check
    def memory_duplicate_check(self, arguments: Mapping[str, Any]) -> Mapping[str, Any]:
        args = self._validate_arguments(
            arguments, allowed=_DUPLICATE_CHECK_KEYS, tool="memory_duplicate_check"
        )
        title = args.get("title")
        content = args.get("content")
        if not isinstance(title, str) or not title.strip():
            raise ToolError("invalid_argument", "memory_duplicate_check 需要非空 title", details={"field": "title"})
        if content is None:
            content = ""
        if not isinstance(content, str):
            raise ToolError("invalid_argument", "content 必须是字符串", details={"field": "content"})
        scene_id = args.get("scene_id")
        project_id = args.get("project_id")
        if scene_id is not None and not isinstance(scene_id, str):
            raise ToolError("invalid_argument", "scene_id 必须是字符串", details={"field": "scene_id"})
        if project_id is not None and not isinstance(project_id, str):
            raise ToolError("invalid_argument", "project_id 必须是字符串", details={"field": "project_id"})
        if scene_id and project_id and scene_id != project_id:
            raise ToolError("invalid_argument", "scene_id 与 project_id 不一致", details={"field": "scene_id"})
        resolved_scene = scene_id or project_id
        similarity = args.get("similarity")
        if similarity is not None:
            if isinstance(similarity, bool) or not isinstance(similarity, (int, float)) or not (0.0 <= float(similarity) <= 1.0):
                raise ToolError("invalid_argument", "similarity 必须是 0..1 的数字", details={"field": "similarity"})
        limit = args.get("limit")
        if limit is not None:
            if isinstance(limit, bool) or not isinstance(limit, int) or limit < 0:
                raise ToolError("invalid_argument", "limit 必须是 >=0 的整数", details={"field": "limit"})
        params = resolve_policy_params(self._parameters)
        if similarity is not None:
            params = dataclasses.replace(params, similarity_threshold=float(similarity))
        request = {
            "id": self._engine.id_factory.new("node"),
            "title": title,
            "body": content,
            "scene_id": resolved_scene,
            "path": "duplicate_check",
        }
        report = duplicate_check_report(request, self._existing_views(), params, limit=limit)
        report["ok"] = True
        report["read_only"] = True
        report["thresholds"] = {
            "similarity_threshold": params.similarity_threshold,
            "body_similarity_merge_threshold": params.body_similarity_merge_threshold,
            "max_candidates": params.max_candidates,
        }
        report["recommended_actions"] = report.get("actions") or []
        return report

    # ------------------------------------------------------------------ maintenance preview
    def maintenance_preview(self, arguments: Mapping[str, Any]) -> Mapping[str, Any]:
        args = self._validate_arguments(arguments, allowed=_MAINTENANCE_KEYS, tool="maintenance_preview")
        op = self._op(args, "maintenance_preview")
        params = self._params(args)
        try:
            if op == "duplicate_review":
                service = self._require_duplicate_review("maintenance_preview")
                return service.preview_review(params)
            if op == "duplicates":
                service = self._require_duplicate_review("maintenance_preview")
                return service.scan_duplicates(params)
            if op == "rollback":
                return self._preview_rollback(params)
            if op == "history_backfill":
                if self._history_backfill is None:
                    raise ToolError(
                        "internal_error",
                        "maintenance_preview(op='history_backfill') 需要注入 T-1829 HistoryBackfillTools",
                        details={"capability": "history_backfill", "op": op},
                    )
                handler = self._history_backfill
                if callable(getattr(handler, "preview", None)):
                    return dict(handler.preview(args))
                raise ToolError(
                    "internal_error",
                    "history_backfill handler 缺少 preview",
                    details={"capability": "history_backfill", "op": op},
                )
            handler = self._op_handlers.get(op)
            if handler is None:
                raise ToolError(
                    "internal_error",
                    f"maintenance_preview(op='{op}') 尚未装配领域处理器（由 T-1834 composition 注入 op_handlers）",
                    details={"capability": op, "op": op},
                )
            return dict(handler.preview(args))
        except ToolError:
            raise
        except Exception as exc:  # noqa: BLE001 - mapped to stable ToolError envelope
            raise self._map_error(exc, "maintenance_preview") from exc

    def _preview_rollback(self, params: Mapping[str, Any]) -> dict[str, Any]:
        relation_ops = self._require_relation_ops("maintenance_preview")
        op_id = params.get("op_id")
        if not isinstance(op_id, str) or not op_id.strip():
            raise ToolError("invalid_argument", "rollback preview 需要 params.op_id", details={"field": "op_id"})
        record = self._engine.relation_ops.get(op_id)
        if record is None:
            raise ToolError(
                "invalid_argument",
                "关系操作记录不存在",
                details={"engine_code": "E_RELATION_OP_NOT_FOUND", "op_id": op_id},
            )
        if record.metadata.get("target_existing"):
            raise ToolError(
                "invalid_argument",
                "该 supersede 记录的目标是既有节点（不创建结果节点），不能走 RelationRollbackOp；"
                "请用 maintenance_rollback(op='rollback', rollback_file=<batch/rollback.jsonl>, apply_changes=true)",
                details={
                    "reason": "target_existing_requires_batch_rollback",
                    "op_id": op_id,
                    "manifest_ref": record.manifest_ref,
                    "batch_id": record.batch_id,
                },
            )
        return relation_ops.preview_rollback(op_id, actor=self._actor)

    # ------------------------------------------------------------------ maintenance apply
    def maintenance_apply(self, arguments: Mapping[str, Any]) -> Mapping[str, Any]:
        args = self._validate_arguments(arguments, allowed=_MAINTENANCE_KEYS, tool="maintenance_apply")
        op = self._op(args, "maintenance_apply")
        params = self._params(args)
        if args.get("confirm") is not True:
            raise ToolError(
                "confirmation_required",
                f"maintenance_apply(op='{op}') 必须显式确认：confirm=true + preview 签发的一次性 confirm_token",
                details={"preview_required": True, "op": op},
            )
        token = args.get("confirm_token")
        if not isinstance(token, str) or not token.strip():
            raise ToolError(
                "confirmation_required",
                f"maintenance_apply(op='{op}') 需要 preview 返回的 confirm_token",
                details={"preview_required": True, "op": op},
            )
        try:
            if op == "duplicate_review":
                service = self._require_duplicate_review("maintenance_apply")
                return service.apply_review(
                    params,
                    confirm=True,
                    confirm_token=token,
                    confirmed_by=args.get("confirmed_by"),
                    actor=self._actor,
                )
            if op == "rollback":
                relation_ops = self._require_relation_ops("maintenance_apply")
                op_id = params.get("op_id")
                if not isinstance(op_id, str) or not op_id.strip():
                    raise ToolError("invalid_argument", "rollback apply 需要 params.op_id", details={"field": "op_id"})
                record = self._engine.relation_ops.get(op_id)
                if record is not None and record.metadata.get("target_existing"):
                    raise ToolError(
                        "invalid_argument",
                        "该 supersede 记录的目标是既有节点，请用 maintenance_rollback(op='rollback', rollback_file=<batch/rollback.jsonl>, apply_changes=true)",
                        details={"reason": "target_existing_requires_batch_rollback", "op_id": op_id},
                    )
                return relation_ops.apply_rollback(
                    op_id,
                    confirm_token=token,
                    confirm=True,
                    confirmed_by=args.get("confirmed_by"),
                    actor=self._actor,
                )
            if op == "history_backfill":
                if self._history_backfill is None:
                    raise ToolError(
                        "internal_error",
                        "maintenance_apply(op='history_backfill') 需要注入 T-1829 HistoryBackfillTools",
                        details={"capability": "history_backfill", "op": op},
                    )
                return dict(self._history_backfill.apply(args))
            handler = self._op_handlers.get(op)
            if handler is None:
                raise ToolError(
                    "internal_error",
                    f"maintenance_apply(op='{op}') 尚未装配领域处理器（由 T-1834 composition 注入 op_handlers）",
                    details={"capability": op, "op": op},
                )
            return dict(handler.apply(args))
        except ToolError:
            raise
        except Exception as exc:  # noqa: BLE001
            raise self._map_error(exc, "maintenance_apply") from exc

    # ------------------------------------------------------------------ maintenance rollback
    def maintenance_rollback(self, arguments: Mapping[str, Any]) -> Mapping[str, Any]:
        args = self._validate_arguments(arguments, allowed=_MAINTENANCE_KEYS, tool="maintenance_rollback")
        op = args.get("op")
        if not isinstance(op, str) or op not in MAINTENANCE_OPS:
            raise ToolError(
                "invalid_argument",
                f"maintenance_rollback 需要 op ∈ {list(MAINTENANCE_OPS)}",
                details={"field": "op", "allowed": list(MAINTENANCE_OPS), "actual": op},
            )
        apply_changes = args.get("apply_changes", False)
        if not isinstance(apply_changes, bool):
            raise ToolError("invalid_argument", "apply_changes 必须是布尔值（默认 false=dry-run）", details={"field": "apply_changes"})
        params = self._params(args) if args.get("params") is not None else {}
        try:
            if op in ("duplicate_review", "rollback"):
                service = self._require_duplicate_review("maintenance_rollback")
                return service.rollback(
                    args.get("rollback_file") or params.get("rollback_file"),
                    manifest_file=args.get("manifest_file") or params.get("manifest_file"),
                    batch_id=args.get("batch_id") or params.get("batch_id"),
                    apply_changes=apply_changes,
                    confirmed_by=args.get("confirmed_by") or "user:maintenance",
                    reason=args.get("reason"),
                )
            if op == "history_backfill":
                if self._history_backfill is None:
                    raise ToolError(
                        "internal_error",
                        "maintenance_rollback(op='history_backfill') 需要注入 T-1829 HistoryBackfillTools",
                        details={"capability": "history_backfill", "op": op},
                    )
                return dict(self._history_backfill.rollback(args))
            handler = self._op_handlers.get(op)
            if handler is None:
                raise ToolError(
                    "internal_error",
                    f"maintenance_rollback(op='{op}') 尚未装配领域处理器（由 T-1834 composition 注入 op_handlers）",
                    details={"capability": op, "op": op},
                )
            return dict(handler.rollback(args))
        except ToolError:
            raise
        except Exception as exc:  # noqa: BLE001
            raise self._map_error(exc, "maintenance_rollback") from exc


__all__ = ["GovernanceTools", "MAINTENANCE_OPS"]
