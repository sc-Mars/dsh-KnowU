"""MCP tool dispatcher: tier governance, schema validation and the query/read/feedback pipeline."""

from __future__ import annotations

import uuid
from typing import Any, Iterable, Mapping

from .errors import ToolError, success_result
from .facade import MemoryEnginePort
from .feedback import ExposureRegistry, FeedbackService
from .registry import ToolCatalog, ToolMeta
from .schema import SchemaViolation, validate_instance
from .caller import CallerContext, normalize_host_identity
from .scenes import READ_MODE, WRITE_MODE, SceneResolution, SceneResolver

_TIER_DANGEROUS = "dangerous"
_CONFIRMATION_FIELDS = ("confirm", "confirm_token", "token")
_NO_HIT_MESSAGE = "未找到匹配记忆"
_NO_HIT_CODE = "no_matching_memory"
_PENDING_DEFAULT = 0
_EMPTY_DEFAULT = 0
_ARCHIVE_CONFIRMATION_TOOL = "archive_memory"
_DEPRECATED_TOOL_ALIASES = {
    "delete_memory": (
        "archive_memory",
        "delete_memory 已弃用（deprecated）：它实际执行的是可恢复归档，请改用 archive_memory；本次调用仍按归档语义执行。",
    ),
    "restore_card": (
        "restore_memory",
        "restore_card 已弃用（deprecated）：恢复记忆请改用 restore_memory；本次调用仍按恢复语义执行。",
    ),
}
_READ_SCENE_TOOLS = frozenset(
    {
        "query_memory",
        "log_search",
        "list_memory",
        "memory_status",
        "list_scenes",
        "read_memory",
        "memory_feedback",
        "memory_duplicate_check",
        "label_pending",
    }
)
_WRITE_SCENE_TOOLS = frozenset(
    {
        "save_memory",
        "update_memory",
        "create_scene",
        "archive_memory",
        "restore_memory",
        # Deprecated aliases are resolved to effective_name before this check.
        "delete_memory",
        "restore_card",
        "memory_merge",
        "memory_split",
        "label_submit",
        "label_confirm",
        "consolidate",
        "promote_concept",
    }
)
_SCENE_TOOLS = _READ_SCENE_TOOLS | _WRITE_SCENE_TOOLS
# Model-controlled argument names that must never become trusted host facts.
# query_memory accepts additive JSON fields, so strip these before copying the
# real host identity from the authenticated caller context only.
_MODEL_HOST_ARGUMENT_KEYS = (
    "caller",
    "caller_context",
    "host",
    "host_kind",
    "host_instance",
    "__anchor_host_kind",
    "__anchor_host_instance",
)
_ENGINE_CODE_MAP = {
    "E_CARD_GATE_BLOCKED": "invalid_argument",
    "E_CHANNEL_EVIDENCE_REQUIRED": "invalid_argument",
    "E_WRITE_REQUEST_INVALID": "invalid_argument",
    "E_NODE_NOT_FOUND": "invalid_argument",
    "E_NODE_REVISION_CONFLICT": "invalid_argument",
    "E_EDGE_VALIDATION": "invalid_argument",
    "E_FEEDBACK_EVENT_INVALID": "invalid_argument",
    "E_GATE_UNAVAILABLE": "internal_error",
    "E_NOTE_TAKING_DISABLED": "invalid_argument",
    "E_NOTE_TAKING_TRIGGER_MODE": "invalid_argument",
    "E_NOTE_TAKING_SCOPE": "invalid_argument",
    "E_NOTE_TAKING_LOW_CONFIDENCE": "invalid_argument",
    "E_NOTE_TAKING_RATE_LIMITED": "invalid_argument",
    "E_NOTE_TAKING_SENSITIVE": "invalid_argument",
    "E_CANDIDATE_CONFIRMATION_REQUIRED": "confirmation_required",
    "E_CANDIDATE_INVALID": "invalid_argument",
    "E_CANDIDATE_INVALID_TRANSITION": "invalid_argument",
    "E_CANDIDATE_LIMIT": "invalid_argument",
    "E_CANDIDATE_NOT_FOUND": "invalid_argument",
    "E_CONSOLIDATION_DISABLED": "invalid_argument",
    "E_CONSOLIDATION_JOB_INVALID": "invalid_argument",
    "E_STRUCTURAL_CONFIRMATION_REQUIRED": "confirmation_required",
    "E_STRUCTURAL_TOKEN_INVALID": "confirm_token_invalid",
    "E_STRUCTURAL_TOKEN_EXPIRED": "confirm_token_invalid",
    "E_STRUCTURAL_CONFIRMATION_CONFLICT": "confirmation_conflict",
}


def _mapped_engine_error(exc: Exception, tool_name: str) -> ToolError:
    """Map engine-layer error codes onto the frozen MCP error envelope (§6.2)."""

    code = getattr(exc, "code", None)
    if not isinstance(code, str) or not code:
        return ToolError(
            "internal_error",
            f"引擎门面执行 {tool_name} 失败：{type(exc).__name__}",
            details={"tool": tool_name},
        )
    message = getattr(exc, "message", None)
    if not isinstance(message, str) or not message:
        message = f"引擎门面执行 {tool_name} 失败（{code}）"
    raw_details = getattr(exc, "details", None)
    details = dict(raw_details) if isinstance(raw_details, Mapping) else {}
    mapped = _ENGINE_CODE_MAP.get(code)
    if mapped:
        details["engine_code"] = code
        return ToolError(mapped, message, details=details)
    return ToolError(code, message, details=details)


def _fused_scene_ids(result: Mapping[str, Any]) -> list[str] | None:
    """Effective fused scene subset from retrieval metadata (additive top-level scene_ids)."""

    retrieval = result.get("retrieval")
    if not isinstance(retrieval, Mapping):
        return None
    routing = retrieval.get("scene_routing")
    if not isinstance(routing, Mapping):
        return None
    fused = routing.get("fused_scene_ids")
    if isinstance(fused, (list, tuple)) and fused:
        return [str(item) for item in fused if isinstance(item, str)]
    return None


class DangerousToolGate:
    """Default-deny authorizer for dangerous tools; only server-authorized sessions pass."""

    def __init__(self, authorized_sessions: Iterable[str] | None = None) -> None:
        self._authorized_sessions = frozenset(str(item) for item in (authorized_sessions or ()))

    @property
    def authorized_sessions(self) -> frozenset[str]:
        return self._authorized_sessions

    def authorize(self, *, tool: str, arguments: Mapping[str, Any], session_id: str) -> bool:
        return session_id in self._authorized_sessions


def new_query_id() -> str:
    """qid_ + 32 lowercase hex (128 bits of entropy from uuid4)."""

    return "qid_" + uuid.uuid4().hex


class ToolDispatcher:
    """The single place where MCP tools are validated, governed and delegated to the engine port."""

    def __init__(
        self,
        *,
        catalog: ToolCatalog,
        facade: MemoryEnginePort,
        feedback: FeedbackService,
        exposures: ExposureRegistry,
        gate: DangerousToolGate | None = None,
        scene_resolver: SceneResolver | None = None,
    ) -> None:
        self._catalog = catalog
        self._facade = facade
        self._feedback = feedback
        self._exposures = exposures
        self._gate = gate or DangerousToolGate()
        if scene_resolver is None:
            ensure_scene = getattr(facade, "ensure_scene", None)
            if callable(ensure_scene):
                scene_resolver = SceneResolver(ensure_scene)
        self._scene_resolver = scene_resolver

    @property
    def catalog(self) -> ToolCatalog:
        return self._catalog

    def list_tools(self) -> list[dict[str, Any]]:
        return self._catalog.list_tools()

    def instructions(self) -> str:
        return self._catalog.instructions()

    # ------------------------------------------------------------------ MCP envelope
    def call(
        self,
        name: str,
        arguments: Mapping[str, Any] | None,
        *,
        session_id: str,
        caller: CallerContext | None = None,
    ) -> dict[str, Any]:
        """Execute a tool and always return an MCP tool result (never raises)."""

        try:
            payload = self.dispatch(name, arguments, session_id=session_id, caller=caller)
        except ToolError as exc:
            return exc.to_mcp_result()
        except Exception as exc:  # noqa: BLE001 - deny stack leaks; stable error envelope only
            return ToolError(
                "internal_error",
                f"工具执行失败：{type(exc).__name__}",
                details={"tool": name},
            ).to_mcp_result()
        return success_result(payload)

    def dispatch(
        self,
        name: str,
        arguments: Mapping[str, Any] | None,
        *,
        session_id: str,
        caller: CallerContext | None = None,
    ) -> dict[str, Any]:
        """Execute a tool and return its payload or raise ToolError (used by HTTP routes too)."""

        args: Mapping[str, Any] = arguments if arguments is not None else {}
        if not isinstance(args, Mapping):
            raise ToolError("invalid_argument", "工具 arguments 必须是 JSON 对象")
        meta = self._catalog.get(str(name))
        if meta is None:
            raise ToolError("invalid_argument", f"未知或当前未注册的工具：{name}")
        effective_name = meta.alias_of or meta.name
        if meta.tier == _TIER_DANGEROUS and effective_name != _ARCHIVE_CONFIRMATION_TOOL:
            self._authorize_dangerous(meta, args, session_id)
        effective_session = caller.session_id if caller is not None else session_id
        if effective_name not in _SCENE_TOOLS and caller is None:
            raise ToolError(
                "E_SCENE_UNRESOLVED",
                f"工具 {name} 需要可信宿主调用上下文（agent/session/工作区）；匿名或缺少 caller 的调用被拒绝",
                details={"reason": "caller_context_missing", "tool": name},
            )
        resolution: SceneResolution | None = None
        mode: str | None = None
        prepared: Mapping[str, Any] = args
        if effective_name != "memory_feedback":
            try:
                validate_instance(meta.input, args)
            except SchemaViolation as exc:
                raise ToolError("invalid_argument", exc.message, details={"path": exc.path}) from exc
        if effective_name in _READ_SCENE_TOOLS:
            mode = READ_MODE
            resolution = self._resolve_scene(caller, args, mode)
            prepared = dict(args)
            prepared["scene_id"] = resolution.primary_scene_id
            prepared["__scene_scope"] = list(resolution.scope_ids)
            if effective_name == "memory_feedback":
                prepared["scene_id"] = self._feedback_scene(resolution, args, effective_session)
        elif effective_name in _WRITE_SCENE_TOOLS:
            mode = WRITE_MODE
            resolution = self._resolve_scene(caller, args, mode)
            prepared = dict(args)
            target = resolution.write_target_id
            prepared["scene_id"] = target
            prepared["__scene_scope"] = [target]
            if effective_name == "save_memory":
                # Trusted host facts for note_taking.* runtime gates; never accepted
                # from model-controlled tool arguments (schema forbids extra fields).
                prepared["__session_id"] = effective_session
                turn_id = getattr(caller, "turn_id", None) if caller is not None else None
                if isinstance(turn_id, int) and not isinstance(turn_id, bool):
                    prepared["__turn_id"] = turn_id
        if effective_name in (
            "query_memory",
            "read_memory",
            "memory_merge",
            "memory_split",
            "label_submit",
            "label_confirm",
            "consolidate",
        ):
            prepared["__session_id"] = effective_session
        if effective_name == "memory_feedback":
            self._feedback.precheck(prepared)
            try:
                validate_instance(meta.input, args)
            except SchemaViolation as exc:
                raise ToolError("invalid_argument", exc.message, details={"path": exc.path}) from exc
        if effective_name == "query_memory":
            # Trusted host identity for the IDE/global anchor layers: only from
            # the authenticated caller context, never from model arguments.
            for key in _MODEL_HOST_ARGUMENT_KEYS:
                prepared.pop(key, None)
            host_kind = getattr(caller, "host_kind", None) if caller is not None else None
            host_instance = getattr(caller, "host_instance", None) if caller is not None else None
            host_kind, host_instance = normalize_host_identity(host_kind, host_instance)
            if host_kind is not None and host_instance is not None:
                prepared["__anchor_host_kind"] = host_kind
                prepared["__anchor_host_instance"] = host_instance
            return self._query(prepared, session_id=effective_session, resolution=resolution)
        if effective_name == "read_memory":
            return self._read(prepared, session_id=effective_session, resolution=resolution)
        if effective_name == "memory_feedback":
            return self._feedback.process(prepared, session_id=effective_session)
        result = self._invoke(
            effective_name,
            prepared,
            resolution=resolution,
            write=mode == WRITE_MODE,
        )
        alias_notice = _DEPRECATED_TOOL_ALIASES.get(meta.name)
        if alias_notice is not None and meta.alias_of == alias_notice[0]:
            result["deprecation"] = {
                "deprecated": True,
                "tool": meta.name,
                "replaced_by": alias_notice[0],
                "message": alias_notice[1],
            }
        return result

    def _resolve_scene(
        self,
        caller: CallerContext | None,
        args: Mapping[str, Any],
        mode: str,
    ) -> SceneResolution:
        if self._scene_resolver is None:
            raise ToolError(
                "E_SCENE_UNRESOLVED",
                "场景解析器未装配，无法从可信调用上下文解析场景；不会回落到默认场景",
                details={"reason": "scene_resolver_unavailable"},
            )
        return self._scene_resolver.resolve(caller, args, mode=mode)

    def _feedback_scene(
        self,
        resolution: SceneResolution,
        args: Mapping[str, Any],
        session_id: str,
    ) -> str:
        scope = set(resolution.scope_ids)
        for key in ("query_id", "rcpt"):
            value = args.get(key)
            if not isinstance(value, str) or not value.strip():
                continue
            record = self._exposures.resolve(value.strip())
            if (
                record is not None
                and record.session_id == session_id
                and record.scene_id in scope
            ):
                return record.scene_id
        return resolution.primary_scene_id

    def _authorize_dangerous(self, meta: ToolMeta, args: Mapping[str, Any], session_id: str) -> None:
        if self._gate.authorize(tool=meta.name, arguments=args, session_id=session_id):
            return
        has_confirmation_fields = any(field in args for field in _CONFIRMATION_FIELDS)
        if not has_confirmation_fields:
            raise ToolError(
                "confirmation_required",
                f"危险工具 {meta.name} 默认拒绝普通记忆 Agent 调用；需用户显式确认并由服务端授权的维护会话携带预览/确认 token 执行",
                details={"tool": meta.name, "tier": meta.tier},
            )
        raise ToolError(
            "forbidden",
            f"危险工具 {meta.name} 的确认未通过服务端授权；本次调用零状态变更",
            details={"tool": meta.name, "tier": meta.tier},
        )

    def _invoke(
        self,
        tool_name: str,
        args: Mapping[str, Any],
        *,
        resolution: SceneResolution | None = None,
        write: bool = False,
    ) -> dict[str, Any]:
        try:
            raw = self._facade.invoke(tool_name, args)
        except ToolError:
            raise
        except Exception as exc:  # noqa: BLE001 - engine boundary becomes structured error
            raise _mapped_engine_error(exc, tool_name) from exc
        if not isinstance(raw, Mapping):
            raise ToolError("internal_error", f"引擎门面 {tool_name} 返回的不是对象", details={"tool": tool_name})
        result = dict(raw)
        if resolution is not None:
            metadata = resolution.metadata(write=write)
            result["scene_id"] = metadata["scene_id"]
            result["scene_ids"] = metadata["scene_ids"]
            result["scene_resolution"] = metadata["scene_resolution"]
            fused = _fused_scene_ids(result)
            if fused:
                result["scene_ids"] = fused
        return result

    # ------------------------------------------------------------------ query_memory
    def _query(
        self,
        args: Mapping[str, Any],
        *,
        session_id: str,
        resolution: SceneResolution | None = None,
    ) -> dict[str, Any]:
        try:
            raw = self._facade.query(args)
        except ToolError:
            raise
        except Exception as exc:  # noqa: BLE001
            raise _mapped_engine_error(exc, "query_memory") from exc
        if not isinstance(raw, Mapping):
            raise ToolError("internal_error", "引擎门面 query_memory 返回的不是对象")
        result = dict(raw)
        matches = result.get("matches")
        if matches is None:
            matches = []
        if not isinstance(matches, list):
            raise ToolError("internal_error", "引擎检索结果 matches 不是数组")
        normalized: list[Any] = []
        node_ids: list[str] = []
        for match in matches:
            if not isinstance(match, Mapping):
                normalized.append(match)
                continue
            item = dict(match)
            node_id = item.get("node_id") or item.get("card_id")
            if isinstance(node_id, str) and node_id:
                item.setdefault("node_id", node_id)
                item.setdefault("card_id", node_id)
                node_ids.append(node_id)
            normalized.append(item)
        result["matches"] = normalized
        empty = len(normalized) == _EMPTY_DEFAULT
        result["empty"] = empty
        if not isinstance(result.get("pending_related"), int) or isinstance(result.get("pending_related"), bool):
            result["pending_related"] = _PENDING_DEFAULT
        existing_query_id = result.get("query_id")
        if not isinstance(existing_query_id, str) or not existing_query_id:
            existing_query_id = new_query_id()
        result["query_id"] = existing_query_id
        scene = resolution.primary_scene_id if resolution is not None else self._scene_of(args, result)
        if scene:
            result["scene_id"] = scene
        if resolution is not None:
            metadata = resolution.metadata()
            result["scene_id"] = metadata["scene_id"]
            result["scene_ids"] = metadata["scene_ids"]
            result["scene_resolution"] = metadata["scene_resolution"]
            fused = _fused_scene_ids(result)
            if fused:
                result["scene_ids"] = fused
        recall_id = result.get("recall_id")
        self._exposures.register(
            query_id=existing_query_id,
            scene_id=scene,
            session_id=session_id,
            node_ids=node_ids,
            receipt=recall_id if isinstance(recall_id, str) and recall_id else None,
        )
        piggyback = args.get("feedback")
        if isinstance(piggyback, Mapping):
            result["feedback_receipt"] = self._process_piggyback(piggyback, scene, session_id)
        if empty:
            result["message"] = _NO_HIT_MESSAGE
            result["message_code"] = _NO_HIT_CODE
        else:
            result.pop("message", None)
            result.pop("message_code", None)
        return result

    def _process_piggyback(self, piggyback: Mapping[str, Any], scene: str, session_id: str) -> dict[str, Any]:
        receipt: dict[str, Any] = {
            "applied": False,
            "recorded": None,
            "skipped": [],
            "pending_feedback": {"count": 0},
            "error_code": None,
        }
        feedback_args = dict(piggyback)
        feedback_args["scene_id"] = scene
        try:
            applied = self._feedback.process(feedback_args, session_id=session_id)
        except ToolError as exc:
            receipt["error_code"] = exc.code
            receipt["message"] = exc.message
            receipt["pending_feedback"] = {
                "count": self._pending_feedback_count(feedback_args, scene, session_id)
            }
            return receipt
        except Exception as exc:  # noqa: BLE001 - piggyback feedback never blocks the query result
            receipt["error_code"] = "feedback_failed"
            receipt["message"] = f"捎带反馈失败：{type(exc).__name__}"
            receipt["pending_feedback"] = {
                "count": self._pending_feedback_count(feedback_args, scene, session_id)
            }
            return receipt
        receipt["applied"] = True
        receipt["recorded"] = applied.get("recorded")
        receipt["skipped"] = applied.get("skipped", [])
        # Remaining pending feedback is derived from the server-side exposure record
        # (nodes drilled since the query minus already attributed feedback), never from
        # an engine-returned counter field.
        receipt["pending_feedback"] = {
            "count": self._pending_feedback_count(feedback_args, scene, session_id)
        }
        receipt["error_code"] = applied.get("error_code")
        # Additive receipt-only observability from the engine feedback receipt.
        applied_deltas = applied.get("channel_deltas")
        if isinstance(applied_deltas, (list, tuple)):
            receipt["channel_deltas"] = [
                dict(item) for item in applied_deltas if isinstance(item, Mapping)
            ]
        applied_reasons = applied.get("not_effective_reasons")
        if isinstance(applied_reasons, Mapping):
            receipt["not_effective_reasons"] = {
                str(key): list(value) if isinstance(value, (list, tuple)) else []
                for key, value in applied_reasons.items()
            }
        return receipt

    def _pending_feedback_count(self, feedback_args: Mapping[str, Any], scene: str, session_id: str) -> int:
        for key in ("query_id", "rcpt"):
            value = feedback_args.get(key)
            if not isinstance(value, str) or not value:
                continue
            record = self._exposures.resolve(value)
            if record is None:
                continue
            if record.scene_id != scene or record.session_id != session_id:
                continue
            return len(record.pending())
        return 0

    # ------------------------------------------------------------------ read_memory
    def _read(
        self,
        args: Mapping[str, Any],
        *,
        session_id: str,
        resolution: SceneResolution | None = None,
    ) -> dict[str, Any]:
        node_id = args.get("node_id") or args.get("card_id")
        query_id = args.get("query_id")
        record = None
        scene = str(args.get("scene_id") or args.get("project_id") or "")
        scope = set(resolution.scope_ids) if resolution is not None else None
        if query_id is not None:
            if not isinstance(query_id, str) or not query_id:
                raise ToolError("invalid_argument", "query_id 必须是非空字符串")
            record = self._exposures.resolve(query_id)
            if (
                record is None
                or record.session_id != session_id
                or (scope is not None and record.scene_id not in scope)
                or (scope is None and scene and record.scene_id != scene)
            ):
                raise ToolError(
                    "query_id_not_found",
                    "query_id 不存在、已过期或不属于当前会话/场景；请重新检索获取新的 query_id",
                    details={"query_id_provided": True},
                )
            scene = record.scene_id
        elif resolution is not None:
            scene = resolution.primary_scene_id
        facade_args = dict(args)
        if scene:
            facade_args["scene_id"] = scene
        try:
            raw = self._facade.read(facade_args)
        except ToolError:
            raise
        except Exception as exc:  # noqa: BLE001
            raise _mapped_engine_error(exc, "read_memory") from exc
        if not isinstance(raw, Mapping):
            raise ToolError("internal_error", "引擎门面 read_memory 返回的不是对象")
        result = dict(raw)
        if isinstance(node_id, str) and node_id:
            result.setdefault("node_id", node_id)
            result.setdefault("card_id", node_id)
        result.setdefault("retrieval_tier", "full")
        result.setdefault("user_original_dialogue_background", None)
        if resolution is not None:
            metadata = resolution.metadata()
            result["scene_id"] = metadata["scene_id"]
            result["scene_ids"] = metadata["scene_ids"]
            result["scene_resolution"] = metadata["scene_resolution"]
        if record is not None and isinstance(node_id, str) and node_id:
            updated = self._exposures.note_read(query_id, node_id, scene_id=scene, session_id=session_id)
            if updated is not None:
                result["query_id"] = query_id
                result["pending_feedback"] = self._exposures.pending_feedback_payload(updated)
        return result

    @staticmethod
    def _scene_of(args: Mapping[str, Any], result: Mapping[str, Any]) -> str:
        for candidate in (
            args.get("scene_id"),
            args.get("project_id"),
            result.get("scene_id"),
        ):
            if isinstance(candidate, str) and candidate.strip():
                return candidate
        return ""
