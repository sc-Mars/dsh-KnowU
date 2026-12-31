"""Single-writer FIFO queue hosting one dedicated worker thread per memory bank."""

from __future__ import annotations

import queue
import threading
from concurrent.futures import Future
from typing import Any, Callable

from .errors import StorageError

_SENTINEL = object()


class WriteCoordinator:
    """Bounded queue + single worker; callers block on their own future for the result."""

    def __init__(
        self,
        worker_fn: Callable[[Any], Any],
        *,
        max_queue: int,
        on_close: Callable[[], None] | None = None,
        thread_name: str = "knowu-writer",
    ) -> None:
        if isinstance(max_queue, bool) or not isinstance(max_queue, int) or max_queue < 1:
            raise ValueError("max_queue must be a positive integer")
        self._worker_fn = worker_fn
        self._on_close = on_close
        self._queue: queue.Queue[Any] = queue.Queue(maxsize=max_queue)
        self._closed = False
        self._lock = threading.Lock()
        self._thread = threading.Thread(target=self._loop, name=thread_name, daemon=True)
        self._thread.start()

    @property
    def queue(self) -> queue.Queue[Any]:
        return self._queue

    def enqueue(self, job: Any) -> None:
        with self._lock:
            if self._closed:
                raise StorageError("E_ENGINE_CLOSED", "memory engine is closed")
            try:
                self._queue.put_nowait(job)
            except queue.Full as exc:
                raise StorageError(
                    "E_WRITE_QUEUE_FULL",
                    "写队列已满，请稍后重试",
                    details={"max_queue": self._queue.maxsize},
                ) from exc

    def close(self) -> None:
        with self._lock:
            if self._closed:
                return
            self._closed = True
        self._queue.put(_SENTINEL)
        self._thread.join()

    def _loop(self) -> None:
        try:
            while True:
                job = self._queue.get()
                if job is _SENTINEL:
                    break
                future: Future[Any] = job.future
                if not future.set_running_or_notify_cancel():
                    continue
                try:
                    result = self._worker_fn(job)
                except BaseException as exc:  # noqa: BLE001 - propagated to the waiting caller
                    future.set_exception(exc)
                else:
                    future.set_result(result)
        finally:
            if self._on_close is not None:
                try:
                    self._on_close()
                except Exception:  # noqa: BLE001 - closing must not crash the host process
                    pass
