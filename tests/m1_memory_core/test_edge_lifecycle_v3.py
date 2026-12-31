import json
import sqlite3
import tempfile
import unittest
from pathlib import Path

from m1_memory_core.storage import (
    Actor,
    EdgeRecord,
    EdgeRevokeOp,
    StorageError,
)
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


class EdgeLifecycleV3Tests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="knowu-edges-v3-")
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.clock = MutableClock()
        self.engine = make_engine(self.root, clock=self.clock)
        self.addCleanup(self.engine.close)
        self.actor = user_actor()
        self.program = program_actor()
        self.scene = self.engine.scenes.bind_workspace(
            "/work/edges-v3", context(self.engine, "op:scene", self.actor)
        )
        self.n1 = make_node(self.engine, title="节点一", body="正文一", scene_id=self.scene.scene_id)
        self.n2 = make_node(self.engine, title="节点二", body="正文二", scene_id=self.scene.scene_id)
        self.n3 = make_node(self.engine, title="节点三", body="正文三", scene_id=self.scene.scene_id)

    def _edge(self, n1=None, n2=None):
        return self.engine.edges.get_or_create_related(
            (n1 or self.n1).id,
            (n2 or self.n2).id,
            self.actor,
            context(self.engine, "op:related", self.actor),
        )

    def _delta(self, edge_id, channel, magnitude):
        return self.engine.edges.append_related_delta(
            edge_id,
            channel,
            "+",
            magnitude,
            observation_evidence("delta"),
            self.actor,
            self.engine.edge_params,
            context(self.engine, f"op:delta:{channel}", self.actor),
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
                    "edge_revocations",
                    "node_relation_ops",
                )
            }
        finally:
            conn.close()

    def test_edges_table_has_no_status_and_lifecycle_is_event_derived(self):
        conn = sqlite3.connect(str(self.engine.db_path))
        try:
            columns = [row[1] for row in conn.execute("PRAGMA table_info(edges)")]
            self.assertEqual(
                columns,
                ["id", "type", "src_id", "dst_id", "evidence", "created_by", "created_at", "updated_at"],
            )
            self.assertNotIn("status", columns)
            view = conn.execute("SELECT sql FROM sqlite_master WHERE type='view' AND name='edge_effective_state'").fetchone()
            self.assertIsNotNone(view)
        finally:
            conn.close()
        edge = self._edge()
        self._delta(edge.id, "U", 0.5)
        self._delta(edge.id, "A", 0.2)
        self._delta(edge.id, "P", 0.1)
        before_snapshot = self.engine.edges.get_snapshot(edge.id)
        rows_before = self._counts()["edges"]
        events_before = len(self.engine.ledger.read_events(edge.id))

        archived = self.engine.edges.archive_edge(
            edge.id,
            observation_evidence("archive"),
            context(self.engine, "op:archive", self.program),
        )
        self.assertEqual(archived.status, "archived")
        self.assertEqual(archived.effective_state, "archived")
        self.assertFalse(archived.revoked)
        self.assertEqual(self.engine.edges.effective_state(edge.id), "archived")
        self.assertEqual(self._counts()["edges"], rows_before)
        snapshot = self.engine.edges.get_snapshot(edge.id)
        self.assertEqual((snapshot.u, snapshot.a, snapshot.p, snapshot.weight), (0.0, 0.0, 0.0, 0.0))
        self.assertEqual(self.engine.edges.related_strength(edge.id, self.engine.edge_params), 0.0)
        stored = sqlite3.connect(str(self.engine.db_path))
        try:
            raw = stored.execute("SELECT * FROM edges WHERE id = ?", (edge.id,)).fetchone()
            self.assertEqual(len(raw), 8)
            state = stored.execute(
                "SELECT state FROM edge_effective_state WHERE edge_id = ?", (edge.id,)
            ).fetchone()[0]
            self.assertEqual(state, "archived")
        finally:
            stored.close()
        # idempotent archive: no new event/log
        events_after_archive = len(self.engine.ledger.read_events(edge.id))
        self.assertEqual(events_after_archive, events_before + 1)
        log_count = len(list(self.engine.store_log.read_all()))
        again = self.engine.edges.archive_edge(
            edge.id,
            observation_evidence("archive-again"),
            context(self.engine, "op:archive-again", self.program),
        )
        self.assertEqual(again.status, "archived")
        self.assertEqual(len(self.engine.ledger.read_events(edge.id)), events_after_archive)
        self.assertEqual(len(list(self.engine.store_log.read_all())), log_count)
        # derived list filters
        listed_active = {item.id for item in self.engine.edges.list(edge_type="related", status="active")}
        listed_archived = {item.id for item in self.engine.edges.list(edge_type="related", status="archived")}
        self.assertNotIn(edge.id, listed_active)
        self.assertIn(edge.id, listed_archived)
        self.assertEqual(self.engine.edges.get(edge.id).status, "archived")
        self.assertEqual(self.engine.edges.get_related_between(self.n1.id, self.n2.id).status, "archived")
        # replay/snapshot verification stays consistent while archived
        replay = self.engine.ledger.replay([edge.id])[edge.id]
        self.assertTrue(replay.archived)
        self.assertEqual(replay.weight, 0.0)
        verified = self.engine.ledger.verify_snapshots(self.engine.edge_params, 1e-9)
        self.assertEqual(verified.verdict, "pass", verified.mismatched_edges)

        restored = self.engine.edges.restore_edge(
            edge.id,
            observation_evidence("restore"),
            context(self.engine, "op:restore", self.actor),
        )
        self.assertEqual(restored.status, "active")
        self.assertEqual(restored.effective_state, "active")
        after_snapshot = self.engine.edges.get_snapshot(edge.id)
        self.assertAlmostEqual(after_snapshot.u, 0.5, places=9)
        self.assertAlmostEqual(after_snapshot.a, 0.2, places=9)
        self.assertAlmostEqual(after_snapshot.p, 0.1, places=9)
        self.assertAlmostEqual(after_snapshot.weight, before_snapshot.weight, places=9)
        events_after_restore = len(self.engine.ledger.read_events(edge.id))
        restore_again = self.engine.edges.restore_edge(
            edge.id,
            observation_evidence("restore-again"),
            context(self.engine, "op:restore-again", self.actor),
        )
        self.assertEqual(restore_again.status, "active")
        self.assertEqual(len(self.engine.ledger.read_events(edge.id)), events_after_restore)
        kinds = [event.kind for event in self.engine.ledger.read_events(edge.id)]
        self.assertEqual(kinds, ["edge_created", "related_delta", "related_delta", "related_delta", "edge_archive", "edge_restore"])
        self.assertEqual(self.engine.ledger.verify_snapshots(self.engine.edge_params, 1e-9).verdict, "pass")
        full = self.engine.ledger.rebuild_snapshots(
            "full",
            self.engine.edge_params,
            10,
            context(self.engine, "op:rebuild", self.program),
        )
        self.assertEqual(full.verdict, "pass")
        self.assertEqual(self.engine.ledger.verify_snapshots(self.engine.edge_params, 1e-9).verdict, "pass")

    def test_revoked_supersede_edge_is_terminal_and_priority_revoked_over_archived(self):
        supersede = self.engine.edges.create_supersede(
            self.n1.id, self.n2.id, observation_evidence("sup"), self.actor,
            context(self.engine, "op:sup", self.actor),
        )
        self.assertEqual(self.engine.nodes.effective_status(self.n1.id), "superseded")
        raw = sqlite3.connect(str(self.engine.db_path), isolation_level=None)
        raw.execute("PRAGMA foreign_keys = ON")
        self.addCleanup(raw.close)
        after_snapshot = json.dumps(
            {"nodes": {}, "edges": [{"edge_id": supersede.id, "src_id": self.n1.id, "dst_id": self.n2.id, "type": "supersede"}]}
        )
        raw.execute(
            "INSERT INTO node_relation_ops(op_id, action, actor_id, created_at, operation_id, source_node_ids,"
            " target_node_ids, basis, before_snapshot, after_snapshot, evidence)"
            " VALUES ('op:creator', 'supersede', 'user:alice', ?, 'op:creator', ?, ?, NULL, '{}', ?, ?)",
            (T0, json.dumps([self.n1.id]), json.dumps([self.n2.id]), after_snapshot, json.dumps(observation_evidence("sup"))),
        )
        raw.execute(
            "INSERT INTO node_relation_ops(op_id, action, actor_id, created_at, operation_id, source_node_ids,"
            " target_node_ids, before_snapshot, after_snapshot, evidence, rollback_of_op_id)"
            " VALUES ('op:rb', 'rollback', 'user:alice', ?, 'op:rb', '[]', '[]', '{}', '{}', ?, 'op:creator')",
            (T0, json.dumps(observation_evidence("rb"))),
        )
        # Archive the supersede edge first, then revoke it through the rollback guard.
        archived = self.engine.edges.archive_edge(
            supersede.id, observation_evidence("archive"), context(self.engine, "op:sup-arch", self.program)
        )
        self.assertEqual(archived.status, "archived")
        rows_before = self._counts()
        revoke_ctx = self.engine.issue_context(operation_id="op:revoke-edge", actor=self.program)
        revocation = self.engine.edges.revoke_edge(
            supersede.id, "op:creator", "op:rb", observation_evidence("revoke"), revoke_ctx
        )
        self.assertEqual(revocation.edge_id, supersede.id)
        self.assertEqual(revocation.created_by_op_id, "op:creator")
        self.assertEqual(revocation.rollback_op_id, "op:rb")
        self.assertEqual(self.engine.edges.effective_state(supersede.id), "revoked")
        edge = self.engine.edges.get(supersede.id)
        self.assertTrue(edge.revoked)
        self.assertEqual(edge.status, "archived")  # legacy enum: revoked maps to archived
        self.assertEqual(edge.effective_state, "revoked")
        self.assertEqual(self.engine.nodes.effective_status(self.n1.id), "active")
        # archived edge was restored before revocation inside the same transaction
        kinds = [event.kind for event in self.engine.ledger.read_events(supersede.id)]
        self.assertEqual(kinds, ["edge_created", "edge_archive", "edge_restore"])
        # zero deletes: only one revocation row added, edge row retained
        self.assertEqual(self._counts()["edges"], rows_before["edges"])
        self.assertEqual(self._counts()["edge_revocations"], rows_before["edge_revocations"] + 1)
        self.assertEqual(self._counts()["edge_events"], rows_before["edge_events"] + 1)
        self.assertIn(supersede.id, {e.id for e in self.engine.edges.list(status="archived")})
        self.assertNotIn(supersede.id, {e.id for e in self.engine.edges.list(status="active")})
        # idempotent second revoke: no new row/event
        log_count = len(list(self.engine.store_log.read_all()))
        again = self.engine.edges.revoke_edge(
            supersede.id, "op:creator", "op:rb", observation_evidence("revoke-again"),
            self.engine.issue_context(operation_id="op:revoke-again", actor=self.program),
        )
        self.assertEqual(again, revocation)
        self.assertEqual(self._counts()["edge_revocations"], rows_before["edge_revocations"] + 1)
        self.assertEqual(len(list(self.engine.store_log.read_all())), log_count)
        # terminal state: restore and archive are rejected
        with self.assertRaises(StorageError) as err:
            self.engine.edges.restore_edge(
                supersede.id, observation_evidence("restore"), context(self.engine, "op:restore-revoked", self.actor)
            )
        self.assertEqual(err.exception.code, "E_EDGE_REVOKED")
        with self.assertRaises(StorageError) as err:
            self.engine.edges.archive_edge(
                supersede.id, observation_evidence("archive-revoked"), context(self.engine, "op:archive-revoked", self.program)
            )
        self.assertEqual(err.exception.code, "E_EDGE_REVOKED")
        # append-only revocation table
        with self.assertRaises(sqlite3.DatabaseError) as exc:
            raw.execute("UPDATE edge_revocations SET actor_id = 'user:x' WHERE edge_id = ?", (supersede.id,))
        self.assertIn("append_only:edge_revocations", str(exc.exception))
        with self.assertRaises(sqlite3.DatabaseError) as exc:
            raw.execute("DELETE FROM edge_revocations WHERE edge_id = ?", (supersede.id,))
        self.assertIn("append_only:edge_revocations", str(exc.exception))
        # non-supersede edges cannot be revoked (handler guard + DB trigger)
        related = self._edge()
        with self.assertRaises(StorageError) as err:
            self.engine.edges.revoke_edge(
                related.id, "op:creator", "op:rb", observation_evidence("revoke-related"),
                self.engine.issue_context(operation_id="op:revoke-related", actor=self.program),
            )
        self.assertEqual(err.exception.code, "E_EDGE_REVOKE_NOT_SUPERSEDE")
        with self.assertRaises(sqlite3.DatabaseError) as exc:
            raw.execute(
                "INSERT INTO edge_revocations(edge_id, created_by_op_id, rollback_op_id, actor_id, evidence, created_at)"
                " VALUES (?, 'op:creator', 'op:rb', 'user:x', ?, ?)",
                (related.id, json.dumps(observation_evidence("bad")), T0),
            )
        self.assertIn("revoke_only_for_supersede", str(exc.exception))

    def test_node_effective_status_priority_and_effective_list_filter(self):
        supersede = self.engine.edges.create_supersede(
            self.n1.id, self.n2.id, observation_evidence("sup"), self.actor,
            context(self.engine, "op:sup", self.actor),
        )
        self.assertEqual(self.engine.nodes.effective_status(self.n1.id), "superseded")
        raw = sqlite3.connect(str(self.engine.db_path), isolation_level=None)
        self.addCleanup(raw.close)
        raw.execute("UPDATE nodes SET status = 'archived' WHERE id = ?", (self.n1.id,))
        self.assertEqual(self.engine.nodes.effective_status(self.n1.id), "archived")
        raw.execute("UPDATE nodes SET status = 'rejected' WHERE id = ?", (self.n1.id,))
        self.assertEqual(self.engine.nodes.effective_status(self.n1.id), "rejected")
        raw.execute("UPDATE nodes SET status = 'active' WHERE id = ?", (self.n1.id,))
        self.assertEqual(self.engine.nodes.effective_status(self.n1.id), "superseded")
        superseded = {node.id for node in self.engine.nodes.list(effective_status="superseded")}
        active = {node.id for node in self.engine.nodes.list(effective_status="active")}
        self.assertIn(self.n1.id, superseded)
        self.assertNotIn(self.n1.id, active)
        self.assertIn(self.n2.id, active)
        # archiving the supersede edge clears derived superseded
        self.engine.edges.archive_edge(
            supersede.id, observation_evidence("archive"), context(self.engine, "op:arch-sup", self.program)
        )
        self.assertEqual(self.engine.nodes.effective_status(self.n1.id), "active")
        restored = self.engine.edges.restore_edge(
            supersede.id, observation_evidence("restore"), context(self.engine, "op:restore-sup", self.actor)
        )
        self.assertEqual(restored.status, "active")
        self.assertEqual(self.engine.nodes.effective_status(self.n1.id), "superseded")
        self.assertIn(self.n1.id, {node.id for node in self.engine.nodes.list(effective_status="superseded")})
        self.assertEqual(self.engine.nodes.effective_status("missing-node"), None)
        with self.assertRaises(StorageError) as err:
            self.engine.nodes.list(effective_status="bogus")
        self.assertEqual(err.exception.code, "E_QUERY_INVALID")

    def test_archive_validation_and_derived_event_guards(self):
        edge = self._edge()
        program_ctx = context(self.engine, "op:arch-empty", self.program)
        with self.assertRaises(StorageError) as err:
            self.engine.edges.archive_edge(edge.id, [], program_ctx)
        self.assertEqual(err.exception.code, "E_EDGE_VALIDATION")
        with self.assertRaises(StorageError) as err:
            self.engine.edges.archive_edge(
                edge.id, observation_evidence("x"), context(self.engine, "op:arch-user", self.actor)
            )
        self.assertEqual(err.exception.code, "E_ARCHIVE_FORBIDDEN")
        self.engine.edges.archive_edge(
            edge.id, observation_evidence("archive"), context(self.engine, "op:arch", self.program)
        )
        # related_delta rejected on archived edge (application + DB trigger)
        with self.assertRaises(StorageError) as err:
            self._delta(edge.id, "U", 0.1)
        self.assertEqual(err.exception.code, "E_EDGE_ARCHIVED")
        raw = sqlite3.connect(str(self.engine.db_path), isolation_level=None)
        raw.execute("PRAGMA foreign_keys = ON")
        self.addCleanup(raw.close)
        with self.assertRaises(sqlite3.DatabaseError) as exc:
            raw.execute(
                "INSERT INTO edge_events(event_id, edge_id, kind, actor_kind, direction, magnitude, evidence, time, operation_id)"
                " VALUES ('ev:raw-delta', ?, 'related_delta', 'U', '+', 0.1, '[]', ?, 'op:raw')",
                (edge.id, T0),
            )
        self.assertIn("related_delta_requires_active_related_edge", str(exc.exception))
        with self.assertRaises(sqlite3.DatabaseError) as exc:
            raw.execute(
                "INSERT INTO edge_events(event_id, edge_id, kind, actor_kind, direction, magnitude, evidence, time, operation_id)"
                " VALUES ('ev:raw-arch', ?, 'edge_archive', NULL, 'none', 0, ?, ?, 'op:raw')",
                (edge.id, json.dumps(observation_evidence("again")), T0),
            )
        self.assertIn("invalid_edge_archive_event", str(exc.exception))
        # restore on active edge rejected at DB level
        structural = self.engine.edges.create_structural(
            self.n1.id, self.n3.id, observation_evidence("struct"), self.actor,
            context(self.engine, "op:struct", self.actor),
        )
        with self.assertRaises(sqlite3.DatabaseError) as exc:
            raw.execute(
                "INSERT INTO edge_events(event_id, edge_id, kind, actor_kind, direction, magnitude, evidence, time, operation_id)"
                " VALUES ('ev:raw-restore', ?, 'edge_restore', NULL, 'none', 0, ?, ?, 'op:raw')",
                (structural.id, json.dumps(observation_evidence("restore")), T0),
            )
        self.assertIn("invalid_edge_restore_event", str(exc.exception))
        # zero physical delete on edges kept even as raw SQL
        with self.assertRaises(sqlite3.DatabaseError) as exc:
            raw.execute("DELETE FROM edges WHERE id = ?", (edge.id,))
        self.assertIn("physical_delete_forbidden:edges", str(exc.exception))

    def test_raw_revocation_requires_supersede_and_rollback_op(self):
        # direct EdgeRevokeOp guard: an unregistered rollback cannot revoke anything
        related = self._edge()
        with self.assertRaises(StorageError) as err:
            self.engine.submit(
                EdgeRevokeOp(related.id, "op:missing", "op:missing", observation_evidence("x")),
                context(self.engine, "op:direct-revoke", self.program),
            )
        self.assertEqual(err.exception.code, "E_EDGE_REVOKE_NOT_SUPERSEDE")

    def test_scene_bind_hook_runs_in_transaction_and_failure_is_isolated(self):
        from m1_memory_core.storage import ensure_structural_edge_in_tx

        calls = []
        created_edges = []

        def good_hook(env, scene, anchor):
            calls.append((scene.scene_id, anchor.id, env.ctx.operation_id))
            edge, drafts = ensure_structural_edge_in_tx(
                env,
                src_id=anchor.id,
                dst_id=self.n1.id,
                evidence=[{"kind": "event", "event_id": "program:anchor_bind:hook"}],
                created_by="program:anchor-policy",
            )
            created_edges.append(edge.id)
            return drafts

        def failing_hook(env, scene, anchor):
            # partial write that must be rolled back to this hook's SAVEPOINT
            env.conn.execute(
                "INSERT INTO term_keys(term_key, scene_id, normalized_title, node_id, created_at)"
                " VALUES ('hook:partial', ?, 'partial', ?, ?)",
                (scene.scene_id, anchor.id, T0),
            )
            raise RuntimeError("injected hook failure")

        self.engine.register_scene_bind_hook(good_hook)
        self.engine.register_scene_bind_hook(failing_hook)
        other_scene = self.engine.scenes.bind_workspace(
            "/work/hooked-workspace-2", context(self.engine, "op:bind-hook", self.actor)
        )
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0][1], other_scene.scene_anchor_id)
        self.assertEqual(calls[0][2], "op:bind-hook")
        self.assertEqual(len(created_edges), 1)
        hook_edge = self.engine.edges.get(created_edges[0])
        self.assertIsNotNone(hook_edge)
        self.assertEqual(hook_edge.type, "structural")
        self.assertEqual(hook_edge.src_id, other_scene.scene_anchor_id)
        self.assertEqual(hook_edge.dst_id, self.n1.id)
        self.assertEqual(hook_edge.evidence[0]["event_id"], "program:anchor_bind:hook")
        # structural edges never create U/A/P snapshots or channel events
        self.assertIsNone(self.engine.edges.get_snapshot(hook_edge.id))
        self.assertEqual(
            [event.kind for event in self.engine.ledger.read_events(hook_edge.id)],
            ["edge_created"],
        )
        conn = sqlite3.connect(str(self.engine.db_path))
        try:
            term_count = conn.execute(
                "SELECT COUNT(*) FROM term_keys WHERE term_key = 'hook:partial'"
            ).fetchone()[0]
        finally:
            conn.close()
        self.assertEqual(term_count, 0)
        degraded = [
            entry
            for entry in self.engine.store_log.read_all()
            if entry.event_type == "scene_bind_hook_degraded"
        ]
        self.assertEqual(len(degraded), 1)
        self.assertEqual(degraded[0].extra.get("reason"), "RuntimeError")
        self.assertEqual(degraded[0].object_id, other_scene.scene_id)
        self.assertEqual(self.engine.scenes.get(other_scene.scene_id).workspace_path, "/work/hooked-workspace-2")


if __name__ == "__main__":
    unittest.main()
