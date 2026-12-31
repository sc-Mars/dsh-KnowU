"""Single-instance engine supervision: probe/reuse first, then per-data_root start lock.

The supervisor never kills or steals another process's port and never spawns a
second engine while a compatible (or stopped/unavailable) engine is present.
The port-file/base-URL resolver and the launch function are injected so the
single M4 resolver and the verified runtime executable stay the only sources.
"""

from __future__ import annotations

import time
from dataclasses import dataclass
from datetime import timedelta
from pathlib import Path
from typing import Any, Callable

from m5_platform.download import DownloadError, FileLock, HealthProbe, probe_engine_health

_REUSE_STATES = ("running", "starting", "restarting", "reconnecting")
_STOPPED_STATES = ("stopped", "unavailable")


@dataclass(frozen=True)
class EngineStatus:
    available: bool
    ready: bool
    degraded: bool
    reused: bool
    spawned: bool
    engine_state: str | None
    warmup: str | None
    model_ready: bool | None
    reason_code: str
    message: str
    probe: HealthProbe | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "available": self.available,
            "ready": self.ready,
            "degraded": self.degraded,
            "reused": self.reused,
            "spawned": self.spawned,
            "engine_state": self.engine_state,
            "warmup": self.warmup,
            "model_ready": self.model_ready,
            "reason_code": self.reason_code,
            "message": self.message,
        }


@dataclass(frozen=True)
class _Snapshot:
    compatible: bool
    engine_state: str | None
    health: HealthProbe | None


def _positive_ms(name: str, value: Any) -> int:
    if not isinstance(value, int) or isinstance(value, bool) or value <= 0:
        raise DownloadError("ENGINE_SUPERVISOR_INVALID", f"{name} 必须是正整数毫秒", details={"field": name, "value": value})
    return value


class EngineSupervisor:
    """Probe-first reuse and double-checked single spawn per data_root."""

    def __init__(
        self,
        *,
        port_file: str | Path,
        resolve_base_url: Callable[[Path], str],
        launch: Callable[[], Any],
        start_lock_path: str | Path,
        wake_timeout_ms: int,
        discovery_timeout_ms: int,
        retry_interval_ms: int,
        probe_timeout_ms: int,
        probe_health: Callable[[str, int], HealthProbe] | None = None,
        lock_poll_ms: int | None = None,
        sleep_fn: Callable[[float], None] | None = None,
        monotonic_fn: Callable[[], float] | None = None,
    ) -> None:
        self._port_file = Path(port_file)
        self._resolve_base_url = resolve_base_url
        self._launch = launch
        self._start_lock_path = Path(start_lock_path)
        self._wake_timeout_ms = _positive_ms("wake_timeout_ms", wake_timeout_ms)
        self._discovery_timeout_ms = _positive_ms("discovery_timeout_ms", discovery_timeout_ms)
        self._retry_interval_ms = _positive_ms("retry_interval_ms", retry_interval_ms)
        self._probe_timeout_ms = _positive_ms("probe_timeout_ms", probe_timeout_ms)
        self._lock_poll_ms = (
            _positive_ms("lock_poll_ms", lock_poll_ms)
            if lock_poll_ms is not None
            else self._retry_interval_ms
        )
        self._probe_health = probe_health if probe_health is not None else probe_engine_health
        self._sleep_fn = sleep_fn if sleep_fn is not None else time.sleep
        self._monotonic_fn = monotonic_fn if monotonic_fn is not None else time.monotonic

    # ----------------------------------------------------------------- helpers
    def _deadline(self, timeout_ms: int) -> float:
        return self._monotonic_fn() + timedelta(milliseconds=timeout_ms).total_seconds()

    def _sleep_ms(self, value_ms: int) -> None:
        self._sleep_fn(timedelta(milliseconds=value_ms).total_seconds())

    def _probe(self) -> _Snapshot:
        try:
            base_url = self._resolve_base_url(self._port_file)
        except Exception:  # noqa: BLE001 - missing/invalid port file is a normal "no compatible engine"
            return _Snapshot(compatible=False, engine_state=None, health=None)
        if not isinstance(base_url, str) or not base_url:
            return _Snapshot(compatible=False, engine_state=None, health=None)
        health = self._probe_health(base_url, self._probe_timeout_ms)
        if health.ok and health.engine_state in _REUSE_STATES:
            return _Snapshot(compatible=True, engine_state=health.engine_state, health=health)
        if health.ok:
            return _Snapshot(compatible=False, engine_state=health.engine_state, health=health)
        return _Snapshot(compatible=False, engine_state=None, health=health)

    @staticmethod
    def _health_fields(snapshot: _Snapshot) -> tuple[str | None, bool | None]:
        health = snapshot.health
        if health is None or not health.ok:
            return None, None
        return health.warmup, health.model_ready

    def _status(
        self,
        snapshot: _Snapshot,
        *,
        available: bool,
        ready: bool,
        reused: bool,
        spawned: bool,
        reason_code: str,
        message: str,
    ) -> EngineStatus:
        warmup, model_ready = self._health_fields(snapshot)
        return EngineStatus(
            available=available,
            ready=ready,
            degraded=not ready,
            reused=reused,
            spawned=spawned,
            engine_state=snapshot.engine_state,
            warmup=warmup,
            model_ready=model_ready,
            reason_code=reason_code,
            message=message,
            probe=snapshot.health,
        )

    def _failure(
        self,
        reason_code: str,
        message: str,
        snapshot: _Snapshot | None = None,
        *,
        spawned: bool = False,
    ) -> EngineStatus:
        current = snapshot if snapshot is not None else _Snapshot(compatible=False, engine_state=None, health=None)
        return EngineStatus(
            available=False,
            ready=False,
            degraded=True,
            reused=False,
            spawned=spawned,
            engine_state=current.engine_state,
            warmup=None,
            model_ready=None,
            reason_code=reason_code,
            message=message,
            probe=current.health,
        )

    # ------------------------------------------------------------------ public
    def ensure_engine(self) -> EngineStatus:
        snapshot = self._probe()
        if snapshot.compatible:
            return self._await_reuse_ready(snapshot)
        if snapshot.engine_state in _STOPPED_STATES:
            return self._await_stopped_recovery(snapshot)
        return self._acquire_and_start()

    def _await_reuse_ready(self, snapshot: _Snapshot) -> EngineStatus:
        deadline = self._deadline(self._wake_timeout_ms)
        current = snapshot
        while True:
            if current.compatible and current.engine_state == "running":
                return self._status(
                    current,
                    available=True,
                    ready=True,
                    reused=True,
                    spawned=False,
                    reason_code="ok",
                    message="已复用现有健康兼容引擎，未新建进程或监听端口",
                )
            if self._monotonic_fn() >= deadline:
                return self._status(
                    current,
                    available=current.compatible,
                    ready=False,
                    reused=True,
                    spawned=False,
                    reason_code="engine_reuse_wait_timeout",
                    message=f"兼容引擎在 wake_timeout_ms={self._wake_timeout_ms} 内未进入 running；不会另起第二个进程",
                )
            self._sleep_ms(self._retry_interval_ms)
            current = self._probe()

    def _await_stopped_recovery(self, snapshot: _Snapshot) -> EngineStatus:
        deadline = self._deadline(self._discovery_timeout_ms)
        current = snapshot
        while True:
            if current.compatible:
                return self._await_reuse_ready(current)
            if self._monotonic_fn() >= deadline:
                return self._failure(
                    "engine_reuse_wait_timeout",
                    f"兼容引擎处于 stopped/unavailable，等待 {self._discovery_timeout_ms} ms 恢复超时；不会另起第二个进程",
                    current,
                )
            self._sleep_ms(self._retry_interval_ms)
            current = self._probe()

    def _acquire_and_start(self) -> EngineStatus:
        lock = FileLock(self._start_lock_path, 0, self._lock_poll_ms)
        deadline = self._deadline(self._discovery_timeout_ms)
        while True:
            try:
                lock.acquire()
                break
            except DownloadError as exc:
                if exc.code != "ARTIFACT_LOCK_BUSY":
                    raise
                snapshot = self._probe()
                if snapshot.compatible:
                    return self._await_reuse_ready(snapshot)
                if snapshot.engine_state in _STOPPED_STATES:
                    return self._await_stopped_recovery(snapshot)
                if self._monotonic_fn() >= deadline:
                    return self._failure(
                        "engine_reuse_wait_timeout",
                        f"启动锁在 discovery_timeout_ms={self._discovery_timeout_ms} 内仍被占用且未发现兼容引擎；不会并发拉起第二个引擎",
                    )
                self._sleep_ms(self._retry_interval_ms)
        try:
            snapshot = self._probe()
            if snapshot.compatible:
                return self._await_reuse_ready(snapshot)
            if snapshot.engine_state in _STOPPED_STATES:
                return self._await_stopped_recovery(snapshot)
            return self._spawn_and_wait()
        finally:
            lock.release()

    def _spawn_and_wait(self) -> EngineStatus:
        try:
            handle = self._launch()
        except Exception as exc:  # noqa: BLE001 - launch failure is reported, not raised
            return self._failure("engine_start_failed", f"无法拉起引擎进程：{type(exc).__name__}")
        deadline = self._deadline(self._wake_timeout_ms)
        while True:
            snapshot = self._probe()
            if snapshot.compatible and snapshot.engine_state == "running":
                return self._status(
                    snapshot,
                    available=True,
                    ready=True,
                    reused=False,
                    spawned=True,
                    reason_code="ok",
                    message="已启动唯一引擎并通过健康握手",
                )
            exit_code = self._poll_handle(handle)
            if exit_code is not None:
                return self._failure(
                    "engine_start_failed",
                    f"新拉起的引擎进程在健康握手前退出（exit_code={exit_code}）",
                    snapshot,
                    spawned=True,
                )
            if self._monotonic_fn() >= deadline:
                self._terminate_handle(handle)
                return self._failure(
                    "engine_start_timeout",
                    f"新拉起的引擎在 wake_timeout_ms={self._wake_timeout_ms} 内未通过健康握手；已结束本次拉起的子进程",
                    snapshot,
                    spawned=True,
                )
            self._sleep_ms(self._retry_interval_ms)

    @staticmethod
    def _poll_handle(handle: Any) -> int | None:
        poll = getattr(handle, "poll", None)
        if callable(poll):
            result = poll()
            return result if isinstance(result, int) else None
        return None

    @staticmethod
    def _terminate_handle(handle: Any) -> None:
        terminate = getattr(handle, "terminate", None)
        if callable(terminate):
            try:
                terminate()
            except Exception:  # noqa: BLE001 - terminating our own child is best effort
                pass
