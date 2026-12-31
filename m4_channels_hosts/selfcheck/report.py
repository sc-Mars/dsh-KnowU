"""selfcheck.json atomic writer: lock file + same-dir temp -> fsync -> os.replace."""

from __future__ import annotations

import json
import os
import time
import uuid
from datetime import timedelta
from enum import Enum
from pathlib import Path
from typing import Any, Mapping

from m4_channels_hosts.runtime import RuntimeChannelError

_SELFCHECK_LABEL = "<selfcheck_file>"


class _WriteLockPolicy(Enum):
    """Writer serialization constants (protocol/IO mechanics, not business parameters)."""

    TIMEOUT_MS = 10000
    RETRY_INTERVAL_MS = 20
    STALE_SECONDS = 60
    LOCK_MODE = 0o600


class _FileLock:
    """Cross-process/thread write lock using an O_CREAT|O_EXCL lock file with bounded wait."""

    def __init__(self, path: Path) -> None:
        self._path = path
        self._held = False

    def acquire(self, timeout_ms: int | None) -> None:
        effective_ms = timeout_ms if timeout_ms is not None else int(_WriteLockPolicy.TIMEOUT_MS.value)
        deadline = time.monotonic() + timedelta(milliseconds=effective_ms).total_seconds()
        retry_interval = timedelta(milliseconds=int(_WriteLockPolicy.RETRY_INTERVAL_MS.value)).total_seconds()
        while True:
            try:
                descriptor = os.open(
                    self._path,
                    os.O_CREAT | os.O_EXCL | os.O_WRONLY,
                    int(_WriteLockPolicy.LOCK_MODE.value),
                )
                os.close(descriptor)
                self._held = True
                return
            except FileExistsError:
                try:
                    age_seconds = time.time() - self._path.stat().st_mtime
                    if age_seconds > float(_WriteLockPolicy.STALE_SECONDS.value):
                        self._path.unlink(missing_ok=True)
                        continue
                except OSError:
                    pass
                if time.monotonic() >= deadline:
                    raise RuntimeChannelError(
                        "selfcheck_write_failed",
                        f"无法在限定时间内获取自检结果写入锁 {_SELFCHECK_LABEL}；请稍后重试",
                        details={"selfcheck_file": _SELFCHECK_LABEL, "reason": "lock_timeout"},
                    ) from None
                time.sleep(retry_interval)

    def release(self) -> None:
        if not self._held:
            return
        self._held = False
        try:
            self._path.unlink(missing_ok=True)
        except OSError:
            pass


def write_selfcheck_report(
    report: Mapping[str, Any],
    path: str | Path,
    *,
    lock_timeout_ms: int | None = None,
) -> None:
    """Serialize writers, then atomically replace selfcheck.json (never leaves partial JSON)."""

    target = Path(path)
    lock = _FileLock(target.parent / f".{target.name}.lock")
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        lock.acquire(lock_timeout_ms)
        temp = target.parent / f".{target.name}.{uuid.uuid4().hex}.tmp"
        payload = json.dumps(dict(report), ensure_ascii=False, indent=2, sort_keys=False) + "\n"
        try:
            with open(temp, "w", encoding="utf-8", newline="\n") as handle:
                handle.write(payload)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temp, target)
        except BaseException:
            try:
                temp.unlink(missing_ok=True)
            except OSError:
                pass
            raise
    except OSError as exc:
        raise RuntimeChannelError(
            "selfcheck_write_failed",
            f"无法写入自检结果 {_SELFCHECK_LABEL}；请检查数据目录是否存在且可写",
            details={"selfcheck_file": _SELFCHECK_LABEL, "reason": type(exc).__name__},
        ) from exc
    finally:
        lock.release()
