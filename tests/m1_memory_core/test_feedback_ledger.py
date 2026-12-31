"""M1 feedback ledger ops (T-1829 minimal increment): ledger-first atomicity and idempotency."""

from __future__ import annotations

import sqlite3
import tempfile
import unittest
from pathlib import Path

from m1_memory_core.storage import (
    FeedbackApplyOp,
    FeedbackDeltaSpec,
    FeedbackExposureSyncOp,
    FeedbackExposureUpdate,
    StorageError,
)
from tests.m1_memory_core.storage_test_support import (
    MutableClock,
    context,
    make_engine,
    make_node,
    observation_evidence,
    user_actor,
)


def _ledger_row(**overrides):
    row = {
        "event_id": "fb:evt:1",
        "idempotency_key": "idem:1",
        "scene_id": "scene:test",
        "session_id": "session:1",
        "query_id": "qid:1",
        "rcpt": None,
        "effect": "helped",
        "tier": "T2",
        "direction": "+",
        "used_ids": [],
        "unused_ids": [],
        "rejected_ids": [],
        "exposed_snapshot": ["node:a"],
        "channel_deltas": [
            {
                "edge_id": "PLACEHOLDER",
                "channel": "U",
                "direction": "+",
                "magnitude": 0.06,
                "before": 0.0,
                "after": 0.06,
                "applied": True,
            }
        ],
        "attribution": {"targets": [{"node_id": "node:a", "role": "used"}], "max_edges_applied": 1},
        "params_hash": "a" * 64,
        "params_snapshot": {"feedback.tier.t2.magnitude": 0.06},
        "evidence": [{"kind": "event", "event_id": "fb:evt:1"}],
        "reason": "test",
        "confidence": None,
        "actor_id": "user:alice",
        "operation_id": "op:fb:1",
        "batch_id": None,
        "rollback_of_event_id": None,
    }
    row.update(overrides)
    return row


class FeedbackLedgerOpsTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="knowu-feedback-ledger-")
        self.addCleanup(self._tmp.cleanup)
        self.clock = MutableClock()
        self.engine = make_engine(Path(self._tmp.name), clock=self.clock)
        self.addCleanup(self.engine.close)
        self.actor = user_actor()
        scene = self.engine.scenes.bind_workspace("/work/feedback", context(self.engine, "op:scene", self.actor))
        self.scene_id = scene.scene_id
        self.a = make_node(self.engine, title="节点甲", body="正文甲", scene_id=self.scene_id)
        self.b = make_node(self.engine, title="节点乙", body="正文乙", scene_id=self.scene_id)
        self.edge = self.engine.edges.get_or_create_related(
            self.a.id, self.b.id, self.actor, context(self.engine, "op:rel", self.actor)
        )

    def _counts(self):
        conn = sqlite3.connect(str(self.engine.db_path))
        try:
            return {
                table: conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
                for table in ("edges", "edge_events", "edge_snapshot", "feedback_events", "edge_exposure_state")
            }
        finally:
            conn.close()

    def _apply(self, op, operation_id="op:fb:1"):
        return self.engine.submit(op, context(self.engine, operation_id, self.actor)).first

    def _op(self, ledger_overrides=None, before=0.0, after=0.06, magnitude=0.06, **op_overrides):
        row = _ledger_row()
        row["scene_id"] = self.scene_id
        row["channel_deltas"][0].update(
            {
                "edge_id": self.edge.id,
                "before": before,
                "after": after,
                "magnitude": magnitude,
            }
        )
        if ledger_overrides:
            row.update(ledger_overrides)
        if "deltas" not in op_overrides:
            op_overrides["deltas"] = [
                FeedbackDeltaSpec(
                    edge_id=self.edge.id,
                    channel="U",
                    direction="+",
                    magnitude=magnitude,
                    before=before,
                    after=after,
                    evidence=[{"kind": "event", "event_id": row["event_id"]}],
                )
            ]
        if "exposure_updates" not in op_overrides:
            op_overrides["exposure_updates"] = [FeedbackExposureUpdate(edge_id=self.edge.id, action="increment")]
        return FeedbackApplyOp(ledger=row, **op_overrides)

    def test_ledger_first_insert_then_deltas_and_exposure(self):
        result = self._apply(self._op())
        self.assertFalse(result["duplicate"])
        self.assertEqual(result["seq"], 1)
        self.assertEqual(len(result["applied"]), 1)
        self.assertEqual(result["event"]["tier"], "T2")
        self.assertEqual(result["event"]["effect"], "helped")
        snapshot = self.engine.edges.get_snapshot(self.edge.id, self.engine.edge_params)
        self.assertAlmostEqual(snapshot.u, 0.06, places=9)
        self.assertAlmostEqual(snapshot.weight, 0.8 * 0.9 * 0.06, places=9)
        events = [event for event in self.engine.ledger.read_events(self.edge.id) if event.kind == "related_delta"]
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0].actor_kind, "U")
        self.assertEqual(events[0].direction, "+")
        self.assertAlmostEqual(events[0].magnitude, 0.06, places=9)
        # the ledger row was written before the edge event (same transaction, seq independent)
        stored = self.engine.feedback.get_by_event_id("fb:evt:1")
        self.assertIsNotNone(stored)
        self.assertEqual(stored["channel_deltas"][0]["after"], 0.06)
        exposure = self.engine.feedback.exposure_state(self.edge.id)
        self.assertEqual(len(exposure), 1)
        self.assertEqual(exposure[0]["consecutive_unadopted"], 1)
        self.assertEqual(exposure[0]["last_signal_seq"], 1)

    def test_duplicate_by_key_or_event_id_returns_stored_without_any_write(self):
        first = self._apply(self._op())
        self.assertFalse(first["duplicate"])
        before = self._counts()
        duplicate = self._apply(self._op(), operation_id="op:fb:dup")
        self.assertTrue(duplicate["duplicate"])
        self.assertEqual(duplicate["seq"], first["seq"])
        self.assertEqual(duplicate["applied"], [])
        self.assertEqual(self._counts(), before)
        self.assertAlmostEqual(self.engine.edges.get_snapshot(self.edge.id, self.engine.edge_params).u, 0.06, places=9)
        # same event_id with a different idempotency key -> still a duplicate by event id
        same_event = self._op({"idempotency_key": "idem:other"}, before=0.06, after=0.12, magnitude=0.06)
        dup_event = self._apply(same_event, operation_id="op:fb:dup2")
        self.assertTrue(dup_event["duplicate"])
        self.assertEqual(dup_event["duplicate_reason"], "event_id")
        self.assertEqual(self._counts(), before)
        # same idempotency key with a different event id -> duplicate by key
        same_key = self._op({"event_id": "fb:evt:other"}, before=0.06, after=0.12, magnitude=0.06)
        dup_key = self._apply(same_key, operation_id="op:fb:dup3")
        self.assertTrue(dup_key["duplicate"])
        self.assertEqual(dup_key["duplicate_reason"], "idempotency_key")
        self.assertEqual(self._counts(), before)

    def test_failure_after_ledger_insert_rolls_back_everything(self):
        before = self._counts()
        bad_plan = self._op(before=0.5, after=0.56)  # actual before is 0.0 -> mismatch
        with self.assertRaises(StorageError) as ctx:
            self._apply(bad_plan)
        self.assertEqual(ctx.exception.code, "E_FEEDBACK_PLAN_MISMATCH")
        self.assertEqual(self._counts(), before)
        self.assertIsNone(self.engine.feedback.get_by_event_id("fb:evt:1"))
        self.assertAlmostEqual(self.engine.edges.get_snapshot(self.edge.id, self.engine.edge_params).u, 0.0, places=9)
        # ledger INSERT failure (bad params_hash) happens before deltas -> zero changes
        bad_hash = self._op({"params_hash": "short"})
        with self.assertRaises(StorageError) as ctx:
            self._apply(bad_hash, operation_id="op:fb:badhash")
        self.assertEqual(ctx.exception.code, "E_FEEDBACK_EVENT_INVALID")
        self.assertEqual(self._counts(), before)
        self.assertAlmostEqual(self.engine.edges.get_snapshot(self.edge.id, self.engine.edge_params).u, 0.0, places=9)
        # after-part mismatch also rolls back the ledger row (delta applied then rolled back)
        wrong_after = self._op(before=0.0, after=0.5, magnitude=0.06)
        with self.assertRaises(StorageError) as ctx:
            self._apply(wrong_after, operation_id="op:fb:wrongafter")
        self.assertEqual(ctx.exception.code, "E_FEEDBACK_PLAN_MISMATCH")
        self.assertEqual(self._counts(), before)

    def test_feedback_events_append_only_triggers(self):
        self._apply(self._op())
        conn = sqlite3.connect(str(self.engine.db_path))
        try:
            with self.assertRaises(sqlite3.DatabaseError):
                conn.execute("UPDATE feedback_events SET reason = 'tampered' WHERE seq = 1")
            with self.assertRaises(sqlite3.DatabaseError):
                conn.execute("DELETE FROM feedback_events WHERE seq = 1")
        finally:
            conn.close()
        self.assertEqual(self.engine.feedback.count(), 1)

    def test_exposure_sync_upserts_without_delete(self):
        result = self.engine.submit(
            FeedbackExposureSyncOp(
                states=[
                    {"edge_id": self.edge.id, "consecutive_unadopted": 4, "last_signal_seq": 7, "updated_at": "2026-12-30T00:00:00.000Z"}
                ]
            ),
            context(self.engine, "op:sync", self.actor),
        ).first
        self.assertEqual(result["upserted"], 1)
        rows = self.engine.feedback.exposure_state(self.edge.id)
        self.assertEqual(rows[0]["consecutive_unadopted"], 4)
        self.assertEqual(rows[0]["last_signal_seq"], 7)
        # second sync overwrites (upsert) and never deletes rows
        self.engine.submit(
            FeedbackExposureSyncOp(
                states=[
                    {"edge_id": self.edge.id, "consecutive_unadopted": 0, "last_signal_seq": 8, "updated_at": "2026-12-30T00:00:01.000Z"}
                ]
            ),
            context(self.engine, "op:sync2", self.actor),
        )
        rows = self.engine.feedback.exposure_state(self.edge.id)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["consecutive_unadopted"], 0)

    def test_ledger_store_filters_and_queries(self):
        self._apply(self._op(), operation_id="op:fb:1")
        second = self._op(
            {"event_id": "fb:evt:2", "idempotency_key": "idem:2", "batch_id": "batch:1", "tier": None, "effect": None, "direction": "+"},
            before=0.06,
            after=0.12,
            magnitude=0.06,
        )
        self._apply(second, operation_id="op:fb:2")
        self.assertEqual(self.engine.feedback.count(), 2)
        self.assertEqual(self.engine.feedback.count(batch_id="batch:1"), 1)
        self.assertEqual(self.engine.feedback.latest_seq(), 2)
        self.assertEqual([row["seq"] for row in self.engine.feedback.list(scene_id=self.scene_id)], [1, 2])
        self.assertEqual([row["seq"] for row in self.engine.feedback.list(tier="T2")], [1])
        self.assertEqual([row["seq"] for row in self.engine.feedback.list(batch_id="batch:1")], [2])
        self.assertEqual(self.engine.feedback.get_by_idempotency_key("idem:2")["event_id"], "fb:evt:2")
        self.assertIsNotNone(self.engine.feedback.find_duplicate(event_id="fb:evt:1"))
        self.assertEqual([row["seq"] for row in self.engine.feedback.list(after_seq=1)], [2])
        self.assertEqual([row["seq"] for row in self.engine.feedback.list(descending=True, limit=1)], [2])


if __name__ == "__main__":
    unittest.main()
