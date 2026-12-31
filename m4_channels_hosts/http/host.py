"""Wiring helper: build the guarded HTTP application and the loopback RuntimeServer."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from m4_channels_hosts.loopback import LoopbackEndpoint
from m4_channels_hosts.mcp import ToolDispatcher
from m4_channels_hosts.runtime import RuntimeServer, RuntimeStatus

from .auth import InternalTokenStore
from .router import HttpApplication
from .routes import build_routes


def build_http_application(
    *,
    dispatcher: ToolDispatcher,
    status: RuntimeStatus,
    token_store: InternalTokenStore,
    model_controls: Any | None = None,
) -> HttpApplication:
    return HttpApplication(
        build_routes(
            dispatcher=dispatcher,
            status=status,
            model_controls=model_controls,
            token_store=token_store,
        ),
        token_store=token_store,
    )


def create_runtime_server(
    *,
    endpoint: LoopbackEndpoint,
    port_file: str | Path,
    dispatcher: ToolDispatcher,
    status: RuntimeStatus,
    token_store: InternalTokenStore,
    model_controls: Any | None = None,
) -> RuntimeServer:
    application = build_http_application(
        dispatcher=dispatcher,
        status=status,
        token_store=token_store,
        model_controls=model_controls,
    )
    application.prepare()
    return RuntimeServer(
        endpoint=endpoint,
        port_file=port_file,
        handler=application.handle,
        status=status,
    )
