"""Feedback ledger replay (100 mixed events, interrupt/restart), idempotency window, params snapshot."""

from __future__ import annotations

import hashlib
import json
import tempfile
import unittest
from pathlib import Path

from m1_memory_core.storage import Actor, RelatedDeltaSpec
from m2_memory_policy.feedback import (
    FeedbackPolicyService,
    HistoryBackfillService,
    rebuild_exposure_state,
    replay_feedback_ledger,
)

from .write_test_support import BankFixture, base_request, bind_scene, make_actor

SEED = {"kind": "event", "event_id": "seed"}


class FeedbackLedgerReplayTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="knowu-feedback-replay-")
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.fx = BankFixture(self.root)
        self.addCleanup(lambda: self.fx.close())
        self.engine = self.fx.engine
        self.store = self.fx.store
        self.actor = make_actor()
        self.scene = bind_scene(self.engine, "C:/work/feedback-replay")

    def _restart(self) -> None:
        self.fx.close()
        self.fx = BankFixture(self.root)
        self.engine = self.fx.engine
        self.store = self.fx.store

    def save(self, title: str) -> str:
        receipt = self.fx.service.save(
            base_request(scene_id=self.scene, title=title, body=f"这是{title}的独立正文内容。"),
            actor=self.actor,
        )
        self.assertIn(receipt["decision"], ("allowed", "allowed_with_warnings"), receipt)
        return receipt["node_id"]

    def make_edge(self, a: str, b: str, u: float = 0.0, a_value: float = 0.0, p: float = 0.0):
        ctx = self.engine.issue_context(operation_id=self.engine.id_factory.new("op"), actor=self.actor)
        deltas = []
        if u:
            deltas.append(RelatedDeltaSpec("U", "+", u, [SEED]))
        if a_value:
            deltas.append(RelatedDeltaSpec("A", "+", a_value, [{"kind": "observation", "note": "seed a"}]))
        if p:
            deltas.append(RelatedDeltaSpec("P", "+", p, [SEED]))
        return self.engine.edges.get_or_create_related(a, b, self.actor, ctx, initial_deltas=deltas)

    def snapshot_digest(self) -> str:
        items = []
        for edge in self.engine.edges.list(edge_type="related"):
            snapshot = self.engine.edges.get_snapshot(edge.id, self.engine.edge_params)
            items.append((edge.id, round(snapshot.u, 10), round(snapshot.a, 10), round(snapshot.p, 10), round(snapshot.weight, 10)))
        return hashlib.sha256(json.dumps(sorted(items)).encode("utf-8")).hexdigest()

    def _mixed_events(self, nodes):
        events = []
        pattern = ["T2", "T4", "T3", "T3", "T1", "T6", "T7", "T5"]
        for index in range(100):
            tier = pattern[index % len(pattern)]
            a, b, c, d = (nodes[(index + offset) % len(nodes)] for offset in (0, 1, 2, 3))
            event = {
                "feedback_event_id": f"mix-{index:03d}",
                "scene_id": self.scene,
                "session_id": "session-mix",
                "query_id": f"q-mix-{index % 5}",
                "unused": [],
                "rejected": [],
                "used": [],
                "tier": tier,
            }
            if tier == "T2":
                event["used"] = [a]
            elif tier == "T4":
                event["used"] = [a]
                event["evidence"] = f"T4 证据 {index}"
            elif tier == "T3":
                event["used"] = [a]
                event["evidence"] = f"T3 证据 {index}"
                event["tier_direction"] = "-" if (index // len(pattern)) % 2 else "+"
            elif tier == "T1":
                event["used"] = [a, b]
                event["reason"] = f"纠正 {index}"
            elif tier == "T6":
                event["unused"] = [a, b, c]
                event["exposed_ids"] = [a, b, c, d]
            elif tier == "T5":
                event["used"] = [a]
                event["reason"] = f"noop {index}"
            else:  # T7
                event["used"] = [a]
            events.append(event)
        return events

    def test_100_mixed_events_interrupt_restart_replay_and_idempotency(self):
        nodes = [self.save(f"混合节点{i:02d}") for i in range(8)]
        edges = []
        for index in range(len(nodes)):
            edges.append(self.make_edge(nodes[index], nodes[(index + 1) % len(nodes)], u=0.15, a_value=0.08, p=0.1))
        edges.append(self.make_edge(nodes[0], nodes[3], u=0.2))
        service = FeedbackPolicyService(self.engine, self.store)
        events = self._mixed_events(nodes)
        unique = 0
        duplicates = 0
        stored_event_ids = set()
        total_calls = 0
        # first 60 events, then simulated interruption (close engine, reopen, replay)
        for index, event in enumerate(events):
            if index == 60:
                self.assertEqual(len(self.engine.feedback.list()), unique)
                self._restart()
                report = replay_feedback_ledger(self.engine, include_event_weights=False)
                self.assertEqual(report["verdict"], "pass", report)
                self.assertEqual(report["mismatched_edges"], [])
                self.assertEqual(report["events_replayed"], unique - 0)
                service = FeedbackPolicyService(self.engine, self.store)
            total_calls += 1
            receipt = service.apply_feedback(event, actor=self.actor)
            if event["feedback_event_id"] in stored_event_ids:
                self.assertTrue(receipt["idempotent_replay"], index)
                self.assertEqual(receipt["duplicate"], 1)
                duplicates += 1
            else:
                stored_event_ids.add(event["feedback_event_id"])
                unique += 1
            # every 10th event repeats the previous event payload (duplicate event id/key)
            if index % 10 == 9:
                previous = events[index - 1]
                total_calls += 1
                replay = service.apply_feedback(previous, actor=self.actor)
                self.assertTrue(replay["idempotent_replay"])
                self.assertEqual(replay["duplicate"], 1)
                duplicates += 1
            if index % 10 == 9 and index >= 60:
                continue
        self.assertEqual(len(self.engine.feedback.list()), unique)
        self.assertGreater(duplicates, 0)
        # replay after completion (engine still online)
        report = replay_feedback_ledger(self.engine, include_event_weights=True)
        self.assertEqual(report["verdict"], "pass", report)
        self.assertEqual(report["events_replayed"], unique)
        self.assertEqual(report["backfill_rows"], 0)
        self.assertLessEqual(report["max_abs_diff_channels"], 1e-9)
        self.assertLessEqual(report["max_abs_diff_weight"], 1e-9)
        self.assertEqual(report["params_hash_mismatches"], [])
        self.assertGreater(len(report["event_weights"]), 0)
        # restart again -> replay still matches online snapshots and duplicates stay idempotent
        digest_before = self.snapshot_digest()
        self._restart()
        report2 = replay_feedback_ledger(self.engine, include_event_weights=False)
        self.assertEqual(report2["verdict"], "pass", report2)
        self.assertEqual(report2["max_abs_diff_channels"], 0.0)
        self.assertEqual(report2["max_abs_diff_weight"], 0.0)
        self.assertEqual(self.snapshot_digest(), digest_before)
        service = FeedbackPolicyService(self.engine, self.store)
        count_before = len(self.engine.feedback.list())
        replay = service.apply_feedback(events[0], actor=self.actor)
        self.assertTrue(replay["idempotent_replay"])
        self.assertEqual(len(self.engine.feedback.list()), count_before)
        self.assertEqual(self.snapshot_digest(), digest_before)
        # exposure state rebuild reproduces the online derived counters and holds steady
        before = {item["edge_id"]: item["consecutive_unadopted"] for item in self.engine.feedback.exposure_state()}
        rebuilt = rebuild_exposure_state(self.engine)
        after = {item["edge_id"]: item["consecutive_unadopted"] for item in self.engine.feedback.exposure_state()}
        for edge_id, value in before.items():
            self.assertEqual(after[edge_id], value)
        self.assertEqual(len(after), len(list(self.engine.edges.list(edge_type="related"))))
        self.assertEqual(rebuilt["edges_synced"], len(after))
        again = rebuild_exposure_state(self.engine)
        self.assertEqual(again["diffs_fixed"], [])

    def test_100_mixed_events_with_history_backfill_interrupt_restart_replay(self):
        nodes = [self.save(f"回填混合节点{i:02d}") for i in range(8)]
        edges = []
        for index in range(len(nodes)):
            edges.append(self.make_edge(nodes[index], nodes[(index + 1) % len(nodes)]))
        edges.append(self.make_edge(nodes[0], nodes[3]))
        backfill = HistoryBackfillService(self.engine, self.store)
        preview = backfill.preview(
            {"target_u": 0.35, "edge_ids": [edges[0].id, edges[1].id, edges[2].id]}
        )
        self.assertEqual(len(preview["preview"]["eligible"]), 3)
        applied = backfill.apply(confirm=True, confirm_token=preview["confirm_token"], batch_id=preview["batch_id"])
        self.assertEqual(applied["written"], 3)
        for edge in edges[:3]:
            self.assertAlmostEqual(
                self.engine.edges.get_snapshot(edge.id, self.engine.edge_params).u, 0.35, places=9
            )
        # backfill alone replays deterministically (B1: ledger event_id evidence alignment)
        immediate = replay_feedback_ledger(self.engine, include_event_weights=False)
        self.assertEqual(immediate["verdict"], "pass", immediate)
        self.assertEqual(immediate["backfill_rows"], 3)
        self.assertEqual(immediate["events_replayed"], 0)
        self.assertEqual(immediate["mismatched_edges"], [])
        # 100 mixed T1–T7 events after the backfill, interrupt at 50, restart + replay,
        # duplicates every 10th event; the backfill rows stay in the ledger throughout.
        service = FeedbackPolicyService(self.engine, self.store)
        events = self._mixed_events(nodes)
        unique = 0
        for index, event in enumerate(events):
            if index == 50:
                self._restart()
                report = replay_feedback_ledger(self.engine, include_event_weights=False)
                self.assertEqual(report["verdict"], "pass", report)
                self.assertEqual(report["backfill_rows"], 3)
                self.assertEqual(report["events_replayed"], unique)
                self.assertEqual(report["mismatched_edges"], [])
                service = FeedbackPolicyService(self.engine, self.store)
            receipt = service.apply_feedback(event, actor=self.actor)
            self.assertFalse(receipt["idempotent_replay"])
            unique += 1
            if index % 10 == 9:
                replay = service.apply_feedback(events[index - 1], actor=self.actor)
                self.assertTrue(replay["idempotent_replay"])
                self.assertEqual(replay["duplicate"], 1)
        self.assertEqual(unique, 100)
        self.assertEqual(self.engine.feedback.count(), 103)
        report = replay_feedback_ledger(self.engine, include_event_weights=True)
        self.assertEqual(report["verdict"], "pass", report)
        self.assertEqual(report["backfill_rows"], 3)
        self.assertEqual(report["events_replayed"], 100)
        self.assertLessEqual(report["max_abs_diff_channels"], 1e-9)
        self.assertLessEqual(report["max_abs_diff_weight"], 1e-9)
        self.assertEqual(report["mismatched_edges"], [])
        # restart again -> replay still matches online snapshots bit-for-bit
        self._restart()
        report2 = replay_feedback_ledger(self.engine, include_event_weights=False)
        self.assertEqual(report2["verdict"], "pass", report2)
        self.assertEqual(report2["backfill_rows"], 3)
        self.assertEqual(report2["events_replayed"], 100)
        self.assertLessEqual(report2["max_abs_diff_channels"], 1e-9)
        self.assertLessEqual(report2["max_abs_diff_weight"], 1e-9)
        # rollback the backfill batch after the live feedback, then replay once more
        backfill2 = HistoryBackfillService(self.engine, self.store)
        rolled = backfill2.rollback(applied["batch_id"], apply_changes=True)
        self.assertEqual(rolled["status"], "rolled_back")
        self.assertGreaterEqual(rolled["rows_written"], 1)
        report3 = replay_feedback_ledger(self.engine, include_event_weights=False)
        self.assertEqual(report3["verdict"], "pass", report3)
        self.assertEqual(report3["backfill_rows"], 3 + rolled["rows_written"])
        self.assertEqual(report3["events_replayed"], 100)
        self.assertLessEqual(report3["max_abs_diff_channels"], 1e-9)
        self.assertLessEqual(report3["max_abs_diff_weight"], 1e-9)
        self.assertEqual(report3["mismatched_edges"], [])

    def test_params_change_replay_uses_snapshot_and_new_hash(self):
        a = self.save("参数节点甲")
        b = self.save("参数节点乙")
        edge = self.make_edge(a, b)
        service = FeedbackPolicyService(self.engine, self.store)
        first = service.apply_feedback(
            {"feedback_event_id": "param-1", "tier": "T2", "used": [a], "unused": [], "rejected": []}, actor=self.actor
        )
        rows = self.engine.feedback.list()
        self.assertEqual(rows[0]["params_snapshot"]["feedback.tier.t2.magnitude"], 0.06)
        hash1 = rows[0]["params_hash"]
        self.assertEqual(hash1, first["params_hash"])
        self.fx.set_params({"feedback.tier.t2.magnitude": 0.08})
        second = service.apply_feedback(
            {"feedback_event_id": "param-2", "tier": "T2", "used": [a], "unused": [], "rejected": []}, actor=self.actor
        )
        rows = self.engine.feedback.list()
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[1]["params_snapshot"]["feedback.tier.t2.magnitude"], 0.08)
        self.assertNotEqual(rows[1]["params_hash"], hash1)
        self.assertEqual(second["params_hash"], rows[1]["params_hash"])
        self.assertAlmostEqual(self.engine.edges.get_snapshot(edge.id, self.engine.edge_params).u, 0.14, places=9)
        report = replay_feedback_ledger(self.engine, include_event_weights=True)
        self.assertEqual(report["verdict"], "pass", report)
        # event weights are recomputed with each row's recorded snapshot (0.06 row first)
        weights = report["event_weights"]
        self.assertEqual(weights[0]["params_hash"], hash1)
        self.assertAlmostEqual(weights[0]["weight"], 0.8 * 0.9 * 0.06, places=9)
        self.assertAlmostEqual(weights[1]["weight"], 0.8 * 0.9 * 0.14, places=9)

    def test_sliding_idempotency_window_epoch_boundary_explicit_key_and_restart(self):
        a = self.save("窗口节点甲")
        b = self.save("窗口节点乙")
        edge = self.make_edge(a, b)
        window = self.store.get_int("feedback.idempotency_window_seconds")
        self.assertEqual(window, 86400)
        # start 0.5s before an epoch bucket boundary: a fixed epoch bucket would treat the
        # request 1 second later as a new event, which violates the sliding 24h window.
        boundary = (1_700_000_000 // window + 1) * window
        now = [float(boundary) - 0.5]
        service = FeedbackPolicyService(self.engine, self.store, clock=lambda: now[0])
        payload = {
            "scene_id": self.scene,
            "session_id": "s-window",
            "query_id": "q-window",
            "used": [a],
            "tier": "T2",
            "unused": [],
            "rejected": [],
        }
        first = service.apply_feedback(payload, actor=self.actor)
        self.assertFalse(first["idempotent_replay"])
        self.assertEqual(self.engine.feedback.count(), 1)
        self.assertAlmostEqual(self.engine.edges.get_snapshot(edge.id, self.engine.edge_params).u, 0.06, places=9)
        same = service.apply_feedback(payload, actor=self.actor)
        self.assertTrue(same["idempotent_replay"])
        self.assertEqual(same["ledger_event_id"], first["ledger_event_id"])
        self.assertEqual(self.engine.feedback.count(), 1)
        # 1 second later crosses the epoch bucket boundary, but is still < 24h from the
        # first recorded request -> duplicate (sliding window, not fixed buckets).
        now[0] += 1.0
        self.assertNotEqual(int(now[0] // window), int((now[0] - 1.0) // window))
        crossed = service.apply_feedback(payload, actor=self.actor)
        self.assertTrue(crossed["idempotent_replay"])
        self.assertEqual(crossed["ledger_event_id"], first["ledger_event_id"])
        self.assertEqual(self.engine.feedback.count(), 1)
        self.assertAlmostEqual(self.engine.edges.get_snapshot(edge.id, self.engine.edge_params).u, 0.06, places=9)
        # restart within the window -> still a persistent duplicate
        self._restart()
        service = FeedbackPolicyService(self.engine, self.store, clock=lambda: now[0])
        restarted = service.apply_feedback(payload, actor=self.actor)
        self.assertTrue(restarted["idempotent_replay"])
        self.assertEqual(restarted["ledger_event_id"], first["ledger_event_id"])
        self.assertEqual(self.engine.feedback.count(), 1)
        self.assertAlmostEqual(self.engine.edges.get_snapshot(edge.id, self.engine.edge_params).u, 0.06, places=9)
        # only after the window elapsed from the recorded request may the same payload
        # become a NEW event with a new suffix/event_id.
        now[0] += window + 1.0
        fresh = service.apply_feedback(payload, actor=self.actor)
        self.assertFalse(fresh["idempotent_replay"])
        self.assertEqual(fresh["duplicate"], 0)
        self.assertNotEqual(fresh["ledger_event_id"], first["ledger_event_id"])
        self.assertEqual(self.engine.feedback.count(), 2)
        self.assertAlmostEqual(self.engine.edges.get_snapshot(edge.id, self.engine.edge_params).u, 0.12, places=9)
        # the new occurrence restarts its own 24h window (measured from that request)
        fresh_epoch = now[0]
        now[0] = fresh_epoch + window - 1.0
        within = service.apply_feedback(payload, actor=self.actor)
        self.assertTrue(within["idempotent_replay"])
        self.assertEqual(within["ledger_event_id"], fresh["ledger_event_id"])
        self.assertEqual(self.engine.feedback.count(), 2)
        now[0] = fresh_epoch + window + 0.1
        third = service.apply_feedback(payload, actor=self.actor)
        self.assertFalse(third["idempotent_replay"])
        self.assertEqual(self.engine.feedback.count(), 3)
        self.assertAlmostEqual(self.engine.edges.get_snapshot(edge.id, self.engine.edge_params).u, 0.18, places=9)
        # explicit idempotency_key is permanent unique: still duplicate after > 2 windows
        explicit_payload = {
            "scene_id": self.scene,
            "session_id": "s-window-explicit",
            "query_id": "q-window-explicit",
            "used": [b],
            "tier": "T5",
            "unused": [],
            "rejected": [],
            "idempotency_key": "same-explicit-key",
        }
        rows_before = self.engine.feedback.count()
        explicit_first = service.apply_feedback(explicit_payload, actor=self.actor)
        self.assertFalse(explicit_first["idempotent_replay"])
        self.assertEqual(self.engine.feedback.count(), rows_before + 1)
        now[0] += window * 2
        explicit_again = service.apply_feedback(explicit_payload, actor=self.actor)
        self.assertTrue(explicit_again["idempotent_replay"])
        self.assertEqual(explicit_again["ledger_event_id"], explicit_first["ledger_event_id"])
        self.assertEqual(self.engine.feedback.count(), rows_before + 1)
        # explicit key across an epoch boundary 1 second later is also duplicate
        now[0] = float(boundary) - 0.5
        boundary_payload = dict(explicit_payload, idempotency_key="explicit-cross-boundary")
        boundary_first = service.apply_feedback(boundary_payload, actor=self.actor)
        self.assertFalse(boundary_first["idempotent_replay"])
        count_after_boundary = self.engine.feedback.count()
        now[0] += 1.0
        boundary_again = service.apply_feedback(boundary_payload, actor=self.actor)
        self.assertTrue(boundary_again["idempotent_replay"])
        self.assertEqual(boundary_again["ledger_event_id"], boundary_first["ledger_event_id"])
        self.assertEqual(self.engine.feedback.count(), count_after_boundary)
        report = replay_feedback_ledger(self.engine, include_event_weights=False)
        self.assertEqual(report["verdict"], "pass", report)


if __name__ == "__main__":
    unittest.main()
