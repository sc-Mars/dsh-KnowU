import json
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from m1_memory_core.storage import (
    NodePatch,
    RelationOpAppendOp,
    StorageError,
)
from m2_memory_policy.relation_ops import RelationOpsError, RelationOpsService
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
EVIDENCE_JSON = json.dumps([{"kind": "event", "event_id": "raw:e"}])
OPS_INSERT = (
    "INSERT INTO node_relation_ops(op_id, action, actor_id, created_at, operation_id, source_node_ids,"
    " target_node_ids, basis, reviewer_kind, reviewer, confidence, batch_id, manifest_ref,"
    " before_snapshot, after_snapshot, evidence, rollback_of_op_id, metadata)"
    " VALUES (?, ?, 'user:x', ?, 'op:raw', '[]', '[]', ?, ?, ?, ?, ?, NULL, '{}', '{}', ?, NULL, '{}')"
)


class RelationOpsTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="knowu-rel-ops-")
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.clock = MutableClock()
        self.engine = make_engine(self.root, clock=self.clock)
        self.addCleanup(self.engine.close)
        self.actor = user_actor()
        self.program = program_actor()
        self.scene = self.engine.scenes.bind_workspace(
            "/work/relation-ops", context(self.engine, "op:scene", self.actor)
        )
        self.service = RelationOpsService(self.engine, ttl_seconds=600, clock=self.clock)

    # ------------------------------------------------------------------ helpers
    def _node(self, title, body, *, scene=None, **extra):
        return make_node(
            self.engine,
            title=title,
            body=body,
            scene_id=(scene or self.scene).scene_id,
            actor=self.actor,
            **extra,
        )

    def _counts(self):
        conn = sqlite3.connect(str(self.engine.db_path))
        try:
            return {
                table: conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
                for table in (
                    "nodes",
                    "edges",
                    "edge_events",
                    "edge_snapshot",
                    "node_relation_ops",
                    "edge_revocations",
                )
            }
        finally:
            conn.close()

    def _active_ids(self):
        return {
            node.id
            for node in self.engine.nodes.list(effective_status="active", exclude_anchors=True)
        }

    def _snapshot_map(self):
        return {
            edge.id: edge.to_dict()
            for edge in self.engine.edges.list(edge_type="related", status="active")
        }

    def _result(self, title="合并结果", content="合并后的新正文", **extra):
        result = {"title": title, "content": content}
        result.update(extra)
        return result

    def _raw_conn(self):
        conn = sqlite3.connect(str(self.engine.db_path), isolation_level=None)
        conn.execute("PRAGMA foreign_keys = ON")
        return conn

    # ------------------------------------------------------------------ schema/guards
    def test_relation_ops_check_accepts_eight_actions_and_rejects_unknown_and_guards(self):
        raw = self._raw_conn()
        self.addCleanup(raw.close)
        rows = [
            ("raw:1:supersede", "supersede", None, None, None, None, None),
            ("raw:2:merge", "merge", "merge basis", None, None, None, None),
            ("raw:3:split", "split", "split basis", None, None, None, None),
            ("raw:4:keep", "keep", "keep basis", None, None, None, "batch:1"),
            ("raw:5:review", "review", "review basis", "llm", "model-a", 0.7, None),
            ("raw:6:rollback", "rollback", None, None, None, None, None),
            ("raw:7:promote", "promote", "promote basis", "rule", None, None, None),
            ("raw:8:history", "history_backfill", "history_backfill:x", None, None, None, "batch:hb"),
        ]
        for op_id, action, basis, reviewer_kind, reviewer, confidence, batch_id in rows:
            raw.execute(
                OPS_INSERT,
                (op_id, action, T0, basis, reviewer_kind, reviewer, confidence, batch_id, EVIDENCE_JSON),
            )
        self.assertEqual(raw.execute("SELECT COUNT(*) FROM node_relation_ops").fetchone()[0], 8)
        self.assertEqual(
            {row[0] for row in raw.execute("SELECT action FROM node_relation_ops")},
            {
                "supersede",
                "merge",
                "split",
                "keep",
                "review",
                "rollback",
                "promote",
                "history_backfill",
            },
        )
        with self.assertRaises(sqlite3.DatabaseError) as exc:
            raw.execute(OPS_INSERT, ("raw:unknown", "delete", T0, None, None, None, None, None, EVIDENCE_JSON))
        self.assertIn("CHECK constraint", str(exc.exception))
        rejects = [
            (("bad:promote-basis", "promote", T0, None, "rule", None, None, None, EVIDENCE_JSON), "relation_promote_fields_required"),
            (("bad:promote-kind", "promote", T0, "b", None, None, None, None, EVIDENCE_JSON), "relation_promote_fields_required"),
            (("bad:hb-batch", "history_backfill", T0, "b", None, None, None, None, EVIDENCE_JSON), "relation_history_backfill_fields_required"),
            (("bad:hb-basis", "history_backfill", T0, None, None, None, None, "batch:x", EVIDENCE_JSON), "relation_history_backfill_fields_required"),
            (("bad:review", "review", T0, "b", "llm", "m", None, None, EVIDENCE_JSON), "relation_review_fields_required"),
            (("bad:merge", "merge", T0, None, None, None, None, None, EVIDENCE_JSON), "relation_basis_required"),
            (("bad:split", "split", T0, "   ", None, None, None, None, EVIDENCE_JSON), "relation_basis_required"),
            (("bad:keep", "keep", T0, None, None, None, None, "batch:k", EVIDENCE_JSON), "relation_basis_required"),
        ]
        for params, expected in rejects:
            with self.subTest(expected=expected, op=params[0]):
                with self.assertRaises(sqlite3.DatabaseError) as exc:
                    raw.execute(OPS_INSERT, params)
                self.assertIn(expected, str(exc.exception))
        with self.assertRaises(sqlite3.DatabaseError) as exc:
            raw.execute("UPDATE node_relation_ops SET basis = 'changed' WHERE op_id = 'raw:1:supersede'")
        self.assertIn("append_only:node_relation_ops", str(exc.exception))
        with self.assertRaises(sqlite3.DatabaseError) as exc:
            raw.execute("DELETE FROM node_relation_ops")
        self.assertIn("append_only:node_relation_ops", str(exc.exception))
        self.assertEqual(raw.execute("SELECT COUNT(*) FROM node_relation_ops").fetchone()[0], 8)

    def test_relation_op_append_promote_history_backfill_atomicity_and_correction(self):
        promote_ev = [{"kind": "event", "event_id": "concept_promote:op:promote"}]
        promote_id = self.engine.relation_ops.append(
            action="promote",
            actor_id="user:alice",
            source_node_ids=[self.scene.scene_anchor_id],
            target_node_ids=[self.scene.scene_anchor_id],
            before_snapshot={},
            after_snapshot={"result": "node:upper"},
            evidence=promote_ev,
            operation_id="op:promote",
            basis="concept.promote_min_refs=2; name=概念甲",
            reviewer_kind="rule",
            metadata={"rule": "concept.promote_min_refs"},
        )
        promote = self.engine.relation_ops.get(promote_id)
        self.assertIsNotNone(promote)
        self.assertEqual(promote.action, "promote")
        self.assertEqual(promote.actor_id, "user:alice")
        self.assertEqual(promote.operation_id, "op:promote")
        self.assertEqual(promote.reviewer_kind, "rule")
        self.assertEqual(promote.basis, "concept.promote_min_refs=2; name=概念甲")
        self.assertEqual(promote.source_node_ids, (self.scene.scene_anchor_id,))
        self.assertEqual(promote.metadata, {"rule": "concept.promote_min_refs"})
        self.assertEqual(promote.evidence[0]["event_id"], "concept_promote:op:promote")
        edges_after_promote = self._counts()["edges"]

        hb_id = self.engine.relation_ops.append(
            action="history_backfill",
            actor_id="program:backfill",
            source_node_ids=[],
            target_node_ids=[],
            before_snapshot={"edges": {"edge:x": {"u": 0.1, "before_u": 0.1}}},
            after_snapshot={"edges": {"edge:x": {"u": 0.2}}},
            evidence=[
                {"kind": "event", "event_id": "history_backfill:batch:hb1"},
                {"kind": "event", "event_id": "history_backfill:meta"},
            ],
            operation_id="op:hb1",
            basis="history_backfill:scope=all",
            batch_id="batch:hb1",
            manifest_ref="manifest:hb1",
        )
        history = self.engine.relation_ops.get(hb_id)
        self.assertEqual(history.action, "history_backfill")
        self.assertEqual(history.batch_id, "batch:hb1")
        self.assertEqual(history.manifest_ref, "manifest:hb1")
        self.assertEqual(history.after_snapshot["edges"]["edge:x"]["u"], 0.2)
        self.assertEqual(self.engine.relation_ops.list(action="history_backfill", batch_id="batch:hb1")[0].op_id, hb_id)
        self.assertEqual(self.engine.relation_ops.list(action="promote")[0].op_id, promote_id)
        self.assertEqual(self._counts()["edges"], edges_after_promote)  # append never writes edges

        # submit_batch atomicity: second op invalid -> first append is rolled back too.
        before = self._counts()["node_relation_ops"]
        ctx = self.engine.issue_context(operation_id="op:append-batch", actor=self.program)
        good = RelationOpAppendOp(
            action="promote",
            actor_id="user:alice",
            source_node_ids=[],
            target_node_ids=[],
            before_snapshot={},
            after_snapshot={},
            evidence=promote_ev,
            operation_id="op:append-batch",
            basis="b",
            reviewer_kind="rule",
        )
        bad = RelationOpAppendOp(
            action="merge",
            actor_id="user:alice",
            source_node_ids=[],
            target_node_ids=[],
            before_snapshot={},
            after_snapshot={},
            evidence=promote_ev,
            operation_id="op:append-batch",
            basis="b",
        )
        with self.assertRaises(StorageError) as err:
            self.engine.submit_batch([good, bad], ctx)
        self.assertEqual(err.exception.code, "E_WRITE_OPERATION_INVALID")
        self.assertEqual(self._counts()["node_relation_ops"], before)

        # handler validation guards
        with self.assertRaises(StorageError) as err:
            self.engine.relation_ops.append(
                action="promote",
                actor_id="user:alice",
                source_node_ids=[],
                target_node_ids=[],
                before_snapshot={},
                after_snapshot={},
                evidence=promote_ev,
                operation_id="op:promote-bad",
                basis=None,
                reviewer_kind="rule",
            )
        self.assertEqual(err.exception.code, "E_RELATION_REVIEW_FIELDS_REQUIRED")
        with self.assertRaises(StorageError) as err:
            self.engine.relation_ops.append(
                action="history_backfill",
                actor_id="user:alice",
                source_node_ids=[],
                target_node_ids=[],
                before_snapshot={},
                after_snapshot={},
                evidence=promote_ev,
                operation_id="op:hb-bad",
                basis="history_backfill:x",
                batch_id=None,
            )
        self.assertEqual(err.exception.code, "E_WRITE_OPERATION_INVALID")
        ctx_bad = self.engine.issue_context(operation_id="op:ctx-a", actor=self.program)
        with self.assertRaises(StorageError) as err:
            self.engine.submit(
                RelationOpAppendOp(
                    action="promote",
                    actor_id="user:alice",
                    source_node_ids=[],
                    target_node_ids=[],
                    before_snapshot={},
                    after_snapshot={},
                    evidence=promote_ev,
                    operation_id="op:ctx-b",
                    basis="b",
                    reviewer_kind="rule",
                ),
                ctx_bad,
            )
        self.assertEqual(err.exception.code, "E_WRITE_CONTEXT_INVALID")
        self.assertEqual(self._counts()["node_relation_ops"], before)

        # corrections append a new record referencing the original (no state change)
        raw = self._raw_conn()
        self.addCleanup(raw.close)
        raw.execute(
            OPS_INSERT,
            ("raw:review:1", "review", T0, "initial basis", "llm", "model-a", 0.6, None, EVIDENCE_JSON),
        )
        correction_id = self.engine.relation_ops.append_correction(
            original_op_id="raw:review:1",
            action="review",
            actor_id="user:alice",
            source_node_ids=[],
            target_node_ids=[],
            before_snapshot={"correction_of": "raw:review:1"},
            after_snapshot={"note": "二次复核"},
            evidence=[{"kind": "event", "event_id": "correction_of:raw:review:1"}],
            operation_id="op:correction",
            basis="corrected review basis",
            reviewer_kind="human",
            reviewer="alice",
            confidence=0.9,
            metadata={"note": "二次复核"},
            actor=self.actor,
        )
        correction = self.engine.relation_ops.get(correction_id)
        self.assertEqual(correction.action, "review")
        self.assertEqual(correction.rollback_of_op_id, "raw:review:1")
        self.assertEqual(correction.metadata["correction_of"], "raw:review:1")
        self.assertEqual(correction.basis, "corrected review basis")
        self.assertEqual(correction.reviewer_kind, "human")
        self.assertEqual(correction.confidence, 0.9)
        self.assertEqual(self.engine.relation_ops.get("raw:review:1").basis, "initial basis")
        with self.assertRaises(StorageError) as err:
            self.engine.relation_ops.append_correction(
                original_op_id="raw:review:1",
                action="merge",
                actor_id="user:alice",
                source_node_ids=[],
                target_node_ids=[],
                before_snapshot={},
                after_snapshot={},
                evidence=[{"kind": "event", "event_id": "x"}],
                operation_id="op:correction-bad",
                basis="b",
            )
        self.assertEqual(err.exception.code, "E_WRITE_OPERATION_INVALID")

    # ------------------------------------------------------------------ merge 2 -> 1 and rollback
    def test_merge_two_to_one_idempotent_and_rollback_full_reconciliation(self):
        n1 = self._node("源一", "正文一")
        n2 = self._node("源二", "正文二")
        pointer = {
            "host": "dsh",
            "session": "s1",
            "turn": "1",
            "offset": {"start": 0, "end": 4},
            "sha256": "a" * 64,
        }
        n1 = self.engine.nodes.attach_reference_text(
            n1.id, "旧原文片段", [pointer], ["idx:old:1"], n1.revision,
            context(self.engine, "op:ref-n1", self.actor),
        )
        # related edge with U/A/P to prove merge/rollback never touches channel snapshots
        related = self.engine.edges.get_or_create_related(
            n1.id, n2.id, self.actor, context(self.engine, "op:rel", self.actor)
        )
        for channel, magnitude in (("U", 0.4), ("A", 0.2), ("P", 0.1)):
            self.engine.edges.append_related_delta(
                related.id, channel, "+", magnitude, observation_evidence("seed"), self.actor,
                self.engine.edge_params, context(self.engine, f"op:rel-{channel}", self.actor),
            )
        before_active = self._active_ids()
        before_n1 = n1.to_dict()
        before_n2 = n2.to_dict()
        before_counts = self._counts()
        before_snapshots = self._snapshot_map()
        before_related_events = len(self.engine.ledger.read_events(related.id))
        before_edge_evidence = {e.id: e.evidence for e in self.engine.edges.list()}

        result_spec = self._result(
            type="merged",
            source_refs=[{"kind": "uri", "uri": "new://merge-source"}],
            evidence=[{"kind": "observation", "note": "本次合并新证据"}],
        )
        preview = self.service.preview_merge(
            [n1.id, n2.id], result_spec, "语义接近且互补", actor=self.actor
        )
        self.assertTrue(preview["ok"])
        self.assertEqual(preview["status"], "preview")
        self.assertIn(".", preview["confirm_token"])
        self.assertEqual(preview["preview"]["operation"], "merge")
        self.assertEqual(preview["preview"]["source_node_ids"], [n1.id, n2.id])
        self.assertEqual(preview["preview"]["nodes_to_archive"], [n1.id, n2.id])
        self.assertEqual(len(preview["preview"]["edges_to_create"]), 2)
        self.assertEqual(preview["preview"]["result"], {"title": "合并结果", "content": "合并后的新正文", "type": "merged"})
        self.assertEqual(preview["warnings"], [])
        self.assertEqual(preview["skipped"], [])
        self.assertEqual(self._counts(), before_counts)
        self.assertEqual(self._active_ids(), before_active)
        token = preview["confirm_token"]

        # explicit confirmation guards: every failure is zero state change
        guard_cases = [
            (dict(confirm=False, confirm_token=token, confirmed_by="user:alice"), "E_RELATION_CONFIRMATION_REQUIRED"),
            (dict(confirm=True, confirm_token="", confirmed_by="user:alice"), "E_RELATION_CONFIRMATION_REQUIRED"),
            (dict(confirm=True, confirm_token=token, confirmed_by=None), "E_RELATION_CONFIRMATION_REQUIRED"),
            (dict(confirm=True, confirm_token=token, confirmed_by="agent:bot"), "E_RELATION_CONFIRMATION_REQUIRED"),
            (dict(confirm=True, confirm_token="rpreview:missing.raw", confirmed_by="user:alice"), "E_RELATION_CONFIRM_TOKEN_INVALID"),
            (dict(confirm=True, confirm_token=token + "tamper", confirmed_by="user:alice"), "E_RELATION_CONFIRM_TOKEN_INVALID"),
        ]
        for kwargs, code in guard_cases:
            with self.subTest(code=code):
                with self.assertRaises(RelationOpsError) as err:
                    self.service.apply_merge(
                        [n1.id, n2.id], result_spec, "语义接近且互补", actor=self.actor, **kwargs
                    )
                self.assertEqual(err.exception.code, code)
                self.assertEqual(self._counts(), before_counts)
        with self.assertRaises(RelationOpsError) as err:
            self.service.apply_merge(
                [n1.id, n2.id],
                self._result(title="不同结果"),
                "语义接近且互补",
                confirm_token=token,
                confirm=True,
                confirmed_by="user:alice",
                actor=self.actor,
            )
        self.assertEqual(err.exception.code, "E_RELATION_CONFIRM_TOKEN_INVALID")
        self.assertEqual(self._counts(), before_counts)

        applied = self.service.apply_merge(
            [n1.id, n2.id],
            result_spec,
            "语义接近且互补",
            confirm_token=token,
            confirm=True,
            confirmed_by="user:alice",
            actor=self.actor,
        )
        self.assertTrue(applied["ok"])
        self.assertEqual(applied["status"], "applied")
        op_id = applied["operation_id"]
        result_node_id = applied["result_node_id"]
        self.assertEqual(applied["source_node_ids"], [n1.id, n2.id])
        self.assertEqual(applied["archived_node_ids"], [n1.id, n2.id])
        self.assertEqual(len(applied["supersede_edges"]), 2)
        self.assertEqual({(e["from"], e["to"]) for e in applied["supersede_edges"]}, {(n1.id, result_node_id), (n2.id, result_node_id)})
        self.assertTrue(applied["rollback_available"])
        record = self.engine.relation_ops.get(op_id)
        self.assertEqual(record.action, "merge")
        self.assertEqual(record.target_node_ids, (result_node_id,))
        self.assertEqual(record.source_node_ids, (n1.id, n2.id))
        self.assertEqual(record.basis, "语义接近且互补")
        self.assertEqual(record.reviewer_kind, "human")
        self.assertEqual(record.reviewer, "user:alice")
        self.assertEqual(record.metadata["confirmed_by"], "user:alice")
        self.assertTrue(record.metadata["token_ref"])
        self.assertEqual(set(record.before_snapshot["nodes"]), {n1.id, n2.id})
        self.assertEqual(
            record.before_snapshot["nodes"][n1.id],
            {key: value for key, value in before_n1.items() if key not in ("id", "created_at")},
        )
        self.assertEqual(record.after_snapshot["nodes"][result_node_id]["revision"], 1)
        self.assertEqual(record.after_snapshot["nodes"][n1.id]["status"], "archived")

        result = self.engine.nodes.get(result_node_id)
        self.assertEqual(result.title, "合并结果")
        self.assertEqual(result.body, "合并后的新正文")
        self.assertEqual(result.type, "merged")
        self.assertEqual(result.status, "active")
        self.assertEqual(result.revision, 1)
        self.assertEqual(result.scene_id, self.scene.scene_id)
        self.assertEqual(result.source_kind, "user_confirmed")
        self.assertIsNone(result.reference_text)
        self.assertEqual(result.reference_pointers, ())
        self.assertEqual(result.original_index_refs, ())
        self.assertEqual(
            list(result.evidence),
            [
                {"kind": "event", "event_id": f"user_confirmed:{op_id}"},
                {"kind": "event", "event_id": f"relation_op:{op_id}"},
                {"kind": "observation", "note": "本次合并新证据"},
            ],
        )
        self.assertEqual(
            result.source_refs,
            (
                {"kind": "event", "event_id": f"relation_op:{op_id}"},
                {"kind": "uri", "uri": "new://merge-source"},
            ),
        )
        # old sources keep all their fields, only storage status flips to explicit archived
        for old_id, before in ((n1.id, before_n1), (n2.id, before_n2)):
            current = self.engine.nodes.get(old_id)
            self.assertEqual(current.status, "archived")
            self.assertEqual(self.engine.nodes.effective_status(old_id), "archived")
            data = current.to_dict()
            for key in ("title", "body", "source_kind", "source_refs", "evidence", "reference_text",
                        "reference_pointers", "original_index_refs", "type", "scene_id", "created_at"):
                self.assertEqual(data[key], before[key], f"{old_id}:{key}")
            self.assertEqual(current.revision, before["revision"] + 1)
        self.assertEqual(self.engine.nodes.effective_status(result_node_id), "active")
        # edges: two new supersede edges, old related edge + evidence untouched
        after_edges = {e.id: e for e in self.engine.edges.list()}
        self.assertEqual(len(after_edges), before_counts["edges"] + 2)
        for item in applied["supersede_edges"]:
            edge = self.engine.edges.get(item["edge_id"])
            self.assertEqual(edge.type, "supersede")
            self.assertEqual(edge.status, "active")
            self.assertEqual(edge.evidence[0], {"kind": "event", "event_id": f"relation_op:{op_id}"})
            self.assertNotIn({"kind": "uri", "uri": "new://merge-source"}, edge.evidence)
        for old_edge_id, evidence in before_edge_evidence.items():
            self.assertEqual(after_edges[old_edge_id].evidence, evidence)
        after_counts = self._counts()
        self.assertEqual(after_counts["nodes"], before_counts["nodes"] + 1)
        self.assertEqual(after_counts["edges"], before_counts["edges"] + 2)
        self.assertEqual(after_counts["edge_events"], before_counts["edge_events"] + 2)
        self.assertEqual(after_counts["node_relation_ops"], before_counts["node_relation_ops"] + 1)
        self.assertEqual(after_counts["edge_revocations"], before_counts["edge_revocations"])
        self.assertEqual(after_counts["edge_snapshot"], before_counts["edge_snapshot"])
        self.assertEqual(self._snapshot_map(), before_snapshots)
        self.assertEqual(len(self.engine.ledger.read_events(related.id)), before_related_events)

        # idempotent retry returns the first result and writes nothing
        retry = self.service.apply_merge(
            [n1.id, n2.id], result_spec, "语义接近且互补",
            confirm_token=token, confirm=True, confirmed_by="user:alice", actor=self.actor,
        )
        self.assertEqual(retry["operation_id"], op_id)
        self.assertEqual(retry["result_node_id"], result_node_id)
        self.assertEqual(self._counts(), after_counts)
        # same token, different request -> token invalid (zero change)
        with self.assertRaises(RelationOpsError) as err:
            self.service.apply_merge(
                [n1.id, n2.id], result_spec, "另一依据",
                confirm_token=token, confirm=True, confirmed_by="user:alice", actor=self.actor,
            )
        self.assertEqual(err.exception.code, "E_RELATION_CONFIRM_TOKEN_INVALID")

        # ---------------- rollback
        active_before_rollback = self._active_ids()
        rollback_preview = self.service.preview_rollback(op_id, actor=self.actor)
        self.assertEqual(rollback_preview["status"], "preview")
        self.assertEqual(rollback_preview["preview"]["rollback_action"], "merge")
        self.assertEqual(rollback_preview["preview"]["nodes_to_archive"], [result_node_id])
        self.assertEqual(rollback_preview["preview"]["nodes_to_restore"], [n1.id, n2.id])
        self.assertEqual(
            set(rollback_preview["preview"]["edges_to_revoke"]),
            {item["edge_id"] for item in applied["supersede_edges"]},
        )
        self.assertEqual(self._counts(), after_counts)
        rollback_token = rollback_preview["confirm_token"]
        for kwargs, code in [
            (dict(confirm=False, confirm_token=rollback_token, confirmed_by="user:alice"), "E_RELATION_CONFIRMATION_REQUIRED"),
            (dict(confirm=True, confirm_token=rollback_token, confirmed_by=None), "E_RELATION_CONFIRMATION_REQUIRED"),
            (dict(confirm=True, confirm_token="rpreview:none.x", confirmed_by="user:alice"), "E_RELATION_CONFIRM_TOKEN_INVALID"),
        ]:
            with self.assertRaises(RelationOpsError) as err:
                self.service.apply_rollback(op_id, actor=self.actor, **kwargs)
            self.assertEqual(err.exception.code, code)
            self.assertEqual(self._counts(), after_counts)
        rolled = self.service.apply_rollback(
            op_id,
            confirm_token=rollback_token,
            confirm=True,
            confirmed_by="user:alice",
            actor=self.actor,
        )
        self.assertTrue(rolled["ok"])
        self.assertEqual(rolled["status"], "applied")
        self.assertEqual(rolled["rollback_of_op_id"], op_id)
        self.assertEqual(rolled["rollback_action"], "merge")
        self.assertEqual(rolled["archived_node_ids"], [result_node_id])
        self.assertEqual(rolled["restored_node_ids"], [n1.id, n2.id])
        self.assertEqual(set(rolled["revoked_edge_ids"]), {item["edge_id"] for item in applied["supersede_edges"]})
        rollback_op_id = rolled["operation_id"]
        rollback_record = self.engine.relation_ops.get(rollback_op_id)
        self.assertEqual(rollback_record.action, "rollback")
        self.assertEqual(rollback_record.rollback_of_op_id, op_id)
        self.assertEqual(rollback_record.source_node_ids, (result_node_id,))
        self.assertEqual(rollback_record.target_node_ids, (n1.id, n2.id))
        # old nodes fully restored exactly (all fields incl. revision/updated_at/reference)
        self.assertEqual(self.engine.nodes.get(n1.id).to_dict(), before_n1)
        self.assertEqual(self.engine.nodes.get(n2.id).to_dict(), before_n2)
        self.assertEqual(self.engine.nodes.effective_status(n1.id), "active")
        self.assertEqual(self.engine.nodes.effective_status(n2.id), "active")
        self.assertEqual(self._active_ids(), before_active)
        self.assertEqual(self.engine.nodes.get(result_node_id).status, "archived")
        self.assertEqual(self.engine.nodes.effective_status(result_node_id), "archived")
        self.assertEqual(self.engine.nodes.get(result_node_id).revision, 2)
        # edges retained, now revoked; evidence untouched; no edge events appended
        for item in applied["supersede_edges"]:
            edge = self.engine.edges.get(item["edge_id"])
            self.assertEqual(edge.effective_state, "revoked")
            self.assertTrue(edge.revoked)
            self.assertEqual(edge.status, "archived")
            self.assertEqual(
                edge.evidence[0], {"kind": "event", "event_id": f"relation_op:{op_id}"}
            )
            revocation = self.engine.relation_ops.revocation(item["edge_id"])
            self.assertIsNotNone(revocation)
            self.assertEqual(revocation.created_by_op_id, op_id)
            self.assertEqual(revocation.rollback_op_id, rollback_op_id)
            self.assertEqual(revocation.actor_id, "user:alice")
        final_counts = self._counts()
        self.assertEqual(final_counts["nodes"], after_counts["nodes"])
        self.assertEqual(final_counts["edges"], after_counts["edges"])
        self.assertEqual(final_counts["edge_events"], after_counts["edge_events"])
        self.assertEqual(final_counts["edge_snapshot"], after_counts["edge_snapshot"])
        self.assertEqual(final_counts["edge_revocations"], after_counts["edge_revocations"] + 2)
        self.assertEqual(final_counts["node_relation_ops"], after_counts["node_relation_ops"] + 1)
        self.assertEqual(self._snapshot_map(), before_snapshots)
        self.assertEqual(len(self.engine.ledger.read_events(related.id)), before_related_events)
        self.assertEqual(self._active_ids(), before_active)
        # idempotent rollback retry returns same result; new preview is a conflict
        retry_rollback = self.service.apply_rollback(
            op_id, confirm_token=rollback_token, confirm=True, confirmed_by="user:alice", actor=self.actor
        )
        self.assertEqual(retry_rollback["operation_id"], rollback_op_id)
        self.assertEqual(self._counts(), final_counts)
        with self.assertRaises(RelationOpsError) as err:
            self.service.preview_rollback(op_id, actor=self.actor)
        self.assertEqual(err.exception.code, "E_ROLLBACK_CONFLICT")

    # ------------------------------------------------------------------ split 1 -> 3
    def test_split_one_to_three_duplicate_rejection_and_rollback(self):
        source = self._node("待拆分源", "包含三个独立结论的正文")
        before_active = self._active_ids()
        before_source = source.to_dict()
        before_counts = self._counts()
        parts = [
            {"title": "片段一", "content": "片段一独立正文", "type": "part"},
            {"title": "片段二", "content": "片段二独立正文"},
            {"title": "片段三", "content": "片段三独立正文", "type": "part"},
        ]
        # duplicate part titles rejected at preview, zero change
        with self.assertRaises(RelationOpsError) as err:
            self.service.preview_split(
                source.id,
                [parts[0], {"title": "片段一", "content": "不同正文"}, parts[2]],
                "拆分依据",
                actor=self.actor,
            )
        self.assertEqual(err.exception.code, "E_RELATION_DUPLICATE_RESULT")
        self.assertEqual(self._counts(), before_counts)
        # invalid part shape / count rejected
        with self.assertRaises(RelationOpsError) as err:
            self.service.preview_split(source.id, [parts[0]], "拆分依据", actor=self.actor)
        self.assertEqual(err.exception.code, "E_WRITE_OPERATION_INVALID")
        with self.assertRaises(RelationOpsError) as err:
            self.service.preview_split(
                source.id,
                [{"title": "片段一", "content": "正文"}, {"title": "片段二", "content": ""}],
                "拆分依据",
                actor=self.actor,
            )
        self.assertEqual(err.exception.code, "E_WRITE_OPERATION_INVALID")
        with self.assertRaises(RelationOpsError) as err:
            self.service.preview_split(
                source.id,
                [{"title": "片段一", "content": "正文", "extra": 1}, {"title": "片段二", "content": "正文"}],
                "拆分依据",
                actor=self.actor,
            )
        self.assertEqual(err.exception.code, "E_WRITE_OPERATION_INVALID")
        self.assertEqual(self._counts(), before_counts)

        preview = self.service.preview_split(source.id, parts, "三个独立结论", actor=self.actor)
        self.assertEqual(preview["status"], "preview")
        self.assertEqual(preview["preview"]["operation"], "split")
        self.assertEqual(preview["preview"]["source_node_id"], source.id)
        self.assertEqual(len(preview["preview"]["parts"]), 3)
        self.assertEqual(preview["preview"]["nodes_to_archive"], [source.id])
        self.assertEqual(len(preview["preview"]["edges_to_create"]), 3)
        self.assertEqual(self._counts(), before_counts)
        token = preview["confirm_token"]

        # existing same-title different-content node rejects the entire split (zero change)
        self._node("片段一", "同 scene 已有的不同内容")
        before_conflict_counts = self._counts()
        with self.assertRaises(RelationOpsError) as err:
            self.service.apply_split(
                source.id, parts, "三个独立结论",
                confirm_token=token, confirm=True, confirmed_by="user:alice", actor=self.actor,
            )
        self.assertEqual(err.exception.code, "E_RELATION_DUPLICATE_RESULT")
        self.assertEqual(self._counts(), before_conflict_counts)
        self.assertEqual(self.engine.nodes.get(source.id).status, "active")
        # retry with fresh preview and unique titles succeeds
        parts[0] = {"title": "片段甲", "content": "片段一独立正文", "type": "part"}
        preview2 = self.service.preview_split(source.id, parts, "三个独立结论", actor=self.actor)
        token2 = preview2["confirm_token"]
        before_apply_counts = self._counts()
        before_apply_active = self._active_ids()
        applied = self.service.apply_split(
            source.id, parts, "三个独立结论",
            confirm_token=token2, confirm=True, confirmed_by="user:alice", actor=self.actor,
        )
        self.assertTrue(applied["ok"])
        self.assertEqual(applied["status"], "applied")
        op_id = applied["operation_id"]
        result_ids = applied["result_node_ids"]
        self.assertEqual(len(result_ids), 3)
        self.assertEqual(len(set(result_ids)), 3)
        self.assertEqual(applied["source_node_ids"], [source.id])
        self.assertEqual(applied["archived_node_ids"], [source.id])
        self.assertEqual(len(applied["supersede_edges"]), 3)
        record = self.engine.relation_ops.get(op_id)
        self.assertEqual(record.action, "split")
        self.assertEqual(record.target_node_ids, tuple(result_ids))
        self.assertEqual(record.source_node_ids, (source.id,))
        self.assertEqual(record.basis, "三个独立结论")
        self.assertEqual(self.engine.nodes.get(source.id).status, "archived")
        self.assertEqual(self.engine.nodes.effective_status(source.id), "archived")
        for index, (rid, part) in enumerate(zip(result_ids, parts)):
            node = self.engine.nodes.get(rid)
            self.assertEqual(node.title, part["title"])
            self.assertEqual(node.body, part["content"])
            self.assertEqual(node.type, part.get("type"))
            self.assertEqual(node.status, "active")
            self.assertEqual(node.revision, 1)
            self.assertEqual(node.source_kind, "user_confirmed")
            self.assertEqual(
                node.evidence,
                (
                    {"kind": "event", "event_id": f"user_confirmed:{op_id}"},
                    {"kind": "event", "event_id": f"relation_op:{op_id}"},
                ),
            )
            self.assertEqual(
                node.source_refs,
                ({"kind": "event", "event_id": f"relation_op:{op_id}"},),
            )
            self.assertIsNone(node.reference_text)
            self.assertEqual(node.reference_pointers, ())
            self.assertEqual(node.original_index_refs, ())
        self.assertEqual(
            {(edge["from"], edge["to"]) for edge in applied["supersede_edges"]},
            {(source.id, rid) for rid in result_ids},
        )
        after_counts = self._counts()
        self.assertEqual(after_counts["nodes"], before_apply_counts["nodes"] + 3)
        self.assertEqual(after_counts["edges"], before_apply_counts["edges"] + 3)
        self.assertEqual(after_counts["node_relation_ops"], before_apply_counts["node_relation_ops"] + 1)
        # split idempotent retry
        retry = self.service.apply_split(
            source.id, parts, "三个独立结论",
            confirm_token=token2, confirm=True, confirmed_by="user:alice", actor=self.actor,
        )
        self.assertEqual(retry["operation_id"], op_id)
        self.assertEqual(retry["result_node_ids"], result_ids)
        self.assertEqual(self._counts(), after_counts)

        # rollback split: all 3 results archived, 3 edges revoked, source restored active exactly
        rb_preview = self.service.preview_rollback(op_id, actor=self.actor)
        self.assertEqual(rb_preview["preview"]["nodes_to_archive"], result_ids)
        self.assertEqual(rb_preview["preview"]["nodes_to_restore"], [source.id])
        self.assertEqual(len(rb_preview["preview"]["edges_to_revoke"]), 3)
        rolled = self.service.apply_rollback(
            op_id,
            confirm_token=rb_preview["confirm_token"],
            confirm=True,
            confirmed_by="user:alice",
            actor=self.actor,
        )
        self.assertEqual(rolled["archived_node_ids"], result_ids)
        self.assertEqual(rolled["restored_node_ids"], [source.id])
        self.assertEqual(len(rolled["revoked_edge_ids"]), 3)
        self.assertEqual(self.engine.nodes.get(source.id).to_dict(), before_source)
        self.assertEqual(self.engine.nodes.effective_status(source.id), "active")
        for rid in result_ids:
            self.assertEqual(self.engine.nodes.get(rid).status, "archived")
            self.assertEqual(self.engine.nodes.effective_status(rid), "archived")
        for edge in applied["supersede_edges"]:
            self.assertEqual(self.engine.edges.effective_state(edge["edge_id"]), "revoked")
        final_counts = self._counts()
        self.assertEqual(final_counts["nodes"], after_counts["nodes"])
        self.assertEqual(final_counts["edges"], after_counts["edges"])
        self.assertEqual(final_counts["edge_revocations"], after_counts["edge_revocations"] + 3)
        self.assertEqual(final_counts["node_relation_ops"], after_counts["node_relation_ops"] + 1)
        self.assertEqual(self._active_ids(), before_apply_active)

    # ------------------------------------------------------------------ validation / conflict
    def test_cross_scene_inactive_sources_and_scene_hint_validation(self):
        n1 = self._node("同场景甲", "正文甲")
        n2 = self._node("同场景乙", "正文乙")
        other_scene = self.engine.scenes.bind_workspace(
            "/work/other-scene", context(self.engine, "op:scene-other", self.actor)
        )
        other = self._node("异场景", "正文异", scene=other_scene)
        result = self._result()
        with self.assertRaises(RelationOpsError) as err:
            self.service.preview_merge([n1.id, other.id], result, "跨场景", actor=self.actor)
        self.assertEqual(err.exception.code, "E_RELATION_SCENE_MISMATCH")
        with self.assertRaises(RelationOpsError) as err:
            self.service.preview_merge(
                [n1.id, n2.id], result, "场景提示不符", actor=self.actor, scene_id=other_scene.scene_id
            )
        self.assertEqual(err.exception.code, "E_SCENE_MISMATCH")
        with self.assertRaises(RelationOpsError) as err:
            self.service.preview_merge([n1.id, "node:missing"], result, "缺失源", actor=self.actor)
        self.assertEqual(err.exception.code, "E_MERGE_SOURCE_NOT_ACTIVE")
        with self.assertRaises(RelationOpsError) as err:
            self.service.preview_merge([n1.id], result, "数量不足", actor=self.actor)
        self.assertEqual(err.exception.code, "E_WRITE_OPERATION_INVALID")
        with self.assertRaises(RelationOpsError) as err:
            self.service.preview_merge([n1.id, n1.id], result, "重复源", actor=self.actor)
        self.assertEqual(err.exception.code, "E_WRITE_OPERATION_INVALID")
        # archived source rejected
        raw = self._raw_conn()
        self.addCleanup(raw.close)
        raw.execute("UPDATE nodes SET status = 'archived' WHERE id = ?", (n2.id,))
        before = self._counts()
        with self.assertRaises(RelationOpsError) as err:
            self.service.preview_merge([n1.id, n2.id], result, "归档源", actor=self.actor)
        self.assertEqual(err.exception.code, "E_MERGE_SOURCE_NOT_ACTIVE")
        self.assertEqual(self._counts(), before)
        raw.execute("UPDATE nodes SET status = 'active' WHERE id = ?", (n2.id,))
        with self.assertRaises(RelationOpsError) as err:
            self.service.preview_split(n2.id, [{"title": "甲", "content": "一"}, {"title": "乙", "content": "二"}], "x", actor=self.actor, scene_id=other_scene.scene_id)
        self.assertEqual(err.exception.code, "E_SCENE_MISMATCH")
        # derived superseded source rejected
        self.engine.edges.create_supersede(
            n1.id, n2.id, observation_evidence("sup"), self.actor,
            context(self.engine, "op:sup-src", self.actor),
        )
        n3 = self._node("同场景丙", "正文丙")
        with self.assertRaises(RelationOpsError) as err:
            self.service.preview_merge([n1.id, n3.id], result, "派生已替代源", actor=self.actor)
        self.assertEqual(err.exception.code, "E_MERGE_SOURCE_NOT_ACTIVE")

    def test_rollback_conflicts_modified_result_later_supersede_and_edge_reuse(self):
        # modified result revision -> rollback conflict
        a = self._node("冲突甲", "正文甲")
        b = self._node("冲突乙", "正文乙")
        preview = self.service.preview_merge([a.id, b.id], self._result(), "冲突测试", actor=self.actor)
        applied = self.service.apply_merge(
            [a.id, b.id], self._result(), "冲突测试",
            confirm_token=preview["confirm_token"], confirm=True, confirmed_by="user:alice", actor=self.actor,
        )
        before = self._counts()
        self.engine.nodes.update(
            applied["result_node_id"],
            NodePatch(title="结果被修改"),
            1,
            context(self.engine, "op:update-result", self.actor),
        )
        with self.assertRaises(RelationOpsError) as err:
            self.service.preview_rollback(applied["operation_id"], actor=self.actor)
        self.assertEqual(err.exception.code, "E_ROLLBACK_CONFLICT")
        self.assertEqual(self._counts()["node_relation_ops"], before["node_relation_ops"])
        # result used as source in a later supersede -> conflict
        c = self._node("冲突丙", "正文丙")
        d = self._node("冲突丁", "正文丁")
        preview2 = self.service.preview_merge([c.id, d.id], self._result(title="结果2", content="正文结果2"), "冲突测试2", actor=self.actor)
        applied2 = self.service.apply_merge(
            [c.id, d.id], self._result(title="结果2", content="正文结果2"), "冲突测试2",
            confirm_token=preview2["confirm_token"], confirm=True, confirmed_by="user:alice", actor=self.actor,
        )
        e = self._node("冲突戊", "正文戊")
        self.engine.edges.create_supersede(
            applied2["result_node_id"], e.id, observation_evidence("later"), self.actor,
            context(self.engine, "op:later-sup", self.actor),
        )
        with self.assertRaises(RelationOpsError) as err:
            self.service.preview_rollback(applied2["operation_id"], actor=self.actor)
        self.assertEqual(err.exception.code, "E_ROLLBACK_CONFLICT")
        # edge referenced by another operation's snapshot -> conflict
        f = self._node("冲突己", "正文己")
        g = self._node("冲突庚", "正文庚")
        preview3 = self.service.preview_merge([f.id, g.id], self._result(title="结果3", content="正文结果3"), "冲突测试3", actor=self.actor)
        applied3 = self.service.apply_merge(
            [f.id, g.id], self._result(title="结果3", content="正文结果3"), "冲突测试3",
            confirm_token=preview3["confirm_token"], confirm=True, confirmed_by="user:alice", actor=self.actor,
        )
        referenced_edge_id = applied3["supersede_edges"][0]["edge_id"]
        hb_id = self.engine.relation_ops.append(
            action="history_backfill",
            actor_id="program:backfill",
            source_node_ids=[],
            target_node_ids=[],
            before_snapshot={},
            after_snapshot={"edges": [{"edge_id": referenced_edge_id, "state": "active"}]},
            evidence=[{"kind": "event", "event_id": "history_backfill:batch:x"}],
            operation_id="op:hb-conflict",
            basis="history_backfill:x",
            batch_id="batch:x",
        )
        with self.assertRaises(RelationOpsError) as err:
            self.service.preview_rollback(applied3["operation_id"], actor=self.actor)
        self.assertEqual(err.exception.code, "E_ROLLBACK_CONFLICT")
        # non-rollback actions and missing op ids
        with self.assertRaises(RelationOpsError) as err:
            self.service.preview_rollback(hb_id, actor=self.actor)
        self.assertEqual(err.exception.code, "E_ROLLBACK_CONFLICT")
        with self.assertRaises(RelationOpsError) as err:
            self.service.preview_rollback("op:no-such", actor=self.actor)
        self.assertEqual(err.exception.code, "E_RELATION_OP_NOT_FOUND")

    # ------------------------------------------------------------------ fault injection
    def test_merge_and_rollback_fault_injection_has_no_partial_commit(self):
        import m1_memory_core.storage.write_relations as write_relations

        a = self._node("故障甲", "正文甲")
        b = self._node("故障乙", "正文乙")
        before_counts = self._counts()
        before_active = self._active_ids()
        preview = self.service.preview_merge([a.id, b.id], self._result(), "故障注入", actor=self.actor)
        token = preview["confirm_token"]
        original_supersede = write_relations.handle_supersede_create
        calls = {"n": 0}

        def failing_supersede(env, op):
            calls["n"] += 1
            if calls["n"] == 2:
                raise StorageError("E_INJECTED_MERGE_FAILURE", "injected supersede failure")
            return original_supersede(env, op)

        with mock.patch.object(write_relations, "handle_supersede_create", side_effect=failing_supersede):
            with self.assertRaises(RelationOpsError) as err:
                self.service.apply_merge(
                    [a.id, b.id], self._result(), "故障注入",
                    confirm_token=token, confirm=True, confirmed_by="user:alice", actor=self.actor,
                )
        self.assertEqual(err.exception.code, "E_INJECTED_MERGE_FAILURE")
        self.assertEqual(self._counts(), before_counts)
        self.assertEqual(self._active_ids(), before_active)
        self.assertEqual(self.engine.nodes.get(a.id).status, "active")
        self.assertEqual(self.engine.nodes.get(b.id).status, "active")
        self.assertEqual(self.engine.nodes.get(a.id).revision, 1)
        self.assertEqual(self.engine.nodes.get(b.id).revision, 1)
        self.assertEqual(self.engine.relation_ops.list(), ())
        self.assertIsNone(self.service.confirmations.get_preview(token.partition(".")[0])["applied"])
        # same token can be retried safely after the transient fault
        applied = self.service.apply_merge(
            [a.id, b.id], self._result(), "故障注入",
            confirm_token=token, confirm=True, confirmed_by="user:alice", actor=self.actor,
        )
        self.assertEqual(applied["status"], "applied")
        op_id = applied["operation_id"]
        after_merge_counts = self._counts()
        self.assertEqual(after_merge_counts["nodes"], before_counts["nodes"] + 1)
        self.assertEqual(after_merge_counts["edges"], before_counts["edges"] + 2)
        self.assertEqual(after_merge_counts["node_relation_ops"], before_counts["node_relation_ops"] + 1)
        active_after_merge = self._active_ids()
        result = self.engine.nodes.get(applied["result_node_id"])
        self.assertEqual((result.status, result.revision), ("active", 1))

        # rollback fault: first edge revocation succeeds, second raises -> whole tx rolls back
        rb_preview = self.service.preview_rollback(op_id, actor=self.actor)
        rb_token = rb_preview["confirm_token"]
        original_revoke = write_relations._revoke_edge_in_tx
        revoke_calls = {"n": 0}

        def failing_revoke(env, **kwargs):
            revoke_calls["n"] += 1
            if revoke_calls["n"] == 2:
                raise StorageError("E_INJECTED_ROLLBACK_FAILURE", "injected revoke failure")
            return original_revoke(env, **kwargs)

        with mock.patch.object(write_relations, "_revoke_edge_in_tx", side_effect=failing_revoke):
            with self.assertRaises(RelationOpsError) as err:
                self.service.apply_rollback(
                    op_id, confirm_token=rb_token, confirm=True, confirmed_by="user:alice", actor=self.actor
                )
        self.assertEqual(err.exception.code, "E_INJECTED_ROLLBACK_FAILURE")
        self.assertEqual(self._counts(), after_merge_counts)
        self.assertEqual(self._active_ids(), active_after_merge)
        self.assertEqual(self.engine.nodes.get(a.id).status, "archived")
        self.assertEqual(self.engine.nodes.get(b.id).status, "archived")
        self.assertEqual(self.engine.nodes.get(applied["result_node_id"]).status, "active")
        self.assertEqual(self.engine.nodes.get(applied["result_node_id"]).revision, 1)
        for edge in applied["supersede_edges"]:
            self.assertEqual(self.engine.edges.effective_state(edge["edge_id"]), "active")
            self.assertIsNone(self.engine.relation_ops.revocation(edge["edge_id"]))
        self.assertEqual(self.engine.relation_ops.list(action="rollback"), ())
        self.assertIsNone(self.service.confirmations.get_preview(rb_token.partition(".")[0])["applied"])
        # retry same rollback token succeeds once, atomically
        rolled = self.service.apply_rollback(
            op_id, confirm_token=rb_token, confirm=True, confirmed_by="user:alice", actor=self.actor
        )
        self.assertEqual(rolled["status"], "applied")
        self.assertEqual(len(rolled["revoked_edge_ids"]), 2)
        self.assertEqual(self._counts()["edge_revocations"], before_counts["edge_revocations"] + 2)
        self.assertEqual(self._counts()["node_relation_ops"], before_counts["node_relation_ops"] + 2)
        self.assertEqual(self._active_ids(), before_active)

    def test_rollback_confirmation_ref_path_and_archived_edge_restore_then_revoke(self):
        a = self._node("归档边甲", "正文甲")
        b = self._node("归档边乙", "正文乙")
        preview = self.service.preview_merge([a.id, b.id], self._result(title="归档边结果", content="归档边正文"), "归档边回滚", actor=self.actor)
        applied = self.service.apply_merge(
            [a.id, b.id],
            self._result(title="归档边结果", content="归档边正文"),
            "归档边回滚",
            confirm_token=preview["confirm_token"],
            confirm=True,
            confirmed_by="user:alice",
            actor=self.actor,
        )
        op_id = applied["operation_id"]
        target_edge = applied["supersede_edges"][0]["edge_id"]
        # archive one of the created supersede edges before rolling back
        self.engine.edges.archive_edge(
            target_edge, observation_evidence("archive-before-rollback"),
            context(self.engine, "op:archive-target-edge", self.program),
        )
        self.assertEqual(self.engine.edges.effective_state(target_edge), "archived")
        rb = self.service.preview_rollback(op_id, actor=self.actor)
        preview_id, _, raw = rb["confirm_token"].partition(".")
        with self.assertRaises(RelationOpsError) as err:
            self.service.rollback(op_id)
        self.assertEqual(err.exception.code, "E_RELATION_CONFIRMATION_REQUIRED")
        ref = self.service.confirm_preview(preview_id, raw, "user:alice")
        with self.assertRaises(RelationOpsError) as err:
            self.service.rollback("op:wrong-target", confirmation=ref, actor=self.actor)
        self.assertEqual(err.exception.code, "E_RELATION_CONFIRM_TOKEN_INVALID")
        rolled = self.service.rollback(op_id, confirmation=ref, actor=self.actor)
        self.assertEqual(rolled["status"], "applied")
        self.assertEqual(self.engine.edges.effective_state(target_edge), "revoked")
        # archived edge was restored inside the rollback transaction before revocation
        kinds = [event.kind for event in self.engine.ledger.read_events(target_edge)]
        self.assertEqual(kinds, ["edge_created", "edge_archive", "edge_restore"])
        revocation = self.engine.relation_ops.revocation(target_edge)
        self.assertEqual(revocation.rollback_op_id, rolled["operation_id"])
        self.assertEqual(self.engine.nodes.get(a.id).status, "active")
        self.assertEqual(self.engine.nodes.get(b.id).status, "active")
        self.assertEqual(self.engine.nodes.get(applied["result_node_id"]).status, "archived")
        # confirmation ref retry is idempotent (same receipt, no new rows)
        counts = self._counts()
        again = self.service.rollback(op_id, confirmation=ref, actor=self.actor)
        self.assertEqual(again["operation_id"], rolled["operation_id"])
        self.assertEqual(self._counts(), counts)


if __name__ == "__main__":
    unittest.main()
