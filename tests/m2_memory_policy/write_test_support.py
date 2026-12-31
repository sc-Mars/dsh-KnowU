"""Shared isolated fixtures for M2 write-policy tests (temporary banks only)."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from m1_memory_core.storage import (
    Actor,
    BankSettings,
    MemoryEngine,
    NodeLimits,
    StorageLimits,
)
from m2_memory_policy.parameters import ParameterStore
from m2_memory_policy.relation_ops import RelationOpsService
from m2_memory_policy.write import WritePolicyService, resolve_policy_params

PTR = {
    "kind": "pointer",
    "host": "dsh",
    "session": "s1",
    "turn": "1",
    "offset": {"start": 0, "end": 3},
    "sha256": "a" * 64,
}
EVT = {"kind": "event", "event_id": "retr-1"}


def base_request(**overrides: Any) -> dict[str, Any]:
    request: dict[str, Any] = {
        "title": "标题甲",
        "body": "这是一个可独立检索的结论内容。",
        "source_kind": "agent",
        "source_refs": [PTR],
        "evidence": [{"kind": "citation", "source_ref": PTR}],
        "scene_id": "s1",
    }
    request.update(overrides)
    return request


class ParameterFixture:
    def __init__(self, root: Path, overrides: dict[str, Any] | None = None) -> None:
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True)
        self.path = self.root / "parameters.json"
        self.path.write_text(
            json.dumps({"schema_version": 1, "overrides": dict(overrides or {})}),
            encoding="utf-8",
        )
        self.store = ParameterStore(self.path)

    def set(self, overrides: dict[str, Any]) -> None:
        self.path.write_text(
            json.dumps({"schema_version": 1, "overrides": overrides}),
            encoding="utf-8",
        )
        self.store.reload()

    def restart(self, overrides: dict[str, Any]) -> None:
        """Apply overrides that are reloadable=restart by rebuilding the store."""

        self.path.write_text(
            json.dumps({"schema_version": 1, "overrides": overrides}),
            encoding="utf-8",
        )
        self.store.close()
        self.store = ParameterStore(self.path)

    def params(self):
        return resolve_policy_params(self.store)


class BankFixture:
    def __init__(self, root: Path, overrides: dict[str, Any] | None = None, bank_id: str = "b1") -> None:
        self.root = Path(root)
        self.bank_id = bank_id
        self.param_fixture = ParameterFixture(self.root, overrides)
        self.store = self.param_fixture.store
        params = resolve_policy_params(self.store)
        settings = BankSettings(self.root / "data", "main.knowu.db", "banks/{bank_id}")
        limits = StorageLimits(
            busy_timeout_ms=self.store.get_int("storage.busy_timeout_ms"),
            write_queue_max=self.store.get_int("storage.write_queue_max"),
            tx_batch_max=self.store.get_int("storage.tx_batch_max"),
            wal_autocheckpoint_pages=self.store.get_int("storage.wal_autocheckpoint_pages"),
            log_segment_max_bytes=self.store.get_int("storage.log.segment_max_bytes"),
            rebuild_batch_events=self.store.get_int("storage.snapshot.rebuild_batch_events"),
            replay_tolerance=self.store.get("edge.snapshot.replay_tolerance"),
        )
        node_limits = NodeLimits(
            title_max_chars=params.title_max_chars,
            body_max_chars=params.body_max_chars,
            reference_text_max_chars=params.reference_text_max_chars,
            scope_max_chars=self.store.get_int("node.scope.max_chars"),
        )
        self.engine = MemoryEngine(
            bank_id=bank_id,
            settings=settings,
            storage_limits=limits,
            node_limits=node_limits,
            edge_params=params.edge_compose_params(),
        )
        self.relation_ops = RelationOpsService(self.engine, ttl_seconds=300)
        self.service = WritePolicyService(
            self.engine, self.store, relation_ops=self.relation_ops
        )

    def set_params(self, overrides: dict[str, Any]) -> None:
        self.param_fixture.set(overrides)

    def close(self) -> None:
        self.engine.close()
        self.store.close()


def make_actor() -> Actor:
    return Actor("agent", "agent:test-writer")


def bind_scene(engine: MemoryEngine, workspace_path: str = "C:/work/proj", actor: Actor | None = None) -> str:
    ctx = engine.issue_context(
        operation_id=engine.id_factory.new("op"),
        actor=actor or Actor("user", "user:test-scene"),
    )
    scene = engine.scenes.bind_workspace(workspace_path, ctx)
    return scene.scene_id
