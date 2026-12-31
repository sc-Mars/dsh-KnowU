"""CT-2 route table: public /health + /mcp and token-guarded /internal/* reuse routes."""

from __future__ import annotations

import json
from typing import Any, Mapping

from m4_channels_hosts.mcp import McpServer, ToolDispatcher
from m4_channels_hosts.mcp.caller import CALLER_CONTEXT_HEADER, CallerContext, CallerContextError
from m4_channels_hosts.runtime import (
    HTTP_BAD_REQUEST,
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
)
