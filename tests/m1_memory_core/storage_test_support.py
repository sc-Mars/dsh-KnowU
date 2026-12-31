"""Shared test support for M1 storage tests (temporary isolated banks only)."""

from __future__ import annotations

import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from m1_memory_core.storage import (
    Actor,
    BankSettings,
    EdgeComposeParams,
    MemoryEngine,
    NodeLimits,
    StorageLimits,
)

DEFAULT_EPOCH = datetime(2026, 12, 30, 0, 0, 0, tzinfo=timezone.utc)


class MutableClock:
    def __init__(self, start: datetime = DEFAULT_EPOCH) -> None:
        self._current = start
        self._lock = threading.Lock()

    def now(self) -> datetime:
        with self._lock:
            return self._current

    def advance(self, *, seconds: float = 0.0, milliseconds: float = 0.0) -> None:
        with self._lock:
            self._current = self._current + timedelta(seconds=seconds, milliseconds=milliseconds)


class SeqIdFactory:
    def __init__(self) -> None:
        self._counter = 0
        self._lock = threading.Lock()

    def new(self, prefix: str) -> str:
        with self._lock:
            self._counter += 1
            return f"{prefix}:t{self._counter:06d}"


def default_params(**overrides: Any) -> EdgeComposeParams:
    values = {"w_cap": 0.8, "w_cap_ratio": 0.9, "cap_u": 1.0, "cap_a": 0.7, "cap_p": 0.3}
    values.update(overrides)
    return EdgeComposeParams(**values)


def default_limits(**overrides: Any) -> StorageLimits:
    values = {
        "busy_timeout_ms": 5000,
        "write_queue_max": 256,
        "tx_batch_max": 100,
        "wal_autocheckpoint_pages": 1000,
        "log_segment_max_bytes": 4194304,
        "rebuild_batch_events": 100,
        "replay_tolerance": 1e-9,
    }
    values.update(overrides)
    return StorageLimits(**values)


def default_node_limits(**overrides: Any) -> NodeLimits:
    values = {
        "title_max_chars": 32,
        "body_max_chars": 500,
        "reference_text_max_chars": 2000,
        "scope_max_chars": 64,
    }
    values.update(overrides)
    return NodeLimits(**values)


def make_engine(
    root: str | Path,
    *,
    bank_id: str = "b1",
    params: EdgeComposeParams | None = None,
    limits: StorageLimits | None = None,
    node_limits: NodeLimits | None = None,
    clock: Any = None,
    id_factory: Any = None,
    bank_file_name: str = "main.knowu.db",
) -> MemoryEngine:
    settings = BankSettings(Path(root), bank_file_name, "banks/{bank_id}")
    return MemoryEngine(
        bank_id=bank_id,
        settings=settings,
        storage_limits=limits or default_limits(),
        node_limits=node_limits or default_node_limits(),
        edge_params=params or default_params(),
        clock=clock or MutableClock(),
        id_factory=id_factory or SeqIdFactory(),
    )


def user_actor(identifier: str = "user:alice") -> Actor:
    return Actor("user", identifier)


def program_actor(identifier: str = "program:maintenance") -> Actor:
    return Actor("program", identifier)


def context(engine: MemoryEngine, operation_id: str, actor: Actor | None = None, batch_id: str | None = None):
    return engine.issue_context(operation_id=operation_id, actor=actor or user_actor(), batch_id=batch_id)


def observation_evidence(note: str = "observed") -> list[dict[str, Any]]:
    return [{"kind": "observation", "note": note}]


def uri_source(uri: str = "test://source") -> list[dict[str, Any]]:
    return [{"kind": "uri", "uri": uri}]


def make_node(
    engine: MemoryEngine,
    *,
    title: str = "节点标题",
    body: str = "节点正文内容",
    scene_id: str | None = None,
    actor: Actor | None = None,
    node_id: str | None = None,
    op_id: str | None = None,
    **extra: Any,
):
    from m1_memory_core.storage import NodeCreate

    op = op_id or f"op:node:{title}"
    kwargs: dict[str, Any] = {
        "title": title,
        "body": body,
        "source_kind": "user",
        "source_refs": uri_source(),
        "evidence": observation_evidence(),
        "scene_id": scene_id,
        "id": node_id,
    }
    kwargs.update(extra)
    return engine.nodes.insert(NodeCreate(**kwargs), context(engine, op, actor))
