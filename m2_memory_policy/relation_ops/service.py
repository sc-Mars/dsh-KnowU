"""Relation operation orchestration: merge/split preview->confirm->apply and rollback.

The service is pure policy/orchestration over M1 public APIs:
* preview  : read-only planning + one-time confirm token bound to the request;
* apply    : explicit confirm + user confirmation + single atomic M1 write op;
* rollback : preview->confirm->single atomic M1 RelationRollbackOp (zero deletes).
"""

from __future__ import annotations

import copy
from typing import Any, Mapping, Sequence

from m1_memory_core.storage import (
    Actor,
    EdgeRecord,
    MemoryEngine,
    NodeRecord,
    NodeRelationOpRecord,
    RelationMergeOp,
    RelationOpsStore,
    RelationResultSpec,
    RelationRollbackOp,
    RelationSplitOp,
    StorageError,
)

from .confirmation import RelationConfirmationAuthority, RelationConfirmationRef
from .errors import RelationOpsError

_MERGE_RESULT_KEYS = ("title", "content", "type", "source_refs", "evidence")
_SPLIT_PART_KEYS = ("title", "content", "type")
_ROLLBACK_ACTIONS = ("supersede", "merge", "split")


def _error(code: str, message: str, **details: Any) -> RelationOpsError:
    return RelationOpsError(code, message, details=details or None)


class RelationOpsService:
    """M2 domain service for merge/split/rollback over one M1 MemoryEngine."""

    def __init__(
        self,
        engine: MemoryEngine,
        *,
        confirmations: RelationConfirmationAuthority | None = None,
        ttl_seconds: float | None = None,
        clock: Any | None = None,
        parameters: Any | None = None,
    ) -> None:
        if not isinstance(engine, MemoryEngine):
            raise TypeError("engine must be a MemoryEngine")
        self._engine = engine
        self._parameters = parameters
        if confirmations is None:
            if ttl_seconds is None:
                raise ValueError(
                    "RelationOpsService requires an injected RelationConfirmationAuthority "
                    "or ttl_seconds (archive_confirmation_ttl_seconds external config)"
                )
            confirmations = RelationConfirmationAuthority(
                engine.logs_dir / "relation-op-confirmations.jsonl",
                ttl_seconds=ttl_seconds,
                clock=clock,
            )
        self._confirmations = confirmations

    @property
    def engine(self) -> MemoryEngine:
        return self._engine

    @property
    def confirmations(self) -> RelationConfirmationAuthority:
        return self._confirmations

    @property
    def relation_ops(self) -> RelationOpsStore:
        return self._engine.relation_ops

    # ------------------------------------------------------------------ input validation
    def _node_limits(self) -> Any:
        return self._engine.node_limits

    def _normalize_basis(self, basis: Any) -> str:
        if not isinstance(basis, str) or not basis.strip():
            raise _error("E_WRITE_OPERATION_INVALID", "basis 必填且非空", field="basis")
        if len(basis) > 500:
            raise _error("E_WRITE_OPERATION_INVALID", "basis 长度必须 <= 500", field="basis")
        return basis

    def _normalize_result(self, result: Any, *, field: str = "result") -> dict[str, Any]:
        if not isinstance(result, Mapping):
            raise _error("E_WRITE_OPERATION_INVALID", f"{field} 必须是对象", field=field)
        unknown = sorted(set(result) - set(_MERGE_RESULT_KEYS))
        if unknown:
            raise _error(
                "E_WRITE_OPERATION_INVALID",
                f"{field} 含不支持字段",
                field=field,
                fields=unknown,
            )
        title = result.get("title")
        content = result.get("content")
        limits = self._node_limits()
        if not isinstance(title, str) or not title.strip():
            raise _error("E_WRITE_OPERATION_INVALID", f"{field}.title 必填且非空", field=f"{field}.title")
        if len(title.strip()) > limits.title_max_chars:
            raise _error(
                "E_WRITE_OPERATION_INVALID",
                f"{field}.title 长度必须 <= {limits.title_max_chars}",
                field=f"{field}.title",
            )
        if not isinstance(content, str) or not content.strip():
            raise _error("E_WRITE_OPERATION_INVALID", f"{field}.content 必填且非空", field=f"{field}.content")
        if len(content) > limits.body_max_chars:
            raise _error(
                "E_WRITE_OPERATION_INVALID",
                f"{field}.content 长度必须 <= {limits.body_max_chars}",
                field=f"{field}.content",
            )
        content_tag = result.get("type")
        if content_tag is not None and not isinstance(content_tag, str):
            raise _error("E_WRITE_OPERATION_INVALID", f"{field}.type 必须是字符串或 null", field=f"{field}.type")
        source_refs = result.get("source_refs") or ()
        evidence = result.get("evidence") or ()
        for name, items in (("source_refs", source_refs), ("evidence", evidence)):
            if isinstance(items, (str, bytes)) or not isinstance(items, Sequence):
                raise _error(
                    "E_WRITE_OPERATION_INVALID",
                    f"{field}.{name} 必须是数组",
                    field=f"{field}.{name}",
                )
            if any(not isinstance(item, Mapping) for item in items):
                raise _error(
                    "E_WRITE_OPERATION_INVALID",
                    f"{field}.{name} 数组项必须是对象",
                    field=f"{field}.{name}",
                )
        return {
            "title": title,
            "content": content,
            "type": content_tag,
            "source_refs": [dict(item) for item in source_refs],
            "evidence": [dict(item) for item in evidence],
        }

    def _normalize_part(self, part: Any, index: int) -> dict[str, Any]:
        field = f"parts[{index}]"
        if not isinstance(part, Mapping):
            raise _error("E_WRITE_OPERATION_INVALID", f"{field} 必须是对象", field=field)
        unknown = sorted(set(part) - set(_SPLIT_PART_KEYS))
        if unknown:
            raise _error(
                "E_WRITE_OPERATION_INVALID",
                f"{field} 含不支持字段（仅 title/content/type）",
                field=field,
                fields=unknown,
            )
        normalized = self._normalize_result(part, field=field)
        return {
            "title": normalized["title"],
            "content": normalized["content"],
            "type": normalized["type"],
        }

    def _normalize_parts(self, parts: Any) -> list[dict[str, Any]]:
        if isinstance(parts, (str, bytes)) or not isinstance(parts, Sequence):
            raise _error("E_WRITE_OPERATION_INVALID", "parts 必须是数组", field="parts")
        items = list(parts)
        if not (2 <= len(items) <= 20):
            raise _error("E_WRITE_OPERATION_INVALID", "parts 数量必须为 2..20", field="parts")
        return [self._normalize_part(item, index) for index, item in enumerate(items)]

    def _normalize_source_ids(self, source_node_ids: Any, *, minimum: int, maximum: int) -> list[str]:
        if isinstance(source_node_ids, (str, bytes)) or not isinstance(source_node_ids, Sequence):
            raise _error("E_WRITE_OPERATION_INVALID", "source_node_ids 必须是数组", field="source_node_ids")
        ids = list(source_node_ids)
        if not (minimum <= len(ids) <= maximum):
            raise _error(
                "E_WRITE_OPERATION_INVALID",
                f"source_node_ids 数量必须为 {minimum}..{maximum}",
                field="source_node_ids",
            )
        for item in ids:
            if not isinstance(item, str) or not item.strip():
                raise _error("E_WRITE_OPERATION_INVALID", "source_node_ids 项必须是非空字符串", field="source_node_ids")
        if len(set(ids)) != len(ids):
            raise _error("E_WRITE_OPERATION_INVALID", "source_node_ids 不可重复", field="source_node_ids")
        return ids

    def _normalize_scene_hint(self, scene_id: Any) -> str | None:
        if scene_id is None:
            return None
        if not isinstance(scene_id, str) or not scene_id.strip():
            raise _error("E_WRITE_OPERATION_INVALID", "scene_id 必须是非空字符串或省略", field="scene_id")
        return scene_id

    def _scene_from_nodes(
        self, nodes: Sequence[NodeRecord], scene_hint: str | None
    ) -> str | None:
        scenes = {node.scene_id for node in nodes}
        if len(scenes) > 1:
            raise _error(
                "E_RELATION_SCENE_MISMATCH",
                "关系操作的源节点必须属于同一 scene",
                scene_ids=sorted(str(item) for item in scenes),
            )
        scene = next(iter(scenes)) if scenes else None
        if scene_hint is not None and scene_hint != scene:
            raise _error(
                "E_SCENE_MISMATCH",
                "显式 scene_id 与源节点 scene 不一致",
                expected_scene_id=scene_hint,
                actual_scene_id=scene,
            )
        return scene

    def _load_active_sources(
        self, source_ids: Sequence[str], scene_hint: str | None
    ) -> tuple[list[NodeRecord], str | None]:
        nodes: list[NodeRecord] = []
        for node_id in source_ids:
            node = self._engine.nodes.get(node_id)
            if node is None:
                raise _error(
                    "E_MERGE_SOURCE_NOT_ACTIVE",
                    "合并/拆分源节点不存在",
                    node_id=node_id,
                    status="missing",
                )
            effective = self._engine.nodes.effective_status(node_id)
            if effective != "active":
                raise _error(
                    "E_MERGE_SOURCE_NOT_ACTIVE",
                    "合并/拆分源节点必须为 effective active",
                    node_id=node_id,
                    status=effective,
                )
            nodes.append(node)
        scene = self._scene_from_nodes(nodes, scene_hint)
        return nodes, scene

    def _fingerprint(self, node_id: str) -> dict[str, Any]:
        node = self._engine.nodes.get(node_id)
        if node is None:
            raise _error("E_MERGE_SOURCE_NOT_ACTIVE", "合并/拆分源节点不存在", node_id=node_id, status="missing")
        effective = self._engine.nodes.effective_status(node_id)
        if effective != "active":
            raise _error(
                "E_MERGE_SOURCE_NOT_ACTIVE",
                "合并/拆分源节点必须为 effective active",
                node_id=node_id,
                status=effective,
            )
        return {
            "revision": node.revision,
            "state_hash": node.state_hash(),
            "status": node.status,
            "effective_status": effective,
        }

    def _actor_dict(self, actor: Actor | None) -> dict[str, Any] | None:
        if actor is None:
            return None
        if not isinstance(actor, Actor):
            raise _error("E_WRITE_OPERATION_INVALID", "actor must be an Actor")
        return {"kind": actor.kind, "id": actor.id}

    # ------------------------------------------------------------------ plans
    def _plan_merge(
        self,
        source_ids: Sequence[str],
        normalized: Mapping[str, Any],
        *,
        scene_hint: str | None = None,
        planned_ids: Sequence[str] | None = None,
    ) -> dict[str, Any]:
        nodes, scene = self._load_active_sources(source_ids, scene_hint)
        if planned_ids is None:
            planned = [self._engine.id_factory.new("node")]
        else:
            planned = [str(item) for item in planned_ids]
            if len(planned) != 1 or any(not item.strip() for item in planned):
                raise _error("E_RELATION_CONFIRMATION_CONFLICT", "预览计划的结果节点 id 非法")
        fingerprints = {node.id: self._fingerprint(node.id) for node in nodes}
        result_preview = {
            "title": normalized["title"],
            "content": normalized["content"],
            "type": normalized["type"],
        }
        return {
            "operation": "merge",
            "source_node_ids": list(source_ids),
            "result": result_preview,
            "normalized_result": dict(normalized),
            "nodes_to_archive": list(source_ids),
            "edges_to_create": [{"from": source_id, "to": planned[0]} for source_id in source_ids],
            "planned_result_node_ids": planned,
            "source_fingerprints": fingerprints,
            "scene_id": scene,
        }

    def _plan_split(
        self,
        source_node_id: str,
        parts: Sequence[Mapping[str, Any]],
        *,
        scene_hint: str | None = None,
        planned_ids: Sequence[str] | None = None,
    ) -> dict[str, Any]:
        if not isinstance(source_node_id, str) or not source_node_id.strip():
            raise _error("E_WRITE_OPERATION_INVALID", "source_node_id 必填", field="source_node_id")
        nodes, scene = self._load_active_sources([source_node_id], scene_hint)
        titles = [str(part["title"]).strip() for part in parts]
        if len(set(titles)) != len(titles):
            raise _error("E_RELATION_DUPLICATE_RESULT", "split parts 存在重复标题", titles=titles)
        if planned_ids is None:
            planned = [self._engine.id_factory.new("node") for _ in parts]
        else:
            planned = [str(item) for item in planned_ids]
            if len(planned) != len(parts) or any(not item.strip() for item in planned) or len(set(planned)) != len(planned):
                raise _error("E_RELATION_CONFIRMATION_CONFLICT", "预览计划的结果节点 id 非法")
        fingerprints = {node.id: self._fingerprint(node.id) for node in nodes}
        parts_preview = [
            {"title": part["title"], "content": part["content"], "type": part["type"]}
            for part in parts
        ]
        return {
            "operation": "split",
            "source_node_id": source_node_id,
            "source_node_ids": [source_node_id],
            "parts": parts_preview,
            "normalized_parts": [dict(part) for part in parts],
            "nodes_to_archive": [source_node_id],
            "edges_to_create": [
                {"from": source_node_id, "to": planned_id} for planned_id in planned
            ],
            "planned_result_node_ids": planned,
            "source_fingerprints": fingerprints,
            "scene_id": scene,
        }

    def plan_merge(
        self,
        source_node_ids: Sequence[str],
        result: Mapping[str, Any],
        *,
        scene_id: str | None = None,
        allow_single_source: bool = False,
    ) -> dict[str, Any]:
        source_ids = self._normalize_source_ids(
            source_node_ids, minimum=1 if allow_single_source else 2, maximum=10
        )
        normalized = self._normalize_result(result)
        scene_hint = self._normalize_scene_hint(scene_id)
        plan = self._plan_merge(source_ids, normalized, scene_hint=scene_hint)
        return self._public_plan(plan)

    def plan_split(
        self,
        source_node_id: str,
        parts: Sequence[Mapping[str, Any]],
        *,
        scene_id: str | None = None,
    ) -> dict[str, Any]:
        normalized = self._normalize_parts(parts)
        scene_hint = self._normalize_scene_hint(scene_id)
        plan = self._plan_split(source_node_id, normalized, scene_hint=scene_hint)
        return self._public_plan(plan)

    def _public_plan(self, plan: Mapping[str, Any]) -> dict[str, Any]:
        keys = (
            "operation",
            "source_node_ids",
            "result",
            "source_node_id",
            "parts",
            "nodes_to_archive",
            "edges_to_create",
            "planned_result_node_ids",
            "source_fingerprints",
            "scene_id",
        )
        return {key: copy.deepcopy(plan[key]) for key in keys if key in plan}

    # ------------------------------------------------------------------ previews
    def _preview_payload(self, plan: Mapping[str, Any]) -> dict[str, Any]:
        if plan["operation"] == "merge":
            return {
                "operation": "merge",
                "source_node_ids": list(plan["source_node_ids"]),
                "result": dict(plan["result"]),
                "nodes_to_archive": list(plan["nodes_to_archive"]),
                "edges_to_create": [dict(item) for item in plan["edges_to_create"]],
            }
        return {
            "operation": "split",
            "source_node_id": plan["source_node_id"],
            "parts": [dict(item) for item in plan["parts"]],
            "nodes_to_archive": list(plan["nodes_to_archive"]),
            "edges_to_create": [dict(item) for item in plan["edges_to_create"]],
        }

    def _merge_binding(
        self,
        plan: Mapping[str, Any],
        basis: str,
        actor: Actor | None,
        session_id: str | None,
    ) -> dict[str, Any]:
        return {
            "tool": "memory_merge",
            "action": "merge",
            "scene_id": plan["scene_id"],
            "source_node_ids": list(plan["source_node_ids"]),
            "result": copy.deepcopy(plan["normalized_result"]),
            "basis": basis,
            "planned_result_node_ids": list(plan["planned_result_node_ids"]),
            "source_fingerprints": copy.deepcopy(plan["source_fingerprints"]),
            "actor": self._actor_dict(actor),
            "session_id": session_id,
        }

    def _split_binding(
        self,
        plan: Mapping[str, Any],
        basis: str,
        actor: Actor | None,
        session_id: str | None,
    ) -> dict[str, Any]:
        return {
            "tool": "memory_split",
            "action": "split",
            "scene_id": plan["scene_id"],
            "source_node_ids": [plan["source_node_id"]],
            "parts": copy.deepcopy(plan["normalized_parts"]),
            "basis": basis,
            "planned_result_node_ids": list(plan["planned_result_node_ids"]),
            "source_fingerprints": copy.deepcopy(plan["source_fingerprints"]),
            "actor": self._actor_dict(actor),
            "session_id": session_id,
        }

    def preview_merge(
        self,
        source_node_ids: Sequence[str],
        result: Mapping[str, Any],
        basis: str,
        *,
        actor: Actor | None = None,
        session_id: str | None = None,
        scene_id: str | None = None,
        allow_single_source: bool = False,
    ) -> dict[str, Any]:
        source_ids = self._normalize_source_ids(
            source_node_ids, minimum=1 if allow_single_source else 2, maximum=10
        )
        normalized = self._normalize_result(result)
        basis_value = self._normalize_basis(basis)
        scene_hint = self._normalize_scene_hint(scene_id)
        plan = self._plan_merge(source_ids, normalized, scene_hint=scene_hint)
        binding = self._merge_binding(plan, basis_value, actor, session_id)
        preview_id, raw_token, expires_at = self._confirmations.create_preview(
            action="merge", tool="memory_merge", binding=binding
        )
        return {
            "ok": True,
            "status": "preview",
            "preview": self._preview_payload(plan),
            "confirm_token": f"{preview_id}.{raw_token}",
            "expires_at": expires_at,
            "warnings": [],
            "skipped": [],
            "scene_id": plan["scene_id"],
            "scene_ids": [plan["scene_id"]] if plan["scene_id"] is not None else [],
        }

    def preview_split(
        self,
        source_node_id: str,
        parts: Sequence[Mapping[str, Any]],
        basis: str,
        *,
        actor: Actor | None = None,
        session_id: str | None = None,
        scene_id: str | None = None,
    ) -> dict[str, Any]:
        normalized = self._normalize_parts(parts)
        basis_value = self._normalize_basis(basis)
        scene_hint = self._normalize_scene_hint(scene_id)
        plan = self._plan_split(source_node_id, normalized, scene_hint=scene_hint)
        binding = self._split_binding(plan, basis_value, actor, session_id)
        preview_id, raw_token, expires_at = self._confirmations.create_preview(
            action="split", tool="memory_split", binding=binding
        )
        return {
            "ok": True,
            "status": "preview",
            "preview": self._preview_payload(plan),
            "confirm_token": f"{preview_id}.{raw_token}",
            "expires_at": expires_at,
            "warnings": [],
            "skipped": [],
            "scene_id": plan["scene_id"],
            "scene_ids": [plan["scene_id"]] if plan["scene_id"] is not None else [],
        }

    # ------------------------------------------------------------------ confirmation helpers
    def _split_token(self, confirm_token: Any) -> tuple[str, str]:
        if not isinstance(confirm_token, str) or not confirm_token:
            raise _error("E_RELATION_CONFIRMATION_REQUIRED", "confirm_token 必填")
        preview_id, separator, raw = confirm_token.partition(".")
        if not separator or not preview_id or not raw:
            raise _error("E_RELATION_CONFIRM_TOKEN_INVALID", "confirm_token 格式无效")
        return preview_id, raw

    def _require_confirmed_by(self, confirmed_by: Any) -> str:
        if (
            not isinstance(confirmed_by, str)
            or not confirmed_by.startswith("user:")
            or len(confirmed_by.strip()) <= len("user:")
        ):
            raise _error(
                "E_RELATION_CONFIRMATION_REQUIRED",
                "执行 merge/split/rollback 必须提供 confirmed_by=user:<id>",
                field="confirmed_by",
            )
        return confirmed_by

    def _require_confirm_flag(self, confirm: Any) -> None:
        if confirm is not True:
            raise _error("E_RELATION_CONFIRMATION_REQUIRED", "必须显式 confirm=true 才执行")

    def _user_actor(self, confirmed_by: str) -> Actor:
        return Actor("user", confirmed_by)

    def _preview_or_invalid(self, confirm_token: Any, *, tool: str, action: str) -> tuple[str, str, dict[str, Any]]:
        preview_id, raw = self._split_token(confirm_token)
        preview = self._confirmations.get_preview(preview_id)
        if preview is None:
            raise _error("E_RELATION_CONFIRM_TOKEN_INVALID", "unknown preview_id")
        if preview.get("tool") != tool or preview.get("action") != action:
            raise _error("E_RELATION_CONFIRM_TOKEN_INVALID", "confirm_token 绑定的工具/动作不匹配")
        if not self._confirmations.token_hash_matches(preview, raw):
            raise _error("E_RELATION_CONFIRM_TOKEN_INVALID", "confirm_token 与预览不匹配")
        return preview_id, raw, preview

    def _require_applied_owner(self, preview: Mapping[str, Any], confirmed_by: str) -> None:
        confirmation = preview.get("confirmation")
        if isinstance(confirmation, Mapping) and confirmation.get("confirmed_by") != confirmed_by:
            raise _error(
                "E_RELATION_CONFIRM_TOKEN_INVALID",
                "confirm_token 已由其他用户确认，不能由当前请求重放",
            )

    @staticmethod
    def _request_view(binding: Mapping[str, Any], keys: Sequence[str]) -> dict[str, Any]:
        return {key: copy.deepcopy(binding.get(key)) for key in keys}

    def _merge_request_view(self, binding: Mapping[str, Any]) -> dict[str, Any]:
        return self._request_view(
            binding,
            ("tool", "action", "scene_id", "source_node_ids", "result", "basis", "actor", "session_id"),
        )

    def _split_request_view(self, binding: Mapping[str, Any]) -> dict[str, Any]:
        return self._request_view(
            binding,
            ("tool", "action", "scene_id", "source_node_ids", "parts", "basis", "actor", "session_id"),
        )

    def _confirm_for_apply(
        self,
        preview_id: str,
        raw: str,
        confirmed_by: str,
    ) -> RelationConfirmationRef:
        return self._confirmations.confirm(preview_id, raw, confirmed_by)

    def _safe_mark_applied(
        self, ref: RelationConfirmationRef, op_id: str, receipt: Mapping[str, Any]
    ) -> None:
        try:
            self._confirmations.mark_applied(ref, op_id=op_id, receipt=receipt)
        except OSError:
            # DB is the durable idempotency source (node_relation_ops.metadata.token_ref);
            # ledger append failure only degrades the confirmation ledger mirror.
            return

    # ------------------------------------------------------------------ merge apply
    def apply_merge(
        self,
        source_node_ids: Sequence[str],
        result: Mapping[str, Any],
        basis: str,
        *,
        confirm_token: Any,
        confirm: Any = False,
        confirmed_by: Any = None,
        actor: Actor | None = None,
        session_id: str | None = None,
        scene_id: str | None = None,
        batch_id: str | None = None,
        manifest_ref: str | None = None,
        allow_single_source: bool = False,
    ) -> dict[str, Any]:
        self._require_confirm_flag(confirm)
        confirmed = self._require_confirmed_by(confirmed_by)
        source_ids = self._normalize_source_ids(
            source_node_ids, minimum=1 if allow_single_source else 2, maximum=10
        )
        normalized = self._normalize_result(result)
        basis_value = self._normalize_basis(basis)
        scene_hint = self._normalize_scene_hint(scene_id)
        preview_id, raw, preview = self._preview_or_invalid(
            confirm_token, tool="memory_merge", action="merge"
        )
        stored = preview["binding"]
        args_view = {
            "tool": "memory_merge",
            "action": "merge",
            "source_node_ids": source_ids,
            "result": copy.deepcopy(normalized),
            "basis": basis_value,
            "actor": self._actor_dict(actor),
            "session_id": session_id,
        }
        if self._merge_request_view(stored) != {
            **args_view,
            "scene_id": stored.get("scene_id"),
        }:
            raise _error("E_RELATION_CONFIRM_TOKEN_INVALID", "confirm_token 与本次请求参数不匹配")
        applied = preview.get("applied")
        if isinstance(applied, Mapping):
            self._require_applied_owner(preview, confirmed)
            return copy.deepcopy(dict(applied.get("receipt") or {}))
        ref = self._confirm_for_apply(preview_id, raw, confirmed)
        existing = self._engine.relation_ops.find_by_confirmation_token(ref.token_ref)
        if existing is not None:
            if existing.metadata.get("binding_hash") != preview.get("binding_hash"):
                raise _error("E_RELATION_CONFIRMATION_CONFLICT", "confirm_token 已绑定其他请求")
            output = self._apply_output_from_record(existing, "merge")
            self._safe_mark_applied(ref, existing.op_id, output)
            return output
        planned_ids = list(stored.get("planned_result_node_ids") or [])
        stored_fingerprints = stored.get("source_fingerprints") or {}
        for source_id in source_ids:
            current = self._fingerprint(source_id)
            if current != stored_fingerprints.get(source_id):
                raise _error(
                    "E_RELATION_CONFIRMATION_CONFLICT",
                    "源节点在预览后发生变化，请重新预览",
                    node_id=source_id,
                )
        plan = self._plan_merge(
            source_ids, normalized, scene_hint=scene_hint, planned_ids=planned_ids
        )
        binding = self._merge_binding(plan, basis_value, actor, session_id)
        if self._merge_request_view(binding) != self._merge_request_view(stored):
            raise _error("E_RELATION_CONFIRM_TOKEN_INVALID", "confirm_token 与本次请求参数不匹配")
        if binding["source_fingerprints"] != stored.get("source_fingerprints"):
            raise _error("E_RELATION_CONFIRMATION_CONFLICT", "源节点在预览后发生变化，请重新预览")
        user_actor = self._user_actor(confirmed)
        self._confirmations.verify(
            ref,
            action="merge",
            tool="memory_merge",
            binding_hash=str(preview.get("binding_hash")),
            actor=user_actor,
        )
        spec = RelationResultSpec(
            title=normalized["title"],
            body=normalized["content"],
            type=normalized["type"],
            source_refs=normalized["source_refs"],
            evidence=normalized["evidence"],
            node_id=plan["planned_result_node_ids"][0],
        )
        try:
            receipt = self._engine.submit(
                RelationMergeOp(
                    source_node_ids=tuple(source_ids),
                    result=spec,
                    basis=basis_value,
                    confirmed_by=confirmed,
                    confirmation_ref=ref.to_dict(),
                    invoked_by=actor.id if actor is not None else None,
                    session_id=session_id,
                    scene_id=plan["scene_id"],
                    metadata={
                        "tool": "memory_merge",
                        "binding_hash": preview.get("binding_hash"),
                        "preview_id": preview_id,
                        "token_ref": ref.token_ref,
                    },
                    batch_id=batch_id,
                    manifest_ref=manifest_ref,
                    allow_single_source=allow_single_source,
                ),
                self._engine.issue_context(
                    operation_id=self._engine.id_factory.new("op"), actor=user_actor
                ),
            ).first
        except StorageError as exc:
            raise RelationOpsError(exc.code, exc.message, details=dict(exc.details)) from exc
        output = self._apply_output(receipt, "merge", plan["scene_id"])
        self._safe_mark_applied(ref, receipt.op_id, output)
        return output

    # ------------------------------------------------------------------ split apply
    def apply_split(
        self,
        source_node_id: str,
        parts: Sequence[Mapping[str, Any]],
        basis: str,
        *,
        confirm_token: Any,
        confirm: Any = False,
        confirmed_by: Any = None,
        actor: Actor | None = None,
        session_id: str | None = None,
        scene_id: str | None = None,
        batch_id: str | None = None,
        manifest_ref: str | None = None,
    ) -> dict[str, Any]:
        self._require_confirm_flag(confirm)
        confirmed = self._require_confirmed_by(confirmed_by)
        if not isinstance(source_node_id, str) or not source_node_id.strip():
            raise _error("E_WRITE_OPERATION_INVALID", "source_node_id 必填", field="source_node_id")
        normalized = self._normalize_parts(parts)
        basis_value = self._normalize_basis(basis)
        scene_hint = self._normalize_scene_hint(scene_id)
        preview_id, raw, preview = self._preview_or_invalid(
            confirm_token, tool="memory_split", action="split"
        )
        stored = preview["binding"]
        args_view = {
            "tool": "memory_split",
            "action": "split",
            "source_node_ids": [source_node_id],
            "parts": copy.deepcopy(normalized),
            "basis": basis_value,
            "actor": self._actor_dict(actor),
            "session_id": session_id,
        }
        if self._split_request_view(stored) != {**args_view, "scene_id": stored.get("scene_id")}:
            raise _error("E_RELATION_CONFIRM_TOKEN_INVALID", "confirm_token 与本次请求参数不匹配")
        applied = preview.get("applied")
        if isinstance(applied, Mapping):
            self._require_applied_owner(preview, confirmed)
            return copy.deepcopy(dict(applied.get("receipt") or {}))
        ref = self._confirm_for_apply(preview_id, raw, confirmed)
        existing = self._engine.relation_ops.find_by_confirmation_token(ref.token_ref)
        if existing is not None:
            if existing.metadata.get("binding_hash") != preview.get("binding_hash"):
                raise _error("E_RELATION_CONFIRMATION_CONFLICT", "confirm_token 已绑定其他请求")
            output = self._apply_output_from_record(existing, "split")
            self._safe_mark_applied(ref, existing.op_id, output)
            return output
        planned_ids = list(stored.get("planned_result_node_ids") or [])
        stored_fingerprints = stored.get("source_fingerprints") or {}
        current = self._fingerprint(source_node_id)
        if current != stored_fingerprints.get(source_node_id):
            raise _error(
                "E_RELATION_CONFIRMATION_CONFLICT",
                "源节点在预览后发生变化，请重新预览",
                node_id=source_node_id,
            )
        plan = self._plan_split(
            source_node_id, normalized, scene_hint=scene_hint, planned_ids=planned_ids
        )
        binding = self._split_binding(plan, basis_value, actor, session_id)
        if self._split_request_view(binding) != self._split_request_view(stored):
            raise _error("E_RELATION_CONFIRM_TOKEN_INVALID", "confirm_token 与本次请求参数不匹配")
        if binding["source_fingerprints"] != stored.get("source_fingerprints"):
            raise _error("E_RELATION_CONFIRMATION_CONFLICT", "源节点在预览后发生变化，请重新预览")
        user_actor = self._user_actor(confirmed)
        self._confirmations.verify(
            ref,
            action="split",
            tool="memory_split",
            binding_hash=str(preview.get("binding_hash")),
            actor=user_actor,
        )
        specs = [
            RelationResultSpec(
                title=part["title"],
                body=part["content"],
                type=part["type"],
                source_refs=(),
                evidence=(),
                node_id=plan["planned_result_node_ids"][index],
            )
            for index, part in enumerate(normalized)
        ]
        try:
            receipt = self._engine.submit(
                RelationSplitOp(
                    source_node_id=source_node_id,
                    parts=tuple(specs),
                    basis=basis_value,
                    confirmed_by=confirmed,
                    confirmation_ref=ref.to_dict(),
                    invoked_by=actor.id if actor is not None else None,
                    session_id=session_id,
                    scene_id=plan["scene_id"],
                    metadata={
                        "tool": "memory_split",
                        "binding_hash": preview.get("binding_hash"),
                        "preview_id": preview_id,
                        "token_ref": ref.token_ref,
                    },
                    batch_id=batch_id,
                    manifest_ref=manifest_ref,
                ),
                self._engine.issue_context(
                    operation_id=self._engine.id_factory.new("op"), actor=user_actor
                ),
            ).first
        except StorageError as exc:
            raise RelationOpsError(exc.code, exc.message, details=dict(exc.details)) from exc
        output = self._apply_output(receipt, "split", plan["scene_id"])
        self._safe_mark_applied(ref, receipt.op_id, output)
        return output

    # ------------------------------------------------------------------ receipt shaping
    def _apply_output(self, receipt: Any, action: str, scene: str | None) -> dict[str, Any]:
        edges = [
            {"edge_id": edge_id, "from": src_id, "to": dst_id}
            for edge_id, src_id, dst_id in receipt.supersede_edges
        ]
        output: dict[str, Any] = {
            "ok": True,
            "status": "applied",
            "operation_id": receipt.op_id,
            "source_node_ids": list(receipt.source_node_ids),
            "archived_node_ids": list(receipt.archived_node_ids),
            "supersede_edges": edges,
            "rollback_available": True,
            "warnings": [],
            "created_at": receipt.created_at,
            "scene_ids": [scene] if scene is not None else [],
        }
        if scene is not None:
            output["scene_id"] = scene
        if action == "merge":
            output["result_node_id"] = receipt.result_node_ids[0]
        else:
            output["result_node_ids"] = list(receipt.result_node_ids)
        return output

    def _apply_output_from_record(self, record: NodeRelationOpRecord, action: str) -> dict[str, Any]:
        edges = []
        for item in record.after_snapshot.get("edges") or []:
            if not isinstance(item, Mapping):
                continue
            edges.append(
                {
                    "edge_id": item.get("edge_id"),
                    "from": item.get("src_id"),
                    "to": item.get("dst_id"),
                }
            )
        scene = record.metadata.get("scene_id")
        output: dict[str, Any] = {
            "ok": True,
            "status": "applied",
            "operation_id": record.op_id,
            "source_node_ids": list(record.source_node_ids),
            "archived_node_ids": list(record.source_node_ids),
            "supersede_edges": edges,
            "rollback_available": True,
            "warnings": [],
            "created_at": record.created_at,
            "scene_ids": [scene] if scene is not None else [],
        }
        if scene is not None:
            output["scene_id"] = scene
        if action == "merge":
            output["result_node_id"] = record.target_node_ids[0]
        else:
            output["result_node_ids"] = list(record.target_node_ids)
        return output

    # ------------------------------------------------------------------ rollback
    def _rollback_edges(self, record: NodeRelationOpRecord) -> list[str]:
        edges: list[str] = []
        for item in record.after_snapshot.get("edges") or []:
            if not isinstance(item, Mapping) or not item.get("edge_id"):
                raise _error("E_ROLLBACK_CONFLICT", "目标操作快照边项非法", op_id=record.op_id)
            edge_id = str(item["edge_id"])
            if edge_id not in edges:
                edges.append(edge_id)
        if not edges:
            raise _error("E_ROLLBACK_CONFLICT", "目标操作缺少替代边列表", op_id=record.op_id)
        return edges

    def _validate_rollback_readonly(self, op_id: str) -> NodeRelationOpRecord:
        if not isinstance(op_id, str) or not op_id.strip():
            raise _error("E_ROLLBACK_CONFLICT", "op_id 必填", field="op_id")
        target = self._engine.relation_ops.get(op_id)
        if target is None:
            raise _error("E_RELATION_OP_NOT_FOUND", "关系操作记录不存在", op_id=op_id)
        if target.action not in _ROLLBACK_ACTIONS:
            raise _error(
                "E_ROLLBACK_CONFLICT",
                "仅 supersede/merge/split 操作可回滚",
                op_id=op_id,
                action=target.action,
            )
        if self._engine.relation_ops.latest_rollback_of(op_id) is not None:
            raise _error("E_ROLLBACK_CONFLICT", "该关系操作已回滚过", op_id=op_id, reason="already_rolled_back")
        after_nodes = target.after_snapshot.get("nodes")
        before_nodes = target.before_snapshot.get("nodes")
        if not isinstance(after_nodes, Mapping) or not isinstance(before_nodes, Mapping):
            raise _error("E_ROLLBACK_CONFLICT", "目标操作快照缺节点信息", op_id=op_id)
        all_ops = self._engine.relation_ops.list()
        others = [
            record
            for record in all_ops
            if record.op_id != target.op_id and not record.metadata.get("correction_of")
        ]
        for result_id in target.target_node_ids:
            node = self._engine.nodes.get(result_id)
            if node is None:
                raise _error("E_ROLLBACK_CONFLICT", "回滚目标结果节点不存在", node_id=result_id, reason="result_missing")
            expected = after_nodes.get(result_id)
            if not isinstance(expected, Mapping):
                raise _error("E_ROLLBACK_CONFLICT", "目标操作 after_snapshot 缺少结果节点", node_id=result_id)
            expected_revision = expected.get("revision")
            if expected_revision != node.revision or node.status != "active":
                raise _error(
                    "E_ROLLBACK_CONFLICT",
                    "结果节点已被后续修改",
                    node_id=result_id,
                    expected_revision=expected_revision,
                    actual_revision=node.revision,
                    status=node.status,
                )
            for other in others:
                if other.action in ("supersede", "merge", "split") and result_id in other.source_node_ids:
                    raise _error(
                        "E_ROLLBACK_CONFLICT",
                        "结果节点已作为后续替代操作源节点",
                        node_id=result_id,
                        reason="result_used_as_source",
                    )
            if self._engine.edges.list(edge_type="supersede", src_id=result_id):
                raise _error(
                    "E_ROLLBACK_CONFLICT",
                    "结果节点已存在后续替代边",
                    node_id=result_id,
                    reason="result_has_supersede_out_edge",
                )
        for edge_id in self._rollback_edges(target):
            edge: EdgeRecord | None = self._engine.edges.get(edge_id)
            if edge is None:
                raise _error("E_ROLLBACK_CONFLICT", "目标操作创建的替代边不存在", edge_id=edge_id)
            if edge.type != "supersede":
                raise _error("E_ROLLBACK_CONFLICT", "目标操作关联边不是 supersede", edge_id=edge_id)
            if self._engine.relation_ops.revocation(edge_id) is not None:
                raise _error("E_ROLLBACK_CONFLICT", "目标替代边已被撤销", edge_id=edge_id)
            for other in others:
                for snapshot in (other.before_snapshot, other.after_snapshot):
                    items = snapshot.get("edges") if isinstance(snapshot, Mapping) else None
                    if isinstance(items, list) and any(
                        isinstance(item, Mapping) and item.get("edge_id") == edge_id for item in items
                    ):
                        raise _error(
                            "E_ROLLBACK_CONFLICT",
                            "目标替代边已被其他操作引用",
                            edge_id=edge_id,
                            reason="edge_used_by_other_op",
                        )
        for old_id in target.source_node_ids:
            node = self._engine.nodes.get(old_id)
            if node is None:
                raise _error("E_ROLLBACK_CONFLICT", "回滚目标旧节点不存在", node_id=old_id, reason="source_missing")
            if node.status == "rejected":
                raise _error("E_ROLLBACK_CONFLICT", "rejected 旧节点不可恢复", node_id=old_id)
            snapshot = before_nodes.get(old_id)
            if not isinstance(snapshot, Mapping) or any(
                key not in snapshot
                for key in (
                    "title",
                    "body",
                    "source_kind",
                    "source_refs",
                    "evidence",
                    "reference_text",
                    "reference_pointers",
                    "original_index_refs",
                    "type",
                    "status",
                    "revision",
                    "updated_at",
                )
            ):
                raise _error("E_ROLLBACK_CONFLICT", "回滚快照字段不完整", node_id=old_id)
        return target

    def preview_rollback(
        self,
        op_id: str,
        *,
        actor: Actor | None = None,
        session_id: str | None = None,
    ) -> dict[str, Any]:
        target = self._validate_rollback_readonly(op_id)
        binding = {"tool": "relation_rollback", "action": "rollback", "op_id": op_id}
        preview_id, raw_token, expires_at = self._confirmations.create_preview(
            action="rollback", tool="relation_rollback", binding=binding
        )
        return {
            "ok": True,
            "status": "preview",
            "preview": {
                "operation": "rollback",
                "op_id": op_id,
                "rollback_action": target.action,
                "nodes_to_archive": list(target.target_node_ids),
                "nodes_to_restore": list(target.source_node_ids),
                "edges_to_revoke": self._rollback_edges(target),
            },
            "confirm_token": f"{preview_id}.{raw_token}",
            "expires_at": expires_at,
            "warnings": [],
        }

    def _rollback_output(self, receipt: Any) -> dict[str, Any]:
        return {
            "ok": True,
            "status": "applied",
            "operation_id": receipt.op_id,
            "rollback_of_op_id": receipt.rollback_of_op_id,
            "rollback_action": receipt.action,
            "archived_node_ids": list(receipt.archived_node_ids),
            "restored_node_ids": list(receipt.restored_node_ids),
            "revoked_edge_ids": list(receipt.revoked_edge_ids),
            "warnings": [],
            "created_at": receipt.created_at,
        }

    def _rollback_output_from_record(self, record: NodeRelationOpRecord) -> dict[str, Any]:
        edges = []
        for item in record.after_snapshot.get("edges") or []:
            if isinstance(item, Mapping) and item.get("edge_id"):
                edges.append(str(item["edge_id"]))
        return {
            "ok": True,
            "status": "applied",
            "operation_id": record.op_id,
            "rollback_of_op_id": record.rollback_of_op_id,
            "rollback_action": record.metadata.get("rollback_action"),
            "archived_node_ids": list(record.source_node_ids),
            "restored_node_ids": list(record.target_node_ids),
            "revoked_edge_ids": edges,
            "warnings": [],
            "created_at": record.created_at,
        }

    def _execute_rollback(
        self,
        op_id: str,
        ref: RelationConfirmationRef,
        preview: Mapping[str, Any],
        *,
        actor: Actor | None,
        session_id: str | None,
        basis: str | None,
        batch_id: str | None = None,
        manifest_ref: str | None = None,
    ) -> dict[str, Any]:
        confirmed = ref.confirmed_by
        applied = preview.get("applied")
        if isinstance(applied, Mapping):
            self._require_applied_owner(preview, confirmed)
            return copy.deepcopy(dict(applied.get("receipt") or {}))
        existing = self._engine.relation_ops.latest_rollback_of(op_id)
        if existing is not None:
            output = self._rollback_output_from_record(existing)
            self._safe_mark_applied(ref, existing.op_id, output)
            return output
        target = self._validate_rollback_readonly(op_id)
        rollback_op_id = self._engine.id_factory.new("relation_op")
        metadata = {
            "tool": "relation_rollback",
            "binding_hash": preview.get("binding_hash"),
            "preview_id": ref.preview_id,
            "token_ref": ref.token_ref,
            "confirmation": ref.to_dict(),
            "confirmed_by": confirmed,
        }
        try:
            receipt = self._engine.submit(
                RelationRollbackOp(
                    op_id=rollback_op_id,
                    rollback_of_op_id=op_id,
                    basis=basis or f"rollback:{op_id}",
                    invoked_by=actor.id if actor is not None else None,
                    session_id=session_id,
                    metadata=metadata,
                    batch_id=batch_id,
                    manifest_ref=manifest_ref,
                ),
                self._engine.issue_context(
                    operation_id=self._engine.id_factory.new("op"),
                    actor=self._user_actor(confirmed),
                ),
            ).first
        except StorageError as exc:
            raise RelationOpsError(exc.code, exc.message, details=dict(exc.details)) from exc
        output = self._rollback_output(receipt)
        self._safe_mark_applied(ref, receipt.op_id, output)
        return output

    def apply_rollback(
        self,
        op_id: str,
        *,
        confirm_token: Any,
        confirm: Any = False,
        confirmed_by: Any = None,
        actor: Actor | None = None,
        session_id: str | None = None,
        basis: str | None = None,
        batch_id: str | None = None,
        manifest_ref: str | None = None,
    ) -> dict[str, Any]:
        self._require_confirm_flag(confirm)
        confirmed = self._require_confirmed_by(confirmed_by)
        preview_id, raw, preview = self._preview_or_invalid(
            confirm_token, tool="relation_rollback", action="rollback"
        )
        stored = preview.get("binding") or {}
        if stored.get("op_id") != op_id:
            raise _error("E_RELATION_CONFIRM_TOKEN_INVALID", "confirm_token 绑定的目标操作不一致")
        applied = preview.get("applied")
        if isinstance(applied, Mapping):
            return copy.deepcopy(dict(applied.get("receipt") or {}))
        ref = self._confirm_for_apply(preview_id, raw, confirmed)
        user_actor = self._user_actor(confirmed)
        self._confirmations.verify(
            ref,
            action="rollback",
            tool="relation_rollback",
            binding_hash=str(preview.get("binding_hash")),
            actor=user_actor,
        )
        return self._execute_rollback(
            op_id,
            ref,
            preview,
            actor=actor,
            session_id=session_id,
            basis=basis,
            batch_id=batch_id,
            manifest_ref=manifest_ref,
        )

    def confirm_preview(
        self, preview_id: str, raw_token: str, confirmed_by: str
    ) -> RelationConfirmationRef:
        return self._confirmations.confirm(preview_id, raw_token, confirmed_by)

    def rollback(
        self,
        op_id: str,
        *,
        confirmation: RelationConfirmationRef | Mapping[str, Any] | None = None,
        confirm_token: Any = None,
        confirm: Any = False,
        confirmed_by: Any = None,
        actor: Actor | None = None,
        session_id: str | None = None,
        basis: str | None = None,
        batch_id: str | None = None,
        manifest_ref: str | None = None,
    ) -> dict[str, Any]:
        if confirm_token is not None:
            return self.apply_rollback(
                op_id,
                confirm_token=confirm_token,
                confirm=confirm,
                confirmed_by=confirmed_by,
                actor=actor,
                session_id=session_id,
                basis=basis,
                batch_id=batch_id,
                manifest_ref=manifest_ref,
            )
        if confirmation is None:
            raise _error("E_RELATION_CONFIRMATION_REQUIRED", "rollback 需要确认凭证（confirmation 或 confirm_token）")
        ref = (
            confirmation
            if isinstance(confirmation, RelationConfirmationRef)
            else RelationConfirmationRef.from_dict(confirmation)
        )
        preview = self._confirmations.get_preview(ref.preview_id)
        if preview is None:
            raise _error("E_RELATION_CONFIRM_TOKEN_INVALID", "unknown preview_id")
        stored = preview.get("binding") or {}
        if (
            preview.get("tool") != "relation_rollback"
            or preview.get("action") != "rollback"
            or stored.get("op_id") != op_id
        ):
            raise _error("E_RELATION_CONFIRM_TOKEN_INVALID", "confirmation 与目标 rollback 请求不匹配")
        self._confirmations.verify(
            ref,
            action="rollback",
            tool="relation_rollback",
            binding_hash=str(preview.get("binding_hash")),
            actor=None,
        )
        return self._execute_rollback(
            op_id,
            ref,
            preview,
            actor=actor,
            session_id=session_id,
            basis=basis,
            batch_id=batch_id,
            manifest_ref=manifest_ref,
        )

    # ------------------------------------------------------------------ corrections
    def append_correction(
        self,
        original_op_id: str,
        *,
        action: str | None = None,
        actor_id: str | None = None,
        basis: str | None = None,
        evidence: Sequence[Mapping[str, Any]] | None = None,
        reviewer_kind: str | None = None,
        reviewer: str | None = None,
        confidence: float | None = None,
        metadata: Mapping[str, Any] | None = None,
        actor: Actor | None = None,
    ) -> str:
        original = self._engine.relation_ops.get(original_op_id)
        if original is None:
            raise _error("E_RELATION_OP_NOT_FOUND", "被更正的关系操作记录不存在", op_id=original_op_id)
        chosen_action = action or original.action
        chosen_actor = actor_id or (actor.id if actor is not None else "program:relation-ops")
        operation_id = self._engine.id_factory.new("op")
        chosen_evidence = list(evidence) if evidence is not None else [
            {"kind": "event", "event_id": f"correction_of:{original_op_id}"}
        ]
        try:
            return self._engine.relation_ops.append_correction(
                original_op_id=original_op_id,
                action=chosen_action,
                actor_id=chosen_actor,
                source_node_ids=original.source_node_ids,
                target_node_ids=original.target_node_ids,
                before_snapshot={"correction_of": original_op_id},
                after_snapshot={"correction_of": original_op_id, "corrected": dict(metadata or {})},
                evidence=chosen_evidence,
                operation_id=operation_id,
                basis=basis,
                reviewer_kind=reviewer_kind,
                reviewer=reviewer,
                confidence=confidence,
                metadata=dict(metadata or {}),
                ctx=self._engine.issue_context(
                    operation_id=operation_id,
                    actor=actor or Actor("program", "program:relation-ops"),
                ),
            )
        except StorageError as exc:
            raise RelationOpsError(exc.code, exc.message, details=dict(exc.details)) from exc
