"""History weak-U backfill (5736): filters, provenance, manifest, exact rollback, G_t exclusion."""

from __future__ import annotations

import json
import sqlite3
import tempfile
import unittest
from pathlib import Path

from m1_memory_core.storage import (
    Actor,
    BankSettings,
    MemoryEngine,
    NodeCreate,
    NodeLimits,
    RelatedDeltaSpec,
    StorageLimits,
)
from m2_memory_policy.feedback import HistoryBackfillService, compute_g_t, replay_feedback_ledger
from m2_memory_policy.write import PolicyError, resolve_policy_params
from tests.m1_memory_core.storage_test_support import MutableClock

from .write_test_support import PTR, ParameterFixture, base_request

SEED = {"kind": "event", "event_id": "seed"}


class HistoryBackfillTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="knowu-history-backfill-")
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.fixture = ParameterFixture(self.root)
        self.store = self.fixture.store
        self.clock = MutableClock()
        self.engine = self._make_engine(self.clock)
        self.addCleanup(lambda: self.engine.close())
        self.actor = Actor("agent", "agent:test-backfill")
        ctx = self.engine.issue_context(operation_id="op:scene", actor=self.actor)
        self.scene = self.engine.scenes.bind_workspace("C:/work/history-backfill", ctx).scene_id

    def _make_engine(self, clock=None) -> MemoryEngine:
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
        return MemoryEngine(
            bank_id="b1",
            settings=settings,
            storage_limits=limits,
            node_limits=node_limits,
            edge_params=params.edge_compose_params(),
            clock=clock,
        )

    def service(self, engine=None):
        return HistoryBackfillService(engine or self.engine, self.store, clock=lambda: self.clock.now().timestamp())

    def node(
        self,
        title: str,
        *,
        source_kind: str = "agent",
        source_refs=None,
    ) -> str:
        ctx = self.engine.issue_context(operation_id=self.engine.id_factory.new("op"), actor=self.actor)
        node = self.engine.nodes.insert(
            NodeCreate(
                title=title,
                body=f"这是{title}的独立正文内容。",
                source_kind=source_kind,
                source_refs=list(source_refs or [PTR]),
                evidence=[{"kind": "citation", "source_ref": PTR}],
                scene_id=self.scene,
                status="active",
            ),
            ctx,
        )
        return node.id

    def edge(self, a: str, b: str, u: float = 0.0):
        ctx = self.engine.issue_context(operation_id=self.engine.id_factory.new("op"), actor=self.actor)
        deltas = [RelatedDeltaSpec("U", "+", u, [SEED])] if u else []
        return self.engine.edges.get_or_create_related(a, b, self.actor, ctx, initial_deltas=deltas)

    def snap_u(self, edge_id: str) -> float:
        return self.engine.edges.get_snapshot(edge_id, self.engine.edge_params).u

    def counts(self):
        conn = sqlite3.connect(str(self.engine.db_path))
        try:
            return {
                table: conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
                for table in ("nodes", "edges", "edge_events", "feedback_events", "node_relation_ops")
            }
        finally:
            conn.close()

    def test_preview_read_only_confirm_required_and_idempotent_apply(self):
        a, b, c, d = (self.node(f"候选节点{index}") for index in range(4))
        e1 = self.edge(a, b)
        e2 = self.edge(c, d)
        svc = self.service()
        before_counts = self.counts()
        before_u = (self.snap_u(e1.id), self.snap_u(e2.id))
        preview = svc.preview({"target_u": 0.4})
        self.assertEqual(preview["status"], "preview")
        self.assertEqual(preview["preview"]["target_u"], 0.4)
        self.assertEqual(len(preview["preview"]["eligible"]), 2)
        self.assertEqual(self.counts(), before_counts)  # preview is read-only
        self.assertEqual((self.snap_u(e1.id), self.snap_u(e2.id)), before_u)
        with self.assertRaises(PolicyError) as ctx:
            svc.apply({"target_u": 0.4}, confirm=False)
        self.assertEqual(ctx.exception.code, "E_BACKFILL_CONFIRMATION_REQUIRED")
        # confirm alone without a preview-issued token is NOT allowed at the service layer
        with self.assertRaises(PolicyError) as ctx:
            svc.apply({"target_u": 0.4}, confirm=True)
        self.assertEqual(ctx.exception.code, "E_BACKFILL_CONFIRMATION_REQUIRED")
        with self.assertRaises(PolicyError) as ctx:
            svc.apply(confirm=True, confirm_token=preview["preview_id"] + ".deadbeefdeadbeef")
        self.assertEqual(ctx.exception.code, "E_BACKFILL_CONFIRMATION_REQUIRED")
        self.assertEqual(self.counts(), before_counts)
        applied = svc.apply(confirm=True, confirm_token=preview["confirm_token"], batch_id=preview["batch_id"])
        self.assertEqual(applied["status"], "applied")
        self.assertEqual(applied["written"], 2)
        self.assertAlmostEqual(self.snap_u(e1.id), 0.4, places=9)
        self.assertAlmostEqual(self.snap_u(e2.id), 0.4, places=9)
        batch_id = applied["batch_id"]
        rows = self.engine.feedback.list(batch_id=batch_id)
        self.assertEqual(len(rows), 2)
        for row in rows:
            self.assertIsNone(row["tier"])
            self.assertIsNone(row["effect"])
            self.assertEqual(row["direction"], "+")
            self.assertEqual(row["batch_id"], batch_id)
            self.assertEqual(row["used_ids"], [])
            self.assertTrue(any(item.get("provenance") == "history_backfill" for item in row["evidence"]))
            self.assertEqual(row["attribution"]["provenance"], "history_backfill")
            self.assertEqual(row["reason"], "history_backfill")
            delta = row["channel_deltas"][0]
            self.assertEqual(delta["channel"], "U")
            self.assertEqual((delta["before"], delta["after"]), (0.0, 0.4))
        ops = self.engine.relation_ops.list(action="history_backfill", batch_id=batch_id)
        self.assertEqual(len(ops), 1)
        op = ops[0]
        self.assertEqual(op.batch_id, batch_id)
        self.assertTrue((op.metadata or {}).get("phase") == "apply")
        self.assertEqual(op.before_snapshot["edges"][e1.id]["u"], 0.0)
        self.assertEqual(op.after_snapshot["edges"][e1.id]["u"], 0.4)
        self.assertEqual(set(op.source_node_ids), {a, b, c, d})
        self.assertTrue(any(item.get("provenance") == "history_backfill" for item in op.evidence))
        manifest_path = self.engine.reports_dir / Path(applied["manifest_ref"]).name
        self.assertTrue(manifest_path.is_file())
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        self.assertEqual(manifest["batch_id"], batch_id)
        self.assertEqual(manifest["provenance"], "history_backfill")
        self.assertEqual(len(manifest["edges"]), 2)
        self.assertEqual(manifest["before_snapshot"]["edges"][e1.id]["u"], 0.0)
        self.assertEqual(manifest["after_snapshot"]["edges"][e1.id]["u"], 0.4)
        rollback_file = self.engine.reports_dir / Path(applied["rollback_file"]).name
        self.assertTrue(rollback_file.is_file())
        lines = [json.loads(line) for line in rollback_file.read_text(encoding="utf-8").splitlines() if line.strip()]
        self.assertEqual(len(lines), 2)
        self.assertEqual({line["edge_id"] for line in lines}, {e1.id, e2.id})
        # idempotent retry with the same (consumed) preview token returns the first receipt
        counts_before = self.counts()
        retry = svc.apply(confirm=True, confirm_token=preview["confirm_token"], batch_id=preview["batch_id"])
        self.assertEqual(retry["status"], "already_applied")
        self.assertEqual(retry["batch_id"], batch_id)
        self.assertIn("idempotent_replay", retry["warnings"])
        self.assertEqual(self.counts(), counts_before)
        self.assertAlmostEqual(self.snap_u(e1.id), 0.4, places=9)

    def test_filters_source_switch_source_kind_doc_set_time_range_and_limit(self):
        a, b = self.node("来源甲"), self.node("来源乙")
        c, d = self.node("来源丙", source_kind="user_confirmed", source_refs=[{"kind": "uri", "uri": "docs:alpha/1"}]), self.node(
            "来源丁", source_kind="user_confirmed", source_refs=[{"kind": "uri", "uri": "docs:alpha/2"}]
        )
        e_ab = self.edge(a, b)
        e_cd = self.edge(c, d)
        svc = self.service()
        # source_kind filter: only agent nodes' edges are eligible
        plan = svc.preview({"target_u": 0.3, "source_kinds": ["agent"]})
        self.assertEqual([item["edge_id"] for item in plan["preview"]["eligible"]], [e_ab.id])
        applied = svc.apply(confirm=True, confirm_token=plan["confirm_token"], batch_id=plan["batch_id"])
        self.assertEqual(applied["written"], 1)
        self.assertAlmostEqual(self.snap_u(e_ab.id), 0.3, places=9)
        self.assertEqual(self.snap_u(e_cd.id), 0.0)
        # doc_set filter: only the docs:alpha edges are eligible
        doc_plan = svc.preview({"target_u": 0.2, "doc_sets": ["docs:alpha"]})
        self.assertEqual([item["edge_id"] for item in doc_plan["preview"]["eligible"]], [e_cd.id])
        doc_applied = svc.apply(confirm=True, confirm_token=doc_plan["confirm_token"], batch_id=doc_plan["batch_id"])
        self.assertEqual(doc_applied["written"], 1)
        self.assertAlmostEqual(self.snap_u(e_cd.id), 0.2, places=9)
        # combined source_kind + doc_set filter
        combined = svc.plan({"target_u": 0.3, "source_kinds": ["user_confirmed"], "doc_sets": ["docs:alpha"]})
        self.assertEqual([item["edge_id"] for item in combined["eligible"]], [e_cd.id])
        # enabled=false switch -> nothing eligible, apply is a no-op with zero writes
        disabled = svc.preview({"target_u": 0.4, "enabled": False})
        self.assertEqual(disabled["preview"]["eligible"], [])
        noop = svc.apply(confirm=True, confirm_token=disabled["confirm_token"], batch_id=disabled["batch_id"])
        self.assertEqual(noop["status"], "noop")
        self.assertEqual(noop["written"], 0)
        # time range filter (edge created at the mutable clock's 2026-12-30 epoch)
        future = svc.plan({"target_u": 0.4, "time_from": "2030-01-01T00:00:00Z"})
        self.assertEqual(future["eligible"], [])
        past = svc.plan({"target_u": 0.4, "time_to": "2000-01-01T00:00:00Z"})
        self.assertEqual(past["eligible"], [])
        inside = svc.plan(
            {"target_u": 0.4, "time_from": "2026-12-29T00:00:00Z", "time_to": "2026-12-31T00:00:00Z"}
        )
        self.assertEqual({item["edge_id"] for item in inside["eligible"]}, {e_ab.id, e_cd.id})
        # limit + batch_max_nodes: only the first edge is written, the rest are skipped
        e, f = self.node("限流甲"), self.node("限流乙")
        g, h = self.node("限流丙"), self.node("限流丁")
        e_ef, e_gh = self.edge(e, f), self.edge(g, h)
        limited_plan = svc.plan({"target_u": 0.4, "limit": 1})
        self.assertEqual(len(limited_plan["eligible"]), 1)
        reasons = [item["reason"] for item in limited_plan["skipped"]]
        self.assertIn("batch_limit", reasons)
        self.fixture.set({"maintenance.batch_max_nodes": 1})
        self.assertEqual(len(svc.plan({"target_u": 0.4})["eligible"]), 1)
        limit_preview = svc.preview({"target_u": 0.4})
        applied_limit = svc.apply(
            {"target_u": 0.4},
            confirm=True,
            confirm_token=limit_preview["confirm_token"],
            batch_id=limit_preview["batch_id"],
        )
        self.assertEqual(applied_limit["written"], 1)
        written_edge = applied_limit["edges"][0]["edge_id"]
        others = {e_ef.id, e_gh.id} - {written_edge}
        for edge_id in others:
            self.assertEqual(self.snap_u(edge_id), 0.0)

    def test_cap_parameter_no_decay_and_g_t_exclusion(self):
        a, b = self.node("回填甲"), self.node("回填乙")
        c, d = self.node("回填丙"), self.node("回填丁")
        e, f = self.node("回填戊"), self.node("回填己")
        edges = [self.edge(a, b), self.edge(c, d), self.edge(e, f)]
        svc = self.service()
        preview = svc.preview({"target_u": 0.4})
        applied = svc.apply(confirm=True, confirm_token=preview["confirm_token"], batch_id=preview["batch_id"])
        self.assertEqual(applied["written"], 3)
        for edge in edges:
            value = self.snap_u(edge.id)
            self.assertGreater(value, 0)
            self.assertLessEqual(value, 0.5)
            self.assertAlmostEqual(value, 0.4, places=9)
            deltas = [event for event in self.engine.ledger.read_events(edge.id) if event.kind == "related_delta"]
            self.assertEqual(deltas[-1].actor_kind, "U")
            self.assertEqual(deltas[-1].direction, "+")
            self.assertTrue(
                any(item.get("provenance") == "history_backfill" for item in deltas[-1].evidence)
            )
        before_g = compute_g_t(self.engine)
        self.assertEqual(before_g["g_t"], 0.0)
        self.assertEqual(before_g["history_backfill_events_excluded"], 3)
        # real T2 feedback after backfill contributes to G_t normally; backfill U does not
        receipt = self.engine.issue_context(operation_id="op:t2", actor=self.actor)
        feedback = self._feedback_service().apply_feedback(
            {"feedback_event_id": "gt-t2", "tier": "T2", "used": [a], "unused": [], "rejected": []},
            actor=self.actor,
        )
        self.assertAlmostEqual(self.snap_u(edges[0].id), 0.46, places=9)
        after_g = compute_g_t(self.engine)
        self.assertAlmostEqual(after_g["g_t"], 0.06, places=9)
        self.assertEqual(after_g["history_backfill_events_excluded"], 3)
        # no calendar decay: advancing 365 days leaves every U value bit-for-bit unchanged
        self.clock.advance(seconds=365 * 86400)
        for edge in edges:
            self.assertAlmostEqual(self.snap_u(edge.id), 0.46 if edge.id == edges[0].id else 0.4, places=9)
        # history_u_cap hot override 0.3 caps the next batch
        self.fixture.set({"edge.history_u_cap": 0.3})
        g, h = self.node("新批甲"), self.node("新批乙")
        new_edge = self.edge(g, h)
        svc2 = self.service()
        capped_plan = svc2.preview({})
        self.assertEqual(capped_plan["preview"]["target_u"], 0.3)
        self.assertEqual([item["edge_id"] for item in capped_plan["preview"]["eligible"]], [new_edge.id])
        capped = svc2.apply(confirm=True, confirm_token=capped_plan["confirm_token"], batch_id=capped_plan["batch_id"])
        self.assertEqual(capped["written"], 1)
        self.assertLessEqual(self.snap_u(new_edge.id), 0.3)
        self.assertAlmostEqual(self.snap_u(new_edge.id), 0.3, places=9)

    def _feedback_service(self):
        from m2_memory_policy.feedback import FeedbackPolicyService

        return FeedbackPolicyService(self.engine, self.store)

    def test_rollback_exact_restore_other_edges_untouched_and_row_counts(self):
        a, b = self.node("回滚甲"), self.node("回滚乙")
        c, d = self.node("回滚丙"), self.node("回滚丁")
        e, f = self.node(
            "回滚戊", source_kind="user_confirmed", source_refs=[{"kind": "uri", "uri": "docs:other/1"}]
        ), self.node(
            "回滚己", source_kind="user_confirmed", source_refs=[{"kind": "uri", "uri": "docs:other/2"}]
        )
        e_ab = self.edge(a, b, u=0.1)
        e_cd = self.edge(c, d)
        e_ef = self.edge(e, f)
        svc = self.service()
        preview = svc.preview({"target_u": 0.4, "source_kinds": ["agent"]})
        self.assertEqual({item["edge_id"] for item in preview["preview"]["eligible"]}, {e_ab.id, e_cd.id})
        applied = svc.apply(confirm=True, confirm_token=preview["confirm_token"], batch_id=preview["batch_id"])
        batch_id = applied["batch_id"]
        self.assertAlmostEqual(self.snap_u(e_ab.id), 0.4, places=9)
        self.assertAlmostEqual(self.snap_u(e_cd.id), 0.4, places=9)
        self.assertEqual(self.snap_u(e_ef.id), 0.0)
        # B1 regression: replay right after backfill + live feedback is deterministic
        report_after_apply = replay_feedback_ledger(self.engine, include_event_weights=False)
        self.assertEqual(report_after_apply["verdict"], "pass", report_after_apply)
        self.assertEqual(report_after_apply["backfill_rows"], 2)
        self.assertLessEqual(report_after_apply["max_abs_diff_channels"], 1e-9)
        # later real T2 feedback raises e_cd U; rollback still restores the pre-batch value exactly
        self._feedback_service().apply_feedback(
            {"feedback_event_id": "live-t2", "tier": "T2", "used": [c], "unused": [], "rejected": []},
            actor=self.actor,
        )
        self.assertAlmostEqual(self.snap_u(e_cd.id), 0.46, places=9)
        counts_before = self.counts()
        dry = svc.rollback(batch_id, apply_changes=False)
        self.assertEqual(dry["status"], "preview")
        self.assertEqual(len(dry["would_restore"]), 2)
        by_edge = {item["edge_id"]: item for item in dry["would_restore"]}
        self.assertEqual((by_edge[e_ab.id]["before_u"], by_edge[e_ab.id]["after_u"]), (0.4, 0.1))
        self.assertEqual((by_edge[e_cd.id]["before_u"], by_edge[e_cd.id]["after_u"]), (0.46, 0.0))
        self.assertEqual(self.counts(), counts_before)
        rolled = svc.rollback(batch_id, apply_changes=True, reason="batch rollback test")
        self.assertEqual(rolled["status"], "rolled_back")
        self.assertEqual(rolled["rows_written"], 2)
        self.assertAlmostEqual(self.snap_u(e_ab.id), 0.1, places=9)
        self.assertAlmostEqual(self.snap_u(e_cd.id), 0.0, places=9)
        self.assertEqual(self.snap_u(e_ef.id), 0.0)
        counts_after = self.counts()
        self.assertEqual(counts_after["nodes"], counts_before["nodes"])
        self.assertEqual(counts_after["edges"], counts_before["edges"])
        self.assertEqual(counts_after["feedback_events"], counts_before["feedback_events"] + 2)
        self.assertEqual(counts_after["edge_events"], counts_before["edge_events"] + 2)
        self.assertEqual(counts_after["node_relation_ops"], counts_before["node_relation_ops"] + 1)
        rows = self.engine.feedback.list(batch_id=batch_id)
        original = [row for row in rows if not row["rollback_of_event_id"]]
        rollback_rows = [row for row in rows if row["rollback_of_event_id"]]
        self.assertEqual(len(original), 2)
        self.assertEqual(len(rollback_rows), 2)
        self.assertEqual({row["rollback_of_event_id"] for row in rollback_rows}, {row["event_id"] for row in original})
        report_after_rollback = replay_feedback_ledger(self.engine, include_event_weights=False)
        self.assertEqual(report_after_rollback["verdict"], "pass", report_after_rollback)
        self.assertEqual(report_after_rollback["backfill_rows"], 4)
        self.assertEqual(report_after_rollback["mismatched_edges"], [])
        self.assertLessEqual(report_after_rollback["max_abs_diff_channels"], 1e-9)
        self.assertLessEqual(report_after_rollback["max_abs_diff_weight"], 1e-9)
        for row in rollback_rows:
            self.assertIsNone(row["tier"])
            self.assertIsNone(row["effect"])
            self.assertEqual(row["batch_id"], batch_id)
            self.assertEqual(row["direction"], "-")
            self.assertIn("history_backfill_rollback", row["attribution"]["provenance"])
            self.assertTrue(any(item.get("provenance") == "history_backfill_rollback" for item in row["evidence"]))
        ops = self.engine.relation_ops.list(action="history_backfill", batch_id=batch_id)
        self.assertEqual(len(ops), 2)
        phases = {(op.metadata or {}).get("phase") for op in ops}
        self.assertEqual(phases, {"apply", "rollback"})
        rollback_op = [op for op in ops if (op.metadata or {}).get("phase") == "rollback"][0]
        self.assertEqual(rollback_op.basis, f"history_backfill_rollback:{batch_id}")
        self.assertEqual(rollback_op.before_snapshot["edges"][e_cd.id]["u"], 0.46)
        self.assertEqual(rollback_op.after_snapshot["edges"][e_cd.id]["u"], 0.0)
        # G_t ignores backfill + rollback provenance: the pre-existing seed U (0.1, a real
        # non-backfill delta) plus the real T2 delta (0.06) count = 0.16.
        g_t = compute_g_t(self.engine)
        self.assertAlmostEqual(g_t["g_t"], 0.16, places=9)
        self.assertGreaterEqual(g_t["history_backfill_events_excluded"], 4)
        # rollback is idempotent
        again = svc.rollback(batch_id, apply_changes=True)
        self.assertEqual(again["status"], "already_rolled_back")
        self.assertEqual(again["rows_written"], 0)
        self.assertAlmostEqual(self.snap_u(e_ab.id), 0.1, places=9)
        # rollback manifest/report exists; original manifest unchanged
        rollback_report = self.engine.reports_dir / f"history-backfill-{batch_id}-rollback.json"
        self.assertTrue(rollback_report.is_file())
        self.assertTrue((self.engine.reports_dir / f"history-backfill-{batch_id}.json").is_file())
        self.assertTrue((self.engine.reports_dir / f"history-backfill-{batch_id}-rollback.jsonl").is_file())


if __name__ == "__main__":
    unittest.main()
