"""CT-2 route table: public /health + /mcp and token-guarded /internal/* reuse routes."""

from __future__ import annotations

import json
import math
import re
from typing import Any, Mapping, NoReturn

from m4_channels_hosts.mcp import McpServer, ToolDispatcher, ToolError
from m4_channels_hosts.mcp.caller import CALLER_CONTEXT_HEADER, CallerContext, CallerContextError
from m4_channels_hosts.runtime import (
    HTTP_BAD_REQUEST,
    HTTP_CONFLICT,
    HTTP_INTERNAL_ERROR,
    HTTP_NOT_FOUND,
    HTTP_OK,
    HTTP_SERVICE_UNAVAILABLE,
    HTTP_UNAUTHORIZED,
    HttpRequest,
    HttpResponse,
    RuntimeStatus,
)

from .errors import HttpError
from .router import Route

_SESSION_HEADER = "x-knowu-mcp-session"
_RESPONSE_SESSION_HEADER = "Mcp-Session-Id"
_INTERNAL_SESSION_HEADER = "x-knowu-session"
_INTERNAL_DEFAULT_SESSION = "internal"

_LOG_LAYER_STATUS_FIELDS = frozenset({"candidate_parameters_fingerprint"})
_LOG_LAYER_SYNC_FIELDS = frozenset(
    {"schema_version", "host", "generation", "session", "cwd", "turns"}
)
_LOG_LAYER_TURN_FIELDS = frozenset({"turn", "ts", "pointers"})
_LOG_LAYER_PURGE_FIELDS = frozenset({"schema_version", "host", "session"})
_LOG_LAYER_MAX_BODY_BYTES = 256 * 1024
_LOG_LAYER_MAX_TURNS = 16
_LOG_LAYER_MAX_POINTERS = 128
_LOG_LAYER_SUPPORTED_HOST = "dsh"
_LOG_LAYER_TURN_ID = re.compile(r"^(0|[1-9][0-9]*)$")
_LOG_LAYER_STATUS_KEYS = (
    "enabled",
    "available",
    "reason",
    "disabled_cause",
    "generation",
    "host",
    "host_supported",
    "host_reader_ready",
)
_LOG_LAYER_STATUS_INDEX_KEYS = (
    "schema_version",
    "instance_id",
    "path_kind",
    "segments",
    "sessions",
    "turns",
)
_LOG_LAYER_BAD_REQUEST_CODES = frozenset(
    {
        "invalid_argument",
        "bad_request",
        "scene_unresolved",
        "host_not_supported",
        "reference_pointer_invalid",
        "reference_pointer_out_of_range",
        "reference_hash_mismatch",
        "log_layer_disabled",
    }
)
_LOG_LAYER_UNAVAILABLE_CODES = frozenset(
    {
        "host_reader_unavailable",
        "reference_host_unavailable",
        "reference_readback_failed",
        "log_index_unavailable",
        "log_layer_unavailable",
        "service_unavailable",
    }
)


def _json_object(request: HttpRequest, *, optional_body: bool | None = None) -> dict[str, Any]:
    if not request.body:
        if optional_body:
            return {}
        raise HttpError(HTTP_BAD_REQUEST, "bad_request", "请求体不能为空，需为 JSON 对象")
    try:
        document = json.loads(request.body.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise HttpError(HTTP_BAD_REQUEST, "bad_request", "请求体不是合法 JSON") from exc
    if not isinstance(document, dict):
        raise HttpError(HTTP_BAD_REQUEST, "bad_request", "请求体必须是 JSON 对象")
    return document


def _internal_session(request: HttpRequest) -> str:
    header = request.header(_INTERNAL_SESSION_HEADER)
    if header and header.strip():
        return header.strip()
    return _INTERNAL_DEFAULT_SESSION


def _caller_from_header(value: str | None) -> CallerContext | None:
    if not value:
        return None
    try:
        return CallerContext.decode(value)
    except CallerContextError:
        return None


def _log_layer_invalid(field: str, message: str, **details: Any) -> HttpError:
    payload: dict[str, Any] = {"field": field}
    payload.update(details)
    return HttpError(HTTP_BAD_REQUEST, "invalid_argument", message, details=payload)


def _log_layer_json(
    request: HttpRequest,
    *,
    optional_body: bool = False,
    max_bytes: int | None = None,
) -> dict[str, Any]:
    """Parse an internal log-layer JSON body with optional hard byte limit."""

    body = request.body or b""
    if max_bytes is not None and len(body) > max_bytes:
        raise _log_layer_invalid(
            "body",
            f"请求体超过 {max_bytes} 字节硬上限；不截断",
            max_body_bytes=max_bytes,
        )
    if not body:
        if optional_body:
            return {}
        raise HttpError(HTTP_BAD_REQUEST, "bad_request", "请求体不能为空，需为 JSON 对象")
    try:
        document = json.loads(body.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise HttpError(
            HTTP_BAD_REQUEST, "bad_request", "请求体不是合法 JSON", details={"field": "body"}
        ) from exc
    if not isinstance(document, dict):
        raise HttpError(
            HTTP_BAD_REQUEST, "bad_request", "请求体必须是 JSON 对象", details={"field": "body"}
        )
    return document


def _log_layer_reject_unknown(
    document: Mapping[str, Any], allowed: frozenset[str], *, scope: str = "body"
) -> None:
    unknown = sorted(str(key) for key in document if key not in allowed)
    if unknown:
        raise _log_layer_invalid(
            scope, "请求包含未知字段；不接受的字段不会被处理", fields=unknown
        )


def _require_log_layer_method(dispatcher: Any, name: str) -> Any:
    facade = getattr(dispatcher, "_facade", None)
    if facade is None:
        facade = getattr(dispatcher, "facade", None)
    method = getattr(facade, name, None) if facade is not None else None
    if not callable(method):
        raise HttpError(
            HTTP_SERVICE_UNAVAILABLE,
            "log_layer_unavailable",
            f"日志层引擎接口尚未装配（facade 未提供 {name}）",
            details={"capability": name},
        )
    return method


def _log_layer_failure(exc: BaseException) -> NoReturn:
    """Map an engine/facade error onto the structured internal HTTP envelope."""

    if isinstance(exc, (HttpError, ToolError)):
        raise exc
    code = getattr(exc, "code", None)
    if not isinstance(code, str) or not code:
        raise HttpError(
            HTTP_INTERNAL_ERROR,
            "internal_error",
            "内部日志层接口处理失败（未返回结构化错误）",
        ) from exc
    message = getattr(exc, "message", None)
    if not isinstance(message, str) or not message:
        message = "日志层请求未完成"
    raw_details = getattr(exc, "details", None)
    details = dict(raw_details) if isinstance(raw_details, Mapping) else {}
    if code in _LOG_LAYER_BAD_REQUEST_CODES:
        status = HTTP_BAD_REQUEST
    elif code in _LOG_LAYER_UNAVAILABLE_CODES:
        status = HTTP_SERVICE_UNAVAILABLE
    elif code in ("conflict", "log_layer_gate_changed"):
        status = HTTP_CONFLICT
    elif code in ("log_reference_not_found", "reference_pointer_not_found"):
        status = HTTP_NOT_FOUND
    else:
        status = HTTP_INTERNAL_ERROR
    raise HttpError(status, code, message, details=details) from exc


def _log_layer_status_data(payload: Any, *, include_legacy: bool) -> dict[str, Any]:
    """Project the status payload onto an allowlist (never paths, text or tokens)."""

    if not isinstance(payload, Mapping):
        raise HttpError(
            HTTP_INTERNAL_ERROR, "internal_error", "日志层状态接口返回了非对象"
        )
    view: dict[str, Any] = {
        key: payload[key] for key in _LOG_LAYER_STATUS_KEYS if key in payload
    }
    index = payload.get("index")
    if isinstance(index, Mapping):
        view["index"] = {
            key: index[key] for key in _LOG_LAYER_STATUS_INDEX_KEYS if key in index
        }
    if include_legacy:
        legacy = payload.get("legacy_source")
        confirmed = (
            legacy.get("parameters_file_confirmed") is True
            if isinstance(legacy, Mapping)
            else False
        )
        view["legacy_source"] = {"parameters_file_confirmed": bool(confirmed)}
    return view


def build_routes(
    *,
    dispatcher: ToolDispatcher,
    status: RuntimeStatus,
    model_controls: Any | None = None,
    token_store: Any | None = None,
) -> list[Route]:
    mcp_server = McpServer(dispatcher)

    def health(request: HttpRequest) -> dict[str, Any]:
        return status.health_payload()

    def mcp_endpoint(request: HttpRequest) -> HttpResponse:
        message = _json_object(request)
        header_session = request.header(_SESSION_HEADER)
        caller: CallerContext | None = None
        authenticated = False
        if token_store is not None:
            provided = request.header("x-knowu-internal")
            if provided and token_store.matches(provided):
                authenticated = True
                caller = _caller_from_header(request.header(CALLER_CONTEXT_HEADER))
            if message.get("method") == "tools/call" and not authenticated:
                provided_token = bool(provided and provided.strip())
                code = "internal_auth_invalid" if provided_token else "internal_auth_missing"
                raise HttpError(
                    HTTP_UNAUTHORIZED,
                    code,
                    "MCP tools/call 需要有效的内部鉴权请求头 x-knowu-internal；匿名仅可 discover（initialize / tools/list / ping）",
                )
        if header_session and header_session.strip():
            session_id = header_session.strip()
        else:
            session_id = f"mcp-{dispatcher_session_seed()}"
        if caller is not None:
            session_id = caller.session_id
        response = mcp_server.handle(message, session_id=session_id, caller=caller)
        headers = {_RESPONSE_SESSION_HEADER: session_id}
        if response is None:
            return HttpResponse(status=202, headers=headers)
        return HttpResponse.json(HTTP_OK, response, headers=headers)

    def retrieval_query(request: HttpRequest) -> dict[str, Any]:
        arguments = _json_object(request)
        caller = _caller_from_header(request.header(CALLER_CONTEXT_HEADER))
        session_id = caller.session_id if caller is not None else _internal_session(request)
        payload = dispatcher.dispatch(
            "query_memory", arguments, session_id=session_id, caller=caller
        )
        return {"ok": True, "data": payload}

    def feedback_record(request: HttpRequest) -> dict[str, Any]:
        arguments = _json_object(request)
        caller = _caller_from_header(request.header(CALLER_CONTEXT_HEADER))
        session_id = caller.session_id if caller is not None else _internal_session(request)
        payload = dispatcher.dispatch(
            "memory_feedback", arguments, session_id=session_id, caller=caller
        )
        return {"ok": True, "data": payload}

    def engine_status(request: HttpRequest) -> dict[str, Any]:
        payload = dict(status.health_payload())
        payload["checked_at"] = _utc_now_iso()
        return {"ok": True, "data": payload}

    def _require_model_controls() -> Any:
        if model_controls is None:
            raise HttpError(
                HTTP_SERVICE_UNAVAILABLE,
                "model_controls_unavailable",
                "模型控制接口未装配：当前引擎实例未提供模型管理器",
            )
        return model_controls

    def model_status(request: HttpRequest) -> dict[str, Any]:
        controls = _require_model_controls()
        return {"ok": True, "data": controls.status()}

    def model_retry(request: HttpRequest) -> dict[str, Any]:
        controls = _require_model_controls()
        _json_object(request, optional_body=True)
        return {"ok": True, "data": controls.retry()}

    def model_auto_download(request: HttpRequest) -> dict[str, Any]:
        controls = _require_model_controls()
        body = _json_object(request)
        enabled = body.get("enabled")
        if not isinstance(enabled, bool):
            raise HttpError(HTTP_BAD_REQUEST, "invalid_argument", "enabled 必须是布尔值 true/false")
        return {"ok": True, "data": controls.set_auto_download(enabled)}

    def log_layer_status(request: HttpRequest) -> dict[str, Any]:
        body = _log_layer_json(request, optional_body=True)
        _log_layer_reject_unknown(body, _LOG_LAYER_STATUS_FIELDS)
        candidate: str | None = None
        if "candidate_parameters_fingerprint" in body:
            raw_candidate = body.get("candidate_parameters_fingerprint")
            if (
                not isinstance(raw_candidate, str)
                or not raw_candidate.strip()
                or len(raw_candidate.strip()) > 256
            ):
                raise _log_layer_invalid(
                    "candidate_parameters_fingerprint",
                    "candidate_parameters_fingerprint 必须是非空字符串（sha256 指纹）",
                )
            candidate = raw_candidate.strip().lower()
        method = _require_log_layer_method(dispatcher, "log_layer_status_view")
        try:
            if candidate is None:
                payload = method()
            else:
                payload = method(candidate_parameters_fingerprint=candidate)
        except Exception as exc:  # noqa: BLE001 - structured HTTP error mapping
            _log_layer_failure(exc)
        return {
            "ok": True,
            "data": _log_layer_status_data(payload, include_legacy=candidate is not None),
        }

    def log_layer_sync(request: HttpRequest) -> dict[str, Any]:
        body = _log_layer_json(request, max_bytes=_LOG_LAYER_MAX_BODY_BYTES)
        _log_layer_reject_unknown(body, _LOG_LAYER_SYNC_FIELDS)
        schema_version = body.get("schema_version")
        if isinstance(schema_version, bool) or schema_version != 1:
            raise _log_layer_invalid("schema_version", "schema_version 必须为 1")
        host = body.get("host")
        if not isinstance(host, str) or host != _LOG_LAYER_SUPPORTED_HOST:
            raise HttpError(
                HTTP_BAD_REQUEST,
                "host_not_supported",
                "只支持 host=dsh 的原文日志同步；其他宿主不采集",
                details={"field": "host"},
            )
        generation = body.get("generation")
        if (
            isinstance(generation, bool)
            or not isinstance(generation, int)
            or generation < 0
        ):
            raise _log_layer_invalid("generation", "generation 必须是 >=0 的整数")
        session = body.get("session")
        if not isinstance(session, str) or not session.strip():
            raise _log_layer_invalid("session", "session 必须是非空字符串")
        cwd = body.get("cwd")
        if not isinstance(cwd, str) or not cwd.strip():
            raise _log_layer_invalid("cwd", "cwd 必须是非空字符串")
        turns = body.get("turns")
        if not isinstance(turns, list) or not turns:
            raise _log_layer_invalid("turns", "turns 必须是非空数组")
        if len(turns) > _LOG_LAYER_MAX_TURNS:
            raise _log_layer_invalid(
                "turns",
                f"一次同步最多 {_LOG_LAYER_MAX_TURNS} 个 turn；不截断",
                max_turns=_LOG_LAYER_MAX_TURNS,
            )
        seen_turns: set[str] = set()
        total_pointers = 0
        for raw_turn in turns:
            if not isinstance(raw_turn, Mapping):
                raise _log_layer_invalid("turns", "turns 的每项必须是对象")
            _log_layer_reject_unknown(raw_turn, _LOG_LAYER_TURN_FIELDS, scope="turns")
            turn_id = raw_turn.get("turn")
            if not isinstance(turn_id, str) or _LOG_LAYER_TURN_ID.fullmatch(turn_id) is None:
                raise _log_layer_invalid(
                    "turns.turn", "turn 必须是规范的十进制字符串"
                )
            if turn_id in seen_turns:
                raise _log_layer_invalid("turns.turn", "同一同步请求中 turn 不能重复")
            seen_turns.add(turn_id)
            if "ts" in raw_turn and raw_turn.get("ts") is not None:
                ts = raw_turn.get("ts")
                if (
                    isinstance(ts, bool)
                    or not isinstance(ts, (int, float))
                    or not math.isfinite(float(ts))
                ):
                    raise _log_layer_invalid(
                        "turns.ts", "ts 必须是有限的 epoch 秒数"
                    )
            pointers = raw_turn.get("pointers")
            if not isinstance(pointers, list):
                raise _log_layer_invalid("turns.pointers", "pointers 必须是数组")
            total_pointers += len(pointers)
            if total_pointers > _LOG_LAYER_MAX_POINTERS:
                raise _log_layer_invalid(
                    "turns.pointers",
                    f"一次同步最多 {_LOG_LAYER_MAX_POINTERS} 个 pointer；不截断",
                    max_pointers=_LOG_LAYER_MAX_POINTERS,
                )
        method = _require_log_layer_method(dispatcher, "sync_log_turns")
        try:
            payload = method(
                host=host,
                generation=generation,
                session=session,
                cwd=cwd,
                turns=turns,
            )
        except Exception as exc:  # noqa: BLE001 - structured HTTP error mapping
            _log_layer_failure(exc)
        if not isinstance(payload, Mapping):
            raise HttpError(
                HTTP_INTERNAL_ERROR, "internal_error", "日志层同步接口返回了非对象"
            )
        return {"ok": True, "data": dict(payload)}

    def log_layer_purge_session(request: HttpRequest) -> dict[str, Any]:
        body = _log_layer_json(request)
        _log_layer_reject_unknown(body, _LOG_LAYER_PURGE_FIELDS)
        schema_version = body.get("schema_version")
        if isinstance(schema_version, bool) or schema_version != 1:
            raise _log_layer_invalid("schema_version", "schema_version 必须为 1")
        host = body.get("host")
        if not isinstance(host, str) or host != _LOG_LAYER_SUPPORTED_HOST:
            raise HttpError(
                HTTP_BAD_REQUEST,
                "host_not_supported",
                "只支持 host=dsh 的原文日志派生索引清理；其他宿主不处理",
                details={"field": "host"},
            )
        session = body.get("session")
        if not isinstance(session, str) or not session.strip():
            raise _log_layer_invalid("session", "session 必须是非空字符串")
        method = _require_log_layer_method(dispatcher, "purge_log_session")
        try:
            payload = method(host=host, session=session)
        except Exception as exc:  # noqa: BLE001 - structured HTTP error mapping
            _log_layer_failure(exc)
        if not isinstance(payload, Mapping):
            raise HttpError(
                HTTP_INTERNAL_ERROR, "internal_error", "日志层清理接口返回了非对象"
            )
        return {"ok": True, "data": dict(payload)}

    return [
        Route(method="GET", path="/health", auth="public", tier="read-only", handler=health),
        Route(method="POST", path="/mcp", auth="public", tier="mcp-transport", handler=mcp_endpoint),
        Route(
            method="POST",
            path="/internal/retrieval/query",
            auth="internal",
            tier="read-only",
            handler=retrieval_query,
        ),
        Route(
            method="POST",
            path="/internal/feedback/record",
            auth="internal",
            tier="controlled-write",
            handler=feedback_record,
        ),
        Route(
            method="POST",
            path="/internal/status",
            auth="internal",
            tier="read-only",
            handler=engine_status,
        ),
        Route(
            method="POST",
            path="/internal/model/status",
            auth="internal",
            tier="read-only",
            handler=model_status,
        ),
        Route(
            method="POST",
            path="/internal/model/retry",
            auth="internal",
            tier="controlled-write",
            handler=model_retry,
        ),
        Route(
            method="POST",
            path="/internal/model/auto-download",
            auth="internal",
            tier="controlled-write",
            handler=model_auto_download,
        ),
        Route(
            method="POST",
            path="/internal/log-layer/status",
            auth="internal",
            tier="read-only",
            handler=log_layer_status,
        ),
        Route(
            method="POST",
            path="/internal/log-layer/sync",
            auth="internal",
            tier="controlled-write",
            handler=log_layer_sync,
        ),
        Route(
            method="POST",
            path="/internal/log-layer/purge-session",
            auth="internal",
            tier="controlled-write",
            handler=log_layer_purge_session,
        ),
    ]


def dispatcher_session_seed() -> str:
    import uuid

    return uuid.uuid4().hex


def _utc_now_iso() -> str:
    from datetime import datetime, timezone

    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


CT2_ROUTE_DESCRIPTORS: tuple[dict[str, Any], ...] = (
    {
        "method": "GET",
        "path": "/health",
        "tier": "read-only",
        "auth": "public",
        "request": {"body": None},
        "response": {
            "status": "string (liveness only, not readiness)",
            "model_ready": "boolean (true only when warmup == ready)",
            "warmup": "warming|ready|failed",
            "embedder": "{state, disabled, paused}",
            "port": "integer",
            "pid": "integer (engine process id, for stop/status identity checks)",
            "engine_state": "running|starting|restarting|reconnecting|stopped|unavailable",
            "protocol_version": 1,
        },
        "errors": ["route_not_found", "method_not_allowed", "internal_error"],
        "semantics": "Public loopback health probe for port discovery/selfcheck/engine stop; existing status/model_ready/warmup/embedder/port kept, engine_state + protocol_version additive; engine_state=running once the loopback HTTP service is listening, independent of model warmup (model_ready/warmup report embedding readiness separately); pid is this engine process id used with engine-runtime.json for stop identity checks; never contains token/path/user config.",
    },
    {
        "method": "POST",
        "path": "/mcp",
        "tier": "mcp-transport",
        "auth": "public",
        "request": {"body": "JSON-RPC 2.0 message (initialize|tools/list|tools/call|ping); optional header x-knowu-mcp-session"},
        "response": {"body": "JSON-RPC 2.0 response; response header Mcp-Session-Id", "notification_status": "202"},
        "errors": ["bad_request", "internal_auth_missing", "internal_auth_invalid", "route_not_found", "method_not_allowed", "internal_error"],
        "semantics": "MCP protocol transport on loopback. initialize/tools/list/ping remain anonymously discoverable, but every tools/call requires the valid x-knowu-internal adapter token (401 internal_auth_missing/internal_auth_invalid otherwise); non-scene tools such as settings_* additionally require a parsed trusted host caller context (x-knowu-caller-context) or return E_SCENE_UNRESOLVED. Tool results keep MCP isError envelopes; additive session header binds exposure/feedback attribution.",
    },
    {
        "method": "POST",
        "path": "/internal/retrieval/query",
        "tier": "read-only",
        "auth": "internal",
        "request": {
            "body": "query_memory arguments (query required; scene_id|project_id, top_k?, include_content?, feedback?)",
            "header": "x-knowu-internal; optional x-knowu-session",
        },
        "response": {"ok": True, "data": "query_memory output envelope (matches, empty, pending_related, query_id, ...)"},
        "errors": [
            "internal_auth_missing",
            "internal_auth_invalid",
            "non_loopback_peer",
            "bad_request",
            "invalid_argument",
            "feedback_rate_limited",
            "internal_error",
        ],
        "semantics": "Old CT-2 route retained (POST path unchanged); delegates to the same query pipeline as MCP query_memory, exposure registration and piggyback feedback included.",
    },
    {
        "method": "POST",
        "path": "/internal/feedback/record",
        "tier": "controlled-write",
        "auth": "internal",
        "request": {
            "body": "memory_feedback arguments (scene_id required; rcpt|query_id anyOf; used/unused/rejected; effect/evidence/confidence/reason; optional idempotency_key)",
            "header": "x-knowu-internal; x-knowu-session binds receipts issued over internal HTTP",
        },
        "response": {"ok": True, "data": "memory_feedback output (ok/recorded/skipped/nodes_touched/edges_*/observe_only/error_code/duplicate/idempotent_replay)"},
        "errors": [
            "internal_auth_missing",
            "internal_auth_invalid",
            "non_loopback_peer",
            "bad_request",
            "feedback_scene_required",
            "feedback_ids_required",
            "feedback_ids_too_many",
            "feedback_unattributed",
            "feedback_receipt_mismatch",
            "feedback_rate_limited",
            "conflict",
            "internal_error",
        ],
        "semantics": "Old CT-2 route retained (POST path unchanged); same attribution/rate-limit/idempotency/ledger pipeline as MCP memory_feedback; token never bypasses confirmation or governance.",
    },
    {
        "method": "POST",
        "path": "/internal/status",
        "tier": "read-only",
        "auth": "internal",
        "request": {"body": "{} (empty object allowed)", "header": "x-knowu-internal"},
        "response": {"ok": True, "data": "health payload + checked_at"},
        "errors": [
            "internal_auth_missing",
            "internal_auth_invalid",
            "non_loopback_peer",
            "bad_request",
            "internal_error",
        ],
        "semantics": "Additive V5 route: internal status view (liveness/engine_state/warmup/model_ready/port/protocol_version/checked_at); no memory content, no token/path leak.",
    },
    {
        "method": "POST",
        "path": "/internal/model/status",
        "tier": "read-only",
        "auth": "internal",
        "request": {"body": "{} (empty object allowed)", "header": "x-knowu-internal"},
        "response": {
            "ok": True,
            "data": {
                "model": "ModelStatus/下载进度对象（state/warmup/model_ready/verified_files/total_files/bytes_verified/bytes_total/downloaded_bytes/reason_code/reason_message/retryable/auto_download/model_id/revision/precision/dim/updated_at）",
                "auto_download": "boolean",
                "network_notice": "{notice_id, first_time, text}（首次运行联网例外说明）",
            },
        },
        "errors": [
            "internal_auth_missing",
            "internal_auth_invalid",
            "non_loopback_peer",
            "model_controls_unavailable",
            "internal_error",
        ],
        "semantics": "Additive V5 route: user-discoverable model download progress / auto-download preference / network notice read view (token-guarded loopback only); no memory content, no token/path leak.",
    },
    {
        "method": "POST",
        "path": "/internal/model/retry",
        "tier": "controlled-write",
        "auth": "internal",
        "request": {"body": "{} (empty object allowed)", "header": "x-knowu-internal"},
        "response": {"ok": True, "data": {"model": "ModelStatus/下载进度对象", "auto_download": "boolean"}},
        "errors": [
            "internal_auth_missing",
            "internal_auth_invalid",
            "non_loopback_peer",
            "model_controls_unavailable",
            "bad_request",
            "invalid_argument",
            "internal_error",
        ],
        "semantics": "Additive V5 route: manual model download/retry (manual=True, allowed even when auto_download=false); only fetches manifest-listed model files from the configured whitelist; never carries memory/query data.",
    },
    {
        "method": "POST",
        "path": "/internal/model/auto-download",
        "tier": "controlled-write",
        "auth": "internal",
        "request": {
            "body": "{enabled: boolean}（true=开启自动下载，false=关闭；持久化到模型状态目录 preferences.json）",
            "header": "x-knowu-internal",
        },
        "response": {"ok": True, "data": {"model": "ModelStatus/下载进度对象", "auto_download": "boolean"}},
        "errors": [
            "internal_auth_missing",
            "internal_auth_invalid",
            "non_loopback_peer",
            "model_controls_unavailable",
            "bad_request",
            "invalid_argument",
            "internal_error",
        ],
        "semantics": "Additive V5 route: persist auto-download preference (ModelManager preferences.json); disabling stops future automatic download triggers only, does not affect already-ready inference and leaves manual retry available.",
    },
    {
        "method": "POST",
        "path": "/internal/log-layer/status",
        "tier": "read-only",
        "auth": "internal",
        "request": {
            "body": "{} or {candidate_parameters_fingerprint: '<sha256 hex>'}; empty body allowed",
            "header": "x-knowu-internal",
        },
        "response": {
            "ok": True,
            "data": {
                "enabled": "boolean",
                "available": "boolean (only when enabled + host_supported + host_reader_ready + index readable)",
                "reason": "string|null (log_layer_disabled|host_reader_unavailable|host_not_supported)",
                "disabled_cause": "string|null (user|legacy_migrated|capture_state_missing|...)",
                "generation": "integer|null (plugin capture generation)",
                "host": "dsh",
                "host_supported": "boolean",
                "host_reader_ready": "boolean",
                "legacy_source": {
                    "parameters_file_confirmed": "boolean (present only when candidate_parameters_fingerprint was supplied)"
                },
                "index": {
                    "schema_version": 2,
                    "instance_id": "string|null (opaque; never a filesystem path)",
                    "path_kind": "bank_derived",
                    "segments": "integer",
                    "sessions": "integer",
                    "turns": "integer",
                },
            },
        },
        "errors": [
            "internal_auth_missing",
            "internal_auth_invalid",
            "non_loopback_peer",
            "bad_request",
            "invalid_argument",
            "log_layer_unavailable",
            "log_index_unavailable",
            "internal_error",
        ],
        "semantics": "Additive v5.1.2 route: read-only DSH original-log gate/index status for the loopback plugin. Returns only allowlisted metadata; never absolute paths, tokens, original text or query text. legacy_source.parameters_file_confirmed compares a caller-supplied parameter-file path fingerprint with the engine's actually loaded parameters file (boolean only, no path).",
    },
    {
        "method": "POST",
        "path": "/internal/log-layer/sync",
        "tier": "controlled-write",
        "auth": "internal",
        "request": {
            "body": "{schema_version:1, host:'dsh', generation:int>=0, session:non-empty string, cwd:non-empty real workspace dir, turns:[{turn:'canonical decimal', ts?:finite epoch seconds, pointers:[{host,session,turn,offset:{start,end},sha256,message_id?,seq?,part?}]}]}",
            "header": "x-knowu-internal",
            "limits": "<=16 turns, <=128 pointers, raw body <=256 KiB, single pointer offset span <=8192 code points; never truncated",
        },
        "response": {
            "ok": True,
            "data": {
                "ok": True,
                "host": "dsh",
                "session": "string",
                "scene_id": "string",
                "generation": "integer",
                "turns": [
                    {
                        "turn": "string",
                        "status": "indexed|unchanged",
                        "indexed": "integer",
                        "unchanged": "boolean",
                        "removed": "integer",
                        "failed": [{"ref_id": "string", "code": "string"}],
                    }
                ],
            },
        },
        "errors": [
            "internal_auth_missing",
            "internal_auth_invalid",
            "non_loopback_peer",
            "bad_request",
            "invalid_argument",
            "host_not_supported",
            "scene_unresolved",
            "reference_pointer_invalid",
            "reference_pointer_out_of_range",
            "log_layer_disabled",
            "log_layer_gate_changed",
            "host_reader_unavailable",
            "log_index_unavailable",
            "log_layer_unavailable",
            "internal_error",
        ],
        "semantics": "Additive v5.1.2 route: synchronise whole DSH user-original turns into the derived index. Validation order: JSON/size/limits -> plugin gate + generation -> scene ensure -> unchanged check -> verified host readback (code-point span + UTF-8 SHA-256) -> gate re-check -> single-transaction whole-turn replacement. Gate closed or changed generation writes nothing; pointer readback failures are reported per turn without persisting text. No original text or absolute path is returned.",
    },
    {
        "method": "POST",
        "path": "/internal/log-layer/purge-session",
        "tier": "controlled-write",
        "auth": "internal",
        "request": {
            "body": "{schema_version:1, host:'dsh', session:'<DSH session id>'} (no generation; gate not consulted)",
            "header": "x-knowu-internal",
        },
        "response": {
            "ok": True,
            "data": {
                "ok": True,
                "host": "dsh",
                "session": "string",
                "removed_segments": "integer",
                "removed_turns": "integer",
                "removed_terms": "integer",
            },
        },
        "errors": [
            "internal_auth_missing",
            "internal_auth_invalid",
            "non_loopback_peer",
            "bad_request",
            "invalid_argument",
            "host_not_supported",
            "log_index_unavailable",
            "log_layer_unavailable",
            "internal_error",
        ],
        "semantics": "Additive v5.1.2 route: delete derived segments/terms/log_turns rows of one DSH session; independent of capture gate/generation, idempotent, missing session returns zero counts; never reads host originals and never touches memory nodes/edges or other sessions.",
    },
)
