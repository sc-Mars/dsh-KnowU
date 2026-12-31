"""Loopback engine HTTP server: candidate-port selection, listen-then-publish, clean stop."""

from __future__ import annotations

import os
import socket
import threading
from enum import Enum
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable
from urllib.parse import urlsplit

from m4_channels_hosts.loopback import LoopbackEndpoint

from .errors import RuntimeChannelError
from .http_types import HttpRequest, HttpResponse
from .portfile import remove_port_file_if_owned, write_port_file_atomic
from .status import EngineState, RuntimeStatus
from .transport import HTTP_BAD_REQUEST, HTTP_INTERNAL_ERROR, HTTP_PAYLOAD_TOO_LARGE


class HttpProtocolLimits(Enum):
    """Transport framing limits (protocol constants, not tunable business parameters)."""

    MAX_BODY_BYTES = 1048576


_MAX_BODY_BYTES = HttpProtocolLimits.MAX_BODY_BYTES.value


def _error_response(status: int, code: str, message: str) -> HttpResponse:
    return HttpResponse.json(
        status,
        {"ok": False, "error": {"code": code, "message": message}},
        headers={"Connection": "close"},
    )


class _RuntimeRequestHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "KnowU-Loopback"
    sys_version = ""

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002 - stdlib signature
        """Never log request lines: they can contain tokens and paths."""

        return

    def _read_body(self) -> bytes | None:
        raw_length = self.headers.get("Content-Length")
        if raw_length is None:
            return b""
        try:
            length = int(raw_length)
        except (TypeError, ValueError):
            return None
        if length < 0:
            return None
        if length > _MAX_BODY_BYTES:
            return None
        return self.rfile.read(length)

    def _dispatch(self) -> None:
        body = self._read_body()
        if body is None:
            raw_length = self.headers.get("Content-Length") or ""
            try:
                too_large = int(raw_length) > _MAX_BODY_BYTES
            except (TypeError, ValueError):
                too_large = False
            if too_large:
                response = _error_response(
                    HTTP_PAYLOAD_TOO_LARGE,
                    "payload_too_large",
                    "请求体超过本机内部接口允许的上限",
                )
            else:
                response = _error_response(HTTP_BAD_REQUEST, "bad_request", "Content-Length 不合法")
        else:
            request = HttpRequest(
                method=self.command,
                path=urlsplit(self.path).path,
                headers={key.lower(): value for key, value in self.headers.items()},
                body=body,
                client_host=str(self.client_address[0]) if self.client_address else "",
            )
            handler: Callable[[HttpRequest], HttpResponse] = self.server.application  # type: ignore[attr-defined]
            try:
                response = handler(request)
            except Exception:  # noqa: BLE001 - never leak internals; structured 500 only
                response = _error_response(
                    HTTP_INTERNAL_ERROR,
                    "internal_error",
                    "本机内部接口处理请求时发生内部错误；请查看引擎日志后重试",
                )
        payload = response.body
        self.send_response(int(response.status))
        headers = dict(response.headers)
        headers.setdefault("Content-Type", "application/json; charset=utf-8")
        headers["Content-Length"] = str(len(payload))
        headers["Connection"] = "close"
        for name, value in headers.items():
            self.send_header(name, value)
        self.end_headers()
        if self.command != "HEAD" and payload:
            self.wfile.write(payload)
        self.close_connection = True

    def do_GET(self) -> None:
        self._dispatch()

    def do_POST(self) -> None:
        self._dispatch()

    def do_PUT(self) -> None:
        self._dispatch()

    def do_PATCH(self) -> None:
        self._dispatch()

    def do_DELETE(self) -> None:
        self._dispatch()

    def do_HEAD(self) -> None:
        self._dispatch()

    def do_OPTIONS(self) -> None:
        self._dispatch()


def _server_class_for(host: str) -> type[ThreadingHTTPServer]:
    family = socket.AF_INET6 if ":" in host else socket.AF_INET

    class _LoopbackHttpServer(ThreadingHTTPServer):
        address_family = family
        # POSIX: allow rebinding over TIME_WAIT sockets (standard HTTPServer
        # behavior; an active listener on the port still wins the bind). On
        # Windows SO_REUSEADDR also permits sharing a port with a live listener,
        # so keep it disabled there.
        allow_reuse_address = os.name != "nt"
        daemon_threads = True

        def __init__(
            self,
            server_address: tuple[str, int],
            handler: Callable[[HttpRequest], HttpResponse],
        ) -> None:
            self.application = handler
            super().__init__(server_address, _RuntimeRequestHandler)

    return _LoopbackHttpServer


class RuntimeServer:
    """Own the listening socket, publish engine_port after listen, serve in a daemon thread."""

    def __init__(
        self,
        *,
        endpoint: LoopbackEndpoint,
        port_file: str | Path,
        handler: Callable[[HttpRequest], HttpResponse],
        status: RuntimeStatus,
    ) -> None:
        self._endpoint = endpoint
        self._port_file = port_file
        self._handler = handler
        self._status = status
        self._server: ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None
        self._port: int | None = None
        self._stopped = False
        self._lock = threading.RLock()

    @property
    def endpoint(self) -> LoopbackEndpoint:
        return self._endpoint

    @property
    def port(self) -> int | None:
        return self._port

    @property
    def status(self) -> RuntimeStatus:
        return self._status

    @property
    def running(self) -> bool:
        return self._server is not None and not self._stopped

    @property
    def server_address(self) -> tuple[str, int] | None:
        """Actual (host, port) returned by the listening socket, or None when stopped."""

        server = self._server
        if server is None:
            return None
        address = server.server_address
        return str(address[0]), int(address[1])

    @property
    def base_url(self) -> str:
        if self._port is None:
            raise RuntimeChannelError("not_listening", "引擎 HTTP 服务尚未启动")
        return self._endpoint.base_url(self._port)

    def start(self) -> int:
        """Bind+listen the first free candidate port, publish engine_port, then serve."""

        with self._lock:
            if self._server is not None:
                if self._port is None:
                    raise RuntimeChannelError("not_listening", "引擎 HTTP 服务端口未知")
                return self._port
            if self._stopped:
                raise RuntimeChannelError("server_stopped", "RuntimeServer 已停止，不能重启；请新建实例")
            server_cls = _server_class_for(self._endpoint.host)
            server: ThreadingHTTPServer | None = None
            attempts: list[dict[str, Any]] = []
            chosen: int | None = None
            for port in self._endpoint.candidate_ports():
                try:
                    server = server_cls((self._endpoint.host, port), self._handler)
                except OSError as exc:
                    attempts.append(
                        {
                            "port": port,
                            "errno": exc.errno,
                            "reason": exc.strerror or type(exc).__name__,
                        }
                    )
                    continue
                chosen = port
                break
            if server is None or chosen is None:
                raise RuntimeChannelError(
                    "port_range_exhausted",
                    f"候选端口范围 {self._endpoint.port_start}..{self._endpoint.port_end} 内没有可监听端口",
                    details={
                        "port_start": self._endpoint.port_start,
                        "port_end": self._endpoint.port_end,
                        "attempts": attempts,
                    },
                )
            try:
                write_port_file_atomic(self._port_file, chosen)
            except RuntimeChannelError:
                server.server_close()
                raise
            self._server = server
            self._port = chosen
            self._status.set_port(chosen)
            # Engine liveness is independent from model warmup: once the
            # loopback HTTP service is listening the engine is running; the
            # model's warming/ready/failed state is reported separately.
            self._status.set_engine_state(EngineState.RUNNING)
            thread = threading.Thread(
                target=server.serve_forever,
                name=f"knowu-http-{chosen}",
                daemon=True,
            )
            self._thread = thread
            thread.start()
            return chosen

    def stop(self) -> None:
        with self._lock:
            if self._stopped:
                return
            self._stopped = True
            server, thread, port = self._server, self._thread, self._port
            self._server = None
        if server is not None:
            server.shutdown()
            server.server_close()
        if thread is not None:
            thread.join()
        if port is not None:
            remove_port_file_if_owned(self._port_file, port)
            if self._status.port == port:
                self._status.set_port(None)
            self._status.set_engine_state(EngineState.STOPPED)

    def __enter__(self) -> "RuntimeServer":
        self.start()
        return self

    def __exit__(self, exc_type: Any, exc: Any, traceback: Any) -> None:
        self.stop()
