"""Minimal MCP JSON-RPC 2.0 server over stdio-friendly request/response dictionaries."""

from __future__ import annotations

from enum import Enum
from typing import Any, Mapping

from .caller import CallerContext
from .tools import ToolDispatcher

_JSONRPC_VERSION = "2.0"
_DEFAULT_PROTOCOL_VERSION = "2025-06-18"


class JsonRpcErrors(Enum):
    """JSON-RPC 2.0 protocol error codes (protocol constants)."""

    PARSE = -32700
    INVALID_REQUEST = -32600
    METHOD_NOT_FOUND = -32601
    INVALID_PARAMS = -32602
    INTERNAL = -32603


def _rpc_result(message_id: Any, result: Any) -> dict[str, Any]:
    return {"jsonrpc": _JSONRPC_VERSION, "id": message_id, "result": result}


def _rpc_error(message_id: Any, code: int, message: str) -> dict[str, Any]:
    return {"jsonrpc": _JSONRPC_VERSION, "id": message_id, "error": {"code": code, "message": message}}


class McpServer:
    """Stateless JSON-RPC dispatcher; session context is passed in by the transport."""

    def __init__(self, dispatcher: ToolDispatcher, *, server_name: str = "knowu", server_version: str = "0.0.0") -> None:
        self._dispatcher = dispatcher
        self._server_name = server_name
        self._server_version = server_version

    @property
    def dispatcher(self) -> ToolDispatcher:
        return self._dispatcher

    def initialize_result(self, params: Mapping[str, Any] | None = None) -> dict[str, Any]:
        requested = None
        if isinstance(params, Mapping):
            requested = params.get("protocolVersion")
        protocol_version = requested if isinstance(requested, str) and requested else _DEFAULT_PROTOCOL_VERSION
        return {
            "protocolVersion": protocol_version,
            "capabilities": {"tools": {"listChanged": False}},
            "serverInfo": {"name": self._server_name, "version": self._server_version},
            "instructions": self._dispatcher.instructions(),
        }

    def handle(
        self,
        message: Any,
        *,
        session_id: str,
        caller: CallerContext | None = None,
    ) -> dict[str, Any] | None:
        """Handle one JSON-RPC message; notifications (no id) return None."""

        if not isinstance(message, Mapping):
            return _rpc_error(None, JsonRpcErrors.INVALID_REQUEST.value, "JSON-RPC 消息必须是对象")
        has_id = "id" in message
        message_id = message.get("id")
        method = message.get("method")
        if not isinstance(method, str) or not method:
            if not has_id:
                return None
            return _rpc_error(message_id, JsonRpcErrors.INVALID_REQUEST.value, "缺少 method")
        if not has_id:
            # notifications/initialized, notifications/cancelled, ... need no reply
            return None
        params = message.get("params")
        if params is None:
            params = {}
        if not isinstance(params, Mapping):
            return _rpc_error(message_id, JsonRpcErrors.INVALID_PARAMS.value, "params 必须是对象")
        try:
            if method == "initialize":
                return _rpc_result(message_id, self.initialize_result(params))
            if method == "ping":
                return _rpc_result(message_id, {})
            if method == "tools/list":
                return _rpc_result(message_id, {"tools": self._dispatcher.list_tools()})
            if method == "tools/call":
                tool_name = params.get("name")
                if not isinstance(tool_name, str) or not tool_name:
                    return _rpc_error(message_id, JsonRpcErrors.INVALID_PARAMS.value, "tools/call 缺少工具 name")
                arguments = params.get("arguments")
                if arguments is not None and not isinstance(arguments, Mapping):
                    return _rpc_error(message_id, JsonRpcErrors.INVALID_PARAMS.value, "tools/call arguments 必须是对象")
                result = self._dispatcher.call(
                    tool_name, arguments, session_id=session_id, caller=caller
                )
                return _rpc_result(message_id, result)
            return _rpc_error(message_id, JsonRpcErrors.METHOD_NOT_FOUND.value, f"不支持的 MCP 方法：{method}")
        except Exception as exc:  # noqa: BLE001 - never leak stack traces over the protocol
            return _rpc_error(message_id, JsonRpcErrors.INTERNAL.value, f"内部协议错误：{type(exc).__name__}")


def parse_error_response() -> dict[str, Any]:
    return _rpc_error(None, JsonRpcErrors.PARSE.value, "JSON 解析失败")
