"""Frozen MCP memory/scene tool handlers: lists, status, scene creation and write receipts."""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Any, Mapping

from common.diagnostics import KnowUError
from m1_memory_core.retrieval import render_preview
from m1_memory_core.storage import Actor, MemoryEngine
from m2_memory_policy.parameters import ParameterStore
from m2_memory_policy.write import (
    NoteTakingPolicyError,
    NoteWriteLimiter,
    contains_sensitive_content,
    load_note_taking_settings,
    safe_default_note_taking_settings,
)
from m2_memory_policy.terms import is_term_shell
from m2_memory_policy.write import PolicyError, WritePolicyService
from m4_channels_hosts.mcp import ToolError

_ANCHOR_ID_PREFIX = "anchor:v1:"
_SOURCE_KIND_BY_SOURCE = {
    "hook_capture": "hook_capture",
    "model_save": "agent",
    "user_direct": "user",
    "user_confirmed": "user_confirmed",
    "agent_inferred": "agent",
}
_CONFIRM_EVENT_PREFIX = "user_confirmed:"
_UNCLASSIFIED_TYPE = "未分类"
_LOGGER = logging.getLogger(__name__)


def _type_bucket(node_type: Any) -> str:
    """Group a node's content tag into a display/facet key (empty -> 未分类)."""

    if isinstance(node_type, str) and node_type.strip():
        return node_type.strip()
    return _UNCLASSIFIED_TYPE


def _has_user_confirmation(evidence: Any) -> bool:
    for item in evidence if isinstance(evidence, list) else ():
        if not isinstance(item, Mapping) or item.get("kind") != "event":
            continue
        event_id = item.get("event_id")
        if (
            isinstance(event_id, str)
            and event_id.startswith(_CONFIRM_EVENT_PREFIX)
            and event_id[len(_CONFIRM_EVENT_PREFIX) :].strip()
        ):
            return True
    return False


# v5.1.2 KU-PRD-C-6030: one shared predicate for every layer; keep the private
# alias for any existing callers/tests that referenced the old local helper.
_is_term_shell = is_term_shell


class MemoryTools:
    """Read/write/list tool handlers over M1 storage and the M2 write policy."""

    def __init__(
        self,
        engine: MemoryEngine,
        write_service: WritePolicyService,
        actor: Actor,
        data_root: str | Path,
        parameters: ParameterStore,
        model_controls: Any | None = None,
        *,
        candidate_service: Any | None = None,
        post_write_hook: Any | None = None,
    ) -> None:
        self._engine = engine
        self._write = write_service
        self._actor = actor
        self._data_root = Path(data_root)
        self._parameters = parameters
        self._model_controls = model_controls
        self._candidate_service = candidate_service
        self._post_write_hook = post_write_hook
        self._note_limiter = NoteWriteLimiter()

    # ------------------------------------------------------------------ note-taking gates
    def _note_settings(self) -> Any:
        try:
            return load_note_taking_settings(self._parameters)
        except Exception as exc:  # noqa: BLE001 - degrade to safe PRD defaults, never skip gates
            _LOGGER.warning(
                "note_taking settings unavailable; using built-in safe PRD defaults: %s",
                type(exc).__name__,
            )
            return safe_default_note_taking_settings()

    @staticmethod
    def _sensitive_guard(*texts: Any) -> None:
        if contains_sensitive_content(*texts):
            raise PolicyError(
                "E_NOTE_TAKING_SENSITIVE",
                "检测到凭据/密钥/高敏信息：按 note_taking.sensitive_capture=deny 拒绝落库（零状态变更）",
                details={
                    "reason_code": "note_taking_sensitive_capture",
                    "key": "note_taking.sensitive_capture",
                    "hint": "请删除密码、令牌、私钥、完整凭据或不必要的高敏个人信息后再写入。",
                },
            )

    # ------------------------------------------------------------------ scenes
    def list_scenes(self, arguments: Mapping[str, Any]) -> Mapping[str, Any]:
        projects: list[dict[str, Any]] = []
        raw_scope = arguments.get("__scene_scope")
        scope = {
            item.strip()
            for item in raw_scope
            if isinstance(item, str) and item.strip()
        } if isinstance(raw_scope, (list, tuple, set)) else None
        for scene in self._engine.scenes.list():
            if scope is not None and scene.scene_id not in scope:
                continue
            nodes = [
                node
                for node in self._engine.nodes.list(
                    effective_status="active",
                    scene_id=scene.scene_id,
                    exclude_anchors=True,
                )
                if not _is_term_shell(node)
            ]
            projects.append(
                {
                    "project_id": scene.scene_id,
                    "scene_id": scene.scene_id,
                    "name": scene.scene_id,
                    "card_count": len(nodes),
                    "last_used_at": scene.updated_at,
                    "archived": False,
                    "workspace_path": scene.workspace_path,
                    "canonical_path": scene.workspace_path,
                }
            )
        return {"projects": projects}

    def create_scene(self, arguments: Mapping[str, Any]) -> Mapping[str, Any]:
        """Return (and idempotently ensure) the caller's current workspace scene.

        Under KU-PRD-C-6001 a scene is a canonical workspace path; the
        dispatcher resolves and auto-creates it from trusted caller context
        before this handler runs. ``name`` is accepted as a legacy display
        label only and never creates a synthetic scene path.
        """

        raw_name = arguments.get("name")
        name = raw_name.strip() if isinstance(raw_name, str) else ""
        if not name:
            raise ToolError("invalid_argument", "create_scene 需要非空 name")
        scene_id = arguments.get("scene_id")
        if not isinstance(scene_id, str) or not scene_id.strip():
            raise ToolError("E_SCENE_UNRESOLVED", "create_scene 需要可信调用上下文解析当前工作区场景")
        scene = self._engine.scenes.get(scene_id)
        if scene is None:
            raise ToolError("E_SCENE_UNRESOLVED", "当前工作区场景不存在", details={"scene_id": scene_id})
        return {
            "ok": True,
            "scene_id": scene.scene_id,
            "project_id": scene.scene_id,
            "name": name or scene.scene_id,
            "workspace_path": scene.workspace_path,
            "canonical_path": scene.workspace_path,
            "node_id": scene.scene_anchor_id,
            "idempotent": True,
        }

    # ------------------------------------------------------------------ memory lists/status
    def list_memory(self, arguments: Mapping[str, Any]) -> Mapping[str, Any]:
        scene = arguments.get("scene_id") or arguments.get("project_id")
        if not isinstance(scene, str) or not scene.strip():
            raise ToolError("E_SCENE_UNRESOLVED", "list_memory 需要可信调用上下文解析场景")
        raw_scope = arguments.get("__scene_scope")
        scope = [
            item.strip()
            for item in raw_scope
            if isinstance(item, str) and item.strip()
        ] if isinstance(raw_scope, (list, tuple)) else []
        if not scope:
            scope = [scene]
        elif scene not in scope:
            scope = [scene]
        status = arguments.get("status")
        status_filter = status if isinstance(status, str) and status.strip() else None
        raw_type = arguments.get("type")
        type_filter: str | None = None
        uncategorized_filter = False
        if isinstance(raw_type, str):
            candidate = raw_type.strip()
            if candidate in ("", _UNCLASSIFIED_TYPE):
                uncategorized_filter = True
            else:
                type_filter = candidate
        raw_limit = arguments.get("limit")
        offset = arguments.get("offset")
        # CE-05 / E04-C3: omitting limit is the conversation preview mode and
        # expands at most chat.list.preview_items entries (M2 parameter, default
        # 8, range 1..50). An explicit limit keeps the legacy 1..200 pagination
        # and full content behaviour.
        preview_mode = raw_limit is None
        effective_limit = (
            self._parameters.get_int("chat.list.preview_items")
            if preview_mode
            else raw_limit
        )
        # AR-RECALL-02 / D-1684-02 (E08-C5): the default list view excludes archived
        # nodes; explicit status=archived is the only way to list archived nodes.
        # Explicit status values (active/superseded/archived/proposed/rejected) stay
        # exactly as requested.
        # v5.1 effective status view: default lists effective-active nodes only
        # (stored active and not superseded by an active supersede edge);
        # explicit superseded/archived/rejected use the derived effective state.
        effective_filter: str | None = "active"
        raw_status: str | None = None
        if status_filter in ("active", "superseded", "archived", "rejected"):
            effective_filter = status_filter
        elif status_filter is not None:
            effective_filter = None
            raw_status = status_filter
        gathered = []
        for scope_scene in scope:
            if effective_filter is not None:
                gathered.extend(
                    node
                    for node in self._engine.nodes.list(
                        effective_status=effective_filter,
                        scene_id=scope_scene,
                        exclude_anchors=True,
                    )
                    if not _is_term_shell(node)
                )
            else:
                gathered.extend(
                    node
                    for node in self._engine.nodes.list(
                        status=raw_status,
                        scene_id=scope_scene,
                        exclude_anchors=True,
                    )
                    if not _is_term_shell(node)
                )
        matching = sorted(gathered, key=lambda node: (node.created_at, node.id))
        visible = list(matching)
        # Facet counts share the same snapshot as the list (single storage read) and
        # aggregate over the scene/status scope ignoring the type filter itself.
        counts: dict[str, int] = {}
        for node in visible:
            bucket = _type_bucket(node.type)
            counts[bucket] = counts.get(bucket, 0) + 1
        if uncategorized_filter:
            visible = [node for node in visible if _type_bucket(node.type) == _UNCLASSIFIED_TYPE]
        elif type_filter is not None:
            visible = [node for node in visible if _type_bucket(node.type) == type_filter]
        effective_offset = offset if isinstance(offset, int) and offset > 0 else 0
        page_nodes = visible[effective_offset : effective_offset + effective_limit]
        if preview_mode:
            head_chars = self._parameters.get_int("search.snippet.head_chars")
            tail_chars = self._parameters.get_int("search.snippet.tail_chars")
            contents = [
                render_preview(node.body or "", head_chars, tail_chars) for node in page_nodes
            ]
        else:
            contents = [node.body for node in page_nodes]
        items = [
            {
                "card_id": node.id,
                "node_id": node.id,
                "title": node.title,
                "content": content,
                "created_at": node.created_at,
                "last_activated_at": node.updated_at,
                "status": node.status,
                "type": node.type,
            }
            for node, content in zip(page_nodes, contents)
        ]
        remaining = max(0, len(visible) - (effective_offset + len(page_nodes)))
        return {
            "items": items,
            "total": len(visible),
            "remaining": remaining,
            "has_more": remaining > 0,
            "page": {"limit": effective_limit, "offset": effective_offset},
            "counts_by_type": {key: counts[key] for key in sorted(counts)},
        }

    def memory_status(self, arguments: Mapping[str, Any]) -> Mapping[str, Any]:
        scene = arguments.get("scene_id") or arguments.get("project_id")
        scene_filter = scene if isinstance(scene, str) and scene.strip() else None
        raw_scope = arguments.get("__scene_scope")
        scope = [
            item.strip()
            for item in raw_scope
            if isinstance(item, str) and item.strip()
        ] if isinstance(raw_scope, (list, tuple)) else []
        if scene_filter is not None and scene_filter not in scope:
            scope = [scene_filter]
        if scope:
            stat_scenes: list[str] = sorted(set(scope))
        elif scene_filter is not None:
            stat_scenes = [scene_filter]
        else:
            # Direct facade use without trusted context keeps the global view;
            # the MCP dispatcher always resolves a caller scene scope first.
            stat_scenes = [scene.scene_id for scene in self._engine.scenes.list()]
        active_all = []
        superseded_count = 0
        archived_count = 0
        for scope_scene in stat_scenes:
            active_all.extend(
                node
                for node in self._engine.nodes.list(
                    effective_status="active", scene_id=scope_scene
                )
                if not _is_term_shell(node)
            )
            superseded_count += len(
                [
                    node
                    for node in self._engine.nodes.list(
                        effective_status="superseded", scene_id=scope_scene
                    )
                    if not _is_term_shell(node)
                ]
            )
            archived_count += len(
                [
                    node
                    for node in self._engine.nodes.list(
                        effective_status="archived", scene_id=scope_scene
                    )
                    if not _is_term_shell(node)
                ]
            )
        anchor_nodes = sum(1 for node in active_all if str(node.id).startswith(_ANCHOR_ID_PREFIX))
        active_total = len(active_all)
        knowledge = [
            node for node in active_all if not str(node.id).startswith(_ANCHOR_ID_PREFIX)
        ]
        knowledge_nodes = len(knowledge)
        type_counts: dict[str, int] = {}
        for node in knowledge:
            bucket = _type_bucket(node.type)
            type_counts[bucket] = type_counts.get(bucket, 0) + 1
        edge_states = {"active": 0, "archived": 0, "revoked": 0}
        edge_count = 0
        try:
            for edge in self._engine.edges.list():
                edge_count += 1
                state = getattr(edge, "effective_state", None) or getattr(edge, "status", "active")
                if bool(getattr(edge, "revoked", False)) and state != "revoked":
                    state = "revoked"
                if state not in edge_states:
                    state = "active"
                edge_states[state] += 1
        except Exception:  # noqa: BLE001 - additive edge stats never break status
            pass
        candidate_count = 0
        if self._candidate_service is not None:
            try:
                if stat_scenes:
                    candidate_count = sum(
                        int(self._candidate_service.candidate_count(scene_id=scope_scene))
                        for scope_scene in stat_scenes
                    )
                else:
                    candidate_count = int(self._candidate_service.candidate_count())
            except Exception:  # noqa: BLE001
                candidate_count = 0
        g_t: dict[str, Any] = {}
        feedback_stats_payload: dict[str, Any] = {}
        stats_scene = stat_scenes[0] if len(stat_scenes) == 1 else None
        try:
            from m2_memory_policy.feedback import compute_g_t, feedback_stats

            g_t = dict(compute_g_t(self._engine, scene_id=stats_scene))
            feedback_stats_payload = dict(feedback_stats(self._engine, scene_id=stats_scene))
        except Exception:  # noqa: BLE001 - additive observability only
            pass
        result = {
            "card_count": knowledge_nodes,
            "knowledge_nodes": knowledge_nodes,
            "anchor_nodes": anchor_nodes,
            "anchor_count": anchor_nodes,
            "active_total": active_total,
            "superseded_count": superseded_count,
            "archived_count": archived_count,
            "edge_count": edge_count,
            "edge_states": edge_states,
            "type_counts": {key: type_counts[key] for key in sorted(type_counts)},
            "project_count": len(scope)
            if scope
            else len(self._engine.scenes.list()),
            "conflict_count": 0,
            "candidate_count": candidate_count,
            "g_t": g_t,
            "feedback_stats": feedback_stats_payload,
            "storage_state": "ok",
        }
        controls = self._model_controls
        fields_getter = getattr(controls, "memory_status_fields", None)
        if callable(fields_getter):
            try:
                fields = fields_getter()
            except Exception:  # noqa: BLE001 - additive model fields must never break status
                fields = None
            if isinstance(fields, Mapping):
                result.update(fields)
        return result

    # ------------------------------------------------------------------ writes
    def save_memory(self, arguments: Mapping[str, Any]) -> Mapping[str, Any]:
        proposed = str(arguments.get("write_state") or "confirmed") == "proposed"
        scene = arguments.get("scene_id") or arguments.get("project_id")
        if not isinstance(scene, str) or not scene.strip():
            raise ToolError("invalid_argument", "save_memory 需要 scene_id（或兼容键 project_id）")
        raw_source = arguments.get("source")
        source = raw_source if isinstance(raw_source, str) and raw_source.strip() else "model_save"
        source_kind = _SOURCE_KIND_BY_SOURCE.get(source)
        if source_kind is None:
            raise ToolError("invalid_argument", f"save_memory 不支持的来源表达：{source}")
        raw_source_refs = arguments.get("source_refs")
        if isinstance(raw_source_refs, list):
            source_refs = [item for item in raw_source_refs if isinstance(item, Mapping)]
        else:
            source_refs = []
            raw_ref = arguments.get("source_ref")
            if isinstance(raw_ref, str) and raw_ref.strip():
                source_refs = [{"kind": "uri", "uri": raw_ref.strip()}]
        # v5.1.2 KU-PRD-C-6031: never silently rewrite/drop an explicit
        # evidence value.  Only when the key is completely absent does the
        # legacy convenience (build citation evidence from source_refs) apply.
        if "evidence" in arguments:
            raw_evidence = arguments.get("evidence")
            evidence = list(raw_evidence) if isinstance(raw_evidence, list) else raw_evidence
        else:
            evidence = [{"kind": "citation", "source_ref": item} for item in source_refs]
        if source == "user_confirmed" and not _has_user_confirmation(evidence):
            # INJ-05: user confirmation must be backed by explicit confirmation
            # evidence; an agent's self-description must never become user_confirmed.
            raise ToolError(
                "invalid_argument",
                "save_memory source=user_confirmed 需要用户确认证据：evidence 中至少一条 "
                '{"kind":"event","event_id":"user_confirmed:<确认事件 id>"}；'
                "不得以 agent 自述代替用户确认（零状态变更）",
                details={
                    "field": "evidence",
                    "source": "user_confirmed",
                    "required_event_prefix": _CONFIRM_EVENT_PREFIX,
                },
            )
        request: dict[str, Any] = {
            "scene_id": scene,
            "title": str(arguments.get("title") or ""),
            "body": str(arguments.get("content") or ""),
            "source_kind": source_kind,
            "source_refs": source_refs,
            "evidence": evidence,
        }
        self._sensitive_guard(request.get("title"), request.get("body"))
        raw_type = arguments.get("type")
        if isinstance(raw_type, str) and raw_type.strip():
            request["type"] = raw_type.strip()
        if "duplicate_decision" in arguments:
            # Keep the caller's value (including non-object values) so the gate
            # can report decision_not_object instead of a misleading
            # "same_title_decision_required".
            raw_decision = arguments["duplicate_decision"]
            request["duplicate_decision"] = (
                dict(raw_decision) if isinstance(raw_decision, Mapping) else raw_decision
            )
        if proposed:
            if self._candidate_service is None:
                raise ToolError(
                    "internal_error",
                    "候选服务尚未装配（write_state=proposed 需要 CandidateService）",
                    details={"capability": "candidate_service"},
                )
            receipt = self._candidate_service.capture_from_write_request(
                request,
                actor=self._actor,
                scene_id=scene,
                session_id=arguments.get("__session_id"),
            )
            result = dict(receipt)
            result.setdefault("ok", True)
            result.setdefault("status", "pending")
            result.setdefault("write_state", "proposed")
            result.setdefault("title", request["title"])
            result.setdefault("node_id", None)
            result.setdefault("card_id", None)
            return result
        proactive = source_kind == "agent"
        note_settings = None
        if proactive:
            note_settings = self._note_settings()
            if note_settings is not None:
                if not note_settings.enabled:
                    raise PolicyError(
                        "E_NOTE_TAKING_DISABLED",
                        "主动记笔记已关闭（note_taking.enabled=false）：本次主动写入未执行；用户明示保存请使用 source=user_direct 或 user_confirmed",
                        details={
                            "reason_code": "note_taking_disabled",
                            "key": "note_taking.enabled",
                            "rule_version": note_settings.rule_version,
                            "hint": "用户明确要求保存时按真实产生方式传 source=user_direct/user_confirmed；或将 note_taking.enabled 重新开启。",
                        },
                    )
                if note_settings.trigger_mode == "explicit_only":
                    raise PolicyError(
                        "E_NOTE_TAKING_TRIGGER_MODE",
                        "note_taking.trigger_mode=explicit_only：仅在用户明确要求记住/采纳时写入，本次主动写入被拒绝",
                        details={
                            "reason_code": "note_taking_trigger_mode",
                            "key": "note_taking.trigger_mode",
                            "trigger_mode": note_settings.trigger_mode,
                            "rule_version": note_settings.rule_version,
                        },
                    )
                note_scope = arguments.get("note_scope")
                if isinstance(note_scope, str) and note_scope.strip():
                    if note_scope.strip() not in note_settings.scope:
                        raise PolicyError(
                            "E_NOTE_TAKING_SCOPE",
                            f"note_scope={note_scope.strip()} 不在 note_taking.scope 配置范围内",
                            details={
                                "reason_code": "note_taking_scope",
                                "key": "note_taking.scope",
                                "note_scope": note_scope.strip(),
                                "allowed": list(note_settings.scope),
                            },
                        )
                confidence = arguments.get("confidence")
                if isinstance(confidence, (int, float)) and not isinstance(confidence, bool):
                    effective = note_settings.effective_min_confidence()
                    if float(confidence) < effective:
                        raise PolicyError(
                            "E_NOTE_TAKING_LOW_CONFIDENCE",
                            f"主动写入置信度 {confidence} 低于有效阈值 {effective}（proactivity={note_settings.proactivity}）",
                            details={
                                "reason_code": "note_taking_low_confidence",
                                "key": "note_taking.min_confidence",
                                "confidence": float(confidence),
                                "effective_min_confidence": effective,
                                "min_confidence": note_settings.min_confidence,
                                "proactivity": note_settings.proactivity,
                            },
                        )
                try:
                    self._note_limiter.check(
                        note_settings,
                        session_id=arguments.get("__session_id"),
                        turn_id=arguments.get("__turn_id"),
                    )
                except NoteTakingPolicyError as exc:
                    raise PolicyError(exc.code, exc.message, details=exc.details) from exc
        receipt = self._write.save(request, actor=self._actor)
        result = self._write_output(
            receipt,
            legacy={
                "title": request["title"],
                "source": arguments.get("source") or "model_save",
                "write_state": "confirmed",
            },
        )
        if proactive and note_settings is not None:
            self._note_limiter.record(
                session_id=arguments.get("__session_id"),
                turn_id=arguments.get("__turn_id"),
            )
        if self._post_write_hook is not None:
            try:
                self._post_write_hook(arguments, request, result)
            except Exception:  # noqa: BLE001 - post-write consolidation never blocks the write
                _LOGGER.warning("post-write consolidation hook failed", exc_info=False)
        return result

    def update_memory(self, arguments: Mapping[str, Any]) -> Mapping[str, Any]:
        node_id = arguments.get("card_id") or arguments.get("node_id")
        if not isinstance(node_id, str) or not node_id.strip():
            raise ToolError("invalid_argument", "update_memory 需要 card_id 或 node_id")
        current = self._engine.nodes.get(node_id)
        if current is None:
            raise PolicyError("E_NODE_NOT_FOUND", "节点不存在", details={"node_id": node_id})
        request_scene = arguments.get("scene_id")
        if (
            isinstance(request_scene, str)
            and request_scene.strip()
            and current.scene_id is not None
            and current.scene_id != request_scene.strip()
        ):
            raise ToolError(
                "E_SCENE_MISMATCH",
                "待更新节点不属于当前工作区场景",
                details={
                    "node_scene_id": current.scene_id,
                    "write_scene_id": request_scene.strip(),
                },
            )
        raw_expected = arguments.get("expected_revision")
        if raw_expected is None:
            expected_revision = current.revision
        else:
            if isinstance(raw_expected, bool) or not isinstance(raw_expected, int) or raw_expected < 1:
                raise ToolError("invalid_argument", "expected_revision 必须为正整数")
            expected_revision = raw_expected
        patch: dict[str, Any] = {"body": str(arguments.get("content") or "")}
        if arguments.get("title") is not None:
            patch["title"] = str(arguments.get("title"))
        if "type" in arguments:
            raw_type = arguments.get("type")
            patch["type"] = (
                raw_type.strip()
                if isinstance(raw_type, str) and raw_type.strip()
                else None
            )
        raw_ref = arguments.get("source_ref")
        if isinstance(raw_ref, str) and raw_ref.strip():
            patch["source_refs"] = [{"kind": "uri", "uri": raw_ref.strip()}]
        self._sensitive_guard(patch.get("title"), patch.get("body"))
        decision = arguments.get("duplicate_decision")
        receipt = self._write.update(
            node_id,
            patch,
            expected_revision=expected_revision,
            actor=self._actor,
            duplicate_decision=decision,
        )
        return self._write_output(receipt, legacy={"card_id": node_id})

    def _write_output(self, receipt: Any, *, legacy: Mapping[str, Any]) -> dict[str, Any]:
        if not isinstance(receipt, Mapping):
            raise KnowUError("internal_error", "写入策略返回了非对象回执")
        if receipt.get("decision") == "blocked":
            error = receipt.get("error")
            if isinstance(error, Mapping):
                raise PolicyError(
                    str(error.get("code") or "E_CARD_GATE_BLOCKED"),
                    str(error.get("message") or "写入门禁拦截"),
                    details=dict(error.get("details") or {}),
                )
            raise PolicyError("E_CARD_GATE_BLOCKED", "写入门禁拦截", details={"receipt": dict(receipt)})
        result = dict(receipt)
        node_id = receipt.get("node_id")
        result["card_id"] = node_id
        node = self._engine.nodes.get(node_id) if isinstance(node_id, str) and node_id else None
        if node is not None:
            result["status"] = node.status
            result["title"] = node.title
            result["updated_at"] = node.updated_at
            result["revision"] = node.revision
        for key, value in legacy.items():
            result.setdefault(key, value)
        return result
