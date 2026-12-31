"""Internal HTTP application: route table, auth middleware, error mapping (H-01/H-02/H-05)."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Callable, Mapping, Sequence

from m4_channels_hosts.loopback import is_loopback_host
from m4_channels_hosts.mcp import ToolError
from m4_channels_hosts.runtime import (
    HTTP_FORBIDDEN,
    HTTP_INTERNAL_ERROR,
    HTTP_METHOD_NOT_ALLOWED,
    HTTP_NOT_FOUND,
    HTTP_UNAUTHORIZED,
    HttpRequest,
    HttpResponse,
    RuntimeChannelError,
)

from .auth import InternalTokenStore
from .errors import HttpError, error_response, tool_error_response

_AUTH_PUBLIC = "public"
_AUTH_INTERNAL = "internal"
_HEADER_INTERNAL = "x-knowu-internal"


@dataclass(frozen=True)
class Route:
    method: str
    path: str
    auth: str
    tier: str
    handler: Callable[[HttpRequest], Any]


class HttpApplication:
    """Loopback-only HTTP dispatcher shared by the engine server and in-process tests."""

    def __init__(self, routes: Sequence[Route], *, token_store: InternalTokenStore) -> None:
        self._routes = list(routes)
        self._token_store = token_store
        self._by_path: dict[str, list[Route]] = {}
        for route in self._routes:
            self._by_path.setdefault(route.path, []).append(route)

    @property
    def token_store(self) -> InternalTokenStore:
        return self._token_store

    def prepare(self) -> None:
        """Ensure the external internal token exists before any internal client reads it."""

        self._token_store.ensure_token()

    def route_table(self) -> list[dict[str, str]]:
        return [
            {"method": route.method, "path": route.path, "auth": route.auth, "tier": route.tier}
            for route in self._routes
        ]

    def handle(self, request: HttpRequest) -> HttpResponse:
        try:
            candidates = self._by_path.get(request.path)
            if not candidates:
                return error_response(HTTP_NOT_FOUND, "route_not_found", "内部路由不存在")
            route = next((item for item in candidates if item.method == request.method), None)
            if route is None:
                return error_response(
                    HTTP_METHOD_NOT_ALLOWED,
                    "method_not_allowed",
                    f"路由 {request.path} 不支持 {request.method} 方法",
                )
            if route.auth == _AUTH_INTERNAL:
                denied = self._check_internal_auth(request)
                if denied is not None:
                    return denied
            outcome = route.handler(request)
            if isinstance(outcome, HttpResponse):
                return outcome
            if outcome is None:
                return HttpResponse(status=202, body=b"")
            return HttpResponse.json(200, outcome)
        except HttpError as exc:
            return exc.to_response()
        except ToolError as exc:
            return tool_error_response(exc)
        except RuntimeChannelError as exc:
            return error_response(HTTP_INTERNAL_ERROR, exc.code, exc.message, exc.details)
        except Exception:  # noqa: BLE001 - structured 500 only; never leak stacks/paths/tokens
            return error_response(
                HTTP_INTERNAL_ERROR,
                "internal_error",
                "本机内部接口处理请求时发生内部错误；请查看引擎日志后重试",
            )

    def _check_internal_auth(self, request: HttpRequest) -> HttpResponse | None:
        provided = request.header(_HEADER_INTERNAL)
        if not provided:
            return error_response(
                HTTP_UNAUTHORIZED,
                "internal_auth_missing",
                "缺少内部标识请求头 x-knowu-internal；该接口仅供本机内部组件复用，不是公共 API",
            )
        if not self._token_store.matches(provided):
            return error_response(
                HTTP_UNAUTHORIZED,
                "internal_auth_invalid",
                "内部标识无效；请从本机外置内部 token 文件读取，不得经 URL query 传递",
            )
        if not is_loopback_host(request.client_host):
            return error_response(
                HTTP_FORBIDDEN,
                "non_loopback_peer",
                "内部接口只接受本机回环来源",
            )
        return None
