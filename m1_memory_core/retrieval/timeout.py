"""Bounded synchronous port calls using stdlib threads (no persistent workers)."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from typing import Callable, TypeVar

_T = TypeVar("_T")


def timeout_seconds(timeout_ms: int) -> float:
    return float(timedelta(milliseconds=timeout_ms).total_seconds())


def call_with_timeout(function: Callable[[], _T], timeout_ms: int) -> _T:
    """Run ``function`` in a short-lived thread and raise ``TimeoutError`` on expiry."""

    executor = ThreadPoolExecutor(max_workers=1)
    future = executor.submit(function)
    try:
        return future.result(timeout=timeout_seconds(timeout_ms))
    finally:
        executor.shutdown(wait=False, cancel_futures=True)
