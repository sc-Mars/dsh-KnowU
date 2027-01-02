"""v5.1 query optimization / multi-term RRF shadow (KU-PRD-C-5761)."""

from __future__ import annotations

import dataclasses
import json
import tempfile
import unittest
from pathlib import Path

from m1_memory_core.retrieval import (
    TASK_KINDS,
    RetrievalService,
    analyze_query,
    extract_task_elements,
    rrf_fuse,
)
from m1_memory_core.retrieval.cache import (
    element_fingerprint,
    observation_term_fingerprint,
    query_fingerprint,
)
from m2_memory_policy.parameters import ParameterStore
from m2_memory_policy.retrieval import load_retrieval_settings
from tests.m1_memory_core.retrieval_test_support import make_node, make_stack


class QueryOptPureTests(unittest.TestCase):
    QUERY = "帮我检索 蓝色笔记本 必须 保留 管理员 风险"

    def test_six_task_labels_frozen(self):
        self.assertEqual(TASK_KINDS, ("意图", "动作", "对象", "约束", "角色", "风险"))

    def test_extract_fields_toggle_changes_elements_and_rewrites(self):
        full = extract_task_elements(self.QUERY, task_fields=TASK_KINDS, extract_enabled=True)
        self.assertEqual(tuple(full), TASK_KINDS)
        self.assertEqual(full["意图"], "帮我检索")
        self.assertEqual(full["约束"], "必须")
        self.assertEqual(full["角色"], "管理员")
        self.assertEqual(full["风险"], "风险")
        self.assertTrue(any(value for value in full.values()))

        only_intent = extract_task_elements(
            self.QUERY, task_fields=("意图",), extract_enabled=True
        )
        self.assertEqual(tuple(only_intent), ("意图",))
        self.assertEqual(only_intent["意图"], "帮我检索")

        disabled = extract_task_elements(
            self.QUERY, task_fields=TASK_KINDS, extract_enabled=False
        )
        self.assertTrue(all(value is None for value in disabled.values()))

        with_extract = analyze_query(
            self.QUERY,
            extract_enabled=True,
            task_fields=TASK_KINDS,
            max_rewrites=3,
            max_terms=8,
        )
        without_extract = analyze_query(
            self.QUERY,
            extract_enabled=False,
            task_fields=TASK_KINDS,
            max_rewrites=3,
            max_terms=8,
        )
        self.assertNotEqual(with_extract["rewrites"], without_extract["rewrites"])
        self.assertNotEqual(with_extract["terms"], without_extract["terms"])
        narrowed = analyze_query(
            self.QUERY,
            extract_enabled=True,
            task_fields=("意图",),
            max_rewrites=3,
            max_terms=8,
        )
        self.assertNotEqual(with_extract["terms"], narrowed["terms"])
        self.assertNotEqual(with_extract["rewrites"], narrowed["rewrites"])

    def test_max_rewrites_and_max_terms_are_enforced(self):
        one = analyze_query(
            self.QUERY,
            extract_enabled=True,
            task_fields=TASK_KINDS,
            max_rewrites=1,
            max_terms=2,
        )
        self.assertLessEqual(len(one["rewrites"]), 1)
        self.assertLessEqual(len(one["terms"]), 2)
        self.assertEqual(one["terms"][0], self.QUERY)
        three = analyze_query(
            self.QUERY,
            extract_enabled=True,
            task_fields=TASK_KINDS,
            max_rewrites=3,
            max_terms=8,
        )
        self.assertGreaterEqual(len(three["rewrites"]), 1)
        self.assertLessEqual(len(three["rewrites"]), 3)
        self.assertLessEqual(len(three["terms"]), 8)
        self.assertGreater(len(three["rewrites"]), len(one["rewrites"]))
        self.assertGreater(len(three["terms"]), len(one["terms"]))

    def test_rrf_k_changes_order(self):
        list_a = ["X", "f1", "f2", "f3", "Y"]
        list_b = ["f4", "f5", "f6", "f7", "Y", "f8", "f9", "f10", "f11", "X"]
        fused_60 = dict(rrf_fuse([list_a, list_b], k=60))
        fused_10 = dict(rrf_fuse([list_a, list_b], k=10))
        self.assertGreater(fused_60["Y"], fused_60["X"])
        self.assertGreater(fused_10["X"], fused_10["Y"])
        order_60 = [node for node, _ in rrf_fuse([list_a, list_b], k=60)]
        order_10 = [node for node, _ in rrf_fuse([list_a, list_b], k=10)]
        self.assertNotEqual(order_60.index("X"), order_10.index("X"))
        with self.assertRaises(ValueError):
            rrf_fuse([list_a], k=0)


class QueryOptServiceTests(unittest.TestCase):
    def _stack(self, **overrides):
        return make_stack(
            self,
            overrides={"search.semantic.enabled": False, **overrides},
        )

    def test_default_shadow_observe_does_not_change_recall(self):
        stack = self._stack(
            **{"search.query_opt.observe": True, "search.query_opt.enabled": False}
        )
        first = make_node(stack.engine, title="影子观测词一", body="影子观测词正文", node_id="shadow-a", scene_id=stack.scene_id)
        second = make_node(stack.engine, title="影子观测词二", body="影子观测词正文", node_id="shadow-b", scene_id=stack.scene_id)
        with_observe = stack.service.query(stack.scene_id, "影子观测词")
        records = stack.service.query_opt_observations()
        self.assertEqual(len(records), 1)
        self.assertEqual(records[0]["mode"], "shadow")
        self.assertEqual(tuple(records[0]["elements"]), TASK_KINDS)
        self.assertIn("terms", records[0])
        self.assertIn("rewrites", records[0])
        self.assertEqual(stack.service.observations()["query_opt_shadow_queries"], 1)
        log_path = stack.engine.logs_dir / "query-opt-observations.jsonl"
        self.assertTrue(log_path.is_file())
        self.assertEqual(len([line for line in log_path.read_text(encoding="utf-8").splitlines() if line]), 1)

        no_observe_settings = dataclasses.replace(stack.settings, query_opt_observe=False)
        no_observe_service = RetrievalService(stack.engine, no_observe_settings, clock=stack.clock)
        without_observe = no_observe_service.query(stack.scene_id, "影子观测词")
        self.assertEqual(with_observe["matches"], without_observe["matches"])
        self.assertEqual(
            [item["score"] for item in with_observe["matches"]],
            [item["score"] for item in without_observe["matches"]],
        )
        self.assertEqual(no_observe_service.query_opt_observations(), [])
        self.assertEqual(no_observe_service.observations()["query_opt_shadow_queries"], 0)
        self.assertEqual(
            len([line for line in log_path.read_text(encoding="utf-8").splitlines() if line]),
            1,
        )
        # baseline default (enabled=false, observe=true) matches the pre-optimization shape
        self.assertFalse(with_observe["retrieval"]["query_opt"]["enabled"])
        self.assertFalse(with_observe["retrieval"]["query_opt"]["rrf_applied"])
        self.assertEqual(
            {item["node_id"] for item in with_observe["matches"]}, {first.id, second.id}
        )

    def test_observe_false_produces_no_shadow_computation_or_log(self):
        stack = self._stack(
            **{"search.query_opt.observe": False, "search.query_opt.enabled": False}
        )
        make_node(stack.engine, title="无影子节点", body="无影词正文", scene_id=stack.scene_id)
        result = stack.service.query(stack.scene_id, "无影词")
        self.assertFalse(result["empty"])
        self.assertEqual(stack.service.query_opt_observations(), [])
        observations = stack.service.observations()
        self.assertEqual(observations["query_opt_shadow_queries"], 0)
        self.assertEqual(observations["query_opt_active_queries"], 0)
        self.assertFalse((stack.engine.logs_dir / "query-opt-observations.jsonl").exists())

    def test_shadow_record_carries_six_elements_and_rewrites(self):
        stack = self._stack(
            **{"search.query_opt.observe": True, "search.query_opt.enabled": False}
        )
        make_node(stack.engine, title="影子改写节点", body="影子改写正文", scene_id=stack.scene_id)
        query = "帮我检索 蓝色笔记本 必须 保留 管理员 风险"
        stack.service.query(stack.scene_id, query)
        records = stack.service.query_opt_observations()
        self.assertEqual(len(records), 1)
        record = records[0]
        self.assertEqual(record["mode"], "shadow")
        self.assertEqual(tuple(record["elements"]), TASK_KINDS)
        self.assertTrue(any(value["present"] for value in record["elements"].values()))
        self.assertGreater(record["rewrites"]["count"], 0)
        self.assertGreater(record["terms"]["count"], 0)
        self.assertEqual(record["schema_version"], 2)
        self.assertNotIn(query, json.dumps(record, ensure_ascii=False))
        log_path = stack.engine.logs_dir / "query-opt-observations.jsonl"
        log_bytes = log_path.read_bytes()
        self.assertNotIn(query.encode("utf-8"), log_bytes)
        payload = json.loads(log_bytes.decode("utf-8").splitlines()[0])
        self.assertEqual(payload["schema_version"], 2)
        self.assertEqual(payload["elements"], record["elements"])
        self.assertEqual(payload["terms"], record["terms"])
        self.assertEqual(payload["query"]["hash"], query_fingerprint(query)["hash"])

    def test_enabled_multi_term_rrf_and_k_change_scores(self):
        stack = self._stack()
        both = make_node(stack.engine, title="检索 策略", body="共同正文", node_id="rrf-both", scene_id=stack.scene_id)
        first = make_node(stack.engine, title="检索", body="单独正文", node_id="rrf-first", scene_id=stack.scene_id)
        second = make_node(stack.engine, title="策略", body="单独正文", node_id="rrf-second", scene_id=stack.scene_id)

        baseline = stack.service.query(stack.scene_id, "检索 策略")
        self.assertEqual({item["node_id"] for item in baseline["matches"]}, {both.id})

        enabled_settings = dataclasses.replace(
            stack.settings, query_opt_enabled=True, query_opt_observe=True
        )
        enabled_service = RetrievalService(stack.engine, enabled_settings, clock=stack.clock)
        enabled = enabled_service.query(stack.scene_id, "检索 策略")
        self.assertTrue(enabled["retrieval"]["query_opt"]["enabled"])
        self.assertTrue(enabled["retrieval"]["query_opt"]["rrf_applied"])
        self.assertEqual(
            {item["node_id"] for item in enabled["matches"]},
            {both.id, first.id, second.id},
        )
        record = enabled_service.query_opt_observations()[0]
        self.assertEqual(record["mode"], "active")
        self.assertIn(observation_term_fingerprint("检索")["hash"], record["terms"]["hashes"])
        self.assertIn(observation_term_fingerprint("策略")["hash"], record["terms"]["hashes"])
        self.assertGreater(record["rewrites"]["count"], 0)
        self.assertEqual(enabled_service.observations()["query_opt_active_queries"], 1)

        k10_settings = dataclasses.replace(stack.settings, query_opt_enabled=True, query_opt_observe=False, rrf_k=10)
        k10_service = RetrievalService(stack.engine, k10_settings, clock=stack.clock)
        k10 = k10_service.query(stack.scene_id, "检索 策略")
        component_60 = {
            item["node_id"]: item["score_components"]["keyword"] for item in enabled["matches"]
        }
        component_10 = {
            item["node_id"]: item["score_components"]["keyword"] for item in k10["matches"]
        }
        self.assertAlmostEqual(component_60[both.id], 0.5, places=9)
        self.assertAlmostEqual(component_10[both.id], 0.5, places=9)
        self.assertNotAlmostEqual(component_60[first.id], component_10[first.id], places=6)
        self.assertEqual(
            {item["node_id"] for item in k10["matches"]},
            {both.id, first.id, second.id},
        )

    def test_extract_toggle_and_task_fields_change_active_telemetry(self):
        stack = self._stack()
        make_node(stack.engine, title="帮我检索", body="蓝色笔记本", scene_id=stack.scene_id)
        query = "帮我检索 蓝色笔记本 必须 保留"
        enabled = dataclasses.replace(stack.settings, query_opt_enabled=True, query_opt_observe=True)
        service_full = RetrievalService(stack.engine, enabled, clock=stack.clock)
        service_full.query(stack.scene_id, query)
        rec_full = service_full.query_opt_observations()[0]
        self.assertEqual(tuple(rec_full["elements"]), TASK_KINDS)
        self.assertEqual(
            rec_full["elements"]["约束"],
            {
                "present": True,
                "hash": element_fingerprint("必须")["hash"],
                "length": element_fingerprint("必须")["length"],
            },
        )

        no_extract = RetrievalService(
            stack.engine,
            dataclasses.replace(enabled, query_opt_extract_enabled=False),
            clock=stack.clock,
        )
        no_extract.query(stack.scene_id, query)
        rec_no_extract = no_extract.query_opt_observations()[0]
        self.assertTrue(
            all(not value["present"] and value["hash"] is None for value in rec_no_extract["elements"].values())
        )
        self.assertNotEqual(rec_full["rewrites"], rec_no_extract["rewrites"])
        self.assertNotEqual(rec_full["terms"], rec_no_extract["terms"])

        narrow = RetrievalService(
            stack.engine,
            dataclasses.replace(enabled, query_opt_task_fields=("意图",)),
            clock=stack.clock,
        )
        narrow.query(stack.scene_id, query)
        rec_narrow = narrow.query_opt_observations()[0]
        self.assertEqual(tuple(rec_narrow["elements"]), ("意图",))
        self.assertNotEqual(rec_full["terms"], rec_narrow["terms"])

    def test_enabled_rrf_k_changes_match_order_with_controlled_multi_term_data(self):
        stack = self._stack(
            **{
                "search.query_opt.observe": False,
                "search.query_opt.max_terms": 2,
                "search.query_opt.per_term_top_k": 20,
            }
        )
        # Two retained terms ("甲 乙" and "甲") rank X/Y differently:
        # term "甲 乙": X rank 1, Y rank 5; term "甲": Y rank 5, X rank 13.
        # RRF k=60 puts Y first, k=10 puts X first.
        make_node(stack.engine, title="甲 乙 乙 乙 乙 乙 乙 乙 乙", body="aa", node_id="rrf-x", scene_id=stack.scene_id, op_id="op:rrf-x")
        make_node(stack.engine, title="甲 乙 甲 甲 甲", body="aaaa", node_id="rrf-y", scene_id=stack.scene_id, op_id="op:rrf-y")
        make_node(stack.engine, title="甲 乙 乙", body="aa", node_id="rrf-f1", scene_id=stack.scene_id, op_id="op:rrf-f1")
        make_node(stack.engine, title="甲 乙 乙 乙", body="aa", node_id="rrf-f2", scene_id=stack.scene_id, op_id="op:rrf-f2")
        make_node(stack.engine, title="甲 乙 乙 乙", body="aa", node_id="rrf-f3", scene_id=stack.scene_id, op_id="op:rrf-f3")
        for index in range(4):
            make_node(stack.engine, title="甲 甲 甲 甲 甲", body=f"b{index}", node_id=f"rrf-a{index}", scene_id=stack.scene_id, op_id=f"op:rrf-a{index}")
        for index in range(4, 8):
            make_node(stack.engine, title="甲 甲", body=f"c{index}", node_id=f"rrf-a{index}", scene_id=stack.scene_id, op_id=f"op:rrf-a{index}")
        for index in range(40):
            make_node(stack.engine, title=f"无关节点{index:02d}", body="nocontent", node_id=f"rrf-u{index:02d}", scene_id=stack.scene_id, op_id=f"op:rrf-u{index}")
        service_60 = RetrievalService(
            stack.engine,
            dataclasses.replace(stack.settings, query_opt_enabled=True, rrf_k=60),
            clock=stack.clock,
        )
        result_60 = service_60.query(stack.scene_id, "甲 乙")
        service_10 = RetrievalService(
            stack.engine,
            dataclasses.replace(stack.settings, query_opt_enabled=True, rrf_k=10),
            clock=stack.clock,
        )
        result_10 = service_10.query(stack.scene_id, "甲 乙")
        self.assertEqual(result_60["matches"][0]["node_id"], "rrf-y")
        self.assertEqual(result_10["matches"][0]["node_id"], "rrf-x")
        self.assertNotEqual(
            [item["node_id"] for item in result_60["matches"]],
            [item["node_id"] for item in result_10["matches"]],
        )

    def test_per_term_top_k_and_max_terms_are_effective(self):
        stack = self._stack()
        for index in range(4):
            make_node(
                stack.engine,
                title=f"检索引擎{index}",
                body="统一正文",
                node_id=f"term-{index}",
                op_id=f"op:term:{index}",
                scene_id=stack.scene_id,
            )
        enabled = dataclasses.replace(stack.settings, query_opt_enabled=True, query_opt_observe=False)
        wide_service = RetrievalService(stack.engine, enabled, clock=stack.clock)
        wide = wide_service.query(stack.scene_id, "检索")
        self.assertEqual(len(wide["matches"]), 4)

        narrow_service = RetrievalService(
            stack.engine,
            dataclasses.replace(enabled, query_opt_per_term_top_k=1),
            clock=stack.clock,
        )
        narrow = narrow_service.query(stack.scene_id, "检索")
        self.assertEqual(len(narrow["matches"]), 1)

        # max_terms=1 keeps only the original query term -> phrase match only
        stack2 = self._stack()
        make_node(stack2.engine, title="检索 策略", body="共同正文", node_id="mt-both", scene_id=stack2.scene_id)
        make_node(stack2.engine, title="检索", body="单独正文", node_id="mt-first", scene_id=stack2.scene_id)
        make_node(stack2.engine, title="策略", body="单独正文", node_id="mt-second", scene_id=stack2.scene_id)
        mt_service = RetrievalService(
            stack2.engine,
            dataclasses.replace(stack2.settings, query_opt_enabled=True, query_opt_observe=False, query_opt_max_terms=1),
            clock=stack2.clock,
        )
        mt_result = mt_service.query(stack2.scene_id, "检索 策略")
        self.assertEqual(
            [item["node_id"] for item in mt_result["matches"]], ["mt-both"]
        )

    def test_query_opt_and_t10_writeback_switches_are_isolated(self):
        root = Path(tempfile.mkdtemp(prefix="knowu-query-opt-config-"))
        self.addCleanup(lambda: __import__("shutil").rmtree(root, ignore_errors=True))
        path = root / "overrides.json"
        path.write_text(
            json.dumps({"schema_version": 1, "overrides": {"retrieval.writeback_terms_enabled": False}}),
            encoding="utf-8",
        )
        store = ParameterStore(path)
        try:
            self.assertFalse(store.get_bool("retrieval.writeback_terms_enabled"))
            self.assertFalse(store.get_bool("search.query_opt.enabled"))
            self.assertTrue(store.get_bool("search.query_opt.observe"))
            settings = load_retrieval_settings(store)
            self.assertFalse(settings.query_opt_enabled)
            self.assertTrue(settings.query_opt_observe)
        finally:
            store.close()
        path.write_text(
            json.dumps({"schema_version": 1, "overrides": {"search.query_opt.enabled": True}}),
            encoding="utf-8",
        )
        store2 = ParameterStore(path)
        try:
            self.assertTrue(store2.get_bool("search.query_opt.enabled"))
            self.assertTrue(store2.get_bool("retrieval.writeback_terms_enabled"))
            self.assertTrue(store2.get_bool("retrieval.writeback_terms_first_round_enabled"))
            settings2 = load_retrieval_settings(store2)
            self.assertTrue(settings2.query_opt_enabled)
        finally:
            store2.close()

        # runtime isolation: writing retrieval.writeback_terms_enabled off does not alter
        # default shadow behavior or defaults of query_opt (and vice versa).
        stack = make_stack(
            self,
            overrides={
                "search.semantic.enabled": False,
                "retrieval.writeback_terms_enabled": False,
            },
        )
        self.assertFalse(stack.settings.query_opt_enabled)
        self.assertTrue(stack.settings.query_opt_observe)
        self.assertEqual(stack.settings.query_opt_max_terms, 8)
        self.assertEqual(stack.settings.rrf_k, 60)


if __name__ == "__main__":
    unittest.main()
