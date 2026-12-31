"""Keyword/semantic retrieval, fusion, filters, top_k and derived-index behavior."""

from __future__ import annotations

import dataclasses
import sqlite3
import unittest

from m1_memory_core.retrieval import (
    CACHE_FILE_NAME,
    RetrievalError,
    RetrievalService,
    build_original_index_ref,
)
from m1_memory_core.storage import NodePatch
from tests.m1_memory_core.retrieval_test_support import (
    FakeEmbedder,
    context,
    make_node,
    make_pointer,
    make_reference_node,
    make_stack,
)


class KeywordRetrievalTests(unittest.TestCase):
    def _stack(self, **overrides):
        merged = {"search.semantic.enabled": False}
        merged.update(overrides)
        return make_stack(self, overrides=merged)

    def test_keyword_hit_sources_priority_and_no_full_content(self) -> None:
        stack = self._stack()
        host_text = "原文片段里有关键词命中"
        pointer = make_pointer(host_text)
        node = make_reference_node(
            stack.engine,
            title="节点标题",
            body="正文也有命中词",
            reference_text=host_text,
            pointer=pointer,
            scene_id=stack.scene_id,
        )
        result = stack.service.query(stack.scene_id, "命中")
        self.assertFalse(result["empty"])
        match = next(item for item in result["matches"] if item["node_id"] == node.id)
        self.assertEqual(match["hit_channels"], ["keyword"])
        self.assertEqual(match["hit_sources"], ["body", "reference_text"])
        self.assertEqual(match["simple_tier"]["source_field"], "reference_text")
        self.assertEqual(match["simple_tier"]["preview"], host_text)
        self.assertEqual(match["reference_pointers"], [pointer])
        self.assertTrue(match["has_body"])
        self.assertTrue(match["has_reference_text"])
        for forbidden in ("body", "reference_text", "content", "user_original_dialogue_background"):
            self.assertNotIn(forbidden, match)
        self.assertNotIn("matches", result.get("feedback_receipt", {}))
        title_result = stack.service.query(stack.scene_id, "节点标题")
        title_match = next(item for item in title_result["matches"] if item["node_id"] == node.id)
        self.assertIn("title", title_match["hit_sources"])
        self.assertEqual(title_match["simple_tier"]["source_field"], "reference_text")

    def test_word_node_with_empty_body_uses_title(self) -> None:
        stack = self._stack()
        node = make_node(
            stack.engine,
            title="孤词",
            body="",
            scene_id=stack.scene_id,
            source_kind="retrieval_event",
            source_refs=[{"kind": "event", "event_id": "event:1"}],
        )
        result = stack.service.query(stack.scene_id, "孤词")
        match = next(item for item in result["matches"] if item["node_id"] == node.id)
        self.assertEqual(match["simple_tier"]["source_field"], "title")
        self.assertFalse(match["has_body"])
        self.assertEqual(match["hit_sources"], ["title"])

    def test_cjk_and_english_literal_terms(self) -> None:
        stack = self._stack()
        node = make_node(
            stack.engine,
            title="Python 检索实现",
            body="bge-m3 模型配置",
            scene_id=stack.scene_id,
        )
        for query in ("检索", "python", "bge-m3", "模型配置"):
            result = stack.service.query(stack.scene_id, query)
            ids = [item["node_id"] for item in result["matches"]]
            self.assertIn(node.id, ids, query)
        empty = stack.service.query(stack.scene_id, "不存在的词xyz")
        self.assertTrue(empty["empty"])
        self.assertEqual(empty["matches"], [])
        self.assertEqual(empty["message"], "未找到匹配记忆")
        self.assertEqual(empty["message_code"], "no_matching_memory")
        self.assertEqual(empty["pending_related"], 0)
        self.assertRegex(empty["query_id"], r"^qid_[0-9a-f]{32}$")
        hit = stack.service.query(stack.scene_id, "检索")
        self.assertNotIn("message", hit)
        self.assertNotIn("message_code", hit)

    def test_type_label_never_affects_score(self) -> None:
        stack = self._stack()
        first = make_node(
            stack.engine, title="检索节点", body="相同正文", scene_id=stack.scene_id, type="项目"
        )
        second = make_node(
            stack.engine, title="检索节点", body="相同正文", scene_id=stack.scene_id, type="规范"
        )
        before = {
            item["node_id"]: item["score"]
            for item in stack.service.query(stack.scene_id, "检索节点")["matches"]
        }
        self.assertAlmostEqual(before[first.id], before[second.id])
        stack.engine.nodes.update(
            first.id,
            NodePatch(type="规范"),
            first.revision,
            context(stack.engine, "op:type-change"),
        )
        after = {
            item["node_id"]: item["score"]
            for item in stack.service.query(stack.scene_id, "检索节点")["matches"]
        }
        self.assertAlmostEqual(after[first.id], after[second.id])
        self.assertAlmostEqual(before[first.id], after[first.id])

    def test_archived_rejected_and_anchor_exclusion(self) -> None:
        stack = self._stack()
        active = make_node(stack.engine, title="可见词条", body="正文", scene_id=stack.scene_id)
        make_node(
            stack.engine,
            title="可见词条 归档",
            body="正文",
            scene_id=stack.scene_id,
            status="archived",
        )
        rejected = make_node(
            stack.engine,
            title="可见词条 拒绝",
            body="正文",
            scene_id=stack.scene_id,
            status="rejected",
        )
        result = stack.service.query(stack.scene_id, "可见词条")
        self.assertEqual([item["node_id"] for item in result["matches"]], [active.id])
        with self.assertRaises(RetrievalError) as ctx:
            stack.service.read_node(rejected.id)
        self.assertEqual(ctx.exception.code, "node_not_found")
        anchor_id = "anchor:v1:session:" + "a" * 32
        make_node(
            stack.engine,
            title="会话锚点",
            body="锚点唯一词",
            node_id=anchor_id,
            source_kind="system",
        )
        excluded = stack.service.query(stack.scene_id, "锚点唯一词")
        self.assertTrue(excluded["empty"])
        with self.assertRaises(RetrievalError):
            stack.service.read_node(anchor_id)

        included_stack = self._stack(**{"inject.anchor_exclusion_enabled": False})
        make_node(
            included_stack.engine,
            title="会话锚点",
            body="锚点唯一词",
            node_id=anchor_id,
            source_kind="system",
        )
        included = included_stack.service.query(included_stack.scene_id, "锚点唯一词")
        self.assertEqual([item["node_id"] for item in included["matches"]], [anchor_id])


class FusionTests(unittest.TestCase):
    def test_two_channel_dedup_fuses_score_once(self) -> None:
        embedder = FakeEmbedder(
            query_vector=[1.0, 0.0],
            doc_vectors={"双路命中": [0.8, 0.6]},
            default_vector=[0.0, 1.0],
        )
        stack = make_stack(
            self,
            embedder=embedder,
            overrides={
                "search.fusion.keyword_weight": 0.5,
                "search.fusion.semantic_weight": 0.5,
                "search.semantic.min_similarity": 0.35,
            },
        )
        node = make_node(
            stack.engine,
            title="双路命中",
            body="关键词 向量",
            scene_id=stack.scene_id,
        )
        result = stack.service.query(stack.scene_id, "关键词")
        matches = [item for item in result["matches"] if item["node_id"] == node.id]
        self.assertEqual(len(matches), 1)
        match = matches[0]
        self.assertEqual(match["hit_channels"], ["keyword", "semantic"])
        self.assertEqual(match["hit_sources"], ["title", "body"])
        self.assertAlmostEqual(match["score"], 0.5 * 1.0 + 0.5 * 0.8, places=6)
        self.assertEqual(match["simple_tier"]["retrieval_mode"], "keyword+semantic")
        self.assertEqual(result["retrieval"]["modes_used"], ["keyword", "semantic"])
        self.assertFalse(result["retrieval"]["degraded"])

    def test_weights_change_ranking_and_threshold_filters(self) -> None:
        def build(overrides):
            embedder = FakeEmbedder(
                query_vector=[1.0, 0.0],
                doc_vectors={"语义目标": [0.8, 0.6]},
                default_vector=[0.0, 1.0],
            )
            stack = make_stack(self, embedder=embedder, overrides=overrides)
            keyword_node = make_node(
                stack.engine,
                title="关键词专属",
                body="关键词命中",
                scene_id=stack.scene_id,
            )
            semantic_node = make_node(
                stack.engine,
                title="语义目标",
                body="仅向量近似",
                scene_id=stack.scene_id,
            )
            return stack, keyword_node, semantic_node

        stack_a, kw_a, sem_a = build(
            {
                "search.fusion.keyword_weight": 1.0,
                "search.fusion.semantic_weight": 1.0,
                "search.semantic.min_similarity": 0.35,
            }
        )
        result_a = stack_a.service.query(stack_a.scene_id, "关键词")
        self.assertEqual(
            [item["node_id"] for item in result_a["matches"]], [kw_a.id, sem_a.id]
        )
        self.assertAlmostEqual(result_a["matches"][0]["score"], 1.0)
        self.assertAlmostEqual(result_a["matches"][1]["score"], 0.8)

        stack_b, kw_b, sem_b = build(
            {
                "search.fusion.keyword_weight": 0.2,
                "search.fusion.semantic_weight": 1.0,
                "search.semantic.min_similarity": 0.35,
            }
        )
        result_b = stack_b.service.query(stack_b.scene_id, "关键词")
        self.assertEqual(
            [item["node_id"] for item in result_b["matches"]], [sem_b.id, kw_b.id]
        )
        self.assertAlmostEqual(result_b["matches"][0]["score"], 0.8)
        self.assertAlmostEqual(result_b["matches"][1]["score"], 0.2)

        stack_c, kw_c, sem_c = build(
            {
                "search.fusion.keyword_weight": 1.0,
                "search.fusion.semantic_weight": 1.0,
                "search.semantic.min_similarity": 0.9,
            }
        )
        result_c = stack_c.service.query(stack_c.scene_id, "关键词")
        self.assertEqual([item["node_id"] for item in result_c["matches"]], [kw_c.id])
        self.assertEqual(result_c["matches"][0]["hit_channels"], ["keyword"])


class TopKAndCacheTests(unittest.TestCase):
    def test_top_k_default_explicit_override_and_safety_limit(self) -> None:
        stack = make_stack(
            self,
            overrides={
                "search.semantic.enabled": False,
                "search.result.top_k": 2,
                "search.result.max_top_k": 6,
                "search.candidate.top_k": 5,
            },
        )
        for index in range(4):
            make_node(
                stack.engine,
                title=f"检索项{index}",
                body="同一个检索项正文",
                scene_id=stack.scene_id,
            )
        # explicit top_k overrides the default (2) and is not silently clamped to it
        explicit = stack.service.query(stack.scene_id, "检索项", top_k=4)
        self.assertEqual(len(explicit["matches"]), 4)
        self.assertEqual(explicit["retrieval"]["top_k"], 4)
        self.assertEqual(explicit["retrieval"]["result_top_k"], 4)
        self.assertEqual(explicit["retrieval"]["candidate_top_k"], 5)
        # exceeding the configurable safety limit is an explicit error, never a silent trim
        with self.assertRaises(RetrievalError) as ctx:
            stack.service.query(stack.scene_id, "检索项", top_k=7)
        self.assertEqual(ctx.exception.code, "invalid_argument")
        self.assertEqual(ctx.exception.details["parameter"], "top_k")
        self.assertEqual(ctx.exception.details["max_top_k"], 6)
        self.assertRegex(ctx.exception.details["query_id"], r"^qid_[0-9a-f]{32}$")
        one = stack.service.query(stack.scene_id, "检索项", top_k=1)
        self.assertEqual(len(one["matches"]), 1)
        self.assertEqual(one["retrieval"]["top_k"], 1)
        default = stack.service.query(stack.scene_id, "检索项")
        self.assertEqual(len(default["matches"]), 2)
        self.assertEqual(default["retrieval"]["top_k"], 2)
        self.assertEqual(default["retrieval"]["result_top_k"], 2)
        for bad in (0, -1, 1.5, True, "2"):
            with self.assertRaises(RetrievalError) as ctx:
                stack.service.query(stack.scene_id, "检索项", top_k=bad)
            self.assertEqual(ctx.exception.code, "invalid_argument")
            self.assertRegex(ctx.exception.details["query_id"], r"^qid_[0-9a-f]{32}$")

    def test_query_id_unique_and_errors_carry_query_id(self) -> None:
        stack = make_stack(self, overrides={"search.semantic.enabled": False})
        first = stack.service.query(stack.scene_id, "无结果查询词")
        second = stack.service.query(stack.scene_id, "无结果查询词")
        self.assertNotEqual(first["query_id"], second["query_id"])
        with self.assertRaises(RetrievalError) as ctx:
            stack.service.query(stack.scene_id, "   ")
        self.assertEqual(ctx.exception.code, "invalid_query")
        self.assertRegex(ctx.exception.details["query_id"], r"^qid_[0-9a-f]{32}$")
        with self.assertRaises(RetrievalError) as ctx:
            stack.service.query("scene:missing", "术语")
        self.assertEqual(ctx.exception.code, "scene_not_found")

    def test_cache_is_separate_and_corruption_raises_unavailable(self) -> None:
        stack = make_stack(self, overrides={"search.semantic.enabled": False})
        node = make_node(stack.engine, title="缓存节点", body="缓存正文", scene_id=stack.scene_id)
        stack.service.query(stack.scene_id, "缓存节点")
        self.assertEqual(stack.service.cache_path.name, CACHE_FILE_NAME)
        self.assertNotEqual(stack.service.cache_path, stack.engine.db_path)
        connection = sqlite3.connect(str(stack.engine.db_path))
        try:
            tables = {
                row[0]
                for row in connection.execute("SELECT name FROM sqlite_master WHERE type='table'")
            }
        finally:
            connection.close()
        for forbidden in ("doc_fts", "node_vectors", "reference_index", "query_actions", "query_pending"):
            self.assertNotIn(forbidden, tables)
        self.assertTrue(stack.service.cache_path.is_file())
        stack.service.cache_path.write_bytes(b"not a sqlite database")
        with self.assertRaises(RetrievalError) as ctx:
            stack.service.query(stack.scene_id, "缓存节点")
        self.assertEqual(ctx.exception.code, "retrieval_unavailable")
        self.assertEqual(stack.engine.nodes.get(node.id).title, "缓存节点")

    def test_rebuild_indexes_restores_cache_without_touching_nodes(self) -> None:
        stack = make_stack(self, overrides={"search.semantic.enabled": False})
        host_text = "重建用原文片段"
        pointer = make_pointer(host_text)
        node = make_reference_node(
            stack.engine,
            title="重建节点",
            body="重建正文",
            reference_text=host_text,
            pointer=pointer,
            scene_id=stack.scene_id,
        )
        before = stack.engine.nodes.get(node.id).to_dict()
        stack.service.query(stack.scene_id, "重建节点")
        cache = stack.service.cache_path
        for suffix in ("", "-wal", "-shm"):
            candidate = cache.with_name(cache.name + suffix)
            if candidate.exists():
                candidate.unlink()
        report = stack.service.rebuild_indexes()
        self.assertGreaterEqual(report["fts_rows"], 1)
        self.assertGreaterEqual(report["reference_rows"], 1)
        result = stack.service.query(stack.scene_id, "重建节点")
        self.assertEqual([item["node_id"] for item in result["matches"]], [node.id])
        self.assertEqual(stack.engine.nodes.get(node.id).to_dict(), before)
        connection = sqlite3.connect(str(cache))
        try:
            row = connection.execute(
                "SELECT ref_sha256 FROM reference_index WHERE node_id = ?", (node.id,)
            ).fetchone()
        finally:
            connection.close()
        self.assertIsNotNone(row)
        self.assertEqual(row[0], pointer["sha256"])
        self.assertEqual(node.original_index_refs, (build_original_index_ref(pointer),))

    def test_service_uses_injected_settings_without_rewiring_code(self) -> None:
        stack = make_stack(self, overrides={"search.semantic.enabled": False})
        node = make_node(stack.engine, title="abcdefg", body="abcdefg", scene_id=stack.scene_id)
        first = stack.service.query(stack.scene_id, "abcdefg")
        self.assertEqual(first["matches"][0]["simple_tier"]["preview"], "abcdefg")
        settings = dataclasses.replace(
            stack.settings,
            snippet_head_chars=2,
            snippet_tail_chars=2,
        )
        rotated = RetrievalService(
            stack.engine, settings, clock=stack.clock
        )
        second = rotated.query(stack.scene_id, "abcdefg")
        match = next(item for item in second["matches"] if item["node_id"] == node.id)
        self.assertEqual(match["simple_tier"]["preview"], "ab\u2026fg")

    def test_cross_scene_factor_default_wired_and_override_applied_once(self) -> None:
        stack = make_stack(self, overrides={"search.semantic.enabled": False})
        other_scene = stack.engine.scenes.bind_workspace(
            str(stack.root / "workspace-other"), context(stack.engine, "op:scene-other")
        )
        same = make_node(
            stack.engine, title="跨场景词", body="同样正文", scene_id=stack.scene_id
        )
        other = make_node(
            stack.engine,
            title="跨场景词",
            body="同样正文",
            scene_id=other_scene.scene_id,
        )
        general = make_node(
            stack.engine, title="跨场景词", body="同样正文", scene_id=None
        )
        base_scores = {
            item["node_id"]: item["score"]
            for item in stack.service.query(stack.scene_id, "跨场景词")["matches"]
        }
        # v5.1: scene.cross_scene_weight_factor is enabled with registry default 0.8;
        # legacy direct calls without scene_scope apply it once to other-scene nodes.
        self.assertAlmostEqual(base_scores[other.id], base_scores[same.id] * 0.8)
        self.assertAlmostEqual(base_scores[same.id], base_scores[general.id])
        weighted_settings = dataclasses.replace(
            stack.settings, cross_scene_weight_factor=0.5
        )
        weighted = RetrievalService(
            stack.engine, weighted_settings, clock=stack.clock
        )
        scores = {
            item["node_id"]: item["score"]
            for item in weighted.query(stack.scene_id, "跨场景词")["matches"]
        }
        self.assertAlmostEqual(scores[other.id] * 2.0, scores[same.id], places=6)
        self.assertAlmostEqual(scores[general.id], scores[same.id])


if __name__ == "__main__":
    unittest.main()
