import json
import sqlite3
import tempfile
import unittest
from pathlib import Path

from m1_memory_core.storage import StorageError
from m3_data_governance.relation_chain import RelationChainView, RelationOpsRecordView
from tests.m1_memory_core.storage_test_support import (
    MutableClock,
    context,
    make_engine,
    make_node,
    observation_evidence,
    program_actor,
    user_actor,
)

T0 = "2026-12-30T00:00:00.000Z"


class RelationViewTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="knowu-rel-view-")
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.clock = MutableClock()
        self.engine = make_engine(self.root, clock=self.clock)
        self.addCleanup(self.engine.close)
        self.actor = user_actor()
        self.program = program_actor()
        self.scene = self.engine.scenes.bind_workspace(
            "/work/relation-view", context(self.engine, "op:scene", self.actor)
        )
        self.view = RelationChainView(self.engine)
        self.records = RelationOpsRecordView(self.engine)

    def _node(self, title):
        return make_node(
            self.engine,
            title=title,
            body="正文" + title,
            scene_id=self.scene.scene_id,
            actor=self.actor,
        )

    def _supersede(self, old_id, new_id, label):
        return self.engine.edges.create_supersede(
            old_id, new_id, observation_evidence(label), self.actor,
            context(self.engine, f"op:sup:{label}", self.actor),
        )

    def _raw_conn(self):
        conn = sqlite3.connect(str(self.engine.db_path), isolation_level=None)
        conn.execute("PRAGMA foreign_keys = ON")
        return conn

    def test_bidirectional_chain_hops_paths_and_truncation(self):
        a = self._node("链甲")
        b = self._node("链乙")
        c = self._node("链丙")
        e1 = self._supersede(a.id, b.id, "ab")
        e2 = self._supersede(b.id, c.id, "bc")
        forward = self.view.chain(a.id, direction="forward", max_hops=20)
        self.assertEqual(forward["start"], a.id)
        self.assertEqual(forward["direction"], "forward")
        self.assertEqual(forward["max_hops"], 20)
        self.assertEqual(set(forward["nodes"]), {a.id, b.id, c.id})
        self.assertEqual(forward["nodes"][a.id]["hop"], 0)
        self.assertEqual(forward["nodes"][b.id]["hop"], 1)
        self.assertEqual(forward["nodes"][c.id]["hop"], 2)
        self.assertEqual(forward["node_count"], 3)
        self.assertEqual(forward["edge_count"], 2)
        self.assertEqual({edge["edge_id"] for edge in forward["edges"]}, {e1.id, e2.id})
        self.assertTrue(all(edge["state"] == "active" for edge in forward["edges"]))
        self.assertEqual(
            [(path["side"], path["node_ids"], path["edge_ids"], path["hops"]) for path in forward["paths"]],
            [
                ("forward", [a.id, b.id], [e1.id], 1),
                ("forward", [a.id, b.id, c.id], [e1.id, e2.id], 2),
            ],
        )
        self.assertFalse(forward["truncated"])
        self.assertFalse(forward["cycles_detected"])

        backward = self.view.chain(c.id, direction="backward", max_hops=20)
        self.assertEqual(set(backward["nodes"]), {a.id, b.id, c.id})
        self.assertEqual(backward["nodes"][c.id]["hop"], 0)
        self.assertEqual(backward["nodes"][b.id]["hop"], 1)
        self.assertEqual(backward["nodes"][a.id]["hop"], 2)
        self.assertEqual(
            {tuple(path["node_ids"]) for path in backward["paths"]},
            {(c.id, b.id), (c.id, b.id, a.id)},
        )
        self.assertTrue(all(path["side"] == "backward" for path in backward["paths"]))

        both = self.view.both(b.id)
        self.assertEqual(both["node_count"], 3)
        self.assertEqual(both["nodes"][a.id]["sides"], ["backward"])
        self.assertEqual(both["nodes"][b.id]["sides"], ["root"])
        self.assertEqual(both["nodes"][c.id]["sides"], ["forward"])
        self.assertEqual({edge["edge_id"]: edge["sides"] for edge in both["edges"]}, {e1.id: ["backward"], e2.id: ["forward"]})

        limited = self.view.forward(a.id, max_hops=1)
        self.assertEqual(set(limited["nodes"]), {a.id, b.id})
        self.assertTrue(limited["truncated"])
        self.assertEqual(limited["nodes"][b.id]["hop"], 1)
        zero = self.view.forward(a.id, max_hops=0)
        self.assertEqual(set(zero["nodes"]), {a.id})
        self.assertTrue(zero["truncated"])
        # terminal node with no outgoing edges is not truncated
        self.assertFalse(self.view.forward(c.id, max_hops=1)["truncated"])
        with self.assertRaises(StorageError) as err:
            self.view.chain(a.id, direction="sideways")
        self.assertEqual(err.exception.code, "E_QUERY_INVALID")
        with self.assertRaises(StorageError) as err:
            self.view.chain(a.id, max_hops=-1)
        self.assertEqual(err.exception.code, "E_QUERY_INVALID")
        with self.assertRaises(StorageError) as err:
            self.view.chain("", direction="both")
        self.assertEqual(err.exception.code, "E_QUERY_INVALID")

    def test_archived_revoked_edges_excluded_and_archived_nodes_remain_explainable(self):
        a = self._node("状态甲")
        b = self._node("状态乙")
        c = self._node("状态丙")
        ab = self._supersede(a.id, b.id, "ab")
        bc = self._supersede(b.id, c.id, "bc")
        self.engine.edges.archive_edge(
            bc.id, observation_evidence("arch"), context(self.engine, "op:arch-bc", self.program)
        )
        forward = self.view.forward(a.id)
        self.assertEqual(set(forward["nodes"]), {a.id, b.id})
        self.assertEqual([edge["edge_id"] for edge in forward["edges"]], [ab.id])
        self.assertFalse(forward["truncated"])
        restored = self.engine.edges.restore_edge(
            bc.id, observation_evidence("restore"), context(self.engine, "op:restore-bc", self.actor)
        )
        self.assertEqual(restored.status, "active")
        # revoke bc via a registered rollback record
        raw = self._raw_conn()
        self.addCleanup(raw.close)
        after_snapshot = json.dumps(
            {"nodes": {}, "edges": [{"edge_id": bc.id, "src_id": b.id, "dst_id": c.id, "type": "supersede"}]}
        )
        raw.execute(
            "INSERT INTO node_relation_ops(op_id, action, actor_id, created_at, operation_id, source_node_ids,"
            " target_node_ids, before_snapshot, after_snapshot, evidence)"
            " VALUES ('op:creator-bc', 'supersede', 'user:alice', ?, 'op:creator-bc', ?, ?, '{}', ?, ?)",
            (T0, json.dumps([b.id]), json.dumps([c.id]), after_snapshot, json.dumps(observation_evidence("sup"))),
        )
        raw.execute(
            "INSERT INTO node_relation_ops(op_id, action, actor_id, created_at, operation_id, source_node_ids,"
            " target_node_ids, before_snapshot, after_snapshot, evidence, rollback_of_op_id)"
            " VALUES ('op:rb-bc', 'rollback', 'user:alice', ?, 'op:rb-bc', '[]', '[]', '{}', '{}', ?, 'op:creator-bc')",
            (T0, json.dumps(observation_evidence("rb"))),
        )
        self.engine.edges.revoke_edge(
            bc.id, "op:creator-bc", "op:rb-bc", observation_evidence("revoke"),
            self.engine.issue_context(operation_id="op:revoke-bc", actor=self.program),
        )
        self.assertEqual(self.engine.edges.effective_state(bc.id), "revoked")
        after_revoke = self.view.forward(a.id)
        self.assertEqual(set(after_revoke["nodes"]), {a.id, b.id})
        self.assertEqual([edge["edge_id"] for edge in after_revoke["edges"]], [ab.id])
        # archived intermediate node remains traversable/explainable via active edges
        raw.execute("UPDATE nodes SET status = 'archived' WHERE id = ?", (b.id,))
        explain = self.view.chain(b.id, direction="both")
        self.assertEqual(set(explain["nodes"]), {a.id, b.id})
        self.assertEqual(explain["nodes"][b.id]["stored_status"], "archived")
        self.assertEqual(explain["nodes"][b.id]["effective_status"], "archived")
        self.assertEqual(explain["nodes"][a.id]["effective_status"], "superseded")
        self.assertTrue(explain["nodes"][b.id]["exists"])
        self.assertEqual(explain["nodes"][a.id]["hop"], 1)
        self.assertEqual(explain["nodes"][a.id]["sides"], ["backward"])
        self.assertEqual(explain["nodes"][b.id]["sides"], ["root"])

    def test_cycle_is_detected_and_traversal_terminates(self):
        x = self._node("环甲")
        y = self._node("环乙")
        z = self._node("环丙")
        raw = self._raw_conn()
        self.addCleanup(raw.close)
        evidence = json.dumps(observation_evidence("cycle"))
        for index, (src_id, dst_id) in enumerate(((x.id, y.id), (y.id, z.id), (z.id, x.id))):
            raw.execute(
                "INSERT INTO edges(id, type, src_id, dst_id, evidence, created_by, created_at, updated_at)"
                " VALUES (?, 'supersede', ?, ?, ?, 'user:x', ?, ?)",
                (f"edge:cycle:{index}", src_id, dst_id, evidence, T0, T0),
            )
            raw.execute(
                "INSERT INTO edge_events(event_id, edge_id, kind, actor_kind, direction, magnitude, evidence, time, operation_id)"
                " VALUES (?, ?, 'edge_created', NULL, 'none', 0, ?, ?, 'op:cycle')",
                (f"event:cycle:{index}", f"edge:cycle:{index}", evidence, T0),
            )
        result = self.view.forward(x.id, max_hops=10)
        self.assertTrue(result["cycles_detected"])
        self.assertEqual(set(result["nodes"]), {x.id, y.id, z.id})
        self.assertEqual(result["edge_count"], 3)
        self.assertTrue(all(path["hops"] <= 2 for path in result["paths"]))
        backward = self.view.backward(x.id, max_hops=10)
        self.assertTrue(backward["cycles_detected"])
        self.assertEqual(set(backward["nodes"]), {x.id, y.id, z.id})

    def test_operation_record_read_view_history_corrections_and_append_only(self):
        a = self._node("记录甲")
        b = self._node("记录乙")
        promote_id = self.engine.relation_ops.append(
            action="promote",
            actor_id="user:alice",
            source_node_ids=[a.id],
            target_node_ids=[b.id],
            before_snapshot={},
            after_snapshot={"result": b.id},
            evidence=[{"kind": "event", "event_id": "concept_promote:op:promote"}],
            operation_id="op:promote",
            basis="concept.promote_min_refs=2; name=记录",
            reviewer_kind="rule",
        )
        hb_id = self.engine.relation_ops.append(
            action="history_backfill",
            actor_id="program:backfill",
            source_node_ids=[a.id, b.id],
            target_node_ids=[],
            before_snapshot={"edges": {"edge:x": {"u": 0.0, "before_u": 0.0}}},
            after_snapshot={"edges": {"edge:x": {"u": 0.1}}},
            evidence=[{"kind": "event", "event_id": "history_backfill:batch:hb"}],
            operation_id="op:hb",
            basis="history_backfill:scope=all",
            batch_id="batch:hb",
            manifest_ref="manifest:hb",
        )
        record = self.records.get(promote_id)
        self.assertEqual(record["op_id"], promote_id)
        self.assertEqual(record["action"], "promote")
        self.assertEqual(record["source_node_ids"], [a.id])
        self.assertEqual(record["target_node_ids"], [b.id])
        self.assertEqual(record["basis"], "concept.promote_min_refs=2; name=记录")
        self.assertEqual(record["reviewer_kind"], "rule")
        self.assertFalse(record["is_correction"])
        self.assertIsNone(self.records.get("op:missing"))
        self.assertEqual(
            [item["op_id"] for item in self.records.list(action="promote")], [promote_id]
        )
        self.assertEqual(
            [item["op_id"] for item in self.records.list(action="history_backfill", batch_id="batch:hb")],
            [hb_id],
        )
        self.assertEqual(
            [item["op_id"] for item in self.records.history_for_node(a.id)],
            [promote_id, hb_id],
        )
        self.assertEqual(
            [item["op_id"] for item in self.records.history_for_node(b.id)],
            [promote_id, hb_id],
        )
        self.assertEqual(self.records.list(node_id=a.id, limit=1), [self.records.get(promote_id)])
        self.assertEqual(self.records.list(node_id=a.id, offset=1), [self.records.get(hb_id)])
        # correction record references original via rollback_of_op_id + metadata.correction_of
        raw = self._raw_conn()
        self.addCleanup(raw.close)
        raw.execute(
            "INSERT INTO node_relation_ops(op_id, action, actor_id, created_at, operation_id, source_node_ids,"
            " target_node_ids, basis, reviewer_kind, reviewer, confidence, before_snapshot, after_snapshot,"
            " evidence, metadata) VALUES ('raw:review:1', 'review', 'user:x', ?, 'op:raw', '[]', '[]',"
            " 'initial', 'llm', 'model-a', 0.6, '{}', '{}', ?, '{}')",
            (T0, json.dumps([{"kind": "event", "event_id": "raw:e"}])),
        )
        correction_id = self.engine.relation_ops.append_correction(
            original_op_id="raw:review:1",
            action="review",
            actor_id="user:alice",
            source_node_ids=[],
            target_node_ids=[],
            before_snapshot={},
            after_snapshot={},
            evidence=[{"kind": "event", "event_id": "correction_of:raw:review:1"}],
            operation_id="op:correction",
            basis="corrected",
            reviewer_kind="human",
            reviewer="alice",
            confidence=0.9,
            metadata={"note": "recheck"},
            actor=self.actor,
        )
        corrections = self.records.corrections_of("raw:review:1")
        self.assertEqual([item["op_id"] for item in corrections], [correction_id])
        self.assertTrue(corrections[0]["is_correction"])
        self.assertEqual(corrections[0]["rollback_of_op_id"], "raw:review:1")
        self.assertEqual(corrections[0]["metadata"]["correction_of"], "raw:review:1")
        self.assertIsNone(self.records.rollback_of(promote_id))
        with self.assertRaises(sqlite3.DatabaseError) as exc:
            raw.execute("UPDATE node_relation_ops SET basis = 'tamper' WHERE op_id = ?", (promote_id,))
        self.assertIn("append_only:node_relation_ops", str(exc.exception))
        with self.assertRaises(sqlite3.DatabaseError) as exc:
            raw.execute("DELETE FROM node_relation_ops WHERE op_id = ?", (promote_id,))
        self.assertIn("append_only:node_relation_ops", str(exc.exception))
        self.assertIsNotNone(self.records.get(promote_id))

    def test_relation_op_record_op_is_part_of_write_operation_union(self):
        from typing import get_args

        from m1_memory_core.storage import RelationOpRecordOp
        from m1_memory_core.storage.operations import WriteOperation

        self.assertIn(RelationOpRecordOp, get_args(WriteOperation))


if __name__ == "__main__":
    unittest.main()
