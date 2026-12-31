"""Disk-space precheck executed before any download/extraction starts."""

from __future__ import annotations

import shutil
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

from .errors import DownloadError


@dataclass(frozen=True)
class DiskSpaceReport:
    anchor: str
    free_bytes: int
    required_bytes: int
    reserve_bytes: int


def _nearest_existing(path: Path) -> Path:
    current = path
    while not current.exists():
        parent = current.parent
        if parent == current:
            break
        current = parent
    return current


def precheck_disk_space(
    anchor: str | Path,
    required_bytes: int,
    reserve_bytes: int,
    *,
    usage_fn: Callable[[Any], Any] = shutil.disk_usage,
) -> DiskSpaceReport:
    """Fail closed (``DISK_SPACE_INSUFFICIENT``) before a download touches the network."""

    if not isinstance(required_bytes, int) or isinstance(required_bytes, bool) or required_bytes < 0:
        raise DownloadError("DOWNLOAD_POLICY_INVALID", "required_bytes 必须是非负整数", details={"required_bytes": required_bytes})
    if not isinstance(reserve_bytes, int) or isinstance(reserve_bytes, bool) or reserve_bytes < 0:
        raise DownloadError("DOWNLOAD_POLICY_INVALID", "reserve_bytes 必须是非负整数", details={"reserve_bytes": reserve_bytes})
    probe = _nearest_existing(Path(anchor))
    try:
        usage = usage_fn(probe)
    except OSError as exc:
        raise DownloadError(
            "DISK_SPACE_PROBE_FAILED",
            f"无法读取目标磁盘可用空间：{probe.name}",
            details={"anchor": str(probe), "error": type(exc).__name__},
        ) from exc
    free_bytes = int(usage.free)
    needed = required_bytes + reserve_bytes
    if free_bytes < needed:
        raise DownloadError(
            "DISK_SPACE_INSUFFICIENT",
            f"磁盘可用空间不足：需要 {needed} 字节（含预留 {reserve_bytes}），可用 {free_bytes} 字节",
            details={
                "anchor": str(probe),
                "required_bytes": required_bytes,
                "reserve_bytes": reserve_bytes,
                "needed_bytes": needed,
                "free_bytes": free_bytes,
            },
        )
    return DiskSpaceReport(
        anchor=str(probe),
        free_bytes=free_bytes,
        required_bytes=required_bytes,
        reserve_bytes=reserve_bytes,
    )
