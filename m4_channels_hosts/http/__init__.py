"""Internal HTTP boundary for the local engine: /health, /mcp and token-guarded /internal/*.

component_id: m4_channels_hosts.http
change_reason: 管理本机内部 HTTP 路由边界、外置内部 token 鉴权、回环校验与统一错误信封。
"""

from m4_channels_hosts.runtime import HttpRequest, HttpResponse

from .auth import InternalTokenStore
from .errors import HttpError, error_response, status_for_tool_error, tool_error_response
from .host import build_http_application, create_runtime_server
from .router import HttpApplication, Route
from .routes import CT2_ROUTE_DESCRIPTORS, build_routes

__all__ = [
    "CT2_ROUTE_DESCRIPTORS",
    "HttpApplication",
    "HttpError",
    "HttpRequest",
    "HttpResponse",
    "InternalTokenStore",
    "Route",
    "build_http_application",
    "build_routes",
    "create_runtime_server",
    "error_response",
    "status_for_tool_error",
    "tool_error_response",
]
