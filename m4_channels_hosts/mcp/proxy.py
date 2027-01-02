"""MCP stdio light proxy: forwards JSON-RPC lines to the loopback /mcp endpoint.

It never starts an engine, never touches the memory database and never falls
back to a fixed port; ``--port-file`` is mandatory.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from enum import Enum
from pathlib import Path
from typing import Any, Mapping, Sequence, TextIO

from m2_memory_policy.parameters import ParameterStore
from m4_channels_hosts.runtime import LoopbackClientError, LoopbackHttpClient

from .errors import ToolError, error_envelope
from .caller import CALLER_CONTEXT_HEADER, CallerContext, CallerContextError
from .protocol import parse_error_response

_SESSION_HEADER = "x-knowu-mcp-session"
_RESPONSE_SESSION_HEADER = "mcp-session-id"
_HTTP_OK = 200


class _ProxyErrors(Enum):
    """Proxy-side JSON-RPC transport failure code (protocol constant)."""

    TRANSPORT = -32000


def _write_line(stream: TextIO, payload: Mapping[str, Any]) -> None:
    stream.write(json.dumps(dict(payload), ensure_ascii=False, separators=(",", ":")) + "\n")
    stream.flush()


def _transport_failure(message: Mapping[str, Any], error: LoopbackClientError) -> dict[str, Any] | None:
    if "id" not in message:
        return None
    message_id = message.get("id")
    if message.get("method") == "tools/call":
        result = ToolError(error.code, error.message, details=error.details).to_mcp_result()
        return {"jsonrpc": "2.0", "id": message_id, "result": result}
    return {
        "jsonrpc": "2.0",
        "id": message_id,
        "error": {
            "code": _ProxyErrors.TRANSPORT.value,
            "message": error.code,
            "data": error_envelope(error.code, error.message, error.details),
        },
    }


def _env_adapter_headers(client: LoopbackHttpClient) -> dict[str, str]:
    headers: dict[str, str] = {}
    token_path = os.environ.get("KNOWU_INTERNAL_TOKEN_FILE", "").strip()
    if not token_path:
        token_path = str(Path(client.port_file).parent / "internal_token")
    try:
        token = Path(token_path).read_text(encoding="utf-8").strip()
    except OSError:
        token = ""
    if token:
        headers["x-knowu-internal"] = token
    try:
        roots: list[str] = []
        raw_roots = os.environ.get("KNOWU_CALLER_WORKSPACES", "").strip()
        if raw_roots:
            parsed = json.loads(raw_roots)
            if isinstance(parsed, list):
                roots = [item for item in parsed if isinstance(item, str) and item.strip()]
        if not roots and os.environ.get("KNOWU_CALLER_WORKSPACE", "").strip():
            roots = [os.environ["KNOWU_CALLER_WORKSPACE"].strip()]
        session_id = (
            os.environ.get("KNOWU_CALLER_SESSION", "").strip()
            or os.environ.get("KNOWU_DSH_SERVER_SESSION", "").strip()
        )
        agent_id = os.environ.get("KNOWU_CALLER_AGENT", "").strip() or session_id
        current = os.environ.get("KNOWU_CALLER_CURRENT_WORKSPACE", "").strip() or (
            roots[0] if len(roots) == 1 else None
        )
        if agent_id and session_id and roots:
            # Optional stable host identity supplied by the host configuration;
            # only BOTH valid vars become host fields (CallerContext normalizes;
            # invalid/missing -> no host identity, no guessing).
            host_kind = os.environ.get("KNOWU_CALLER_HOST_KIND", "")
            host_instance = os.environ.get("KNOWU_CALLER_HOST_INSTANCE", "")
            headers[CALLER_CONTEXT_HEADER] = CallerContext(
                agent_id=agent_id,
                session_id=session_id,
                workspace_roots=tuple(roots),
                current_workspace=current,
                host_kind=host_kind or None,
                host_instance=host_instance or None,
            ).encode()
    except (ValueError, CallerContextError):
        pass
    return headers


def run_stdio_proxy(
    client: LoopbackHttpClient,
    stdin: TextIO,
    stdout: TextIO,
    *,
    adapter_headers: Mapping[str, str] | None = None,
) -> int:
    session_id: str | None = None
    extra_headers = dict(adapter_headers) if adapter_headers is not None else _env_adapter_headers(client)
    for raw_line in stdin:
        line = raw_line.strip()
        if not line:
            continue
        try:
            message = json.loads(line)
        except json.JSONDecodeError:
            _write_line(stdout, parse_error_response())
            continue
        if not isinstance(message, Mapping):
            _write_line(stdout, parse_error_response())
            continue
        headers: dict[str, str] = {}
        if session_id:
            headers[_SESSION_HEADER] = session_id
        headers.update(extra_headers)
        try:
            response = client.request_json("POST", "/mcp", dict(message), headers)
        except LoopbackClientError as exc:
            failure = _transport_failure(message, exc)
            if failure is not None:
                _write_line(stdout, failure)
            continue
        new_session = response.headers.get(_RESPONSE_SESSION_HEADER)
        if new_session:
            session_id = new_session
        if "id" not in message:
            continue
        if response.status == _HTTP_OK and isinstance(response.payload, Mapping):
            _write_line(stdout, response.payload)
            continue
        payload = response.payload if isinstance(response.payload, Mapping) else {}
        error = payload.get("error") if isinstance(payload.get("error"), Mapping) else {}
        code = str(error.get("code") or "protocol_handshake_failed")
        text = str(error.get("message") or f"/mcp 返回 HTTP {response.status}")
        if message.get("method") == "tools/call":
            result = ToolError(code, text, details={"stage": "proxy_forward", "http_status": response.status}).to_mcp_result()
            _write_line(stdout, {"jsonrpc": "2.0", "id": message.get("id"), "result": result})
        else:
            _write_line(
                stdout,
                {
                    "jsonrpc": "2.0",
                    "id": message.get("id"),
                    "error": {"code": _ProxyErrors.TRANSPORT.value, "message": code, "data": error_envelope(code, text)},
                },
            )
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m m4_channels_hosts.mcp.proxy",
        description="KnowU MCP stdio light proxy (forwards to loopback /mcp; never starts an engine).",
    )
    parser.add_argument("--port-file", help="engine_port file path (required; no fixed-port fallback)")
    parser.add_argument("--parameters", help="optional external parameter override file")
    args = parser.parse_args(argv)
    if not args.port_file:
        print(
            json.dumps(
                {
                    "error": {
                        "code": "port_file_required",
                        "message": "MCP stdio 轻代理必须显式传入 --port-file <engine_port 路径>；不会回落到任何固定端口",
                    }
                },
                ensure_ascii=False,
            ),
            file=sys.stderr,
        )
        return 2
    try:
        params = ParameterStore(args.parameters)
    except Exception as exc:  # noqa: BLE001 - actionable startup failure, no stack output
        print(
            json.dumps(
                {
                    "error": {
                        "code": "parameters_invalid",
                        "message": f"无法加载 M2 参数源：{type(exc).__name__}",
                    }
                },
                ensure_ascii=False,
            ),
            file=sys.stderr,
        )
        return 2
    client = LoopbackHttpClient(Path(args.port_file), params)
    try:
        return run_stdio_proxy(client, sys.stdin, sys.stdout)
    except KeyboardInterrupt:
        return 0
    except BrokenPipeError:
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
