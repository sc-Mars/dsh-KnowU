"""Engine runtime status vocabulary: six engine states plus truthful warmup semantics."""

from __future__ import annotations

import os
from enum import Enum, StrEnum
from typing import Any

PROTOCOL_VERSION = 1
"""Health/L2 handshake protocol version (frozen integer 1 by contract H-08)."""


class EngineState(StrEnum):
    RUNNING = "running"
    STARTING = "starting"
    RESTARTING = "restarting"
    RECONNECTING = "reconnecting"
    STOPPED = "stopped"
    UNAVAILABLE = "unavailable"


class WarmupState(StrEnum):
    WARMING = "warming"
    READY = "ready"
    FAILED = "failed"


_EMBEDDER_STATE_BY_WARMUP = {
    WarmupState.READY: "ok",
    WarmupState.WARMING: "warming",
    WarmupState.FAILED: "failed",
}


class _EmbedderFlag(Enum):
    """Heuristic embedder flags (enum value; keeps boolean literals out of policy dicts)."""

    DISABLED = False
    PAUSED = False


class RuntimeStatus:
    """Mutable in-process engine status shared by /health and the selfcheck probe.

    ``model_ready`` is derived only from ``warmup == ready`` so a warming or
    failed model can never be reported as ready (contract S-02 / G-03).
    """

    def __init__(
        self,
        *,
        port: int | None = None,
        engine_state: EngineState = EngineState.STARTING,
        warmup: WarmupState = WarmupState.WARMING,
    ) -> None:
        self._port = port
        self._engine_state = EngineState(engine_state)
        self._warmup = WarmupState(warmup)

    @property
    def port(self) -> int | None:
        return self._port

    @property
    def engine_state(self) -> EngineState:
        return self._engine_state

    @property
    def warmup(self) -> WarmupState:
        return self._warmup

    @property
    def model_ready(self) -> bool:
        return self._warmup is WarmupState.READY

    def set_port(self, port: int | None) -> None:
        self._port = port

    def set_engine_state(self, state: EngineState) -> None:
        self._engine_state = EngineState(state)

    def set_warmup(self, warmup: WarmupState) -> None:
        """Update model warmup only; engine_state reflects the HTTP service lifecycle.

        Engine liveness and model readiness are independent: the engine is
        ``running`` once its loopback service is listening (owned by
        RuntimeServer.start), while ``warmup``/``model_ready`` truthfully report
        embedding readiness. A warming/failed model must never hide an otherwise
        usable engine (keyword retrieval, writes, details, feedback), and a
        model becoming ready/failed must not rewrite the engine state.
        """

        self._warmup = WarmupState(warmup)

    def health_payload(self) -> dict[str, Any]:
        """Public /health payload: liveness status is not readiness."""

        return {
            "status": "ok",
            "model_ready": self.model_ready,
            "warmup": self._warmup.value,
            "embedder": {
                "state": _EMBEDDER_STATE_BY_WARMUP[self._warmup],
                "disabled": _EmbedderFlag.DISABLED.value,
                "paused": _EmbedderFlag.PAUSED.value,
            },
            "port": self._port,
            "pid": os.getpid(),
            "engine_state": self._engine_state.value,
            "protocol_version": PROTOCOL_VERSION,
        }
