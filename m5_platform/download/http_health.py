"""Loopback-only ``GET /health`` probe used by engine supervision and self-check seams."""

from __future__ import annotations

import http.client
import json
import socket
from dataclasses import dataclass
from http import HTTPStatus
from typing import Any
from urllib.parse import urlsplit

from .policy import is_loopback_literal, ms_to_seconds

_REQUIRED_FIELDS = ("status", "model_ready", "warmup", "port", "engine_state", "protocol_version")
_WARMUP_STATES = ("warming", "ready", "failed")
_ENGINE_STATES = ("running", "starting", "restarting", "reconnecting", "stopped", "unavailable")


@dataclass(frozen=True)
class HealthProbe:
    ok: bool
    reason_code: str
    message: str
    payload: dict[str, Any] | None = None
    engine_state: str | None = None
    warmup: str | None = None
    model_ready: bool | None = None
    port: int | None = None
    protocol_version: int | None = None


def _fail(code: str, message: str) -> HealthProbe:
    return HealthProbe(ok=False, reason_code=code, message=message)


def probe_engine_health(base_url: str, timeout_ms: int) -> HealthProbe:
    """Probe the engine health endpoint; never raises for transport/protocol failures."""

    parsed = urlsplit(base_url)
    if (
        parsed.scheme != "http"
        or not is_loopback_literal(parsed.hostname)
        or parsed.port is None
        or parsed.username
        or parsed.password
        or parsed.query
        or parsed.fragment
    ):
        return _fail("health_base_url_invalid", "健康探测只允许显式端口的回环 http 基址")
    host = parsed.hostname or ""
    port = parsed.port
    conn = http.client.HTTPConnection(host, port, timeout=ms_to_seconds(timeout_ms))
    try:
        conn.request("GET", "/health", headers={"Accept": "application/json"})
        response = conn.getresponse()
        status = response.status
        raw = response.read()
    except (socket.timeout, TimeoutError):
        return _fail("health_timeout", f"GET /health 超时（{timeout_ms} ms）")
    except (OSError, http.client.HTTPException) as exc:
        return _fail("health_unreachable", f"无法连接引擎健康接口：{type(exc).__name__}")
    finally:
        try:
            conn.close()
        except Exception:  # noqa: BLE001 - best effort cleanup
            pass
    if status != HTTPStatus.OK:
        return _fail("health_http_status", f"GET /health 返回 HTTP {status}")
    try:
        payload = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return _fail("health_invalid_json", "GET /health 响应不是合法 JSON")
    if not isinstance(payload, dict):
        return _fail("health_invalid_json", "GET /health 响应顶层不是 JSON 对象")
    missing = [field for field in _REQUIRED_FIELDS if field not in payload]
    if missing:
        return _fail("health_invalid_payload", f"/health 响应缺少必填字段：{missing}")
    if payload.get("protocol_version") != 1:
        return _fail("protocol_version_mismatch", f"/health protocol_version 不匹配：{payload.get('protocol_version')!r}")
    warmup = payload.get("warmup")
    engine_state = payload.get("engine_state")
    model_ready = payload.get("model_ready")
    reported_port = payload.get("port")
    if warmup not in _WARMUP_STATES:
        return _fail("health_invalid_payload", f"/health warmup 取值非法：{warmup!r}")
    if engine_state not in _ENGINE_STATES:
        return _fail("health_invalid_payload", f"/health engine_state 取值非法：{engine_state!r}")
    if not isinstance(model_ready, bool):
        return _fail("health_invalid_payload", "/health model_ready 必须是布尔值")
    if model_ready and warmup != "ready":
        return _fail("health_inconsistent_model_ready", "/health 虚报 model_ready=true 但 warmup 未就绪")
    if not isinstance(reported_port, int) or isinstance(reported_port, bool) or reported_port != port:
        return _fail("health_port_mismatch", f"/health port 与请求端口不一致：{reported_port!r} != {port}")
    if not isinstance(payload.get("status"), str) or not payload.get("status"):
        return _fail("health_invalid_payload", "/health status 必须是非空字符串")
    return HealthProbe(
        ok=True,
        reason_code="ok",
        message="引擎健康接口握手成功",
        payload=payload,
        engine_state=engine_state,
        warmup=warmup,
        model_ready=model_ready,
        port=reported_port,
        protocol_version=payload.get("protocol_version"),
    )
