"""KU-PRD-C-6003: retrieval default top_k=30, explicit override, candidate separation, v5.0.0 scope."""

from __future__ import annotations

import unittest

from m1_memory_core.storage import NodeCreate
from m4_channels_hosts.mcp import ToolCatalog
from tests.m4.test_engine_wiring import EngineWiringTestBase

_TOKEN = "zzdefaultthirtyprobe"


class _RetrievalDefaultsBase(EngineWiringTestBase):
    def _insert_nodes(self, count):
        ids = []
        for index in range(count):
            body = (
                f"检索默认值探针正文{index:02d}：唯一检索词 {_TOKEN} 用于验证默认最多返回三十条、"
                "显式 top_k 覆盖默认以及候选池与最终结果条数分离。"
                + "补充正文长度，确保默认预览只返回短摘要而不下发完整正文内容。" * 4
            )
            source = {"kind": "uri", "uri": f"ref:{_TOKEN}:{index}"}
            ctx = self.facade.engine.issue_context(
                operation_id=self.facade.engine.id_factory.new("op"),
                actor=self.facade.actor,
            )
            node = self.facade.engine.nodes.insert(
                NodeCreate(
                    title=f"检索默认值探针节点{index:02d}",
                    body=body,
                    source_kind="agent",
                    source_refs=[source],
                    evidence=[{"kind": "citation", "source_ref": dict(source)}],
                    scene_id=self.scene_id,
                    type=("甲类" if index % 2 == 0 else None),
                ),
                ctx,
            )
            ids.append(node.id)
        return ids

    def _query(self, **arguments):
        payload = {"scene_id": self.scene_id, "query": _TOKEN}
        payload.update(arguments)
        return self.rpc.call("query_memory", payload)


class DefaultTopKThirtyTests(_RetrievalDefaultsBase):
    overrides = {
        "search.candidate.top_k": 60,
        "retrieval.writeback_terms_enabled": False,
    }

    def test_default_returns_at_most_30_and_explicit_top_k_overrides_without_content(self):
        ids = self._insert_nodes(40)
        meta = ToolCatalog.load(self.app.parameters).get("query_memory")
        self.assertIsNotNone(meta)
        self.assertEqual(meta.input["properties"]["top_k"]["default"], 30)

        is_error, default_view = self._query()
        self.assertFalse(is_error, default_view)
        self.assertFalse(default_view["empty"])
        self.assertEqual(len(default_view["matches"]), 30)
        self.assertEqual(default_view["retrieval"]["top_k"], 30)
        self.assertEqual(default_view["retrieval"]["result_top_k"], 30)
        self.assertEqual(default_view["retrieval"]["candidate_top_k"], 60)
        returned_ids = [match["node_id"] for match in default_view["matches"]]
        self.assertEqual(len(set(returned_ids)), 30)
        self.assertTrue(set(returned_ids) <= set(ids))
        scores = [float(match["score"]) for match in default_view["matches"]]
        self.assertEqual(scores, sorted(scores, reverse=True))
        # default include_content=false: matches carry preview/summary only, never the full body
        for match in default_view["matches"]:
            node = self.facade.engine.nodes.get(match["node_id"])
            self.assertIsNotNone(node)
            self.assertIn("content", match)
            self.assertNotEqual(match["content"], node.body)
            self.assertLess(len(match["content"]), len(node.body))

        is_error, explicit_five = self._query(top_k=5)
        self.assertFalse(is_error, explicit_five)
        self.assertEqual(len(explicit_five["matches"]), 5)
        self.assertEqual(explicit_five["retrieval"]["top_k"], 5)
        self.assertEqual(explicit_five["retrieval"]["result_top_k"], 5)
        self.assertEqual(explicit_five["retrieval"]["candidate_top_k"], 60)

        # explicit top_k above the default 30 (but within candidate pool) is honored, not clamped to 30
        is_error, explicit_45 = self._query(top_k=45)
        self.assertFalse(is_error, explicit_45)
        self.assertEqual(len(explicit_45["matches"]), 40)
        self.assertEqual(explicit_45["retrieval"]["top_k"], 45)
        self.assertEqual(explicit_45["retrieval"]["result_top_k"], 45)
        # fewer hits than top_k is returned as-is (no padding/backfill)
        self.assertLess(len(explicit_45["matches"]), 45)
        self.assertEqual(len({m["node_id"] for m in explicit_45["matches"]}), 40)

        is_error, full = self._query(top_k=2, include_content=True)
        self.assertFalse(is_error, full)
        self.assertEqual(len(full["matches"]), 2)
        node = self.facade.engine.nodes.get(full["matches"][0]["node_id"])
        self.assertEqual(full["matches"][0]["content"], node.body)
        self.assertIn(_TOKEN, full["matches"][0]["content"])

    def test_empty_result_is_explicit_and_top_k_input_is_validated(self):
        is_error, empty = self._query()
        self.assertFalse(is_error, empty)
        self.assertTrue(empty["empty"])
        self.assertEqual(empty["matches"], [])
        self.assertEqual(empty["message_code"], "no_matching_memory")
        self.assertEqual(empty["message"], "未找到匹配记忆")
        self.assertEqual(empty["retrieval"]["top_k"], 30)

        is_error, empty_explicit = self._query(top_k=5)
        self.assertFalse(is_error, empty_explicit)
        self.assertTrue(empty_explicit["empty"])
        self.assertEqual(empty_explicit["matches"], [])

        for bad in (0, -1, "5", True, 1.5):
            with self.subTest(top_k=bad):
                is_error, payload = self._query(top_k=bad)
                self.assertTrue(is_error, payload)
                self.assertEqual(payload["error"]["code"], "invalid_argument")

    def test_short_body_preview_equals_full_body_at_head_plus_tail_boundary(self):
        head = self.app.parameters.get_int("search.snippet.head_chars")
        tail = self.app.parameters.get_int("search.snippet.tail_chars")
        short_body = f"短正文 {_TOKEN} 预览边界验证：" + "短" * 20
        self.assertLessEqual(len(short_body), head + tail)
        source = {"kind": "uri", "uri": f"ref:{_TOKEN}:short"}
        ctx = self.facade.engine.issue_context(
            operation_id=self.facade.engine.id_factory.new("op"),
            actor=self.facade.actor,
        )
        node = self.facade.engine.nodes.insert(
            NodeCreate(
                title=f"短正文预览探针节点 {_TOKEN}",
                body=short_body,
                source_kind="agent",
                source_refs=[source],
                evidence=[{"kind": "citation", "source_ref": dict(source)}],
                scene_id=self.scene_id,
            ),
            ctx,
        )
        is_error, default_view = self._query()
        self.assertFalse(is_error, default_view)
        match = next(item for item in default_view["matches"] if item["node_id"] == node.id)
        # include_content=false returns the simple-tier preview; when the body is short
        # enough the head+tail preview is the full body (documented as-is in KU-PRD-C-6003).
        self.assertEqual(match["content"], short_body)
        is_error, full = self._query(include_content=True)
        self.assertFalse(is_error, full)
        full_match = next(item for item in full["matches"] if item["node_id"] == node.id)
        self.assertEqual(full_match["content"], short_body)


class CandidateResultSeparationTests(_RetrievalDefaultsBase):
    overrides = {
        "search.candidate.top_k": 8,
        "search.result.top_k": 5,
        "retrieval.writeback_terms_enabled": False,
    }

    def test_candidate_pool_is_distinct_from_result_top_k_and_does_not_pad(self):
        ids = self._insert_nodes(10)
        meta = ToolCatalog.load(self.app.parameters).get("query_memory")
        self.assertEqual(meta.input["properties"]["top_k"]["default"], 5)

        is_error, default_view = self._query()
        self.assertFalse(is_error, default_view)
        # candidate pool (8) does not change the result cap: default result top_k is 5
        self.assertEqual(len(default_view["matches"]), 5)
        self.assertEqual(default_view["retrieval"]["top_k"], 5)
        self.assertEqual(default_view["retrieval"]["result_top_k"], 5)
        self.assertEqual(default_view["retrieval"]["candidate_top_k"], 8)
        self.assertTrue(set(m["node_id"] for m in default_view["matches"]) <= set(ids))

        is_error, explicit = self._query(top_k=6)
        self.assertFalse(is_error, explicit)
        self.assertEqual(len(explicit["matches"]), 6)
        self.assertEqual(explicit["retrieval"]["result_top_k"], 6)
        self.assertEqual(explicit["retrieval"]["candidate_top_k"], 8)

        is_error, over_pool = self._query(top_k=10)
        self.assertFalse(is_error, over_pool)
        # result top_k=10 while the candidate pool (8) holds only 8 hits: no padding to top_k
        self.assertEqual(len(over_pool["matches"]), 8)
        self.assertEqual(over_pool["retrieval"]["result_top_k"], 10)
        self.assertEqual(over_pool["retrieval"]["candidate_top_k"], 8)


class ConfigurableTopKParametersTests(_RetrievalDefaultsBase):
    overrides = {
        "retrieval.writeback_terms_enabled": False,
        "search.result.top_k": 5,
        "search.result.max_top_k": 6,
        "search.candidate.top_k": 60,
    }

    def test_default_top_k_and_safety_limit_follow_parameters(self):
        self._insert_nodes(10)
        meta = ToolCatalog.load(self.app.parameters).get("query_memory")
        self.assertEqual(meta.input["properties"]["top_k"]["default"], 5)

        is_error, default_view = self._query()
        self.assertFalse(is_error, default_view)
        self.assertEqual(len(default_view["matches"]), 5)
        self.assertEqual(default_view["retrieval"]["top_k"], 5)

        is_error, max_allowed = self._query(top_k=6)
        self.assertFalse(is_error, max_allowed)
        self.assertEqual(len(max_allowed["matches"]), 6)
        self.assertEqual(max_allowed["retrieval"]["top_k"], 6)

        is_error, over_limit = self._query(top_k=7)
        self.assertTrue(is_error, over_limit)
        self.assertEqual(over_limit["error"]["code"], "invalid_argument")
        self.assertEqual(over_limit["error"]["details"]["parameter"], "top_k")
        self.assertEqual(over_limit["error"]["details"]["max_top_k"], 6)


if __name__ == "__main__":
    unittest.main()
