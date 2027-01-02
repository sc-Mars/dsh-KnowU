"""v5.1 integration closeout: real composition/facade/MCP wiring coverage."""

from __future__ import annotations

import json
import unittest

from m1_memory_core.storage import RelatedDeltaSpec
from tests.m4.test_engine_wiring import EngineWiringTestBase


class V51IntegrationCloseoutTests(EngineWiringTestBase):
    def _counts(self) -> tuple[int, int, int]:
        engine = self.facade.engine
        return (
            len(engine.nodes.list()),
            len(engine.edges.list()),
            len(engine.ledger.read_events()),
        )

    def test_log_search_is_callable_and_read_only_degraded_by_default(self) -> None:
        is_error, saved_payload = self._save_memory_rpc()
        self.assertFalse(is_error, saved_payload)
        node_id = saved_payload["card_id"]
        before = self._counts()
        is_error, payload = self.rpc.call("log_search", {"query": "日志检索"})
        self.assertFalse(is_error, payload)
        self.assertTrue(payload["ok"])
        self.assertTrue(payload["degraded"])
        self.assertIn("host_reader_unavailable", payload["degraded_reasons"])
        log_layer = payload["retrieval"]["log_layer"]
        self.assertEqual(log_layer["reason"], "host_reader_unavailable")
        self.assertEqual(log_layer["disabled_cause"], "capture_state_missing")
        self.assertEqual(log_layer["source_layer_label"], "原文层")
        self.assertEqual(payload["log_count"], 0)
        self.assertTrue(all(item.get("source_layer") == "memory" for item in payload["results"]))
        self.assertTrue(all(item.get("source_layer_label") == "记忆层" for item in payload["results"]))
        self.assertNotIn("query_id", payload)
        self.assertEqual(self._counts(), before)
        self.assertIsNotNone(self.facade.engine.nodes.get(node_id))

    def _save_memory_rpc(self):
        return self.rpc.call(
            "save_memory",
            {
                "title": "日志检索测试节点",
                "content": "日志检索测试节点的独立正文内容足够长。",
                "source_ref": "ref:log-search",
            },
        )

    def test_query_memory_exposes_seed_routing_and_low_weight_edges(self) -> None:
        _, a = self.rpc.call(
            "save_memory",
            {"title": "种子路由节点甲", "content": "种子路由测试正文甲，包含 token seedv51。", "source_ref": "ref:seed-a"},
        )
        _, b = self.rpc.call(
            "save_memory",
            {"title": "种子路由节点乙", "content": "种子路由测试正文乙，包含 token seedv51。", "source_ref": "ref:seed-b"},
        )
        is_error, hit = self.rpc.call("query_memory", {"query": "seedv51"})
        self.assertFalse(is_error, hit)
        routing = hit["retrieval"].get("seed_routing")
        self.assertIsInstance(routing, dict)
        self.assertIn("keyword", routing["routes"])
        self.assertIn("alias", routing["routes"])
        self.assertIn("semantic", routing["routes"])
        self.assertNotIn("low_weight_edges", hit)
        engine = self.facade.engine
        ctx = engine.issue_context(operation_id="op:v51-low", actor=self.facade.actor)
        edge = engine.edges.get_or_create_related(
            a["card_id"],
            b["card_id"],
            self.facade.actor,
            ctx,
            initial_deltas=[RelatedDeltaSpec("P", "+", 0.01, [{"kind": "observation", "note": "low"}])],
        )
        is_error, hit_reported = self.rpc.call(
            "query_memory", {"query": "seedv51", "include_low_weight": True}
        )
        self.assertFalse(is_error, hit_reported)
        entries = hit_reported.get("low_weight_edges")
        self.assertIsInstance(entries, list)
        self.assertIn(edge.id, [item.get("edge_id") for item in entries])

    def test_terms_port_writes_term_shell_and_p_link(self) -> None:
        _, saved = self.rpc.call(
            "save_memory",
            {"title": "抽词回写节点", "content": "抽词回写测试正文，包含唯一英文词 v51alpha。", "source_ref": "ref:term"},
        )
        is_error, hit = self.rpc.call("query_memory", {"query": "v51alpha"})
        self.assertFalse(is_error, hit)
        self.assertEqual(hit["matches"][0]["node_id"], saved["card_id"])
        writeback = hit["retrieval"].get("term_writeback")
        self.assertIsInstance(writeback, dict)
        self.assertFalse(writeback.get("skipped"))
        self.assertTrue(writeback.get("node_ids"))
        engine = self.facade.engine
        term_id = writeback["node_ids"][0]
        term_node = engine.nodes.get(term_id)
        self.assertIsNotNone(term_node)
        self.assertEqual(term_node.source_kind, "retrieval_event")
        edge = engine.edges.get_related_between(term_id, saved["card_id"])
        self.assertIsNotNone(edge)
        snapshot = engine.edges.get_snapshot(edge.id, engine.edge_params)
        self.assertGreater(snapshot.p, 0.0)

    def test_candidate_write_state_proposed_label_flow_and_consolidate(self) -> None:
        _, before_list = self.rpc.call("list_memory", {})
        before_total = before_list["total"]
        is_error, saved = self.rpc.call(
            "save_memory",
            {
                "write_state": "proposed",
                "title": "候选准入节点",
                "content": "候选准入节点的独立正文内容足够长。",
                "source_ref": "ref:candidate",
            },
        )
        self.assertFalse(is_error, saved)
        self.assertEqual(saved["status"], "pending")
        self.assertTrue(saved["candidate_id"])
        _, after_list = self.rpc.call("list_memory", {})
        self.assertEqual(after_list["total"], before_total)
        is_error, pending = self.rpc.call("label_pending", {})
        self.assertFalse(is_error, pending)
        self.assertIn(saved["candidate_id"], [item["candidate_id"] for item in pending["items"]])
        is_error, submitted = self.rpc.call(
            "label_submit",
            {"items": [{"candidate_id": saved["candidate_id"], "title": "候选准入节点（打标）"}]},
        )
        self.assertFalse(is_error, submitted)
        self.assertEqual(submitted["submitted"], 1)
        is_error, confirmed = self.rpc.call(
            "label_confirm",
            {"candidate_ids": [saved["candidate_id"]], "decision": "confirm", "user_confirmed": True},
        )
        self.assertFalse(is_error, confirmed)
        self.assertEqual(confirmed["confirmed"], 1)
        _, after_confirm = self.rpc.call("list_memory", {})
        self.assertEqual(after_confirm["total"], before_total + 1)
        is_error, status = self.rpc.call("memory_status", {})
        self.assertFalse(is_error, status)
        self.assertEqual(status["candidate_count"], 0)

        is_error, consolidated = self.rpc.call(
            "consolidate",
            {
                "session_id": "sess-consolidate",
                "turns": [{"turn_id": 1, "text": "结论：巩固管道会保留独立结论并记录来源。"}],
            },
        )
        self.assertFalse(is_error, consolidated)
        self.assertTrue(consolidated["triggered"])
        self.assertTrue(consolidated["job_id"])
        self.assertEqual(consolidated["status"], "done")
        exit_receipt = self.facade.on_exit()
        self.assertTrue(exit_receipt["ok"])
        self.assertTrue(exit_receipt["hooks"])
        self.assertTrue(exit_receipt["hooks"][0].get("persisted"))

    def test_memory_duplicate_check_and_maintenance_preview_callable(self) -> None:
        _, duplicate_saved = self.rpc.call(
            "save_memory",
            {"title": "查重测试节点", "content": "查重测试节点的独立正文内容足够长。", "source_ref": "ref:dup"},
        )
        is_error, duplicate = self.rpc.call(
            "memory_duplicate_check", {"title": "查重测试节点", "content": "查重测试节点的独立正文内容足够长。"}
        )
        self.assertFalse(is_error, duplicate)
        self.assertTrue(duplicate["ok"])
        self.assertTrue(duplicate["read_only"])
        self.assertIn(
            duplicate_saved["card_id"],
            [item.get("card_id") for item in duplicate["candidates"]],
        )
        is_error, preview = self.rpc.call("maintenance_preview", {"op": "duplicates"})
        self.assertFalse(is_error, preview)
        self.assertIn("ok", preview)

    def test_memory_feedback_production_path_silences_low_weight_edge(self) -> None:
        _, a = self.rpc.call(
            "save_memory",
            {"title": "静默测试节点甲", "content": "静默测试正文甲，包含 token silencev51。", "source_ref": "ref:sil-a"},
        )
        _, b = self.rpc.call(
            "save_memory",
            {"title": "静默测试节点乙", "content": "静默测试正文乙，包含 token silencev51。", "source_ref": "ref:sil-b"},
        )
        engine = self.facade.engine
        ctx = engine.issue_context(operation_id="op:v51-sil", actor=self.facade.actor)
        edge = engine.edges.get_or_create_related(
            a["card_id"],
            b["card_id"],
            self.facade.actor,
            ctx,
            initial_deltas=[
                RelatedDeltaSpec("A", "+", 0.04, [{"kind": "observation", "note": "seed a"}]),
                RelatedDeltaSpec("U", "+", 0.02, [{"kind": "event", "event_id": "seed-u"}]),
            ],
        )
        is_error, hit = self.rpc.call("query_memory", {"query": "silencev51"})
        self.assertFalse(is_error, hit)
        query_id = hit["query_id"]
        is_error, receipt = self.rpc.call(
            "memory_feedback",
            {
                "query_id": query_id,
                "tier": "T3",
                "tier_direction": "-",
                "used": [a["card_id"]],
                "evidence": "负向 A 证据",
            },
        )
        self.assertFalse(is_error, receipt)
        self.assertEqual(receipt["tier"], "T3")
        self.assertTrue(any(item["edge_id"] == edge.id for item in receipt["applied_edges"]))
        forgetting = receipt.get("forgetting") or {}
        self.assertIn(edge.id, [item["edge_id"] for item in forgetting.get("silenced") or []])
        snapshot = engine.edges.get_snapshot(edge.id, engine.edge_params)
        self.assertEqual((snapshot.u, snapshot.a, snapshot.p), (0.0, 0.0, 0.0))

    def test_relation_merge_split_and_maintenance_rollback_wired(self) -> None:
        _, a = self.rpc.call(
            "save_memory",
            {"title": "合并旧节点甲", "content": "合并旧节点甲的独立正文内容足够长。", "source_ref": "ref:m-a"},
        )
        _, b = self.rpc.call(
            "save_memory",
            {"title": "合并旧节点乙", "content": "合并旧节点乙的独立正文内容足够长。", "source_ref": "ref:m-b"},
        )
        preview = self.facade.invoke(
            "memory_merge",
            {
                "source_node_ids": [a["card_id"], b["card_id"]],
                "result": {"title": "合并结果节点", "content": "合并结果节点的独立正文内容足够长。"},
                "basis": "v5.1 集成测试合并",
                "preview": True,
            },
        )
        self.assertEqual(preview["status"], "preview")
        applied = self.facade.invoke(
            "memory_merge",
            {
                "source_node_ids": [a["card_id"], b["card_id"]],
                "result": {"title": "合并结果节点", "content": "合并结果节点的独立正文内容足够长。"},
                "basis": "v5.1 集成测试合并",
                "confirm": True,
                "confirm_token": preview["confirm_token"],
                "confirmed_by": "user:alice",
            },
        )
        self.assertEqual(applied["status"], "applied")
        engine = self.facade.engine
        self.assertEqual(engine.nodes.get(a["card_id"]).status, "archived")
        self.assertEqual(engine.nodes.get(b["card_id"]).status, "archived")
        rollback_preview = self.facade.invoke(
            "maintenance_preview", {"op": "rollback", "params": {"op_id": applied["operation_id"]}}
        )
        self.assertEqual(rollback_preview["status"], "preview")
        rolled = self.facade.invoke(
            "maintenance_apply",
            {
                "op": "rollback",
                "params": {"op_id": applied["operation_id"]},
                "confirm": True,
                "confirm_token": rollback_preview["confirm_token"],
                "confirmed_by": "user:alice",
            },
        )
        self.assertEqual(rolled["status"], "applied")
        self.assertEqual(engine.nodes.get(a["card_id"]).status, "active")
        self.assertEqual(engine.nodes.get(b["card_id"]).status, "active")

        _, c = self.rpc.call(
            "save_memory",
            {"title": "拆分源节点", "content": "拆分源节点的独立正文内容足够长，用于拆分测试。", "source_ref": "ref:s-c"},
        )
        split_preview = self.facade.invoke(
            "memory_split",
            {
                "source_node_id": c["card_id"],
                "parts": [
                    {"title": "拆分结果甲", "content": "拆分结果甲的独立正文内容足够长。"},
                    {"title": "拆分结果乙", "content": "拆分结果乙的独立正文内容足够长。"},
                ],
                "basis": "v5.1 集成测试拆分",
                "preview": True,
            },
        )
        self.assertEqual(split_preview["status"], "preview")
        split_applied = self.facade.invoke(
            "memory_split",
            {
                "source_node_id": c["card_id"],
                "parts": [
                    {"title": "拆分结果甲", "content": "拆分结果甲的独立正文内容足够长。"},
                    {"title": "拆分结果乙", "content": "拆分结果乙的独立正文内容足够长。"},
                ],
                "basis": "v5.1 集成测试拆分",
                "confirm": True,
                "confirm_token": split_preview["confirm_token"],
                "confirmed_by": "user:alice",
            },
        )
        self.assertEqual(split_applied["status"], "applied")
        self.assertEqual(engine.nodes.get(c["card_id"]).status, "archived")
        self.assertEqual(len(split_applied["result_node_ids"]), 2)

    def test_structural_maintenance_preview_and_history_backfill_preview_callable(self) -> None:
        _, a = self.rpc.call(
            "save_memory",
            {"title": "结构边父节点", "content": "结构边父节点的独立正文内容足够长。", "source_ref": "ref:st-a"},
        )
        _, b = self.rpc.call(
            "save_memory",
            {"title": "结构边子节点", "content": "结构边子节点的独立正文内容足够长。", "source_ref": "ref:st-b"},
        )
        preview = self.facade.invoke(
            "maintenance_preview",
            {
                "op": "structural",
                "params": {
                    "src_id": b["card_id"],
                    "dst_id": a["card_id"],
                    "evidence": [{"kind": "observation", "note": "v5.1 结构边测试"}],
                },
            },
        )
        self.assertEqual(preview["status"], "preview")
        self.assertTrue(preview["confirm_token"])
        is_error, backfill = self.rpc.call(
            "maintenance_preview", {"op": "history_backfill", "params": {}}
        )
        self.assertFalse(is_error, backfill)
        self.assertIn("ok", backfill)

    def test_save_memory_enqueues_consolidation_job(self) -> None:
        engine = self.facade.engine
        before = len(engine.consolidation_jobs.list())
        is_error, saved = self.rpc.call(
            "save_memory",
            {
                "title": "写后巩固入队节点",
                "content": "写后巩固入队节点的独立正文内容足够长。",
                "source_ref": "ref:auto-enqueue",
            },
        )
        self.assertFalse(is_error, saved)
        jobs = engine.consolidation_jobs.list()
        self.assertEqual(len(jobs), before + 1)
        newest = jobs[-1]
        self.assertEqual(newest.get("session_id"), "engine-test")
        self.assertTrue(newest.get("turns"))


if __name__ == "__main__":
    unittest.main()
