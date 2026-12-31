"""Local HTTP fixture server and manifest helpers for m5 platform tests (no external network)."""

from __future__ import annotations

import hashlib
import io
import json
import tarfile
import threading
import time
import zipfile
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from m5_platform.download import DownloadPolicy, model_manifest_from_document, runtime_manifest_from_document


def sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def file_entry(path: str, data: bytes) -> dict[str, Any]:
    return {"path": path, "size": len(data), "sha256": sha256_hex(data)}


def model_manifest_document(
    files: dict[str, bytes],
    *,
    model_id: str = "BAAI/bge-m3",
    revision: str = "main",
    precision: str = "fp32",
    dim: int = 1024,
    manifest_version: str = "test-model-v1",
) -> dict[str, Any]:
    return {
        "schema_version": 1,
        "manifest_version": manifest_version,
        "model_id": model_id,
        "revision": revision,
        "precision": precision,
        "dim": dim,
        "url_path_template": "/{model_id}/resolve/{revision}/{path}",
        "excluded_path_prefixes": ["onnx/"],
        "files": [file_entry(path, data) for path, data in sorted(files.items())],
    }


def write_model_manifest(path: Path, document: dict[str, Any]) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(document, ensure_ascii=False, indent=2), encoding="utf-8")
    return path


def make_policy(sources: list[str] | tuple[str, ...], **overrides: Any) -> DownloadPolicy:
    values: dict[str, Any] = {
        "sources": tuple(sources),
        "connect_timeout_ms": 2000,
        "read_timeout_ms": 2000,
        "max_retries": 1,
        "retry_backoff_base_ms": 1,
        "retry_backoff_max_ms": 2,
        "resume_enabled": True,
        "disk_reserve_bytes": 0,
        "lock_timeout_ms": 2000,
        "lock_poll_ms": 5,
    }
    values.update(overrides)
    return DownloadPolicy(**values)


def build_zip(entries: dict[str, bytes]) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", compression=zipfile.ZIP_STORED) as archive:
        for name, data in entries.items():
            archive.writestr(name, data)
    return buffer.getvalue()


def build_tar_gz(entries: dict[str, bytes], *, symlinks: dict[str, str] | None = None) -> bytes:
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:gz") as archive:
        for name, data in entries.items():
            info = tarfile.TarInfo(name)
            info.size = len(data)
            archive.addfile(info, io.BytesIO(data))
        for name, target in (symlinks or {}).items():
            info = tarfile.TarInfo(name)
            info.type = tarfile.SYMTYPE
            info.linkname = target
            archive.addfile(info)
    return buffer.getvalue()


def runtime_tarball(
    archive_name: str,
    archive_format: str,
    archive_bytes: bytes,
    files: dict[str, bytes],
    *,
    version: str = "3.12.7-1",
    platform_tag: str = "test-os-x64",
    python_executable: str = "python/python.exe",
    urls: list[str] | None = None,
    mirrors: list[str] | None = None,
    archive_size: int | None = None,
    archive_sha256: str | None = None,
    manifest_version: str = "test-runtime-v1",
) -> dict[str, Any]:
    return {
        "schema_version": 1,
        "manifest_version": manifest_version,
        "targets": {
            platform_tag: {
                "version": version,
                "archive": {
                    "name": archive_name,
                    "format": archive_format,
                    "size": len(archive_bytes) if archive_size is None else archive_size,
                    "sha256": sha256_hex(archive_bytes) if archive_sha256 is None else archive_sha256,
                    "urls": urls or [],
                    "mirrors": mirrors or [],
                },
                "python_executable": python_executable,
                "files": [file_entry(path, data) for path, data in sorted(files.items())],
            }
        },
    }


@dataclass
class ServerState:
    files: dict[str, bytes] = field(default_factory=dict)
    faults: dict[str, list[dict[str, Any]]] = field(default_factory=dict)
    requests: list[dict[str, Any]] = field(default_factory=list)
    health: dict[str, Any] | None = None
    delay_s: float = 0.0
    lock: threading.Lock = field(default_factory=threading.Lock)

    def add_file(self, path: str, data: bytes) -> None:
        with self.lock:
            self.files[path] = data

    def add_fault(self, path: str, fault: dict[str, Any]) -> None:
        with self.lock:
            self.faults.setdefault(path, []).append(fault)

    def _next_fault(self, path: str) -> dict[str, Any] | None:
        with self.lock:
            queue = self.faults.get(path)
            if queue:
                return queue.pop(0)
        return None

    def record(self, item: dict[str, Any]) -> None:
        with self.lock:
            self.requests.append(item)

    def requests_for(self, path: str) -> list[dict[str, Any]]:
        with self.lock:
            return [item for item in self.requests if item["path"] == path]

    def request_count(self) -> int:
        with self.lock:
            return len(self.requests)


class _Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.0"
    server: "_FixtureServer"

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002 - stdlib signature
        return

    def _send(self, status: int, body: bytes, headers: dict[str, str] | None = None) -> None:
        self.send_response(status)
        for key, value in (headers or {}).items():
            self.send_header(key, value)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if body:
            try:
                self.wfile.write(body)
            except (ConnectionAbortedError, ConnectionResetError, BrokenPipeError):
                return

    def do_GET(self) -> None:  # noqa: N802 - stdlib naming
        state = self.server.state
        raw_path, _, query = self.path.partition("?")
        headers = {key.lower(): value for key, value in self.headers.items()}
        state.record(
            {
                "method": "GET",
                "path": raw_path,
                "raw_path": self.path,
                "query": query,
                "headers": headers,
            }
        )
        if state.delay_s > 0:
            time.sleep(state.delay_s)
        if raw_path == "/health" and state.health is not None:
            body = json.dumps(state.health).encode("utf-8")
            self._send(200, body, {"Content-Type": "application/json"})
            return
        fault = state._next_fault(raw_path)
        if fault is not None:
            if "redirect" in fault:
                self._send(fault.get("status", 302), b"", {"Location": fault["redirect"]})
                return
            if "status" in fault:
                self._send(fault["status"], fault.get("body", b"error"))
                return
            if "body" in fault:
                self._send(200, fault["body"], {"Content-Type": "application/octet-stream"})
                return
            if "truncate" in fault:
                data = state.files.get(raw_path, b"")
                cut = fault["truncate"]
                self.send_response(200)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data[:cut])
                self.wfile.flush()
                self.close_connection = True
                return
        data = state.files.get(raw_path)
        if data is None:
            self._send(404, b"not found")
            return
        range_header = headers.get("range")
        if range_header and range_header.startswith("bytes="):
            start_text = range_header[len("bytes=") :].split("-", 1)[0]
            try:
                start = int(start_text)
            except ValueError:
                self._send(400, b"bad range")
                return
            if start >= len(data):
                self._send(416, b"", {"Content-Range": f"bytes */{len(data)}"})
                return
            chunk = data[start:]
            self._send(
                206,
                chunk,
                {
                    "Content-Type": "application/octet-stream",
                    "Content-Range": f"bytes {start}-{len(data) - 1}/{len(data)}",
                },
            )
            return
        self._send(200, data, {"Content-Type": "application/octet-stream"})


class _FixtureServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True
    state: ServerState

    def handle_error(self, request: Any, client_address: Any) -> None:
        return


class LocalHTTPServer:
    """Threaded local HTTP server bound to 127.0.0.1 on an ephemeral port."""

    def __init__(self) -> None:
        self.state = ServerState()
        self._server = _FixtureServer(("127.0.0.1", 0), _Handler)
        self._server.state = self.state
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)

    @property
    def port(self) -> int:
        return int(self._server.server_address[1])

    @property
    def base_url(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    @property
    def url(self) -> str:
        return self.base_url

    def set_health(
        self,
        *,
        engine_state: str = "running",
        warmup: str = "ready",
        model_ready: bool = True,
        protocol_version: int = 1,
        status: str = "ok",
    ) -> None:
        self.state.health = {
            "status": status,
            "model_ready": model_ready,
            "warmup": warmup,
            "port": self.port,
            "engine_state": engine_state,
            "protocol_version": protocol_version,
        }

    def start(self) -> "LocalHTTPServer":
        self._thread.start()
        return self

    def stop(self) -> None:
        self._server.shutdown()
        self._server.server_close()
        self._thread.join(timeout=5)

    def __enter__(self) -> "LocalHTTPServer":
        return self.start()

    def __exit__(self, exc_type: Any, exc: Any, traceback: Any) -> None:
        self.stop()


def model_manifest_or_document(document: dict[str, Any]):
    return model_manifest_from_document(document)


def runtime_manifest_or_document(document: dict[str, Any]):
    return runtime_manifest_from_document(document)
