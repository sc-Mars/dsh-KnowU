"""End-to-end memory_feedback v5.1 tests over the real engine (receipt, persistence, retry, handlers)."""

from __future__ import annotations

import json
import types
import unittest

from composition import build_runtime
from m2_memory_policy.feedback import HistoryBackfillService
from m4_channels_hosts.engine.feedback_tools import FeedbackTools, HistoryBackfillTools
from m4_channels_hosts.mcp import ToolError
from tests.m4.test_engine_wiring import EngineWiringTestBase, _Rpc


class FeedbackRealEngineTests(EngineWiringTestBase):
    overrides = {
        "note_taking.max_writes_per_turn": 20,
        "note_taking.max_writes_per_session": 50,
    }

    def _save_distinct(self, title: str, body_suffix: str = "") -> str:
        is_error, saved = self._save(title=title, content=self.body + body_suffix)
        self.assertFalse(is_error, saved)
        self.assertEqual(saved.get("status"), "active")
        return saved["card_id"]

    def _related(self, a: str, b: str):
        ctx = self.facade.engine.issue_context(operation_id="op:test-rel", actor=self.facade.actor)
        return self.facade.engine.edges.get_or_create_related(a, b, self.facade.actor, ctx)

    def _feedback(self, rpc, scene, query_id, **fields):
        arguments = {"scene_id": scene, "query_id": query_id, "unused": [], "rejected": []}
        arguments.update(fields)
        return rpc.call("memory_feedback", arguments)

    def test_legacy_helped_receipt_and_ledger_row(self):
        node1 = self._save_distinct("集成反馈节点甲")
        node2 = self._save_distinct("集成反馈节点乙", "（第二段独立正文内容）")
        edge = self._related(node1, node2)
        is_error, hit = self._query()
        self.assertFalse(is_error, hit)
        query_id = hit["query_id"]
        self.assertIn(node1, [match["card_id"] for match in hit["matches"]])
        before = self.facade.engine.nodes.get(node1)
        is_error, receipt = self._feedback(
            self.rpc,
            self.scene_id,
            query_id,
            used=[node1],
            effect="helped",
            evidence="用户明确采纳",
        )
        self.assertFalse(is_error, receipt)
        self.assertTrue(receipt["ok"])
        self.assertEqual(receipt["tier"], "T2")
        self.assertEqual(receipt["effect"], "helped")
        self.assertFalse(receipt["observe_only"])
        self.assertFalse(receipt["idempotent_replay"])
        self.assertEqual(receipt["duplicate"], 0)
        self.assertFalse(receipt["correction_required"])
        self.assertEqual(receipt["supersede_candidate_node_ids"], [])
        self.assertTrue(receipt["ledger_event_id"])
        self.assertTrue(receipt["applied_edges"])
        # v5.1 may also attribute the T10 query-term P edges created for the same
        # query; the explicitly seeded related edge must be among the applied set.
        applied = next(
            (item for item in receipt["applied_edges"] if item["edge_id"] == edge.id),
            None,
        )
        self.assertIsNotNone(applied, receipt["applied_edges"])
        self.assertEqual(applied["edge_id"], edge.id)
        self.assertEqual(applied["channel"], "U")
        self.assertEqual(applied["direction"], "+")
        self.assertAlmostEqual(applied["magnitude"], 0.06, places=9)
        self.assertEqual(receipt["warnings"], [])
        self.assertIn("coverage", receipt)
        self.assertEqual(receipt["coverage"]["exposed_count"], len(hit["matches"]))
        self.assertEqual(receipt["coverage"]["attributed_count"], 1)
        # node untouched; ledger row exists; edge channel updated
        after = self.facade.engine.nodes.get(node1)
        self.assertEqual((after.body, after.revision, after.scene_id), (before.body, before.revision, before.scene_id))
        rows = self.facade.engine.feedback.list()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["tier"], "T2")
        self.assertEqual(rows[0]["effect"], "helped")
        self.assertEqual(rows[0]["event_id"], receipt["ledger_event_id"])
        self.assertEqual(rows[0]["scene_id"], self.scene_id)
        snapshot = self.facade.engine.edges.get_snapshot(edge.id, self.facade.engine.edge_params)
        self.assertAlmostEqual(snapshot.u, 0.06, places=9)
        lines = self.bundle.ledger_path.read_text(encoding="utf-8").strip().splitlines()
        self.assertEqual(len(lines), 1)
        mirror = json.loads(lines[0])
        self.assertEqual(mirror["tier"], "T2")
        self.assertEqual(mirror["ledger_event_id"], receipt["ledger_event_id"])
        self.assertEqual(mirror["used"], [node1])

    def test_tier_extension_and_missing_tier_effect_invalid(self):
        node1 = self._save_distinct("层级扩展节点甲")
        node2 = self._save_distinct("层级扩展节点乙", "（补充独立正文）")
        edge = self._related(node1, node2)
        ctx = self.facade.engine.issue_context(operation_id="op:seed-a", actor=self.facade.actor)
        self.facade.engine.edges.append_related_delta(
            edge.id,
            "A",
            "+",
            0.12,
            [{"kind": "observation", "note": "seed A"}],
            self.facade.actor,
            self.facade.engine.edge_params,
            ctx,
        )
        is_error, hit = self._query()
        query_id = hit["query_id"]
        feedback = self.bundle.dispatcher._feedback
        # explicit tier=T3 with direction "-" and evidence (bypasses the legacy tool schema
        # which T-1834 updates; the handler/service path itself accepts the additive fields)
        receipt = feedback.process(
            {
                "scene_id": self.scene_id,
                "query_id": query_id,
                "used": [node1],
                "unused": [],
                "rejected": [],
                "tier": "T3",
                "tier_direction": "-",
                "evidence": "核对后认为该条不准确",
            },
            session_id="engine-test",
        )
        self.assertEqual(receipt["tier"], "T3")
        self.assertEqual(receipt["effect"], "referenced")
        self.assertEqual(receipt["direction"], "-")
        self.assertAlmostEqual(receipt["applied_edges"][0]["magnitude"], 0.04, places=9)
        snapshot = self.facade.engine.edges.get_snapshot(edge.id, self.facade.engine.edge_params)
        self.assertAlmostEqual(snapshot.a, 0.08, places=9)
        # explicit tier wins over a conflicting legacy effect
        tier_wins = feedback.process(
            {
                "scene_id": self.scene_id,
                "query_id": query_id,
                "used": [node1],
                "unused": [],
                "rejected": [],
                "effect": "wrong",
                "tier": "T2",
            },
            session_id="engine-test",
        )
        self.assertEqual((tier_wins["tier"], tier_wins["effect"]), ("T2", "helped"))
        # both tier and effect missing -> invalid_argument with zero state change
        rows_before = len(self.facade.engine.feedback.list())
        with self.assertRaises(ToolError) as ctx_err:
            feedback.process(
                {"scene_id": self.scene_id, "query_id": query_id, "used": [node1], "unused": [], "rejected": []},
                session_id="engine-test",
            )
        self.assertEqual(ctx_err.exception.code, "invalid_argument")
        self.assertEqual(len(self.facade.engine.feedback.list()), rows_before)

    def test_persistent_idempotency_and_exposure_survive_runtime_restart(self):
        node1 = self._save_distinct("重启幂等节点甲")
        node2 = self._save_distinct("重启幂等节点乙", "（补充独立正文）")
        edge = self._related(node1, node2)
        is_error, hit = self._query()
        self.assertFalse(is_error, hit)
        query_id = hit["query_id"]
        args = {
            "scene_id": self.scene_id,
            "query_id": query_id,
            "used": [node1],
            "effect": "helped",
            "evidence": "跨重启幂等",
            "idempotency_key": "idem-restart-0001",
        }
        is_error, first = self.rpc.call("memory_feedback", args)
        self.assertFalse(is_error, first)
        self.assertFalse(first["idempotent_replay"])
        self.assertEqual(len(self.facade.engine.feedback.list()), 1)
        snapshot1 = self.facade.engine.edges.get_snapshot(edge.id, self.facade.engine.edge_params)
        self.assertAlmostEqual(snapshot1.u, 0.06, places=9)
        exposures_path = self.bundle.ledger_path.parent / "exposures.jsonl"
        self.assertTrue(exposures_path.is_file())
        self.assertIn("register", exposures_path.read_text(encoding="utf-8"))
        # rebuild runtime over the same app/facade: fresh in-memory caches and exposure registry
        bundle2 = build_runtime(self.app, self.facade)
        rpc2 = _Rpc(bundle2.dispatcher, caller=self.rpc.caller)
        is_error, replay = rpc2.call("memory_feedback", args)
        self.assertFalse(is_error, replay)
        self.assertTrue(replay["idempotent_replay"])
        self.assertEqual(replay["duplicate"], 1)
        self.assertEqual(replay["recorded"], first["recorded"])
        self.assertEqual(replay["ledger_event_id"], first["ledger_event_id"])
        self.assertEqual(len(self.facade.engine.feedback.list()), 1)
        snapshot2 = self.facade.engine.edges.get_snapshot(edge.id, self.facade.engine.edge_params)
        self.assertAlmostEqual(snapshot2.u, 0.06, places=9)
        self.assertEqual(len(bundle2.ledger_path.read_text(encoding="utf-8").strip().splitlines()), 1)
        # a genuinely new request on the restarted runtime still accepts the persisted exposure
        is_error, fresh = rpc2.call(
            "memory_feedback",
            {
                "scene_id": self.scene_id,
                "query_id": query_id,
                "used": [node1],
                "effect": "helped",
                "evidence": "第二次独立反馈",
            },
        )
        self.assertFalse(is_error, fresh)
        self.assertFalse(fresh["idempotent_replay"])
        self.assertEqual(len(self.facade.engine.feedback.list()), 2)
        snapshot3 = self.facade.engine.edges.get_snapshot(edge.id, self.facade.engine.edge_params)
        self.assertAlmostEqual(snapshot3.u, 0.12, places=9)

    def test_bounded_retry_and_mirror_failure_warning(self):
        node1 = self._save_distinct("重试节点甲")
        node2 = self._save_distinct("重试节点乙", "（补充独立正文）")
        edge = self._related(node1, node2)
        is_error, hit = self._query()
        query_id = hit["query_id"]
        service = self.facade.write_service
        original = type(service).apply_feedback
        calls = {"n": 0}

        def flaky(self_, event, *, actor, operation_id=None):
            calls["n"] += 1
            if calls["n"] == 1:
                raise RuntimeError("transient engine failure")
            return original(self_, event, actor=actor, operation_id=operation_id)

        service.apply_feedback = types.MethodType(flaky, service)
        try:
            is_error, receipt = self._feedback(
                self.rpc, self.scene_id, query_id, used=[node1], effect="helped", evidence="有界重试"
            )
        finally:
            del service.apply_feedback
        self.assertFalse(is_error, receipt)
        self.assertEqual(calls["n"], 2)  # 1 initial attempt + retry_max(1)
        self.assertEqual(len(self.facade.engine.feedback.list()), 1)
        snapshot = self.facade.engine.edges.get_snapshot(edge.id, self.facade.engine.edge_params)
        self.assertAlmostEqual(snapshot.u, 0.06, places=9)

        def boom(*args, **kwargs):
            raise RuntimeError("engine down")

        service.apply_feedback = types.MethodType(boom, service)
        rows_before = len(self.facade.engine.feedback.list())
        try:
            is_error, failed = self._feedback(
                self.rpc, self.scene_id, query_id, used=[node1], effect="helped", evidence="最终失败"
            )
        finally:
            del service.apply_feedback
        self.assertTrue(is_error)
        self.assertEqual(failed["error"]["code"], "feedback_failed")
        self.assertEqual(failed["error"]["details"]["attempts"], 2)
        self.assertEqual(len(self.facade.engine.feedback.list()), rows_before)
        snapshot = self.facade.engine.edges.get_snapshot(edge.id, self.facade.engine.edge_params)
        self.assertAlmostEqual(snapshot.u, 0.06, places=9)

        feedback_service = self.bundle.dispatcher._feedback
        ledger = feedback_service._ledger

        def fail_mirror(entry):
            raise OSError("disk full")

        ledger.append = fail_mirror
        try:
            is_error, mirrored = self._feedback(
                self.rpc, self.scene_id, query_id, used=[node1], effect="helped", evidence="镜像失败"
            )
        finally:
            del ledger.append
        self.assertFalse(is_error, mirrored)
        self.assertTrue(mirrored["ok"])
        self.assertIn("ledger_mirror_failed", mirrored["warnings"])
        self.assertEqual(len(self.facade.engine.feedback.list()), rows_before + 1)
        snapshot = self.facade.engine.edges.get_snapshot(edge.id, self.facade.engine.edge_params)
        self.assertAlmostEqual(snapshot.u, 0.12, places=9)
        self.assertGreaterEqual(feedback_service.stats()["ledger_mirror_failures"], 1)
        self.assertEqual(len(self.bundle.ledger_path.read_text(encoding="utf-8").strip().splitlines()), 1)

    def test_t1_correction_required_receipt_and_no_auto_supersede(self):
        node1 = self._save_distinct("纠正节点甲")
        node2 = self._save_distinct("纠正节点乙", "（补充独立正文）")
        self._related(node1, node2)
        is_error, hit = self._query()
        query_id = hit["query_id"]
        is_error, receipt = self._feedback(
            self.rpc,
            self.scene_id,
            query_id,
            used=[node1],
            effect="wrong",
            reason="用户否定该结论",
        )
        self.assertFalse(is_error, receipt)
        self.assertEqual(receipt["tier"], "T1")
        self.assertTrue(receipt["correction_required"])
        self.assertEqual(receipt["supersede_candidate_node_ids"], [node1])
        self.assertEqual(self.facade.engine.edges.list(edge_type="supersede"), ())
        row = self.facade.engine.feedback.list()[-1]
        self.assertTrue(row["attribution"]["correction_required"])
        self.assertEqual(row["attribution"]["supersede_candidate_node_ids"], [node1])
        self.assertEqual(self.facade.engine.nodes.get(node1).body, self.body)

    def test_a_channel_requires_real_evidence_not_reason(self):
        node1 = self._save_distinct("证据节点甲")
        node2 = self._save_distinct("证据节点乙", "（补充独立正文）")
        edge = self._related(node1, node2)
        ctx = self.facade.engine.issue_context(operation_id="op:seed-a", actor=self.facade.actor)
        self.facade.engine.edges.append_related_delta(
            edge.id,
            "A",
            "+",
            0.05,
            [{"kind": "observation", "note": "seed A"}],
            self.facade.actor,
            self.facade.engine.edge_params,
            ctx,
        )
        is_error, hit = self._query()
        query_id = hit["query_id"]
        feedback = self.bundle.dispatcher._feedback
        rows_before = len(self.facade.engine.feedback.list())
        with self.assertRaises(ToolError) as ctx_err:
            feedback.process(
                {
                    "scene_id": self.scene_id,
                    "query_id": query_id,
                    "used": [node1],
                    "unused": [],
                    "rejected": [],
                    "tier": "T4",
                    "reason": "only-a-reason",
                },
                session_id="engine-test",
            )
        self.assertEqual(ctx_err.exception.code, "invalid_argument")
        self.assertEqual(ctx_err.exception.details["engine_code"], "E_CHANNEL_EVIDENCE_REQUIRED")
        self.assertEqual(len(self.facade.engine.feedback.list()), rows_before)
        snapshot = self.facade.engine.edges.get_snapshot(edge.id, self.facade.engine.edge_params)
        self.assertAlmostEqual(snapshot.a, 0.05, places=9)
        # the same request with a real evidence string applies A+0.02
        receipt = feedback.process(
            {
                "scene_id": self.scene_id,
                "query_id": query_id,
                "used": [node1],
                "unused": [],
                "rejected": [],
                "tier": "T4",
                "evidence": "用户确认可参考该条",
            },
            session_id="engine-test",
        )
        self.assertEqual(receipt["tier"], "T4")
        self.assertEqual(len(self.facade.engine.feedback.list()), rows_before + 1)
        snapshot = self.facade.engine.edges.get_snapshot(edge.id, self.facade.engine.edge_params)
        self.assertAlmostEqual(snapshot.a, 0.07, places=9)

    def test_default_feedback_parameters_from_registry(self):
        params = self.app.parameters
        self.assertEqual(params.get_int("feedback.idempotency_window_seconds"), 86400)
        self.assertEqual(params.get_int("feedback.rate_limit.max_requests"), 60)
        self.assertEqual(params.get_int("feedback.rate_limit.window_seconds"), 3600)
        self.assertEqual(params.get_int("feedback.max_ids_per_request"), 20)
        self.assertEqual(params.get_int("prompt.feedback.retry_max"), 1)
        self.assertEqual(params.get_int("feedback.max_edges_per_update"), 20)
        self.assertEqual(params.get_int("feedback.attribution.max_hops"), 4)
        self.assertAlmostEqual(params.get("feedback.attribution.path_decay"), 0.5, places=9)
        self.assertAlmostEqual(params.get("feedback.tier.t1.magnitude"), 0.10, places=9)
        self.assertAlmostEqual(params.get("feedback.tier.t2.magnitude"), 0.06, places=9)
        self.assertAlmostEqual(params.get("feedback.tier.t3.magnitude"), 0.04, places=9)
        self.assertAlmostEqual(params.get("feedback.tier.t4.magnitude"), 0.02, places=9)
        self.assertAlmostEqual(params.get("edge.channel_cap.u"), 1.0, places=9)
        self.assertAlmostEqual(params.get("edge.channel_cap.a"), 0.7, places=9)
        self.assertAlmostEqual(params.get("edge.channel_cap.p"), 0.3, places=9)
        self.assertAlmostEqual(params.get("edge.channel_step.p"), 0.05, places=9)
        self.assertAlmostEqual(params.get("edge.history_u_cap"), 0.5, places=9)
        self.assertAlmostEqual(params.get("edge.evo_weaken_step"), 0.02, places=9)
        self.assertEqual(params.get_int("edge.evo_consecutive_n"), 3)
        self.assertTrue(params.get_bool("evo_enabled"))

    def test_engine_handler_modules_for_t1834(self):
        node1 = self._save_distinct("处理器节点甲")
        node2 = self._save_distinct("处理器节点乙", "（补充独立正文）")
        edge = self._related(node1, node2)
        feedback_tools = FeedbackTools(self.facade.engine, self.facade.write_service, self.facade.actor)
        result = feedback_tools.record_feedback(
            {
                "scene_id": self.scene_id,
                "query_id": "q-handler",
                "used": [node1],
                "unused": [],
                "rejected": [],
                "tier": "T2",
                "evidence": "handler path",
            }
        )
        self.assertTrue(result["ok"])
        self.assertEqual(result["tier"], "T2")
        self.assertEqual(result["applied_edges"][0]["edge_id"], edge.id)
        with self.assertRaises(ToolError) as ctx:
            feedback_tools.record_feedback(
                {"scene_id": self.scene_id, "query_id": "q-handler", "used": [node1], "unused": [], "rejected": []}
            )
        self.assertEqual(ctx.exception.code, "invalid_argument")
        self.assertIn("latest_seq", feedback_tools.stats({}))
        # history_backfill handler module: preview -> apply (confirm_token) -> rollback
        node3 = self._save_distinct("处理器节点丙")
        node4 = self._save_distinct("处理器节点丁", "（补充独立正文）")
        edge2 = self._related(node3, node4)
        backfill_tools = HistoryBackfillTools(HistoryBackfillService(self.facade.engine, self.app.parameters))
        preview = backfill_tools.preview({"params": {"target_u": 0.4, "edge_ids": [edge2.id]}})
        self.assertEqual(preview["status"], "preview")
        self.assertEqual(preview["preview"]["eligible"][0]["edge_id"], edge2.id)
        with self.assertRaises(ToolError) as ctx:
            backfill_tools.apply({"confirm": False, "confirm_token": preview["confirm_token"]})
        self.assertEqual(ctx.exception.code, "confirmation_required")
        applied = backfill_tools.apply(
            {"confirm": True, "confirm_token": preview["confirm_token"], "params": {"target_u": 0.4, "edge_ids": [edge2.id]}}
        )
        self.assertEqual(applied["status"], "applied")
        self.assertEqual(applied["written"], 1)
        snapshot = self.facade.engine.edges.get_snapshot(edge2.id, self.facade.engine.edge_params)
        self.assertAlmostEqual(snapshot.u, 0.4, places=9)
        rolled = backfill_tools.rollback({"batch_id": applied["batch_id"], "apply_changes": True})
        self.assertEqual(rolled["status"], "rolled_back")
        snapshot = self.facade.engine.edges.get_snapshot(edge2.id, self.facade.engine.edge_params)
        self.assertAlmostEqual(snapshot.u, 0.0, places=9)


if __name__ == "__main__":
    unittest.main()
