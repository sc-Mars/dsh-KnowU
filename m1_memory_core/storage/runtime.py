"""Bounded StorageRuntime that owns opened memory banks for one process."""

from __future__ import annotations

import threading
from typing import Any

from .clock import Clock
from .engine import MemoryEngine
from .errors import StorageError
from .id_factory import IdFactory
from .settings import BankSettings, EdgeComposeParams, NodeLimits, StorageLimits


class StorageRuntime:
    """Factory/registry for banks configured by composition (no rules live here)."""

    def __init__(
        self,
        *,
        settings: BankSettings,
        storage_limits: StorageLimits,
        node_limits: NodeLimits,
        edge_params: EdgeComposeParams,
        clock: Clock | None = None,
        id_factory: IdFactory | None = None,
    ) -> None:
        self._settings = settings
        self._storage_limits = storage_limits
        self._node_limits = node_limits
        self._edge_params = edge_params
        self._clock = clock
        self._id_factory = id_factory
        self._banks: dict[str, MemoryEngine] = {}
        self._lock = threading.RLock()
        self._closed = False

    @property
    def settings(self) -> BankSettings:
        return self._settings

    @property
    def storage_limits(self) -> StorageLimits:
        return self._storage_limits

    @property
    def node_limits(self) -> NodeLimits:
        return self._node_limits

    @property
    def edge_params(self) -> EdgeComposeParams:
        return self._edge_params

    def open_bank(self, bank_id: str) -> MemoryEngine:
        with self._lock:
            if self._closed:
                raise StorageError("E_ENGINE_CLOSED", "storage runtime is closed")
            engine = self._banks.get(bank_id)
            if engine is not None:
                return engine
            engine = MemoryEngine(
                bank_id=bank_id,
                settings=self._settings,
                storage_limits=self._storage_limits,
                node_limits=self._node_limits,
                edge_params=self._edge_params,
                clock=self._clock,
                id_factory=self._id_factory,
            )
            self._banks[bank_id] = engine
            return engine

    def close_bank(self, bank_id: str) -> None:
        with self._lock:
            engine = self._banks.pop(bank_id, None)
        if engine is not None:
            engine.close()

    def close_all(self) -> None:
        with self._lock:
            self._closed = True
            engines = list(self._banks.values())
            self._banks.clear()
        for engine in engines:
            engine.close()

    def bank_ids(self) -> tuple[str, ...]:
        with self._lock:
            return tuple(sorted(self._banks))
