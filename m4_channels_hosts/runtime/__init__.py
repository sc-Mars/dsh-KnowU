"""Loopback runtime plumbing: path expansion, port discovery, HTTP transport and server.

component_id: m4_channels_hosts.runtime
change_reason: 管理引擎端口选择与发布、engine_port 单源解析、回环 HTTP 传输与漂移重连。
"""

from .errors import RuntimeChannelError
from .http_types import HttpRequest, HttpResponse
from .paths import expand_data_root_path
from .portfile import read_port_file, remove_port_file_if_owned, write_port_file_atomic
from .protocols import ParameterReader
from .resolver import PortResolver, resolve_base_url, resolve_engine_port, resolve_mcp_url
from .server import RuntimeServer
from .status import PROTOCOL_VERSION, EngineState, RuntimeStatus, WarmupState
from .transport import (
    HTTP_BAD_REQUEST,
    HTTP_CONFLICT,
    HTTP_FORBIDDEN,
    HTTP_INTERNAL_ERROR,
    HTTP_METHOD_NOT_ALLOWED,
    HTTP_NOT_FOUND,
    HTTP_OK,
    HTTP_PAYLOAD_TOO_LARGE,
    HTTP_SERVICE_UNAVAILABLE,
    HTTP_TOO_MANY_REQUESTS,
    HTTP_UNAUTHORIZED,
    LoopbackClientError,
    LoopbackHttpClient,
    TransportError,
    TransportResponse,
    http_json_request,
)

__all__ = [
    "EngineState",
    "HTTP_BAD_REQUEST",
    "HTTP_CONFLICT",
    "HTTP_FORBIDDEN",
    "HTTP_INTERNAL_ERROR",
    "HTTP_METHOD_NOT_ALLOWED",
    "HTTP_NOT_FOUND",
    "HTTP_OK",
    "HTTP_PAYLOAD_TOO_LARGE",
    "HTTP_SERVICE_UNAVAILABLE",
    "HTTP_TOO_MANY_REQUESTS",
    "HTTP_UNAUTHORIZED",
    "HttpRequest",
    "HttpResponse",
    "LoopbackClientError",
    "LoopbackHttpClient",
    "PROTOCOL_VERSION",
    "ParameterReader",
    "PortResolver",
    "RuntimeChannelError",
    "RuntimeServer",
    "RuntimeStatus",
    "TransportError",
    "TransportResponse",
    "WarmupState",
    "expand_data_root_path",
    "http_json_request",
    "read_port_file",
    "remove_port_file_if_owned",
    "resolve_base_url",
    "resolve_engine_port",
    "resolve_mcp_url",
    "write_port_file_atomic",
]
