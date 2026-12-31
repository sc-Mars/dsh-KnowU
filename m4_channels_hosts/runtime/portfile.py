"""Atomic engine_port publication plus strict uncached reads."""

from __future__ import annotations

import os
import uuid
from pathlib import Path

from common.diagnostics import KnowUError
from m4_channels_hosts.loopback import EndpointError, format_port_file, parse_port_file

from .errors import RuntimeChannelError

_PORT_FILE_LABEL = "<port_file>"


def read_port_file(port_file: str | Path) -> int:
    """Read and validate engine_port with no cache; failures are structured."""

    path = Path(port_file)
    try:
        text = path.read_text(encoding="ascii")
    except FileNotFoundError as exc:
        raise RuntimeChannelError(
            "port_file_missing",
            f"端口文件 {_PORT_FILE_LABEL} 不存在；引擎可能尚未启动",
            details={"port_file": _PORT_FILE_LABEL},
        ) from exc
    except (OSError, UnicodeDecodeError) as exc:
        raise RuntimeChannelError(
            "port_file_invalid",
            f"端口文件 {_PORT_FILE_LABEL} 无法读取或不是 ASCII 端口数字",
            details={"port_file": _PORT_FILE_LABEL},
        ) from exc
    try:
        return parse_port_file(text)
    except EndpointError as exc:
        raise RuntimeChannelError(
            "port_file_invalid",
            "端口文件内容必须只含 1..65535 的 ASCII 十进制端口数字与一个可选结尾换行",
            details={"port_file": _PORT_FILE_LABEL, "reason": exc.code},
        ) from exc


def write_port_file_atomic(port_file: str | Path, port: int) -> None:
    """Write port to a same-directory temp file, fsync it, then atomically replace."""

    path = Path(port_file)
    content = format_port_file(port)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        temp = path.parent / f".{path.name}.{uuid.uuid4().hex}.tmp"
        try:
            with open(temp, "w", encoding="ascii", newline="") as handle:
                handle.write(content)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temp, path)
        except BaseException:
            try:
                temp.unlink(missing_ok=True)
            except OSError:
                pass
            raise
        _fsync_directory_best_effort(path.parent)
    except OSError as exc:
        raise RuntimeChannelError(
            "port_file_write_failed",
            f"无法原子写入端口文件 {_PORT_FILE_LABEL}",
            details={"port_file": _PORT_FILE_LABEL, "reason": type(exc).__name__},
        ) from exc


def remove_port_file_if_owned(port_file: str | Path, port: int) -> None:
    """Best-effort cleanup that only removes the file when it still names this port."""

    path = Path(port_file)
    try:
        if parse_port_file(path.read_text(encoding="ascii")) == port:
            path.unlink(missing_ok=True)
    except (OSError, UnicodeDecodeError, EndpointError, KnowUError):
        return


def _fsync_directory_best_effort(directory: Path) -> None:
    flags = getattr(os, "O_RDONLY", 0)
    try:
        descriptor = os.open(directory, flags)
    except OSError:
        return
    try:
        os.fsync(descriptor)
    except OSError:
        pass
    finally:
        os.close(descriptor)
