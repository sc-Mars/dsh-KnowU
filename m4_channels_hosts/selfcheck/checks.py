"""L1/L2/L3 connection selfcheck with truthful ok/degraded/absent aggregation (§6)."""

from __future__ import annotations

import json
import socket
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Mapping, Sequence

from m4_channels_hosts.mcp import ToolCatalog
from m4_channels_hosts.runtime import (
    PROTOCOL_VERSION,
    EngineState,
    ParameterReader,
    RuntimeChannelError,
    TransportError,
    WarmupState,
    http_json_request,
    read_port_file,
)
from m4_channels_hosts.mcp.caller import CallerContext
from m4_channels_hosts.mcp.scenes import ScenePathError, canonicalize_workspace_path

from .hosts import HostState
from .report import write_selfcheck_report
from .settings import CONTRACT_VERSION, SelfcheckSettings

SCHEMA_VERSION = 1
STATUS_OK = "ok"
STATUS_DEGRADED = "degraded"
STATUS_ABSENT = "absent"
STATUS_WORKSPACE_SCOPED = "workspace-scoped"
_HOST_STATUSES = (STATUS_OK, STATUS_DEGRADED, STATUS_ABSENT, STATUS_WORKSPACE_SCOPED)
CHECK_OK = "ok"
CHECK_DEGRADED = "degraded"
CHECK_ABSENT = "absent"
CHECK_SKIPPED = "skipped"
_ENGINE_STATES = tuple(state.value for state in EngineState)
_WARMUP_STATES = tuple(state.value for state in WarmupState)
_LOOPBACK = "127.0.0.1"
_LAYER_NAMES = {"L1": "port_reachable", "L2": "protocol_handshake", "L3": "capability_probe"}
_HINT_BY_REASON = {
    "port_file_missing": "启动 KnowU 引擎（或由 DSH 插件按单实例规则拉起），等待 engine_port 发布后重试自检",
    "port_file_invalid": "端口文件必须只含 ASCII 十进制端口数字；删除损坏文件后重启引擎重新发布",
    "tcp_refused": "端口文件指向的端口无人监听；重新启动引擎并确认实际监听成功后再试",
    "tcp_timeout": "本机回环连接超时；检查是否有防火墙/安全软件拦截回环端口或引擎进程卡死",
    "port_not_listening": "引擎端口不可用；确认本机回环网络可用并重启引擎",
    "health_http_status": "检查引擎 /health 是否返回 HTTP 200 与合法载荷；必要时重启引擎",
    "health_invalid_json": "确认引擎版本与契约一致，/health 载荷应包含必填字段；必要时重启引擎",
    "health_timeout": "引擎健康探测超时；稍后重试，持续超时请检查引擎进程是否卡死",
    "protocol_version_mismatch": "引擎协议版本与当前客户端不匹配；升级/重启到匹配版本的 KnowU 引擎",
    "mcp_handshake_failed": "确认 /mcp 可完成 initialize 与 tools/list，且工具面与最新 CT-1 快照一致",
    "model_warming": "等待模型预热完成（warmup 变为 ready）；超时后检查模型清单或手动重试预热",
    "model_failed": "模型预热失败；检查模型文件/清单是否完整并手动重试预热（关键词检索与写入仍可用）",
    "model_ready_false": "模型尚未就绪；等待预热完成后再检查 model_ready",
    "warmup_timeout": "模型预热超时；检查模型清单与设备资源后手动重试预热",
    "probe_timeout": "L3 能力探针超时；稍后重试并检查引擎负载",
    "probe_failed": "轻量只读查询失败；查看引擎日志与检索索引状态后重试",
    "probe_unavailable": "无法执行 L3 能力探针；确认 MCP /mcp 端点可访问且引擎门面已装配",
    "index_unavailable": "检索索引不可用；等待索引重建完成或重启引擎",
    "embedder_unavailable": "嵌入模型不可用；检查模型文件并重试预热",
    "dual_owner_conflict": "同一 data_root 出现多个引擎实例；关闭多余进程，只保留一个所有者",
    "slow_path_degraded": "语义检索降级但关键词检索/写入可用；等待预热完成或检查嵌入器后重试",
    "engine_state_not_running": "引擎尚未处于 running；等待预热完成或重启引擎",
    "engine_unreachable": "引擎不可达；确认进程存活并已发布 engine_port",
    "engine_restarting": "引擎正在受控重启；等待退避结束并重试自检",
    "engine_unavailable": "引擎不可用（重启超限或端口区间耗尽）；修复后手动重试启动",
    "engine_stopped": "引擎已停止；重新启动引擎后再自检",
    "not_installed": "安装 KnowU DSH 插件包后重新运行自检",
    "not_configured": "在 DSH 配置中启用 knowu 插件/托管块后重新运行自检",
    "workspace_scoped_only": "该宿主仅在工作区级接入生效；如需全局主流程请完成宿主级安装配置",
}
_MISSING_HINT = "查看引擎日志并按原因修复后重试自检"


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _ms_seconds(ms: int) -> float:
    return timedelta(milliseconds=ms).total_seconds()


def _elapsed_ms(started_monotonic: float) -> int:
    elapsed = timedelta(seconds=time.monotonic() - started_monotonic)
    return max(0, int(elapsed / timedelta(milliseconds=1)))


def _reason(code: str, message: str, hint: str | None = None) -> dict[str, str]:
    return {"code": code, "message": message, "hint": hint or _HINT_BY_REASON.get(code, _MISSING_HINT)}


def _check_entry(
    layer: str,
    *,
    status: str,
    started_monotonic: float,
    reason_code: str,
    message: str,
    hint: str = "",
) -> dict[str, Any]:
    return {
        "layer": layer,
        "name": _LAYER_NAMES[layer],
        "status": status,
        "checked_at": utc_now_iso(),
        "duration_ms": _elapsed_ms(started_monotonic),
        "reason_code": reason_code,
        "message": message,
        "hint": hint,
    }


@dataclass
class _LayerResult:
    check: dict[str, Any]
    reason: dict[str, str] | None
    data: dict[str, Any]


def _layer1(settings: SelfcheckSettings) -> _LayerResult:
    started = time.monotonic()
    try:
        port = read_port_file(settings.port_file)
    except RuntimeChannelError as exc:
        message = exc.message
        reason = _reason(exc.code, message)
        return _LayerResult(
            check=_check_entry("L1", status=CHECK_DEGRADED, started_monotonic=started, reason_code=exc.code, message=message, hint=reason["hint"]),
            reason=reason,
            data={"port": None},
        )
    timeout_s = _ms_seconds(settings.step_timeout_ms)
    try:
        with socket.create_connection((_LOOPBACK, port), timeout=timeout_s):
            pass
    except (socket.timeout, TimeoutError):
        message = f"连接 127.0.0.1:{port} 超时（{settings.step_timeout_ms}ms）"
        reason = _reason("tcp_timeout", message)
        return _LayerResult(
            check=_check_entry("L1", status=CHECK_DEGRADED, started_monotonic=started, reason_code="tcp_timeout", message=message, hint=reason["hint"]),
            reason=reason,
            data={"port": port},
        )
    except ConnectionRefusedError:
        message = f"连接 127.0.0.1:{port} 被拒绝（端口未监听）"
        reason = _reason("tcp_refused", message)
        return _LayerResult(
            check=_check_entry("L1", status=CHECK_DEGRADED, started_monotonic=started, reason_code="tcp_refused", message=message, hint=reason["hint"]),
            reason=reason,
            data={"port": port},
        )
    except OSError as exc:
        message = f"连接 127.0.0.1:{port} 失败：{type(exc).__name__}"
        reason = _reason("port_not_listening", message)
        return _LayerResult(
            check=_check_entry("L1", status=CHECK_DEGRADED, started_monotonic=started, reason_code="port_not_listening", message=message, hint=reason["hint"]),
            reason=reason,
            data={"port": port},
        )
    return _LayerResult(
        check=_check_entry("L1", status=CHECK_OK, started_monotonic=started, reason_code="ok", message=f"端口文件有效且 127.0.0.1:{port} TCP 可达"),
        reason=None,
        data={"port": port},
    )


def _skipped_layer(layer: str, *, blocked_by: str, message: str) -> tuple[dict[str, Any], dict[str, str]]:
    started = time.monotonic()
    return (
        _check_entry(layer, status=CHECK_SKIPPED, started_monotonic=started, reason_code=blocked_by, message=message, hint="先修复上一层失败后重新运行自检"),
        _reason(blocked_by, message),
    )


def _health_from_port(settings: SelfcheckSettings, port: int) -> tuple[dict[str, Any] | None, str | None, str | None]:
    try:
        response = http_json_request(
            host=_LOOPBACK,
            port=port,
            method="GET",
            path="/health",
            timeout_ms=settings.step_timeout_ms,
        )
    except TransportError as exc:
        if exc.kind == "timeout":
            return None, "health_timeout", f"GET /health 超时（{settings.step_timeout_ms}ms）"
        return None, "health_http_status", f"GET /health 连接失败：{exc.message}"
    if response.status != 200:
        return None, "health_http_status", f"GET /health 返回 HTTP {response.status}"
    payload = response.payload
    if not isinstance(payload, Mapping):
        return None, "health_invalid_json", "GET /health 响应不是合法 JSON 对象"
    required = ("status", "model_ready", "warmup", "port", "engine_state", "protocol_version")
    missing = [field for field in required if field not in payload]
    if missing:
        return None, "health_invalid_json", f"GET /health 响应缺少必填字段：{missing}"
    if payload.get("protocol_version") != PROTOCOL_VERSION:
        return None, "protocol_version_mismatch", f"/health protocol_version={payload.get('protocol_version')!r}，期望 {PROTOCOL_VERSION}"
    if payload.get("warmup") not in _WARMUP_STATES:
        return None, "health_invalid_json", f"/health warmup 非法：{payload.get('warmup')!r}"
    if payload.get("engine_state") not in _ENGINE_STATES:
        return None, "health_invalid_json", f"/health engine_state 非法：{payload.get('engine_state')!r}"
    if not isinstance(payload.get("model_ready"), bool):
        return None, "health_invalid_json", "/health model_ready 必须是布尔值"
    return dict(payload), None, None


def _mcp_request(
    port: int,
    message: Mapping[str, Any],
    *,
    timeout_ms: int,
    session_id: str | None,
    adapter_headers: Mapping[str, str] | None = None,
) -> tuple[dict[str, Any] | None, str | None, str | None]:
    headers: dict[str, str] = {}
    if session_id:
        headers["x-knowu-mcp-session"] = session_id
    if adapter_headers:
        headers.update({str(key): str(value) for key, value in adapter_headers.items()})
    try:
        response = http_json_request(
            host=_LOOPBACK,
            port=port,
            method="POST",
            path="/mcp",
            payload=dict(message),
            headers=headers,
            timeout_ms=timeout_ms,
        )
    except TransportError as exc:
        code = "health_timeout" if exc.kind == "timeout" else "probe_unavailable"
        return None, code, f"/mcp 请求失败：{exc.message}"
    if response.status != 200:
        error = (response.payload or {}).get("error") if isinstance(response.payload, Mapping) else None
        message_text = error.get("message") if isinstance(error, Mapping) else f"/mcp 返回 HTTP {response.status}"
        return None, "probe_failed", str(message_text)
    if not isinstance(response.payload, Mapping):
        return None, "probe_failed", "/mcp 响应不是 JSON-RPC 对象"
    return dict(response.payload), None, response.headers.get("mcp-session-id")


def _mcp_initialize(port: int, *, timeout_ms: int) -> tuple[str | None, dict[str, Any] | None, str | None, str | None]:
    message = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "initialize",
        "params": {
            "protocolVersion": "2025-06-18",
            "capabilities": {},
            "clientInfo": {"name": "knowu-selfcheck", "version": "1"},
        },
    }
    payload, code, detail = _mcp_request(port, message, timeout_ms=timeout_ms, session_id=None)
    if payload is None:
        return None, None, code, detail
    result = payload.get("result")
    if not isinstance(result, Mapping):
        return None, None, "mcp_handshake_failed", "initialize 响应缺少 result"
    session_id = detail if detail else None
    return session_id, dict(result), None, None


def _mcp_tools_list(port: int, session_id: str | None, *, timeout_ms: int) -> tuple[list[Any] | None, str | None, str | None]:
    message = {"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}}
    payload, code, detail = _mcp_request(port, message, timeout_ms=timeout_ms, session_id=session_id)
    if payload is None:
        return None, code, detail
    result = payload.get("result")
    if not isinstance(result, Mapping) or not isinstance(result.get("tools"), list):
        return None, "mcp_handshake_failed", "tools/list 响应缺少 tools 数组"
    return list(result["tools"]), None, None


def _tool_surface_diff(expected: list[dict[str, Any]], actual: list[Any]) -> str | None:
    actual_by_name: dict[str, Mapping[str, Any]] = {}
    for tool in actual:
        if isinstance(tool, Mapping) and isinstance(tool.get("name"), str):
            actual_by_name[str(tool["name"])] = tool
    expected_by_name = {str(tool["name"]): tool for tool in expected}
    missing = sorted(set(expected_by_name) - set(actual_by_name))
    extra = sorted(set(actual_by_name) - set(expected_by_name))
    if missing or extra:
        return f"工具集合不一致：缺少={missing}，多出={extra}"
    for name, expected_tool in expected_by_name.items():
        actual_tool = actual_by_name[name]
        for field in ("description", "inputSchema", "outputSchema"):
            actual_text = json.dumps(actual_tool.get(field), sort_keys=True, ensure_ascii=False)
            expected_text = json.dumps(expected_tool.get(field), sort_keys=True, ensure_ascii=False)
            if actual_text != expected_text:
                return f"工具 {name} 的 {field} 与 CT-1 快照不一致"
    return None


def _layer2(settings: SelfcheckSettings, port: int, expected_tools: list[dict[str, Any]] | None) -> _LayerResult:
    if settings.handshake == "mcp":
        started = time.monotonic()
        session_id, _result, code, detail = _mcp_initialize(port, timeout_ms=settings.step_timeout_ms)
        if code is not None:
            reason = _reason(code, detail or "MCP initialize 握手失败")
            return _LayerResult(
                check=_check_entry("L2", status=CHECK_DEGRADED, started_monotonic=started, reason_code=code, message=detail or "MCP initialize 握手失败", hint=reason["hint"]),
                reason=reason,
                data={"session_id": None, "health": None},
            )
        tools, tool_code, tool_detail = _mcp_tools_list(port, session_id, timeout_ms=settings.step_timeout_ms)
        if tool_code is not None or tools is None:
            code = tool_code or "mcp_handshake_failed"
            detail = tool_detail or "MCP tools/list 失败"
            reason = _reason(code, detail)
            return _LayerResult(
                check=_check_entry("L2", status=CHECK_DEGRADED, started_monotonic=started, reason_code=code, message=detail, hint=reason["hint"]),
                reason=reason,
                data={"session_id": session_id, "health": None},
            )
        if expected_tools is not None:
            diff = _tool_surface_diff(expected_tools, tools)
            if diff is not None:
                reason = _reason("mcp_handshake_failed", diff)
                return _LayerResult(
                    check=_check_entry("L2", status=CHECK_DEGRADED, started_monotonic=started, reason_code="mcp_handshake_failed", message=diff, hint=reason["hint"]),
                    reason=reason,
                    data={"session_id": session_id, "health": None},
                )
        health, health_code, health_detail = _health_from_port(settings, port)
        if health_code is not None:
            reason = _reason(health_code, health_detail or "健康载荷不可用")
            return _LayerResult(
                check=_check_entry("L2", status=CHECK_DEGRADED, started_monotonic=started, reason_code=health_code, message=health_detail or "健康载荷不可用", hint=reason["hint"]),
                reason=reason,
                data={"session_id": session_id, "health": None},
            )
        return _LayerResult(
            check=_check_entry("L2", status=CHECK_OK, started_monotonic=started, reason_code="ok", message="MCP initialize/tools/list 握手通过且工具面与 CT-1 一致"),
            reason=None,
            data={"session_id": session_id, "health": health},
        )
    started = time.monotonic()
    health, code, detail = _health_from_port(settings, port)
    if code is not None:
        reason = _reason(code, detail or "健康握手失败")
        return _LayerResult(
            check=_check_entry("L2", status=CHECK_DEGRADED, started_monotonic=started, reason_code=code, message=detail or "健康握手失败", hint=reason["hint"]),
            reason=reason,
            data={"health": None, "session_id": None},
        )
    return _LayerResult(
        check=_check_entry("L2", status=CHECK_OK, started_monotonic=started, reason_code="ok", message=f"健康握手通过（protocol_version={PROTOCOL_VERSION}，HTTP 200）"),
        reason=None,
        data={"health": health, "session_id": None},
    )


def _mcp_tool_call(
    port: int,
    session_id: str | None,
    *,
    name: str,
    arguments: Mapping[str, Any],
    timeout_ms: int,
    adapter_headers: Mapping[str, str] | None = None,
) -> tuple[dict[str, Any] | None, str | None, str | None]:
    message = {
        "jsonrpc": "2.0",
        "id": 3,
        "method": "tools/call",
        "params": {"name": name, "arguments": dict(arguments)},
    }
    payload, code, detail = _mcp_request(
        port,
        message,
        timeout_ms=timeout_ms,
        session_id=session_id,
        adapter_headers=adapter_headers,
    )
    if payload is None:
        return None, code, detail
    if "error" in payload:
        error = payload.get("error") or {}
        return None, "probe_failed", f"{name} 失败：{error.get('message') if isinstance(error, Mapping) else error}"
    result = payload.get("result")
    if not isinstance(result, Mapping):
        return None, "probe_failed", f"{name} 响应缺少 result"
    text = ""
    content = result.get("content")
    if isinstance(content, list):
        for item in content:
            if isinstance(item, Mapping) and isinstance(item.get("text"), str):
                text = str(item["text"])
                break
    try:
        parsed = json.loads(text) if text else {}
    except json.JSONDecodeError:
        parsed = {}
    if result.get("isError"):
        error = parsed.get("error") if isinstance(parsed, Mapping) else {}
        error_code = str(error.get("code") or "probe_failed") if isinstance(error, Mapping) else "probe_failed"
        error_message = str(error.get("message") or f"{name} 返回错误") if isinstance(error, Mapping) else f"{name} 返回错误"
        return {"__error__": {"code": error_code, "message": error_message}}, None, None
    if not isinstance(parsed, Mapping):
        return None, "probe_failed", f"{name} 返回不是 JSON 对象"
    return dict(parsed), None, None


def _scene_candidates(payload: Mapping[str, Any]) -> list[str]:
    scenes = payload.get("scenes")
    if not isinstance(scenes, list):
        scenes = payload.get("projects")
    result: list[str] = []
    if isinstance(scenes, list):
        for scene in scenes:
            if not isinstance(scene, Mapping):
                continue
            for field in ("scene_id", "project_id", "id"):
                value = scene.get(field)
                if isinstance(value, str) and value and value not in result:
                    result.append(value)
                    break
    return result


def _readiness_failure(health: Mapping[str, Any] | None, probe_payload: Mapping[str, Any] | None) -> str | None:
    if health is None:
        return "probe_unavailable"
    warmup = health.get("warmup")
    if warmup == "failed":
        return "model_failed"
    if warmup == "warming":
        return "model_warming"
    model_ready = health.get("model_ready")
    if not (isinstance(model_ready, bool) and model_ready):
        return "model_ready_false"
    state = health.get("engine_state")
    if state != EngineState.RUNNING.value:
        mapping = {
            "restarting": "engine_restarting",
            "unavailable": "engine_unavailable",
            "stopped": "engine_stopped",
        }
        return mapping.get(str(state), "engine_state_not_running")
    if isinstance(probe_payload, Mapping):
        retrieval = probe_payload.get("retrieval")
        if isinstance(retrieval, Mapping) and retrieval.get("degraded"):
            return "slow_path_degraded"
    return None


def _layer3(
    settings: SelfcheckSettings,
    port: int,
    *,
    health: Mapping[str, Any] | None,
    session_id: str | None,
) -> _LayerResult:
    started = time.monotonic()
    try:
        settings.probe_workspace.mkdir(parents=True, exist_ok=True)
        probe_workspace = canonicalize_workspace_path(str(settings.probe_workspace))
    except (OSError, ScenePathError) as exc:
        reason_code = "probe_unavailable"
        reason = _reason(reason_code, f"自检探针工作区不可用：{getattr(exc, 'reason', type(exc).__name__)}")
        return _LayerResult(
            check=_check_entry("L3", status=CHECK_DEGRADED, started_monotonic=started, reason_code=reason_code, message=reason["message"], hint=reason["hint"]),
            reason=reason,
            data={"mode": "query", "scene_id": None},
        )
    adapter_headers: dict[str, str] = {}
    try:
        token = settings.token_file.read_text(encoding="utf-8").strip()
    except OSError:
        token = ""
    if token:
        adapter_headers["x-knowu-internal"] = token
    probe_session = session_id or "knowu-selfcheck"
    adapter_headers["x-knowu-caller-context"] = CallerContext(
        agent_id="knowu-selfcheck",
        session_id=probe_session,
        workspace_roots=(probe_workspace,),
        current_workspace=probe_workspace,
    ).encode()
    probe_args = {
        "query": settings.probe_query,
        "top_k": settings.probe_top_k,
    }
    probe_payload, code, detail = _mcp_tool_call(
        port,
        session_id,
        name="query_memory",
        arguments=probe_args,
        timeout_ms=settings.step_timeout_ms,
        adapter_headers=adapter_headers,
    )
    if code is not None:
        reason_code = "probe_timeout" if code == "health_timeout" else code
        reason = _reason(reason_code, detail or "L3 能力探针失败")
        return _LayerResult(
            check=_check_entry("L3", status=CHECK_DEGRADED, started_monotonic=started, reason_code=reason_code, message=detail or "L3 能力探针失败", hint=reason["hint"]),
            reason=reason,
            data={"mode": "query", "scene_id": settings.probe_scene_id},
        )
    probe_mode = "query"
    probe_scene = settings.probe_scene_id
    if isinstance(probe_payload, Mapping) and "__error__" in probe_payload:
        error = probe_payload["__error__"]
        error_code = str(error.get("code") or "")
        if error_code in ("scene_not_found", "invalid_argument"):
            listed, list_code, list_detail = _mcp_tool_call(
                port, session_id, name="list_scenes", arguments={}, timeout_ms=settings.step_timeout_ms,
                adapter_headers=adapter_headers,
            )
            candidates: list[str] = []
            if list_code is None and isinstance(listed, Mapping) and "__error__" not in listed:
                candidates = [scene for scene in _scene_candidates(listed) if scene != settings.probe_scene_id]
            retried = False
            for candidate in candidates:
                retry_payload, retry_code, retry_detail = _mcp_tool_call(
                    port,
                    session_id,
                    name="query_memory",
                    arguments={
                        "scene_id": candidate,
                        "query": settings.probe_query,
                        "top_k": settings.probe_top_k,
                    },
                    timeout_ms=settings.step_timeout_ms,
                    adapter_headers=adapter_headers,
                )
                if retry_code is None and isinstance(retry_payload, Mapping) and "__error__" not in retry_payload:
                    probe_payload = retry_payload
                    probe_scene = candidate
                    retried = True
                    break
            if not retried:
                status_payload, status_code, status_detail = _mcp_tool_call(
                    port, session_id, name="memory_status", arguments={}, timeout_ms=settings.step_timeout_ms,
                    adapter_headers=adapter_headers,
                )
                if status_code is not None or not isinstance(status_payload, Mapping) or "__error__" in status_payload:
                    reason_code = "probe_failed"
                    text = status_detail or f"无可用场景且只读索引探针失败：{error.get('message')}"
                    reason = _reason(reason_code, text)
                    return _LayerResult(
                        check=_check_entry("L3", status=CHECK_DEGRADED, started_monotonic=started, reason_code=reason_code, message=text, hint=reason["hint"]),
                        reason=reason,
                        data={"mode": "index", "scene_id": None},
                    )
                probe_payload = status_payload
                probe_mode = "index"
                probe_scene = ""
        else:
            reason = _reason("probe_failed", f"query_memory 探针失败（{error_code}）：{error.get('message')}")
            return _LayerResult(
                check=_check_entry("L3", status=CHECK_DEGRADED, started_monotonic=started, reason_code="probe_failed", message=reason["message"], hint=reason["hint"]),
                reason=reason,
                data={"mode": "query", "scene_id": settings.probe_scene_id},
            )
    failure = _readiness_failure(health, probe_payload)
    if failure is not None:
        if failure == "model_warming":
            message = "模型正在预热（warming），记忆写入/关键词检索可用但语义能力未就绪"
        elif failure == "model_failed":
            message = "模型预热失败（failed），语义能力不可用；关键词检索与记忆写入仍可用"
        elif failure == "model_ready_false":
            message = "model_ready=false，模型尚未就绪"
        elif failure == "slow_path_degraded":
            message = "语义检索降级，已由关键词路兜底返回"
        else:
            state = health.get("engine_state") if isinstance(health, Mapping) else "unknown"
            message = f"引擎状态为 {state}，尚未达到 running/ready"
        reason = _reason(failure, message)
        return _LayerResult(
            check=_check_entry("L3", status=CHECK_DEGRADED, started_monotonic=started, reason_code=failure, message=message, hint=reason["hint"]),
            reason=reason,
            data={"mode": probe_mode, "scene_id": probe_scene},
        )
    if probe_mode == "index":
        message = "无任何既有场景；只读记忆状态/索引探针通过，模型与引擎状态就绪"
    else:
        matches = probe_payload.get("matches") if isinstance(probe_payload, Mapping) else None
        count = len(matches) if isinstance(matches, list) else 0
        message = f"只读 query_memory 探针通过（scene={probe_scene}，命中 {count} 条，未写记忆/未发反馈）"
    return _LayerResult(
        check=_check_entry("L3", status=CHECK_OK, started_monotonic=started, reason_code="ok", message=message),
        reason=None,
        data={"mode": probe_mode, "scene_id": probe_scene},
    )


def _absent_checks(host: HostState) -> tuple[list[dict[str, Any]], list[dict[str, str]]]:
    if not host.installed:
        code = "not_installed"
        message = f"宿主 {host.host} 未安装（非故障）"
    elif not host.configured:
        code = "not_configured"
        message = f"宿主 {host.host} 已安装但未配置 KnowU（非故障）"
    else:
        code = "workspace_scoped_only"
        message = f"宿主 {host.host} 仅工作区级接入"
    reason = _reason(code, message)
    checks: list[dict[str, Any]] = []
    for layer in ("L1", "L2", "L3"):
        started = time.monotonic()
        checks.append(
            {
                "layer": layer,
                "name": _LAYER_NAMES[layer],
                "status": CHECK_ABSENT,
                "checked_at": utc_now_iso(),
                "duration_ms": _elapsed_ms(started),
                "reason_code": code,
                "message": message,
                "hint": reason["hint"],
            }
        )
    return checks, [reason]


def _engine_snapshot(health: Mapping[str, Any] | None, port: int | None) -> dict[str, Any]:
    if health is None:
        return {"state": "unavailable", "port": port, "model_ready": False, "warmup": "warming"}
    warmup = str(health.get("warmup"))
    if warmup not in _WARMUP_STATES:
        warmup = "warming"
    state = str(health.get("engine_state"))
    if state not in _ENGINE_STATES:
        state = "unavailable"
    model_ready = isinstance(health.get("model_ready"), bool) and bool(health.get("model_ready")) and warmup == "ready"
    reported_port = health.get("port")
    effective_port = reported_port if isinstance(reported_port, int) and not isinstance(reported_port, bool) else port
    return {"state": state, "port": effective_port, "model_ready": model_ready, "warmup": warmup}


def evaluate_selfcheck(
    settings: SelfcheckSettings,
    *,
    hosts: Sequence[HostState],
    expected_tools: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Run L1-L3 once and aggregate per-host + top-level status truthfully."""

    checked_at = utc_now_iso()
    host_list = list(hosts)
    active_hosts = [host for host in host_list if host.installed and host.configured and not host.workspace_scoped]
    layer_results: list[_LayerResult] | None = None
    if active_hosts:
        l1 = _layer1(settings)
        results: list[_LayerResult] = [l1]
        if l1.check["status"] != CHECK_OK:
            skipped_check, skipped_reason = _skipped_layer("L2", blocked_by="blocked_by_L1", message="L1 未通过，未执行 L2 协议握手")
            results.append(_LayerResult(check=skipped_check, reason=skipped_reason, data={"health": None, "session_id": None}))
            skipped_check3, skipped_reason3 = _skipped_layer("L3", blocked_by="blocked_by_L1", message="L1 未通过，未执行 L3 能力探针")
            results.append(_LayerResult(check=skipped_check3, reason=skipped_reason3, data={"mode": "skipped", "scene_id": None}))
        else:
            port = int(l1.data["port"])
            l2 = _layer2(settings, port, expected_tools)
            results.append(l2)
            if l2.check["status"] != CHECK_OK:
                skipped_check3, skipped_reason3 = _skipped_layer("L3", blocked_by="blocked_by_L2", message="L2 未通过，未执行 L3 能力探针")
                results.append(_LayerResult(check=skipped_check3, reason=skipped_reason3, data={"mode": "skipped", "scene_id": None}))
            else:
                results.append(
                    _layer3(
                        settings,
                        port,
                        health=l2.data.get("health"),
                        session_id=l2.data.get("session_id"),
                    )
                )
        layer_results = results
    engine_reasons: list[dict[str, str]] = []
    health_payload: Mapping[str, Any] | None = None
    observed_port: int | None = None
    if layer_results is not None:
        health_payload = layer_results[1].data.get("health")
        observed_port = layer_results[0].data.get("port")
        for result in layer_results:
            if result.reason is not None and result.reason not in engine_reasons:
                engine_reasons.append(result.reason)
    engine = _engine_snapshot(health_payload, observed_port)
    host_entries: list[dict[str, Any]] = []
    top_reasons: list[dict[str, str]] = []
    for host in host_list:
        if host.workspace_scoped:
            checks, reasons = _absent_checks(host)
            status = STATUS_WORKSPACE_SCOPED
        elif not host.installed or not host.configured:
            checks, reasons = _absent_checks(host)
            status = STATUS_ABSENT
        elif layer_results is None:
            checks, reasons = _absent_checks(host)
            status = STATUS_ABSENT
        else:
            checks = [dict(result.check) for result in layer_results]
            reasons = list(engine_reasons)
            all_checks_ok = all(check["status"] == CHECK_OK for check in checks)
            status = STATUS_OK if all_checks_ok else STATUS_DEGRADED
            if not all_checks_ok and not reasons:
                reasons = [_reason("engine_state_not_running", "自检存在未通过项，引擎尚未完全就绪")]
        if status != STATUS_OK and not reasons:
            reasons = [_reason("engine_state_not_running", f"宿主 {host.host} 状态为 {status}")]
        host_entries.append(
            {
                "host": host.host,
                "installed": host.installed,
                "configured": host.configured,
                "status": status,
                "checked_at": utc_now_iso(),
                "checks": checks,
                "reasons": reasons,
            }
        )
        for reason in reasons:
            if reason not in top_reasons:
                top_reasons.append(reason)
    statuses = [entry["status"] for entry in host_entries]
    if STATUS_DEGRADED in statuses:
        top_status = STATUS_DEGRADED
    elif STATUS_OK in statuses:
        top_status = STATUS_OK
    elif STATUS_WORKSPACE_SCOPED in statuses:
        top_status = STATUS_WORKSPACE_SCOPED
    else:
        top_status = STATUS_ABSENT
    if top_status == STATUS_OK:
        top_reasons = []
    elif not top_reasons:
        top_reasons = [_reason("engine_state_not_running", "自检未达到 ok 状态，请查看 hosts[].checks 明细")]
    return {
        "schema_version": SCHEMA_VERSION,
        "contract_version": CONTRACT_VERSION,
        "checked_at": checked_at,
        "status": top_status,
        "engine": engine,
        "hosts": host_entries,
        "reasons": top_reasons,
    }


def run_selfcheck(
    settings: SelfcheckSettings,
    params: ParameterReader,
    *,
    hosts: Sequence[HostState] | None = None,
    write: bool | None = None,
) -> tuple[dict[str, Any], int, str | None]:
    """Evaluate, persist selfcheck.json and compute the contract exit code.

    Returns (report, exit_code, error_message). Exit codes: default 0 for every
    status; hard-fail non-ok -> 1; report write failure -> 2.
    """

    if hosts is None:
        from .hosts import default_hosts

        hosts = default_hosts()
    expected_tools: list[dict[str, Any]] | None = None
    if settings.handshake == "mcp":
        expected_tools = ToolCatalog.load(params).list_tools()
    report = evaluate_selfcheck(settings, hosts=hosts, expected_tools=expected_tools)
    error_message: str | None = None
    if write is None or write:
        try:
            write_selfcheck_report(report, settings.selfcheck_file)
        except RuntimeChannelError as exc:
            error_message = exc.message
            return report, 2, error_message
    if settings.hard_fail and report["status"] != STATUS_OK:
        return report, 1, error_message
    return report, 0, error_message
