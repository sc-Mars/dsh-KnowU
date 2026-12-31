"""Cross-process per-target file lock used to prevent duplicate concurrent downloads."""

from __future__ import annotations

import os
import time
from datetime import timedelta
from pathlib import Path
from typing import Any

from .errors import DownloadError
from .policy import ms_to_seconds


def _sleep_ms(value_ms: int) -> None:
    time.sleep(timedelta(milliseconds=value_ms).total_seconds())


class FileLock:
    """Exclusive advisory lock on a lock file, bounded wait, never blocks forever.

    Uses ``msvcrt.locking`` on Windows and ``fcntl.flock`` on POSIX. The lock file
    is left in place on release so waiters keep locking the same inode.
    """

    def __init__(self, path: str | Path, timeout_ms: int, poll_ms: int) -> None:
        if not isinstance(timeout_ms, int) or timeout_ms < 0:
            raise DownloadError("DOWNLOAD_POLICY_INVALID", "lock timeout_ms 必须是非负整数", details={"timeout_ms": timeout_ms})
        if not isinstance(poll_ms, int) or poll_ms <= 0:
            raise DownloadError("DOWNLOAD_POLICY_INVALID", "lock poll_ms 必须是正整数", details={"poll_ms": poll_ms})
        self.path = Path(path)
        self.timeout_ms = timeout_ms
        self.poll_ms = poll_ms
        self._fd: int | None = None

    def __enter__(self) -> "FileLock":
        self.acquire()
        return self

    def __exit__(self, exc_type: Any, exc: Any, traceback: Any) -> None:
        self.release()

    def acquire(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        deadline = time.monotonic() + ms_to_seconds(self.timeout_ms)
        while True:
            if self._try_lock():
                return
            now = time.monotonic()
            if now >= deadline:
                raise DownloadError(
                    "ARTIFACT_LOCK_BUSY",
                    f"目标文件锁在等待上限内仍被占用：{self.path.name}",
                    details={"lock": str(self.path), "timeout_ms": self.timeout_ms},
                    retryable=True,
                )
            remaining_ms = int(
                timedelta(seconds=max(deadline - now, 0)) / timedelta(milliseconds=1)
            )
            _sleep_ms(min(self.poll_ms, max(remaining_ms, 1)))

    def release(self) -> None:
        fd = self._fd
        self._fd = None
        if fd is None:
            return
        try:
            if os.name == "nt":
                import msvcrt

                os.lseek(fd, 0, os.SEEK_SET)
                msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
            else:
                import fcntl

                fcntl.flock(fd, fcntl.LOCK_UN)
        except OSError:
            pass
        finally:
            try:
                os.close(fd)
            except OSError:
                pass

    def _try_lock(self) -> bool:
        try:
            fd = os.open(self.path, os.O_RDWR | os.O_CREAT, 0o600)
        except OSError:
            return False
        try:
            if os.name == "nt":
                import msvcrt

                if os.fstat(fd).st_size == 0:
                    os.write(fd, b"0")
                os.lseek(fd, 0, os.SEEK_SET)
                msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            try:
                os.close(fd)
            except OSError:
                pass
            return False
        self._fd = fd
        return True
