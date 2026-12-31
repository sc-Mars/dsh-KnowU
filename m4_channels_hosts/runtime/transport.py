"""Loopback HTTP transport: minimal stdlib client (socket), bounded retry and drift self-heal."""

from __future__ import annotations

import json
import socket
import time
from dataclasses import dataclass
from datetime import timedelta
from enum import Enum
from pathlib import Path
from typing import Any, Callable, Mapping

from .errors import RuntimeChannelError
from .portfile import read_port_file
from .protocols import ParameterReader
from .resolver import PortResolver

HTTP_OK = 200
HTTP_BAD_REQUEST = 400
HTTP_UNAUTHORIZED = 401
HTTP_FORBIDDEN = 403
HTTP_NOT_FOUND = 404
HTTP_METHOD_NOT_ALLOWED = 405
HTTP_CONFLICT = 409
HTTP_PAYLOAD_TOO_LARGE = 413
HTTP_TOO_MANY_REQUESTS = 429
HTTP_INTERNAL_ERROR = 500
HTTP_SERVICE_UNAVAILABLE = 503

_LOOPBACK_HOST = "127.0.0.1"
_CRLF = "\r\n"


class _TransportFraming(Enum):
    """Fixed local framing size (protocol constant, not a tunable business parameter)."""

    RECV_CHUNK_BYTES = 65536


_RECV_CHUNK = _TransportFraming.RECV_CHUNK_BYTES.value


class TransportError(Exception):
    """Low-level socket/HTTP framing failure with a stable kind."""

    def __init__(self, kind: str, message: str) -> None:
        super().__init__(message)
        self.kind = kind
        self.message = message


@dataclass(frozen=True)
class TransportResponse:
    status: int
    headers: Mapping[str, str]
    body: bytes
    payload: Any


class LoopbackClientError(RuntimeChannelError):
    """Client error after bounded retries (connection_unavailable / wake_timeout)."""


def _ms_to_seconds(ms: int) -> float:
    return timedelta(milliseconds=ms).total_seconds()


def http_json_request(
    *,
    host: str,
    port: int,
    method: str,
    path: str,
    payload: Any | None = None,
    headers: Mapping[str, str] | None = None,
    timeout_ms: int,
) -> TransportResponse:
    """One HTTP/1.1 request over a plain loopback socket; raises TransportError."""

    timeout_s = _ms_to_seconds(timeout_ms)
    body = b""
    if payload is not None:
        body = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    lines = [f"{method} {path} HTTP/1.1", f"Host: {host}:{port}", "Accept: application/json", "Connection: close"]
    if body:
        lines.append("Content-Type: application/json; charset=utf-8")
        lines.append(f"Content-Length: {len(body)}")
    for name, value in (headers or {}).items():
        lines.append(f"{name}: {value}")
    raw = (_CRLF.join(lines) + _CRLF + _CRLF).encode("utf-8") + body
    try:
        connection = socket.create_connection((host, port), timeout=timeout_s)
    except socket.timeout as exc:
        raise TransportError("timeout", f"连接 {host}:{port} 超时（{timeout_ms}ms）") from exc
    except ConnectionRefusedError as exc:
        raise TransportError("refused", f"连接 {host}:{port} 被拒绝（端口未监听）") from exc
    except OSError as exc:
        raise TransportError("unreachable", f"连接 {host}:{port} 失败：{type(exc).__name__}") from exc
    try:
        connection.settimeout(timeout_s)
        connection.sendall(raw)
        chunks: list[bytes] = []
        while True:
            chunk = connection.recv(_RECV_CHUNK)
            if not chunk:
                break
            chunks.append(chunk)
    except socket.timeout as exc:
        raise TransportError("timeout", f"读取 {host}:{port} 响应超时（{timeout_ms}ms）") from exc
    except ConnectionResetError as exc:
        raise TransportError("reset", f"{host}:{port} 重置了连接") from exc
    except OSError as exc:
        raise TransportError("reset", f"读取 {host}:{port} 响应失败：{type(exc).__name__}") from exc
    finally:
        connection.close()
    data = b"".join(chunks)
    header_end = data.find(b"\r\n\r\n")
    if header_end < 0:
        raise TransportError("protocol", "响应不是合法的 HTTP/1.1 报文（缺少头部终止符）")
    head = data[:header_end].decode("iso-8859-1")
    body_bytes = data[header_end + len(b"\r\n\r\n") :]
    head_lines = head.split(_CRLF)
    status_parts = head_lines[0].split(" ", 2)
    if len(status_parts) <= 1:
        raise TransportError("protocol", "响应状态行格式非法")
    try:
        status = int(status_parts[1])
    except ValueError as exc:
        raise TransportError("protocol", "响应状态码不是整数") from exc
    response_headers: dict[str, str] = {}
    for line in head_lines[1:]:
        if ":" not in line:
            continue
        name, value = line.split(":", 1)
        response_headers[name.strip().lower()] = value.strip()
    declared = response_headers.get("content-length")
    if declared is not None:
        try:
            expected = int(declared)
        except ValueError:
            expected = -1
        if expected >= 0:
            body_bytes = body_bytes[:expected]
    parsed: Any = None
    if body_bytes:
        try:
            parsed = json.loads(body_bytes.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            parsed = None
    return TransportResponse(status=status, headers=response_headers, body=body_bytes, payload=parsed)


class LoopbackHttpClient:
    """Client that resolves the port from engine_port, caches briefly, and self-heals on drift."""

    def __init__(
        self,
        port_file: str | Path,
        params: ParameterReader,
        *,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self._params = params
        self._resolver = PortResolver(port_file, params.get_int("engine.cache_ttl_ms"), clock=clock)
        self._clock = clock
        self._sleep = sleep

    @property
    def port_file(self) -> Path:
        return self._resolver.port_file

    def invalidate(self) -> None:
        self._resolver.invalidate()

    def resolve_base_url(self) -> str:
        return self._resolver.resolve_base_url()

    def resolve_mcp_url(self) -> str:
        return self._resolver.resolve_mcp_url()

    def request_json(
        self,
        method: str,
        path: str,
        payload: Any | None = None,
        headers: Mapping[str, str] | None = None,
        *,
        timeout_ms: int | None = None,
    ) -> TransportResponse:
        """Send one request with bounded retry; re-reads engine_port on every connection failure."""

        retry_interval_ms = self._params.get_int("engine.retry_interval_ms")
        discovery_timeout_ms = self._params.get_int("engine.discovery_timeout_ms")
        wake_timeout_ms = self._params.get_int("engine.wake_timeout_ms")
        request_timeout_ms = timeout_ms if timeout_ms is not None else self._params.get_int("engine.request_timeout_ms")
        retry_interval_s = _ms_to_seconds(retry_interval_ms)
        discovery_deadline = self._clock() + _ms_to_seconds(discovery_timeout_ms)
        wake_deadline: float | None = None
        attempts = 0
        last_message = "连接失败"
        last_kind = "unavailable"
        last_port: int | None = None
        while True:
            attempts += 1
            try:
                port = self._resolver.resolve_port()
            except RuntimeChannelError as exc:
                last_message = exc.message
                last_kind = exc.code
                if self._clock() + retry_interval_s > discovery_deadline:
                    raise LoopbackClientError(
                        "connection_unavailable",
                        f"无法从端口文件解析引擎端口：{exc.message}",
                        details={"attempts": attempts, "reason": exc.code},
                    ) from exc
                self._sleep(retry_interval_s)
                continue
            last_port = port
            try:
                response = http_json_request(
                    host=_LOOPBACK_HOST,
                    port=port,
                    method=method,
                    path=path,
                    payload=payload,
                    headers=headers,
                    timeout_ms=request_timeout_ms,
                )
            except TransportError as exc:
                # Immediate cache invalidation; the next iteration re-reads engine_port uncached.
                self._resolver.invalidate()
                last_message = exc.message
                last_kind = exc.kind
                now = self._clock()
                if now + retry_interval_s > discovery_deadline:
                    code = "wake_timeout" if exc.kind == "timeout" else "connection_unavailable"
                    raise LoopbackClientError(
                        code,
                        f"本机引擎连接不可用（已重试 {attempts} 次）：{exc.message}",
                        details={"attempts": attempts, "port": port, "reason": exc.kind},
                    ) from exc
                self._sleep(retry_interval_s)
                continue
            not_ready = (
                response.status == HTTP_SERVICE_UNAVAILABLE
                and isinstance(response.payload, Mapping)
                and (response.payload.get("error") or {}).get("code") == "service_unavailable"
            )
            if not_ready:
                now = self._clock()
                if wake_deadline is None:
                    wake_deadline = now + _ms_to_seconds(wake_timeout_ms)
                if now + retry_interval_s <= wake_deadline:
                    self._sleep(retry_interval_s)
                    continue
                raise LoopbackClientError(
                    "wake_timeout",
                    f"引擎端口已可达但尚未就绪，等待超过 {wake_timeout_ms}ms",
                    details={"attempts": attempts, "port": port, "reason": "service_unavailable"},
                )
            return response

    def probe_connection(self, *, timeout_ms: int | None = None) -> bool:
        """TCP reachability check against the resolved port (no cache pre-read)."""

        try:
            port = self._resolver.resolve_port()
        except RuntimeChannelError:
            return False
        timeout_s = _ms_to_seconds(timeout_ms if timeout_ms is not None else self._params.get_int("engine.connect_timeout_ms"))
        try:
            with socket.create_connection((_LOOPBACK_HOST, port), timeout=timeout_s):
                return True
        except OSError:
            self._resolver.invalidate()
            return False
