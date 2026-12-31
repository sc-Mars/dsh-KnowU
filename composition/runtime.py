"""Additive runtime wiring: MCP dispatcher + internal HTTP server over the composed app."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Iterable

from m4_channels_hosts.http import InternalTokenStore, create_runtime_server
from m4_channels_hosts.mcp import (
    DangerousToolGate,
    ExposureRegistry,
    FeedbackLedger,
    FeedbackService,
    MemoryEnginePort,
    ToolCatalog,
    ToolDispatcher,
    default_ledger_path,
)
from m4_channels_hosts.runtime import (
    RuntimeServer,
    RuntimeStatus,
    WarmupState,
    expand_data_root_path,
)
from m5_platform.model import ModelControls

from .app import App
from .engine import CompositionEngineFacade, ModelManagerEmbeddingPort


@dataclass(frozen=True)
class RuntimeBundle:
    """Wired runtime surface; the caller owns start()/stop() and injects the engine facade."""

    dispatcher: ToolDispatcher
    status: RuntimeStatus
    token_store: InternalTokenStore
    server: RuntimeServer
    ledger_path: Path
    on_start: Callable[[], None] | None = None
    on_stop: Callable[[], None] | None = None

    def start(self) -> int:
        port = self.server.start()
        hook = self.on_start
        if hook is not None:
            try:
                hook()
            except Exception:  # noqa: BLE001 - startup must never fail because warmup failed
                pass
        return port

    def stop(self) -> None:
        hook = self.on_stop
        if hook is not None:
            try:
                hook()
            except Exception:  # noqa: BLE001 - shutdown hooks must not block stopping
                pass
        self.server.stop()


def build_runtime(
    app: App,
    facade: MemoryEnginePort,
    *,
    authorized_sessions: Iterable[str] = (),
    status: RuntimeStatus | None = None,
    on_start: Callable[[], None] | None = None,
    on_stop: Callable[[], None] | None = None,
    model_controls: Any | None = None,
) -> RuntimeBundle:
    """Wire the MCP tool dispatcher and loopback HTTP server from app config + M2 parameters.

    This is pure wiring: every memory read/write still goes through the injected
    engine facade, and the server publishes engine_port only after listen succeeds.
    """

    params = app.parameters
    data_root = app.config.data_root
    catalog = ToolCatalog.load(params)
    exposures = ExposureRegistry(params)
    ledger_path = default_ledger_path(data_root)
    feedback = FeedbackService(
        params=params,
        facade=facade,
        exposures=exposures,
        ledger=FeedbackLedger(ledger_path),
    )
    dispatcher = ToolDispatcher(
        catalog=catalog,
        facade=facade,
        feedback=feedback,
        exposures=exposures,
        gate=DangerousToolGate(authorized_sessions),
    )
    runtime_status = status if status is not None else RuntimeStatus()
    token_file = expand_data_root_path(params.get_str("paths.internal_token_file"), data_root)
    port_file = expand_data_root_path(params.get_str("paths.port_file"), data_root)
    token_store = InternalTokenStore(token_file)
    server = create_runtime_server(
        endpoint=app.endpoint,
        port_file=port_file,
        dispatcher=dispatcher,
        status=runtime_status,
        token_store=token_store,
        model_controls=model_controls,
    )
    return RuntimeBundle(
        dispatcher=dispatcher,
        status=runtime_status,
        token_store=token_store,
        server=server,
        ledger_path=ledger_path,
        on_start=on_start,
        on_stop=on_stop,
    )


def bind_model_status(model_manager: Any, status: RuntimeStatus) -> None:
    """Bridge ModelManager warmup state onto the /health RuntimeStatus."""

    def apply(model_status: Any) -> None:
        warmup = getattr(model_status, "warmup", None)
        try:
            mapped = WarmupState(str(warmup))
        except ValueError:
            mapped = WarmupState.FAILED
        status.set_warmup(mapped)

    add_listener = getattr(model_manager, "add_status_listener", None)
    if callable(add_listener):
        add_listener(apply)
    apply(model_manager.status())


def _warmup_hook(model_manager: Any) -> Callable[[], None]:
    def start() -> None:
        try:
            model_manager.ensure_ready_async()
        except Exception:  # noqa: BLE001 - background warmup never escapes
            pass

    return start


def build_engine_runtime(
    app: App,
    *,
    bank_id: str = "main",
    embedder: Any | None = None,
    host_reader: Any | None = None,
    authorized_sessions: Iterable[str] = (),
    model_manager: Any | None = None,
    auto_warmup: bool = True,
) -> tuple[RuntimeBundle, CompositionEngineFacade]:
    """Turnkey wiring: real retrieval/write facade + MCP dispatcher + loopback HTTP server.

    When a ``ModelManager`` built by ``build_model_manager`` is provided, the
    engine wraps it in ``ModelManagerEmbeddingPort`` (with the manager's real
    inference runtime), bridges its warming/ready/failed status to ``/health``
    and starts background warmup once ``RuntimeBundle.start()`` is called.
    """

    status = RuntimeStatus()
    model_controls = None
    if model_manager is not None:
        bind_model_status(model_manager, status)
        # Real engine-startup caller of the first-run network-exception notice:
        # marks it shown once in NoticeStore and keeps the text for the first
        # memory_status presentation.
        model_controls = ModelControls(model_manager)
        if embedder is None:
            embedder = ModelManagerEmbeddingPort(
                model_manager,
                inference=getattr(model_manager, "runtime", None),
            )
    facade = CompositionEngineFacade(
        app,
        bank_id=bank_id,
        embedder=embedder,
        host_reader=host_reader,
        model_controls=model_controls,
    )
    on_start = None
    if model_manager is not None and auto_warmup:
        on_start = _warmup_hook(model_manager)
    bundle = build_runtime(
        app,
        facade,
        authorized_sessions=authorized_sessions,
        status=status,
        on_start=on_start,
        on_stop=facade.on_exit,
        model_controls=model_controls,
    )
    return bundle, facade


__all__ = ["RuntimeBundle", "bind_model_status", "build_engine_runtime", "build_runtime"]
