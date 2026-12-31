"""v5.1 retrieval modes: keyword(+alias), semantic, time, structural, anchors (5758/5739/5763)."""

from __future__ import annotations

import dataclasses
import json
import sqlite3
import unittest
from datetime import timedelta
from pathlib import Path

from m1_memory_core.retrieval import (
    RetrievalService,
    RetrievalSettings,
)
from m1_memory_core.retrieval.expansion import split_recall_and_graph
from m1_memory_core.storage import NodeMetaWrite
from tests.m1_memory_core.retrieval_test_support import (
    FakeEmbedder,
    make_node,
    make_stack,
)
from tests.m1_memory_core.storage_test_support import (
    context,
    observation_evidence,
    user_actor,
)


def set_temporal(engine, node_id, valid_from=None, valid_until=None):
    conn = sqlite3.connect(str(engine.db_path))
    try:
        conn.execute(
            "UPDATE nodes SET valid_from = ?, valid_until = ? WHERE id = ?",
            (valid_from, valid_until, node_id),
        )
        conn.commit()
    finally:
        conn.close()


def add_structural(engine, src_id, dst_id, label):
    return engine.edges.create_structural(
        src_id,
        dst_id,
        observation_evidence(label),
        user_actor(),
        context(engine, f"op:struct:{label}"),
    )


def table_counts(engine):
    conn = sqlite3.connect(str(engine.db_path))
    try:
        return {
            table: int(conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0])
            for table in ("nodes", "edges", "edge_events", "edge_snapshot")
        }
    finally:
        conn.close()


class FourModeDefaultsTests(unittest.TestCase):
    def test_default_four_modes_enabled_and_registry_values(self):
        stack = make_stack(self)
        settings = stack.settings
        self.assertTrue(settings.keyword_enabled)
        self.assertTrue(settings.semantic_enabled)
        self.assertTrue(settings.time_enabled)
        self.assertTrue(settings.structural_enabled)
        self.assertEqual(settings.keyword_weight, 0.5)
        self.assertEqual(settings.semantic_weight, 0.5)
        self.assertEqual(settings.time_weight, 0.3)
        self.assertEqual(settings.structural_weight, 0.3)
        self.assertEqual(settings.time_window_days, 30)
        self.assertEqual(settings.time_decay_per_day, 0.02)
        self.assertEqual(settings.structural_max_depth, 3)
        self.assertEqual(settings.structural_up_weight, 0.8)
        self.assertEqual(settings.structural_down_weight, 0.3)

    def test_keyword_fts_and_title_alias_route(self):
        stack = make_stack(self, overrides={"search.semantic.enabled": False})
        alias_node = make_node(
            stack.engine,
            title="AB12",
            body="正文不含检索词",
            node_id="node-alias",
            scene_id=stack.scene_id,
        )
        fts_node = make_node(
            stack.engine,
            title="普通关键词节点",
            body="正文含 检索策略 词",
            node_id="node-fts",
            scene_id=stack.scene_id,
        )
        alias_result = stack.service.query(stack.scene_id, "AB-12")
        self.assertEqual(
            [item["node_id"] for item in alias_result["matches"]], [alias_node.id]
        )
        match = alias_result["matches"][0]
        self.assertEqual(match["hit_channels"], ["keyword"])
        self.assertIn("title", match["hit_sources"])
        fts_result = stack.service.query(stack.scene_id, "检索策略")
        self.assertEqual(
            [item["node_id"] for item in fts_result["matches"]], [fts_node.id]
        )

    def test_keyword_disabled_removes_keyword_route(self):
        stack = make_stack(
            self,
            overrides={
                "search.semantic.enabled": False,
                "search.keyword.enabled": False,
            },
        )
        make_node(stack.engine, title="关键词独有", body="关键词", scene_id=stack.scene_id)
        result = stack.service.query(stack.scene_id, "关键词")
        self.assertTrue(result["empty"])
        self.assertEqual(result["retrieval"]["modes_requested"], [])
        self.assertEqual(result["retrieval"]["modes_used"], [])

    def test_semantic_mode_creates_no_edges(self):
        embedder = FakeEmbedder(
            query_vector=[1.0, 0.0],
            doc_vectors={"语义目标": [0.8, 0.6]},
            default_vector=[0.0, 1.0],
        )
        stack = make_stack(self, embedder=embedder)
        node = make_node(
            stack.engine,
            title="语义目标",
            body="仅向量近似",
            scene_id=stack.scene_id,
        )
        before = table_counts(stack.engine)
        result = stack.service.query(stack.scene_id, "不存在的关键词zz")
        after = table_counts(stack.engine)
        self.assertEqual(before, after)
        self.assertIn("semantic", result["retrieval"]["modes_used"])
        match = next(item for item in result["matches"] if item["node_id"] == node.id)
        self.assertIn("semantic", match["hit_channels"])
        self.assertGreater(match["score_components"]["semantic"], 0.0)


class TimeModeTests(unittest.TestCase):
    def _stack(self, **overrides):
        return make_stack(
            self,
            overrides={"search.semantic.enabled": False, **overrides},
        )

    def test_temporal_fields_decay_and_weights_change_scores(self):
        stack = self._stack()
        now = stack.clock.now()
        new = make_node(
            stack.engine, title="时间词新", body="时间检索正文", node_id="n-new", scene_id=stack.scene_id
        )
        old = make_node(
            stack.engine, title="时间词旧", body="时间检索正文", node_id="n-old", scene_id=stack.scene_id
        )
        set_temporal(stack.engine, new.id, (now - timedelta(days=1)).isoformat(), None)
        set_temporal(stack.engine, old.id, (now - timedelta(days=20)).isoformat(), None)
        result = stack.service.query(stack.scene_id, "时间检索")
        self.assertEqual(
            [item["node_id"] for item in result["matches"]], [new.id, old.id]
        )
        self.assertIn("time", result["retrieval"]["modes_used"])
        by_id = {item["node_id"]: item for item in result["matches"]}
        self.assertGreater(by_id[new.id]["score"], by_id[old.id]["score"])
        self.assertAlmostEqual(
            by_id[new.id]["score_components"]["time"], 0.3 * (0.98 - 1.0), places=9
        )
        self.assertAlmostEqual(
            by_id[old.id]["score_components"]["time"], 0.3 * (0.60 - 1.0), places=9
        )

        zero_weight_settings = dataclasses.replace(stack.settings, time_weight=0.0)
        zero_service = RetrievalService(stack.engine, zero_weight_settings, clock=stack.clock)
        zero_result = zero_service.query(stack.scene_id, "时间检索")
        zero_scores = {item["node_id"]: item["score"] for item in zero_result["matches"]}
        self.assertAlmostEqual(zero_scores[new.id], zero_scores[old.id], places=9)
        self.assertNotIn("time", zero_result["retrieval"]["modes_used"])

        narrow_settings = dataclasses.replace(stack.settings, time_window_days=5)
        narrow_service = RetrievalService(stack.engine, narrow_settings, clock=stack.clock)
        narrow = narrow_service.query(stack.scene_id, "时间检索")
        narrow_by_id = {item["node_id"]: item for item in narrow["matches"]}
        # old node (20 days) falls outside the 5-day window -> recency 0, bigger penalty
        self.assertAlmostEqual(
            narrow_by_id[old.id]["score_components"]["time"], 0.3 * (0.0 - 1.0), places=9
        )
        self.assertLess(narrow_by_id[old.id]["score"], by_id[old.id]["score"])

        disabled_settings = dataclasses.replace(stack.settings, time_enabled=False)
        disabled_service = RetrievalService(stack.engine, disabled_settings, clock=stack.clock)
        disabled = disabled_service.query(stack.scene_id, "时间检索")
        disabled_scores = {item["node_id"]: item["score"] for item in disabled["matches"]}
        self.assertAlmostEqual(disabled_scores[new.id], disabled_scores[old.id], places=9)
        self.assertNotIn("time", disabled["retrieval"]["modes_used"])
        for item in disabled["matches"]:
            self.assertEqual(item["score_components"]["time"], 0.0)

    def test_created_at_fallback_orders_nodes_without_temporal_fields(self):
        stack = self._stack()
        old = make_node(
            stack.engine, title="回退旧", body="回退词正文", node_id="a-old", scene_id=stack.scene_id
        )
        stack.clock.advance(seconds=10 * 86400)
        new = make_node(
            stack.engine, title="回退新", body="回退词正文", node_id="z-new", scene_id=stack.scene_id
        )
        result = stack.service.query(stack.scene_id, "回退词")
        self.assertEqual([item["node_id"] for item in result["matches"]], [new.id, old.id])
        self.assertIn("time", result["retrieval"]["modes_used"])
        by_id = {item["node_id"]: item for item in result["matches"]}
        self.assertAlmostEqual(by_id[old.id]["score_components"]["time"], -0.06, places=9)
        self.assertAlmostEqual(by_id[new.id]["score_components"]["time"], 0.0, places=9)

        disabled_settings = dataclasses.replace(stack.settings, time_enabled=False)
        disabled_service = RetrievalService(stack.engine, disabled_settings, clock=stack.clock)
        disabled = disabled_service.query(stack.scene_id, "回退词")
        # without time the equal base scores tie-break by node_id -> old first
        self.assertEqual([item["node_id"] for item in disabled["matches"]], [old.id, new.id])

    def test_valid_until_expired_and_future_are_ranked_not_dropped(self):
        stack = self._stack()
        now = stack.clock.now()
        expired = make_node(
            stack.engine, title="过期词A", body="有效期检索正文", node_id="a-expired", scene_id=stack.scene_id
        )
        future = make_node(
            stack.engine, title="未来词B", body="有效期检索正文", node_id="b-future", scene_id=stack.scene_id
        )
        fresh = make_node(
            stack.engine, title="新鲜词C", body="有效期检索正文", node_id="c-fresh", scene_id=stack.scene_id
        )
        set_temporal(
            stack.engine,
            expired.id,
            (now - timedelta(days=3)).isoformat(),
            (now - timedelta(days=1)).isoformat(),
        )
        set_temporal(
            stack.engine, future.id, (now + timedelta(days=2)).isoformat(), None
        )
        result = stack.service.query(stack.scene_id, "有效期检索")
        by_id = {item["node_id"]: item for item in result["matches"]}
        self.assertEqual(set(by_id), {expired.id, future.id, fresh.id})
        self.assertEqual(by_id[expired.id]["score_components"]["time"], -0.3)
        self.assertEqual(by_id[future.id]["score_components"]["time"], -0.3)
        self.assertEqual(by_id[fresh.id]["score_components"]["time"], 0.0)
        self.assertEqual(result["matches"][0]["node_id"], fresh.id)

    def test_sidecar_node_meta_fallback_supplies_temporal_fields(self):
        stack = self._stack()
        now = stack.clock.now()
        node = make_node(
            stack.engine, title="侧车时间词", body="侧车时间正文", node_id="sidecar-node", scene_id=stack.scene_id
        )
        stack.engine.sidecar.append_node_meta(
            NodeMetaWrite(
                object_id=node.id,
                valid_from=(now - timedelta(days=15)).strftime("%Y-%m-%dT%H:%M:%SZ"),
                valid_until=(now + timedelta(days=5)).strftime("%Y-%m-%dT%H:%M:%SZ"),
            ),
            context(stack.engine, "op:sidecar-temporal"),
        )
        result = stack.service.query(stack.scene_id, "侧车时间")
        self.assertIn("time", result["retrieval"]["modes_used"])
        match = result["matches"][0]
        self.assertAlmostEqual(match["score_components"]["time"], 0.3 * (0.70 - 1.0), places=9)

    def test_time_mode_does_not_mutate_nodes_edges_or_snapshots(self):
        stack = self._stack()
        now = stack.clock.now()
        node = make_node(
            stack.engine, title="快照时间词", body="快照时间正文", scene_id=stack.scene_id
        )
        set_temporal(stack.engine, node.id, (now - timedelta(days=10)).isoformat(), None)
        nodes_before = [item.to_dict() for item in stack.engine.nodes.list()]
        edges_before = [item.to_dict() for item in stack.engine.edges.list()]
        counts_before = table_counts(stack.engine)
        stack.service.query(stack.scene_id, "快照时间")
        self.assertEqual(nodes_before, [item.to_dict() for item in stack.engine.nodes.list()])
        self.assertEqual(edges_before, [item.to_dict() for item in stack.engine.edges.list()])
        self.assertEqual(counts_before, table_counts(stack.engine))


class StructuralModeTests(unittest.TestCase):
    def _graph_stack(self, **overrides):
        stack = make_stack(
            self,
            overrides={"search.semantic.enabled": False, **overrides},
        )
        start = make_node(
            stack.engine, title="结构起点", body="唯一结构搜索词", node_id="s-start", scene_id=stack.scene_id
        )
        up1 = make_node(
            stack.engine, title="直系上级", body="上级正文", node_id="s-up1", scene_id=stack.scene_id
        )
        top = make_node(
            stack.engine, title="顶层", body="顶层正文", node_id="s-top", scene_id=stack.scene_id
        )
        down = make_node(
            stack.engine, title="下级", body="下级正文", node_id="s-down", scene_id=stack.scene_id
        )
        related = make_node(
            stack.engine, title="相关节点", body="相关正文", node_id="s-related", scene_id=stack.scene_id
        )
        superseded = make_node(
            stack.engine, title="替代节点", body="替代正文", node_id="s-superseded", scene_id=stack.scene_id
        )
        add_structural(stack.engine, start.id, up1.id, "start-up1")
        add_structural(stack.engine, up1.id, top.id, "up1-top")
        add_structural(stack.engine, down.id, start.id, "down-start")
        stack.engine.edges.get_or_create_related(
            start.id, related.id, user_actor(), context(stack.engine, "op:rel")
        )
        stack.engine.edges.create_supersede(
            related.id, superseded.id, observation_evidence("sup"), user_actor(), context(stack.engine, "op:sup")
        )
        return stack, {
            "start": start,
            "up1": up1,
            "top": top,
            "down": down,
            "related": related,
            "superseded": superseded,
        }

    def test_structural_up_down_depth_and_no_related_or_supersede(self):
        stack, nodes = self._graph_stack()
        result = stack.service.query(stack.scene_id, "结构搜索词")
        by_id = {item["node_id"]: item for item in result["matches"]}
        self.assertEqual(
            set(by_id), {nodes["start"].id, nodes["up1"].id, nodes["top"].id, nodes["down"].id}
        )
        self.assertNotIn(nodes["related"].id, by_id)
        self.assertNotIn(nodes["superseded"].id, by_id)
        self.assertEqual(by_id[nodes["start"].id]["hit_channels"], ["keyword"])
        self.assertIn("structural", by_id[nodes["up1"].id]["hit_channels"])
        self.assertEqual(by_id[nodes["up1"].id]["hit_sources"], [])
        up_path = by_id[nodes["up1"].id]["structural_paths"][0]
        self.assertEqual(up_path["direction"], "up")
        self.assertEqual(up_path["hop_count"], 1)
        self.assertEqual(up_path["seed_node_id"], nodes["start"].id)
        self.assertAlmostEqual(up_path["score"], 0.8, places=9)
        top_path = by_id[nodes["top"].id]["structural_paths"][0]
        self.assertEqual(top_path["hop_count"], 2)
        self.assertAlmostEqual(top_path["score"], 0.64, places=9)
        down_path = by_id[nodes["down"].id]["structural_paths"][0]
        self.assertEqual(down_path["direction"], "down")
        self.assertAlmostEqual(down_path["score"], 0.3, places=9)
        self.assertIn("structural", result["retrieval"]["modes_used"])
        self.assertAlmostEqual(
            by_id[nodes["up1"].id]["score_components"]["structural"], 0.3 * 0.8, places=9
        )

        shallow = dataclasses.replace(stack.settings, structural_max_depth=1)
        shallow_service = RetrievalService(stack.engine, shallow, clock=stack.clock)
        shallow_result = shallow_service.query(stack.scene_id, "结构搜索词")
        shallow_ids = {item["node_id"] for item in shallow_result["matches"]}
        self.assertIn(nodes["up1"].id, shallow_ids)
        self.assertIn(nodes["down"].id, shallow_ids)
        self.assertNotIn(nodes["top"].id, shallow_ids)

        disabled = dataclasses.replace(stack.settings, structural_enabled=False)
        disabled_service = RetrievalService(stack.engine, disabled, clock=stack.clock)
        disabled_result = disabled_service.query(stack.scene_id, "结构搜索词")
        self.assertEqual(
            [item["node_id"] for item in disabled_result["matches"]], [nodes["start"].id]
        )
        self.assertNotIn("structural", disabled_result["retrieval"]["modes_used"])

    def test_structural_weight_and_direction_coefficients_change_scores(self):
        stack, nodes = self._graph_stack()
        heavier = dataclasses.replace(stack.settings, structural_weight=0.9)
        heavier_service = RetrievalService(stack.engine, heavier, clock=stack.clock)
        result = heavier_service.query(stack.scene_id, "结构搜索词")
        by_id = {item["node_id"]: item for item in result["matches"]}
        # up1 structural score 0.8 * 0.9 = 0.72 > start keyword base 0.5
        self.assertEqual(result["matches"][0]["node_id"], nodes["up1"].id)
        self.assertAlmostEqual(by_id[nodes["up1"].id]["score_components"]["structural"], 0.72, places=9)

        weighted_stack, weighted_nodes = self._graph_stack(
            **{
                "edge.structural.up_weight": 0.2,
                "edge.structural.down_weight": 0.9,
            }
        )
        weighted_result = weighted_stack.service.query(weighted_stack.scene_id, "结构搜索词")
        weighted_by_id = {item["node_id"]: item for item in weighted_result["matches"]}
        self.assertAlmostEqual(
            weighted_by_id[weighted_nodes["up1"].id]["structural_paths"][0]["coefficient"],
            0.2,
            places=9,
        )
        self.assertAlmostEqual(
            weighted_by_id[weighted_nodes["down"].id]["structural_paths"][0]["score"],
            0.9,
            places=9,
        )
        self.assertAlmostEqual(
            weighted_by_id[weighted_nodes["top"].id]["structural_paths"][0]["score"],
            0.04,
            places=9,
        )

    def test_structural_max_display_paths_truncates_paths_per_target(self):
        stack = make_stack(self, overrides={"search.semantic.enabled": False, "search.structural.max_display_paths": 1})
        first = make_node(stack.engine, title="入口一", body="双入口结构词", node_id="m-first", scene_id=stack.scene_id)
        second = make_node(stack.engine, title="入口二", body="双入口结构词", node_id="m-second", scene_id=stack.scene_id)
        target = make_node(stack.engine, title="汇聚目标", body="目标正文", node_id="m-target", scene_id=stack.scene_id)
        add_structural(stack.engine, first.id, target.id, "first-target")
        add_structural(stack.engine, second.id, target.id, "second-target")
        result = stack.service.query(stack.scene_id, "双入口结构词")
        match = next(item for item in result["matches"] if item["node_id"] == target.id)
        self.assertEqual(len(match["structural_paths"]), 1)
        self.assertEqual(match["structural_paths"][0]["hop_count"], 1)

        wider = dataclasses.replace(stack.settings, structural_max_display_paths=2)
        wider_service = RetrievalService(stack.engine, wider, clock=stack.clock)
        wider_result = wider_service.query(stack.scene_id, "双入口结构词")
        wider_match = next(item for item in wider_result["matches"] if item["node_id"] == target.id)
        self.assertEqual(len(wider_match["structural_paths"]), 2)


class AnchorBoundaryTests(unittest.TestCase):
    def test_only_single_anchor_switch_in_registry(self):
        registry = json.loads(
            (
                Path(__file__).resolve().parents[2]
                / "m2_memory_policy"
                / "parameters"
                / "registry.json"
            ).read_text(encoding="utf-8")
        )
        keys = {item["key"] for item in registry["keys"]}
        self.assertIn("inject.anchor_exclusion_enabled", keys)
        self.assertNotIn("anchor.exclude_from_recall", keys)

    def test_anchor_excluded_from_recall_but_used_as_structural_intermediary(self):
        stack = make_stack(self, overrides={"search.semantic.enabled": False})
        entry = make_node(
            stack.engine, title="锚点入口", body="锚点结构入口词", node_id="entry-node", scene_id=stack.scene_id
        )
        anchor_id = "anchor:v1:session:" + "b" * 32
        make_node(
            stack.engine,
            title="会话锚点",
            body="锚点独有内容",
            node_id=anchor_id,
            source_kind="system",
        )
        target = make_node(
            stack.engine, title="锚点后方目标", body="目标正文", node_id="target-node", scene_id=stack.scene_id
        )
        add_structural(stack.engine, entry.id, anchor_id, "entry-anchor")
        add_structural(stack.engine, anchor_id, target.id, "anchor-target")

        result = stack.service.query(stack.scene_id, "锚点结构入口词")
        ids = [item["node_id"] for item in result["matches"]]
        self.assertIn(target.id, ids)
        self.assertNotIn(anchor_id, ids)
        target_match = next(item for item in result["matches"] if item["node_id"] == target.id)
        self.assertEqual(
            target_match["structural_paths"][0]["node_ids"],
            [entry.id, anchor_id, target.id],
        )
        self.assertEqual(target_match["structural_paths"][0]["hop_count"], 2)
        self.assertIn("structural", result["retrieval"]["modes_used"])

        included_settings = dataclasses.replace(stack.settings, anchor_exclusion_enabled=False)
        included_service = RetrievalService(stack.engine, included_settings, clock=stack.clock)
        included = included_service.query(stack.scene_id, "锚点结构入口词")
        self.assertIn(anchor_id, [item["node_id"] for item in included["matches"]])

    def test_anchor_visible_to_propagation_port_but_not_recall(self):
        class RecordingPort:
            def __init__(self):
                self.graph_ids = []
                self.recall_flag = None
                self.seeds = None

            def propagate(self, *, query, seeds, graph_nodes, anchor_exclusion_enabled, query_id):
                self.graph_ids = [node.id for node in graph_nodes]
                self.recall_flag = anchor_exclusion_enabled
                self.seeds = dict(seeds)
                return {
                    "candidates": [
                        {"node_id": "reachable-node", "score": 0.4, "channels": ["related"], "sources": ["body"]}
                    ],
                    "degraded": False,
                    "degraded_level": "L0",
                    "assoc": {"iterations": 3, "converged": True, "budget_exhausted": False},
                }

        port = RecordingPort()
        stack = make_stack(
            self,
            overrides={"search.semantic.enabled": False},
        )
        stack.service = RetrievalService(
            stack.engine, stack.settings, clock=stack.clock, related_port=port
        )
        anchor_id = "anchor:v1:session:" + "c" * 32
        make_node(
            stack.engine,
            title="会话锚点",
            body="锚点传播正文",
            node_id=anchor_id,
            source_kind="system",
        )
        seed = make_node(
            stack.engine, title="关联种子", body="端口种子词", node_id="seed-node", scene_id=stack.scene_id
        )
        reachable = make_node(
            stack.engine, title="经锚点可达", body="目标正文", node_id="reachable-node", scene_id=stack.scene_id
        )
        result = stack.service.query(stack.scene_id, "端口种子词")
        self.assertIn(anchor_id, port.graph_ids)
        self.assertTrue(port.recall_flag)
        self.assertIn(seed.id, port.seeds)
        ids = [item["node_id"] for item in result["matches"]]
        self.assertIn(reachable.id, ids)
        self.assertNotIn(anchor_id, ids)
        match = next(item for item in result["matches"] if item["node_id"] == reachable.id)
        self.assertIn("related", match["hit_channels"])
        self.assertIn("related", result["retrieval"]["modes_used"])
        self.assertEqual(result["retrieval"]["degraded_level"], "L0")
        self.assertEqual(result["retrieval"]["assoc"]["iterations"], 3)

    def test_split_recall_and_graph_keeps_anchor_in_graph(self):
        class N:
            def __init__(self, identifier, status="active"):
                self.id = identifier
                self.status = status

        anchor = N("anchor:v1:global:" + "d" * 32)
        normal = N("node-normal")
        archived = N("node-archived", "archived")
        recall, graph = split_recall_and_graph(
            [anchor, normal, archived], anchor_exclusion_enabled=True
        )
        self.assertEqual([item.id for item in recall], ["node-normal"])
        self.assertEqual([item.id for item in graph], [anchor.id, "node-normal"])
        recall_off, graph_off = split_recall_and_graph(
            [anchor, normal, archived], anchor_exclusion_enabled=False
        )
        self.assertEqual([item.id for item in recall_off], [anchor.id, "node-normal"])
        self.assertEqual([item.id for item in graph_off], [anchor.id, "node-normal"])


if __name__ == "__main__":
    unittest.main()
