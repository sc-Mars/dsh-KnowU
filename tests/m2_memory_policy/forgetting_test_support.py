"""Shared isolated fixture helpers for the T-1830 forgetting / silent-zero tests."""

from __future__ import annotations

import sqlite3
import tempfile
import unittest
from pathlib import Path
from typing import Any

from m1_memory_core.storage import RelatedDeltaSpec
from m2_memory_policy.forgetting import ForgettingService
from m2_memory_policy.write import resolve_policy_params

from .write_test_support import BankFixture, base_request, bind_scene, make_actor

SEED = {"kind": "event", "event_id": "seed"}


class ForgettingCase(unittest.TestCase):
    """Isolated temporary bank + real MemoryEngine + ForgettingService."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="knowu-forgetting-")
        self.addCleanup(self._tmp.cleanup)
        self.fx = BankFixture(Path(self._tmp.name))
        self.addCleanup(self.fx.close)
        self.engine = self.fx.engine
        self.store = self.fx.store
        self.write_service = self.fx.service
        self.actor = make_actor()
        self.scene = bind_scene(self.engine, "C:/work/forgetting-tests")
        self.service = ForgettingService(self.engine, self.store)
        self._node_counter = 0

    # ------------------------------------------------------------------ fixture helpers
    def save(self, title: str | None = None, **overrides: Any) -> str:
        self._node_counter += 1
        title = title or f"遗忘节点{self._node_counter}"
        body = overrides.pop("body", f"这是{title}的独立正文内容，用于遗忘策略测试。")
        scene_id = overrides.pop("scene_id", self.scene)
        receipt = self.write_service.save(
            base_request(scene_id=scene_id, title=title, body=body, **overrides),
            actor=self.actor,
        )
        self.assertIn(receipt["decision"], ("allowed", "allowed_with_warnings"), receipt)
        return receipt["node_id"]

    def ctx(self):
        return self.engine.issue_context(
            operation_id=self.engine.id_factory.new("op"), actor=self.actor
        )

    def make_edge(
        self,
        a: str,
        b: str,
        *,
        u: float = 0.0,
        a_value: float = 0.0,
        p: float = 0.0,
    ):
        deltas = []
        if u:
            deltas.append(RelatedDeltaSpec("U", "+", u, [SEED]))
        if a_value:
            deltas.append(RelatedDeltaSpec("A", "+", a_value, [{"kind": "observation", "note": "seed a"}]))
        if p:
            deltas.append(RelatedDeltaSpec("P", "+", p, [SEED]))
        return self.engine.edges.get_or_create_related(
            a, b, self.actor, self.ctx(), initial_deltas=deltas
        )

    def snap(self, edge_id: str):
        return self.engine.edges.get_snapshot(edge_id, self.engine.edge_params)

    def channels(self, edge_id: str) -> tuple[float, float, float]:
        snapshot = self.snap(edge_id)
        return (round(snapshot.u, 10), round(snapshot.a, 10), round(snapshot.p, 10))

    def raw_snapshot(self, edge_id: str) -> tuple[float, float, float, float]:
        snapshot = self.snap(edge_id)
        return (snapshot.u, snapshot.a, snapshot.p, snapshot.weight)

    def weight(self, edge_id: str) -> float:
        return self.snap(edge_id).weight

    def exposure_count(self, edge_id: str) -> int:
        rows = self.engine.feedback.exposure_state(edge_id)
        return int(rows[0]["consecutive_unadopted"]) if rows else 0

    def ledger_rows(self, *, edge_id: str | None = None) -> list[dict[str, Any]]:
        rows = self.engine.feedback.list()
        if edge_id is None:
            return rows
        out = []
        for row in rows:
            if any(
                isinstance(delta, dict) and delta.get("edge_id") == edge_id
                for delta in row.get("channel_deltas") or []
            ):
                out.append(row)
        return out

    def policy_params(self):
        return resolve_policy_params(self.store)

    def sqlite_scalar(self, sql: str, params: tuple[Any, ...] = ()) -> Any:
        connection = sqlite3.connect(str(self.engine.db_path))
        try:
            row = connection.execute(sql, params).fetchone()
            return None if row is None else row[0]
        finally:
            connection.close()

    def assert_live_replay(self) -> dict[str, Any]:
        from m2_memory_policy.feedback import replay_feedback_ledger

        report = replay_feedback_ledger(self.engine)
        self.assertEqual(report["verdict"], "pass", report)
        self.assertEqual(report["mismatched_edges"], [])
        self.assertEqual(report["params_hash_mismatches"], [])
        self.assertLessEqual(report["max_abs_diff_channels"], 1e-9)
        self.assertLessEqual(report["max_abs_diff_weight"], 1e-9)
        return report
