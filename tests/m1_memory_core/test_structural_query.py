"""Tests for structural-only up/down queries and externally configured coefficients (5739)."""

from __future__ import annotations

import json
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from m1_memory_core.retrieval import (
    StructuralQueryService,
    StructuralSettings,
    structural_query,
)
from m2_memory_policy.parameters import ParameterStore
from tests.m1_memory_core.storage_test_support import (
    MutableClock,
    context,
    make_engine,
    make_node,
    observation_evidence,
    user_actor,
)


def settings_from_store(store: ParameterStore) -> StructuralSettings:
    """Mirror of the T-1831 loader: every value comes from the ParameterStore."""

    return StructuralSettings(
        enabled=store.get_bool("search.structural.enabled"),
        max_depth=store.get_int("search.structural.max_depth"),
        max_display_paths=store.get_int("search.structural.max_display_paths"),
        up_weight=float(store.get("edge.structural.up_weight")),
        down_weight=float(store.get("edge.structural.down_weight")),
    )


class StructuralQueryTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="knowu-struct-query-")
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.clock = MutableClock()
        self.engine = make_engine(self.root / "bank", clock=self.clock)
        self.addCleanup(self.engine.close)
        self.overrides = self.root / "parameters.json"
        self.overrides.write_text(
            json.dumps({"schema_version": 1, "overrides": {}}), encoding="utf-8"
        )
        self.store = ParameterStore(self.overrides)
        self.actor = user_actor()

        def node(identifier, title, body):
            return make_node(
                self.engine, title=title, body=body, node_id=identifier, actor=self.actor
            )

        self.start = node("n-start", "起点", "起点正文")
        self.up1 = node("n-up1", "直系上级", "上级正文")
        self.alt = node("n-alt", "旁系上级", "旁系正文")
        self.top = node("n-top", "顶层", "顶层正文")
        self.extra_a = node("n-extra-a", "额外上级A", "A正文")
        self.extra_b = node("n-extra-b", "额外上级B", "B正文")
        self.down = node("n-down", "下级", "下级正文")
        self.grand = node("n-grand", "下级的下级", "更深正文")
        self.related = node("n-related", "相关节点", "相关正文")
        self.superseded = node("n-supersede", "替代节点", "替代正文")

        self.edges = {}
        pairs = [
            ("e1", self.start.id, self.up1.id),
            ("e2", self.up1.id, self.top.id),
            ("e3", self.start.id, self.alt.id),
            ("e6", self.alt.id, self.top.id),
            ("e4", self.down.id, self.start.id),
            ("e5", self.grand.id, self.down.id),
            ("e7", self.start.id, self.extra_a.id),
            ("e8", self.start.id, self.extra_b.id),
        ]
        for label, src, dst in pairs:
            edge = self.engine.edges.create_structural(
                src, dst, observation_evidence(label), self.actor,
                context(self.engine, f"op:struct:{label}", self.actor),
            )
            self.edges[label] = edge
        self.related_edge = self.engine.edges.get_or_create_related(
            self.start.id, self.related.id, self.actor,
            context(self.engine, "op:related", self.actor),
        )
        self.supersede_edge = self.engine.edges.create_supersede(
            self.start.id, self.superseded.id, observation_evidence("supersede"),
            self.actor, context(self.engine, "op:supersede", self.actor),
        )

    def set_params(self, **values):
        self.overrides.write_text(
            json.dumps({"schema_version": 1, "overrides": values}), encoding="utf-8"
        )
        diagnostics = self.store.reload()
        self.assertFalse([item for item in diagnostics if item.severity == "error"])

    def service(self):
        return StructuralQueryService(self.engine, settings_from_store(self.store))

    def test_up_query_is_structural_only_and_respects_path_display_limit(self):
        result = self.service().query(self.start.id, "up", 2)
        self.assertTrue(result["enabled"])
        self.assertFalse(result["degraded"])
        self.assertEqual(result["direction"], "up")
        self.assertEqual(result["depth"], 2)
        self.assertAlmostEqual(result["coefficient"], 0.8)
        self.assertEqual(result["max_display_paths"], 3)
        self.assertEqual(result["edges_considered"], len(self.edges))
        target_ids = {item["node_id"] for item in result["results"]}
        self.assertEqual(
            target_ids,
            {self.up1.id, self.alt.id, self.top.id, self.extra_a.id, self.extra_b.id},
        )
        self.assertEqual(result["total_paths"], 5)
        self.assertEqual(len(result["paths"]), 3)
        self.assertTrue(result["truncated"])
        structural_ids = {edge.id for edge in self.edges.values()}
        for item in result["results"]:
            self.assertNotIn(item["node_id"], {self.related.id, self.superseded.id, self.down.id, self.grand.id})
            self.assertTrue(set(item["edge_ids"]) <= structural_ids)
            self.assertEqual(set(item["edge_ids"]) & {self.related_edge.id, self.supersede_edge.id}, set())
            self.assertEqual(item["chain"][0], {"node_id": self.start.id, "title": "起点"})
            self.assertEqual(item["chain_titles"][0], "起点")
            self.assertEqual(item["chain_titles"][-1], item["title"])
            self.assertIn("structural up", item["relation_explanation"])
            self.assertIn(item["title"], item["relation_explanation"])
            # Every chain step follows a stored structural edge src -> dst (child -> parent).
            for index in range(len(item["edge_ids"])):
                edge = self.engine.edges.get(item["edge_ids"][index])
                self.assertEqual(edge.type, "structural")
                self.assertEqual(edge.src_id, item["node_ids"][index])
                self.assertEqual(edge.dst_id, item["node_ids"][index + 1])
            self.assertAlmostEqual(item["coefficient"], 0.8 ** item["hop_count"])
        top = next(item for item in result["results"] if item["node_id"] == self.top.id)
        self.assertEqual(top["hop_count"], 2)
        self.assertEqual(top["via_paths_count"], 2)
        self.assertTrue(top["converged"])
        self.assertIn("汇聚 2 条结构路径", top["relation_explanation"])
        # Results are deduped by node id (one converged entry for the top node).
        self.assertEqual(len(result["results"]), len({item["node_id"] for item in result["results"]}))

    def test_down_direction_is_explicit_reverse_with_down_weight(self):
        result = self.service().query(self.start.id, "down", 2)
        self.assertEqual(result["direction"], "down")
        self.assertAlmostEqual(result["coefficient"], 0.3)
        self.assertEqual(result["total_paths"], 2)
        by_id = {item["node_id"]: item for item in result["results"]}
        self.assertEqual(set(by_id), {self.down.id, self.grand.id})
        self.assertEqual(by_id[self.down.id]["hop_count"], 1)
        self.assertAlmostEqual(by_id[self.down.id]["score"], 0.3)
        self.assertEqual(by_id[self.grand.id]["hop_count"], 2)
        self.assertAlmostEqual(by_id[self.grand.id]["score"], 0.3 ** 2)
        self.assertEqual(by_id[self.grand.id]["chain_titles"], ["起点", "下级", "下级的下级"])
        self.assertIn("上位→下位（显式反向）", by_id[self.grand.id]["relation_explanation"])
        for item in result["results"]:
            edge = self.engine.edges.get(item["edge_ids"][0])
            # Reverse walk: the first edge points at the start node in stored direction.
            self.assertEqual(edge.dst_id, self.start.id)
        # An up query never returns down-side nodes.
        up_ids = {item["node_id"] for item in self.service().query(self.start.id, "up", 3)["results"]}
        self.assertNotIn(self.down.id, up_ids)
        self.assertNotIn(self.grand.id, up_ids)

    def test_depth_one_two_and_parameter_depth_change_hop_count(self):
        service = self.service()
        depth_one = service.query(self.start.id, "up", 1)
        self.assertEqual(
            {item["node_id"] for item in depth_one["results"]},
            {self.up1.id, self.alt.id, self.extra_a.id, self.extra_b.id},
        )
        self.assertEqual(depth_one["total_paths"], 4)
        self.assertTrue(all(item["hop_count"] == 1 for item in depth_one["results"]))
        depth_two = service.query(self.start.id, "up", 2)
        self.assertEqual(depth_two["total_paths"], 5)
        depth_default = service.query(self.start.id, "up")
        self.assertEqual(depth_default["depth"], 3)
        self.assertEqual(depth_default["total_paths"], 5)
        # Parameter change: max_depth=1 shrinks the default query depth.
        self.set_params(**{"search.structural.max_depth": 1})
        shrunken = self.service().query(self.start.id, "up")
        self.assertEqual(shrunken["depth"], 1)
        self.assertEqual(shrunken["total_paths"], 4)
        with self.assertRaises(ValueError):
            service.query(self.start.id, "up", 0)
        with self.assertRaises(ValueError):
            service.query(self.start.id, "both", 1)

    def test_max_display_paths_parameter_controls_displayed_paths(self):
        self.set_params(**{"search.structural.max_display_paths": 2})
        result = self.service().query(self.start.id, "up", 2)
        self.assertEqual(result["max_display_paths"], 2)
        self.assertEqual(len(result["paths"]), 2)
        self.assertEqual(result["total_paths"], 5)
        self.assertTrue(result["truncated"])
        self.set_params(**{"search.structural.max_display_paths": 10})
        wide = self.service().query(self.start.id, "up", 2)
        self.assertEqual(len(wide["paths"]), 5)
        self.assertFalse(wide["truncated"])

    def test_weight_change_only_reorders_and_never_mutates_edges_or_snapshots(self):
        def dump():
            conn = sqlite3.connect(str(self.engine.db_path))
            try:
                edges = conn.execute("SELECT * FROM edges ORDER BY id").fetchall()
                events = conn.execute("SELECT * FROM edge_events ORDER BY seq").fetchall()
                snapshots = conn.execute("SELECT * FROM edge_snapshot ORDER BY edge_id").fetchall()
                nodes = conn.execute("SELECT * FROM nodes ORDER BY id").fetchall()
            finally:
                conn.close()
            return edges, events, snapshots, nodes

        before = dump()
        seeds = {self.up1.id: 1.0, self.top.id: 1.5}
        first = self.service().query(self.start.id, "up", 2, seed_scores=seeds)
        order_before = [item["node_id"] for item in first["results"]]
        self.assertEqual(order_before[0], self.top.id)  # 1.5 * 0.8^2 = 0.96 > 0.8
        self.set_params(**{"edge.structural.up_weight": 0.2})
        second = self.service().query(self.start.id, "up", 2, seed_scores=seeds)
        order_after = [item["node_id"] for item in second["results"]]
        # All direct targets now score 0.2 (tie-break by node id); the two-hop
        # top node drops to 1.5 * 0.2^2 = 0.06 and falls behind every direct node.
        self.assertEqual(order_after[0], self.alt.id)
        self.assertLess(order_after.index(self.up1.id), order_after.index(self.top.id))
        self.assertNotEqual(order_before, order_after)
        top_after = next(item for item in second["results"] if item["node_id"] == self.top.id)
        self.assertAlmostEqual(top_after["score"], 1.5 * 0.2 ** 2)
        self.assertEqual(second["coefficient"], 0.2)
        after = dump()
        self.assertEqual(before, after)
        for edge in self.engine.edges.list(edge_type="structural"):
            self.assertIsNone(self.engine.edges.get_snapshot(edge.id))
        related_snapshot = self.engine.edges.get_snapshot(self.related_edge.id)
        self.assertIsNotNone(related_snapshot)
        self.assertEqual(related_snapshot.u, 0.0)
        self.assertEqual(related_snapshot.a, 0.0)
        self.assertEqual(related_snapshot.p, 0.0)

    def test_disabled_switch_returns_no_structural_paths(self):
        self.set_params(**{"search.structural.enabled": False})
        result = self.service().query(self.start.id, "up", 2)
        self.assertFalse(result["enabled"])
        self.assertFalse(result["degraded"])
        self.assertEqual(result["paths"], [])
        self.assertEqual(result["results"], [])
        self.assertEqual(result["total_paths"], 0)
        self.assertFalse(result["truncated"])
        # Explicit override can still force the read path for diagnostics.
        forced = self.service().query(self.start.id, "up", 2, enabled=True)
        self.assertTrue(forced["enabled"])
        self.assertEqual(forced["total_paths"], 5)

    def test_storage_failure_degrades_silently(self):
        service = self.service()
        with mock.patch.object(
            self.engine.edges, "list", side_effect=RuntimeError("injected read failure")
        ):
            result = service.query(self.start.id, "up", 2)
        self.assertTrue(result["degraded"])
        self.assertEqual(result["error"]["code"], "RuntimeError")
        self.assertEqual(result["paths"], [])
        self.assertEqual(result["results"], [])
        self.assertEqual(result["total_paths"], 0)

    def test_functional_entry_and_settings_validation(self):
        settings = settings_from_store(self.store)
        result = structural_query(self.engine, self.start.id, "up", 1, settings=settings)
        self.assertEqual(result["total_paths"], 4)
        self.assertEqual(
            structural_query(self.engine, self.start.id, "down", 1, settings=settings)["total_paths"],
            1,
        )
        with self.assertRaises(ValueError):
            StructuralSettings(enabled=True, max_depth=0, max_display_paths=3, up_weight=0.8, down_weight=0.3)
        with self.assertRaises(ValueError):
            StructuralSettings(enabled=True, max_depth=3, max_display_paths=3, up_weight=1.5, down_weight=0.3)
        with self.assertRaises(ValueError):
            StructuralSettings(enabled="yes", max_depth=3, max_display_paths=3, up_weight=0.8, down_weight=0.3)
        with self.assertRaises(ValueError):
            self.service().query(self.start.id, "up", 1, weight=2.0)


if __name__ == "__main__":
    unittest.main()
