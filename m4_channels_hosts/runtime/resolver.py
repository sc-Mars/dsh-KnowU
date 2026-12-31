"""Single-source engine port / base URL resolution."""

from __future__ import annotations

import time
from pathlib import Path
from typing import Callable

from datetime import timedelta

from .portfile import read_port_file

LOOPBACK_HOST = "127.0.0.1"
_MCP_PATH = "/mcp"


def resolve_engine_port(port_file: str | Path) -> int:
    """Uncached read of engine_port; invalid content raises port_file_invalid."""

    return read_port_file(port_file)


def resolve_base_url(port_file: str | Path) -> str:
    """Build the loopback base URL purely from the current port file."""

    return f"http://{LOOPBACK_HOST}:{resolve_engine_port(port_file)}"


def resolve_mcp_url(port_file: str | Path) -> str:
    """Build the MCP transport URL purely from the current port file."""

    return resolve_base_url(port_file) + _MCP_PATH


class PortResolver:
    """Short-TTL cached resolver whose cache can be invalidated immediately on failure."""

    def __init__(
        self,
        port_file: str | Path,
        cache_ttl_ms: int,
        *,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._port_file = Path(port_file)
        self._cache_ttl_s = max(0.0, timedelta(milliseconds=cache_ttl_ms).total_seconds())
        self._clock = clock
        self._cached_port: int | None = None
        self._cached_at = 0.0

    @property
    def port_file(self) -> Path:
        return self._port_file

    def resolve_port(self) -> int:
        if self._cached_port is not None and (self._clock() - self._cached_at) < self._cache_ttl_s:
            return self._cached_port
        port = read_port_file(self._port_file)
        self._cached_port = port
        self._cached_at = self._clock()
        return port

    def resolve_base_url(self) -> str:
        return f"http://{LOOPBACK_HOST}:{self.resolve_port()}"

    def resolve_mcp_url(self) -> str:
        return self.resolve_base_url() + _MCP_PATH

    def invalidate(self) -> None:
        self._cached_port = None
        self._cached_at = 0.0
