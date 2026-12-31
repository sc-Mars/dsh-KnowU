"""Loopback binding guard and port-file parsing (R-01)."""

from __future__ import annotations

import ipaddress
import re
from typing import Any

from common.diagnostics import KnowUError

_PORT_MIN = 1
_PORT_MAX = 65535
_PORT_FILE_PATTERN = re.compile(r"^(0|[1-9][0-9]{0,4})(\r?\n)?$")


class EndpointError(KnowUError):
    """Structured endpoint/port-file error."""

    def __init__(self, code: str, message: str, *, details: dict[str, Any] | None = None) -> None:
        super().__init__(code, message, details=details)


def is_loopback_host(host: str) -> bool:
    """True only for an explicit loopback IP literal (never for a hostname)."""

    if not isinstance(host, str):
        return False
    try:
        return ipaddress.ip_address(host.strip()).is_loopback and host == host.strip()
    except ValueError:
        return False


class LoopbackEndpoint:
    """Validated bind host and candidate port range for the local engine."""

    def __init__(self, host: str, port_start: int, port_end: int) -> None:
        if not is_loopback_host(host):
            raise EndpointError(
                "ENDPOINT_INVALID_HOST",
                f"引擎只允许绑定本机回环 IP 字面量，收到：{host!r}",
                details={"host": host, "expected": "127.0.0.1 or ::1"},
            )
        for name, port in (("port_start", port_start), ("port_end", port_end)):
            if not isinstance(port, int) or isinstance(port, bool) or not _PORT_MIN <= port <= _PORT_MAX:
                raise EndpointError(
                    "ENDPOINT_INVALID_PORT",
                    f"{name} 必须是 {_PORT_MIN}..{_PORT_MAX} 的整数，收到：{port!r}",
                    details={"field": name, "value": port, "expected": f"{_PORT_MIN}..{_PORT_MAX}"},
                )
        if port_start > port_end:
            raise EndpointError(
                "ENDPOINT_INVALID_PORT_RANGE",
                f"port_start ({port_start}) 不得大于 port_end ({port_end})",
                details={"port_start": port_start, "port_end": port_end},
            )
        self._host = host
        self._port_start = port_start
        self._port_end = port_end

    @property
    def host(self) -> str:
        return self._host

    @property
    def port_start(self) -> int:
        return self._port_start

    @property
    def port_end(self) -> int:
        return self._port_end

    def candidate_ports(self) -> tuple[int, ...]:
        return tuple(range(self._port_start, self._port_end + 1))

    def base_url(self, port: int) -> str:
        if not isinstance(port, int) or isinstance(port, bool) or not self._port_start <= port <= self._port_end:
            raise EndpointError(
                "ENDPOINT_PORT_OUT_OF_RANGE",
                f"端口 {port!r} 不在候选范围 {self._port_start}..{self._port_end} 内",
                details={"port": port, "port_start": self._port_start, "port_end": self._port_end},
            )
        host = f"[{self._host}]" if ":" in self._host else self._host
        return f"http://{host}:{port}"


def parse_port_file(text: str) -> int:
    """Parse engine_port: ASCII decimal port with at most one trailing newline."""

    if not isinstance(text, str):
        raise EndpointError("PORT_FILE_INVALID", "端口文件内容必须是文本", details={"actual": type(text).__name__})
    match = _PORT_FILE_PATTERN.fullmatch(text)
    if not match:
        raise EndpointError(
            "PORT_FILE_INVALID",
            "端口文件必须只含 ASCII 十进制端口数字与一个可选结尾换行",
            details={"actual": text},
        )
    port = int(match.group(1))
    if not _PORT_MIN <= port <= _PORT_MAX:
        raise EndpointError(
            "PORT_FILE_INVALID",
            f"端口必须在 {_PORT_MIN}..{_PORT_MAX} 内",
            details={"actual": port},
        )
    return port


def format_port_file(port: int) -> str:
    """Format a validated port for engine_port (single trailing newline)."""

    if not isinstance(port, int) or isinstance(port, bool) or not _PORT_MIN <= port <= _PORT_MAX:
        raise EndpointError(
            "PORT_FILE_INVALID",
            f"端口必须在 {_PORT_MIN}..{_PORT_MAX} 内",
            details={"actual": port},
        )
    return f"{port}\n"
