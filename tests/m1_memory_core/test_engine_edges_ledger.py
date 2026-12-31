import math
import sqlite3
import tempfile
import unittest
from pathlib import Path

from m1_memory_core.storage import (
    ArchiveAudit,
    EdgeComposeParams,
    StorageError,
    compose_params_hash,
    events_hash,
)
from tests.m1_memory_core.storage_test_support import (
    MutableClock,
    SeqIdFactory,
    context,
    default_params,
    make_engine,
    make_node,
    observation_evidence,
    program_actor,
    user_actor,
)


class EdgeAndLedgerTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="knowu-edges-")
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.clock = MutableClock()
        self.engine = make_engine(self.root, clock=self.clock)
        self.addCleanup(self.engine.close)
        self.actor = user_actor()
        self.nodes = [
            make_node(self.engine, title=f"节点{i}", body=f"正文{i}") for i in range(1, 5)
        ]

    def _edge(self):
        return self.engine.edges.get_or_create_related(
            self.nodes[0].id,
            self.nodes[1].id,
            self.actor,
            context(self.engine, f"op:edge:{len(list(self.engine.store_log.read_all()))}", self.actor),
        )

    def _delta(self, edge_id, channel, direction, magnitude, evidence=None, op_id=None):
        ctx = context(self.engine, op_id or f"op:delta:{channel}:{self.engine.ledger.latest_seq()}", self.actor)
        return self.engine.edges.append_related_delta(
            edge_id, channel, direction, magnitude, evidence or [], self.actor, self.engine.edge_params, ctx
        )

    def _archive_audit(self, operation_id):
        return ArchiveAudit(
            batch_id="b-edge",
            operation_id=operation_id,
            confirmation_ref=None,
        )

    def test_related_edge_is_undirected_canonical_and_idempotent(self):
        a, b = self.nodes[0].id, self.nodes[1].id
        first = self.engine.edges.get_or_create_related(
            b, a, self.actor, context(self.engine, "op:r1", self.actor)
        )
        self.assertLess(first.src_id, first.dst_id)
        self.assertEqual(first.type, "related")
        events_before = self.engine.ledger.latest_seq()
        second = self.engine.edges.get_or_create_related(
            a, b, self.actor, context(self.engine, "op:r2", self.actor)
        )
        self.assertEqual(first.id, second.id)
        self.assertEqual(self.engine.ledger.latest_seq(), events_before)
        self.assertEqual(self.engine.edges.get_related_between(a, b).id, first.id)
        self.assertEqual(self.engine.edges.get_related_between(b, a).id, first.id)
        self.assertEqual(len(self.engine.edges.list(edge_type="related")), 1)
        self.assertAlmostEqual(
            self.engine.edges.related_strength(first.id, self.engine.edge_params), 0.0
        )
        snapshot = self.engine.edges.get_snapshot(first.id)
        self.assertEqual((snapshot.u, snapshot.a, snapshot.p, snapshot.weight), (0.0, 0.0, 0.0, 0.0))
        self.assertEqual(snapshot.last_event_seq, 1)
        with self.assertRaises(StorageError) as err:
            self.engine.edges.get_or_create_related(
                a, a, self.actor, context(self.engine, "op:self", self.actor)
            )
        self.assertEqual(err.exception.code, "E_EDGE_VALIDATION")
        with self.assertRaises(StorageError) as err:
            self.engine.edges.create_related(
                b, a, self.actor, context(self.engine, "op:dup", self.actor)
            )
        self.assertEqual(err.exception.code, "E_EDGE_ALREADY_EXISTS")
        with self.assertRaises(StorageError) as err:
            self.engine.edges.get_or_create_related(
                a, "node:missing", self.actor, context(self.engine, "op:missing", self.actor)
            )
        self.assertEqual(err.exception.code, "E_NODE_NOT_FOUND")

    def test_related_weight_samples_caps_clamp_and_parameter_refresh(self):
        samples = [
            (("U", 0.5), ("A", 0.2), ("P", 0.1), 0.576),
            (("P", 0.3), 0.216),
            (("A", 0.7), 0.504),
            (("U", 1.0), 0.72),
        ]
        pairs = [(0, 1), (0, 2), (0, 3), (1, 2)]
        for index, sample in enumerate(samples):
            samples_edges = self.engine.edges.create_related(
                self.nodes[pairs[index][0]].id,
                self.nodes[pairs[index][1]].id,
                self.actor,
                context(self.engine, f"op:sample-edge-{index}", self.actor),
            )
            for entry in sample[:-1]:
                channel, magnitude = entry
                self._delta(samples_edges.id, channel, "+", magnitude)
            snapshot = self.engine.edges.get_snapshot(samples_edges.id)
            self.assertAlmostEqual(snapshot.weight, sample[-1], places=9)
            self.assertAlmostEqual(
                self.engine.edges.related_strength(samples_edges.id, self.engine.edge_params),
                sample[-1],
                places=9,
            )
        edge = self.engine.edges.get_related_between(self.nodes[0].id, self.nodes[1].id)
        with self.assertRaises(StorageError) as err:
            self._delta(edge.id, "U", "+", 0.6)
        self.assertEqual(err.exception.code, "E_CHANNEL_CAP_EXCEEDED")
        with self.assertRaises(StorageError) as err:
            self._delta(edge.id, "U", "+", 2.0)
        self.assertEqual(err.exception.code, "E_CHANNEL_CAP_EXCEEDED")
        for bad in (("X", "+", 0.1), ("U", "*", 0.1), ("U", "+", -0.1), ("U", "+", 0.0), ("U", "+", float("nan"))):
            with self.subTest(bad=bad):
                with self.assertRaises(StorageError) as err:
                    self._delta(edge.id, *bad)
                self.assertEqual(err.exception.code, "E_CHANNEL_OUT_OF_RANGE")
        decremented = self._delta(edge.id, "U", "-", 0.3)
        self.assertAlmostEqual(decremented.u, 0.2, places=9)
        clamped = self._delta(edge.id, "U", "-", 5.0)
        self.assertEqual(clamped.u, 0.0)
        events = list(self.engine.ledger.read_events(edge.id))
        last_delta = [event for event in events if event.kind == "related_delta"][-1]
        self.assertEqual(last_delta.direction, "-")
        self.assertEqual(last_delta.magnitude, 5.0)
        # A new engine with changed injected params reads fresh weight and refreshes cached params_hash.
        before_seq = self.engine.edges.get_snapshot(edge.id).last_event_seq
        self.engine.close()
        changed = make_engine(self.root, clock=self.clock, params=default_params(w_cap=0.7))
        self.addCleanup(changed.close)
        snapshot = changed.edges.get_snapshot(edge.id)
        expected = compose_params_hash(EdgeComposeParams(0.7, 0.9, 1.0, 0.7, 0.3))
        self.assertEqual(snapshot.params_hash, expected)
        self.assertEqual(snapshot.last_event_seq, before_seq)
        self.assertAlmostEqual(
            snapshot.weight,
            0.7 * min(1.0, 0.9 * (snapshot.u + snapshot.a + snapshot.p)),
            places=12,
        )
        self.assertEqual(changed.ledger.verify_snapshots(changed.edge_params, 1e-9).verdict, "pass")
        with self.assertRaises(StorageError) as err:
            changed.edges.append_related_delta(
                edge.id, "U", "+", 0.1, [], self.actor, self.engine.edge_params, context(changed, "op:bad-params", self.actor)
            )
        self.assertEqual(err.exception.code, "E_PARAM_INJECTION_MISMATCH")

    def test_structural_and_supersede_edges_rules(self):
        a, b, c, d = [item.id for item in self.nodes]
        evidence = observation_evidence("structure evidence")
        structural = self.engine.edges.create_structural(
            a, b, evidence, self.actor, context(self.engine, "op:struct", self.actor)
        )
        self.assertEqual((structural.type, structural.src_id, structural.dst_id), ("structural", a, b))
        reverse = self.engine.edges.create_structural(
            b, a, evidence, self.actor, context(self.engine, "op:struct-rev", self.actor)
        )
        self.assertNotEqual(structural.id, reverse.id)
        duplicate = self.engine.edges.create_structural(
            a, b, evidence, self.actor, context(self.engine, "op:struct-dup", self.actor)
        )
        self.assertEqual(duplicate.id, structural.id)
        self.assertIsNone(self.engine.edges.get_snapshot(structural.id))
        with self.assertRaises(StorageError) as err:
            self.engine.edges.create_structural(
                a, c, [], self.actor, context(self.engine, "op:struct-empty", self.actor)
            )
        self.assertEqual(err.exception.code, "E_EDGE_VALIDATION")
        with self.assertRaises(StorageError) as err:
            self.engine.edges.create_structural(
                a, a, evidence, self.actor, context(self.engine, "op:struct-self", self.actor)
            )
        self.assertEqual(err.exception.code, "E_EDGE_VALIDATION")
        with self.assertRaises(StorageError) as err:
            self._delta(structural.id, "U", "+", 0.1)
        self.assertEqual(err.exception.code, "E_EDGE_VALIDATION")
        supersede = self.engine.edges.create_supersede(
            c, d, evidence, self.actor, context(self.engine, "op:sup", self.actor)
        )
        self.assertEqual((supersede.type, supersede.src_id, supersede.dst_id), ("supersede", c, d))
        self.assertEqual(self.engine.nodes.effective_status(c), "superseded")
        self.assertEqual(self.engine.nodes.effective_status(d), "active")
        self.assertIsNone(self.engine.edges.get_snapshot(supersede.id))
        with self.assertRaises(StorageError) as err:
            self.engine.edges.create_supersede(
                c, d, [], self.actor, context(self.engine, "op:sup-empty", self.actor)
            )
        self.assertEqual(err.exception.code, "E_EDGE_VALIDATION")
        with self.assertRaises(StorageError) as err:
            self.engine.edges.create_supersede(
                d, c, evidence, self.actor, context(self.engine, "op:sup-cycle", self.actor)
            )
        self.assertEqual(err.exception.code, "E_SUPERSEDE_CYCLE")
        with self.assertRaises(StorageError) as err:
            self.engine.edges.create_supersede(
                a, a, evidence, self.actor, context(self.engine, "op:sup-self", self.actor)
            )
        self.assertEqual(err.exception.code, "E_SUPERSEDE_CYCLE")
        # Fork and merge are allowed; a three-node cycle is rejected.
        fork = self.engine.edges.create_supersede(
            c, a, evidence, self.actor, context(self.engine, "op:sup-fork", self.actor)
        )
        self.assertEqual(fork.src_id, c)
        merge = self.engine.edges.create_supersede(
            a, d, evidence, self.actor, context(self.engine, "op:sup-cycle-3", self.actor)
        )
        self.assertEqual(merge.dst_id, d)
        self.engine.edges.create_supersede(
            a, b, evidence, self.actor, context(self.engine, "op:sup-fork2", self.actor)
        )

    def test_edge_archive_zeroes_snapshot_and_restore_replays_accumulator(self):
        edge = self._edge()
        for channel, magnitude in (("U", 0.5), ("A", 0.2), ("P", 0.1)):
            self._delta(edge.id, channel, "+", magnitude)
        before = self.engine.edges.get_snapshot(edge.id)
        self.assertAlmostEqual(before.weight, 0.576, places=9)
        evidence = observation_evidence("archive evidence")
        with self.assertRaises(StorageError) as err:
            self.engine.edges.archive_edge(
                edge.id, [], context(self.engine, "op:arch-empty", program_actor())
            )
        self.assertEqual(err.exception.code, "E_EDGE_VALIDATION")
        with self.assertRaises(StorageError) as err:
            self.engine.edges.archive_edge(
                edge.id, evidence, context(self.engine, "op:arch-user", self.actor)
            )
        self.assertEqual(err.exception.code, "E_ARCHIVE_FORBIDDEN")
        ctx = self.engine.issue_context(
            operation_id="op:arch", actor=program_actor(), batch_id="b-edge"
        )
        archived = self.engine.edges.archive_edge(edge.id, evidence, ctx)
        self.assertEqual(archived.status, "archived")
        snapshot = self.engine.edges.get_snapshot(edge.id)
        self.assertEqual((snapshot.u, snapshot.a, snapshot.p, snapshot.weight), (0.0, 0.0, 0.0, 0.0))
        self.assertEqual(snapshot.last_event_seq, self.engine.ledger.latest_seq())
        self.assertEqual(snapshot.params_hash, compose_params_hash(self.engine.edge_params))
        with self.assertRaises(StorageError) as err:
            self._delta(edge.id, "U", "+", 0.1)
        self.assertEqual(err.exception.code, "E_EDGE_ARCHIVED")
        event_count = len(list(self.engine.ledger.read_events(edge.id)))
        log_count = len(list(self.engine.store_log.read_all()))
        again = self.engine.edges.archive_edge(
            edge.id, evidence, context(self.engine, "op:arch-again", program_actor())
        )
        self.assertEqual(again.status, "archived")
        self.assertEqual(len(list(self.engine.ledger.read_events(edge.id))), event_count)
        self.assertEqual(len(list(self.engine.store_log.read_all())), log_count)
        restored = self.engine.edges.restore_edge(
            edge.id, evidence, context(self.engine, "op:restore", user_actor())
        )
        self.assertEqual(restored.status, "active")
        after = self.engine.edges.get_snapshot(edge.id)
        self.assertAlmostEqual(after.u, 0.5, places=9)
        self.assertAlmostEqual(after.a, 0.2, places=9)
        self.assertAlmostEqual(after.p, 0.1, places=9)
        self.assertAlmostEqual(after.weight, 0.576, places=9)
        event_count = len(list(self.engine.ledger.read_events(edge.id)))
        restore_again = self.engine.edges.restore_edge(
            edge.id, evidence, context(self.engine, "op:restore-again", self.actor)
        )
        self.assertEqual(restore_again.status, "active")
        self.assertEqual(len(list(self.engine.ledger.read_events(edge.id))), event_count)
        # structural and supersede archive/restore keep derivation truthful
        structural = self.engine.edges.create_structural(
            self.nodes[0].id,
            self.nodes[2].id,
            evidence,
            self.actor,
            context(self.engine, "op:s", self.actor),
        )
        self.engine.edges.archive_edge(
            structural.id,
            evidence,
            context(self.engine, "op:s-arch", program_actor()),
        )
        self.assertEqual(self.engine.edges.get(structural.id).status, "archived")
        self.assertIsNone(self.engine.edges.get_snapshot(structural.id))
        self.engine.edges.restore_edge(
            structural.id, evidence, context(self.engine, "op:s-restore", self.actor)
        )
        self.assertEqual(self.engine.edges.get(structural.id).status, "active")
        supersede = self.engine.edges.create_supersede(
            self.nodes[2].id,
            self.nodes[3].id,
            evidence,
            self.actor,
            context(self.engine, "op:sup", self.actor),
        )
        self.assertEqual(self.engine.nodes.effective_status(self.nodes[2].id), "superseded")
        self.engine.edges.archive_edge(
            supersede.id, evidence, context(self.engine, "op:sup-arch", program_actor())
        )
        self.assertEqual(self.engine.nodes.effective_status(self.nodes[2].id), "active")
        self.engine.edges.restore_edge(
            supersede.id, evidence, context(self.engine, "op:sup-restore", self.actor)
        )
        self.assertEqual(self.engine.nodes.effective_status(self.nodes[2].id), "superseded")
        self.assertTrue(self.engine.store_log.verify_chain().ok)

    def test_edge_event_segments_archive_restore_and_immutability(self):
        edge = self._edge()
        for channel, magnitude in (("U", 0.25), ("A", 0.2), ("P", 0.05)):
            self._delta(edge.id, channel, "+", magnitude)
        events = list(self.engine.ledger.read_events(edge.id))
        self.assertEqual([event.seq for event in events], [1, 2, 3, 4])
        self.assertEqual(events_hash(events[1:3]), events_hash([events[1], events[2]]))
        self.assertNotEqual(events_hash(events[0:1]), events_hash(events[1:2]))
        before_snapshot = self.engine.edges.get_snapshot(edge.id)
        with self.assertRaises(StorageError) as err:
            self.engine.ledger.archive_event_segment(
                2, 3, "b-seg", "op:seg-user", self.actor, context(self.engine, "op:seg-user", self.actor)
            )
        self.assertEqual(err.exception.code, "E_ARCHIVE_FORBIDDEN")
        ctx = context(self.engine, "op:seg", program_actor())
        segment = self.engine.ledger.archive_event_segment(2, 3, "b-seg", "op:seg", program_actor(), ctx)
        self.assertEqual((segment.record_kind, segment.seq_from, segment.seq_to), ("archive", 2, 3))
        self.assertEqual(segment.event_count, 2)
        self.assertEqual(segment.events_hash, events_hash(events[1:3]))
        self.assertEqual(segment.actor_kind, "program")
        self.assertEqual(
            [event.seq for event in self.engine.ledger.read_events(view="main")], [1, 4]
        )
        self.assertEqual(
            [event.seq for event in self.engine.ledger.read_events(view="all")], [1, 2, 3, 4]
        )
        self.assertEqual(self.engine.edges.get_snapshot(edge.id), before_snapshot)
        merged = self.engine.ledger.replay([edge.id])[edge.id]
        self.assertAlmostEqual(merged.weight, before_snapshot.weight, places=9)
        with self.assertRaises(StorageError) as err:
            self.engine.ledger.archive_event_segment(
                3, 4, "b-overlap", "op:seg-overlap", program_actor(),
                context(self.engine, "op:seg-overlap", program_actor()),
            )
        self.assertEqual(err.exception.code, "E_EDGE_EVENT_SEGMENT_OVERLAP")
        with self.assertRaises(StorageError) as err:
            self.engine.ledger.archive_event_segment(
                2, 5, "b-range", "op:seg-range", program_actor(),
                context(self.engine, "op:seg-range", program_actor()),
            )
        self.assertEqual(err.exception.code, "E_EDGE_EVENT_RANGE_INVALID")
        raw = sqlite3.connect(str(self.engine.db_path), isolation_level=None)
        try:
            with self.assertRaises(sqlite3.DatabaseError) as exc:
                raw.execute("UPDATE edge_event_segments SET events_hash = ?", ("0" * 64,))
            self.assertIn("append_only:edge_event_segments", str(exc.exception))
            with self.assertRaises(sqlite3.DatabaseError) as exc:
                raw.execute("DELETE FROM edge_event_segments")
            self.assertIn("physical_delete_forbidden:edge_event_segments", str(exc.exception))
            with self.assertRaises(sqlite3.DatabaseError) as exc:
                raw.execute("UPDATE edge_events SET magnitude = 9 WHERE seq = 2")
            self.assertIn("append_only:edge_events", str(exc.exception))
        finally:
            raw.close()
        restore_ctx = context(self.engine, "op:seg-restore", user_actor())
        restored = self.engine.ledger.restore_event_segment(
            segment.segment_id, "b-seg-restore", "op:seg-restore", user_actor(), restore_ctx
        )
        self.assertEqual(
            (restored.record_kind, restored.seq_from, restored.seq_to, restored.events_hash),
            ("restore", 2, 3, segment.events_hash),
        )
        self.assertEqual(
            [event.seq for event in self.engine.ledger.read_events(view="main")], [1, 2, 3, 4]
        )
        record_count = len(self.engine.ledger.event_segments())
        again = self.engine.ledger.restore_event_segment(
            segment.segment_id, "b-again", "op:seg-again", user_actor(),
            context(self.engine, "op:seg-again", user_actor()),
        )
        self.assertEqual(again, restored)
        self.assertEqual(len(self.engine.ledger.event_segments()), record_count)
        rearchived = self.engine.ledger.archive_event_segment(
            2, 3, "b-rearchive", "op:seg-rearchive", program_actor(),
            context(self.engine, "op:seg-rearchive", program_actor()),
        )
        self.assertNotEqual(rearchived.segment_id, segment.segment_id)
        self.assertEqual(len(self.engine.ledger.archived_segments()), 1)
        self.assertEqual([event.seq for event in self.engine.ledger.read_events(view="main")], [1, 4])
        self.assertEqual(len(list(self.engine.ledger.read_events(view="all"))), 4)
        self.assertEqual(self.engine.edges.get(edge.id).status, "active")

    def test_snapshot_replay_rebuild_incremental_and_verify_consistency(self):
        edges = []
        for index in range(1, 4):
            edge = self.engine.edges.create_related(
                self.nodes[0].id,
                self.nodes[index].id,
                self.actor,
                context(self.engine, f"op:replay-edge-{index}", self.actor),
            )
            edges.append(edge)
            self._delta(edge.id, "U", "+", 0.1 * index)
            self._delta(edge.id, "P", "+", 0.05)
        self._delta(edges[2].id, "A", "+", 0.2)
        evidence = observation_evidence("life")
        self.engine.edges.archive_edge(
            edges[2].id, evidence, context(self.engine, "op:life-arch", program_actor())
        )
        self.engine.edges.restore_edge(
            edges[2].id, evidence, context(self.engine, "op:life-restore", self.actor)
        )
        baseline = {edge.id: self.engine.edges.get_snapshot(edge.id) for edge in edges}
        verified = self.engine.ledger.verify_snapshots(self.engine.edge_params, 1e-9)
        self.assertEqual(verified.verdict, "pass", verified.mismatched_edges)
        self.assertEqual(verified.mismatched_edges, ())
        self.assertEqual(verified.related_edges, 3)
        self.assertEqual(verified.snapshot_rows, 3)
        report_full = self.engine.ledger.rebuild_snapshots(
            "full", self.engine.edge_params, 1, context(self.engine, "op:rebuild-full", program_actor())
        )
        self.assertEqual(report_full.verdict, "pass", report_full.mismatched_edges)
        self.assertEqual(report_full.mode, "full")
        self.assertLessEqual(report_full.max_abs_diff_weight, 1e-9)
        self.assertEqual(report_full.params_hash, compose_params_hash(self.engine.edge_params))
        for edge in edges:
            self.assertEqual(self.engine.edges.get_snapshot(edge.id), baseline[edge.id])
        # Clear cache and rebuild full: pass and byte-equal snapshot states.
        raw = sqlite3.connect(str(self.engine.db_path), isolation_level=None)
        try:
            raw.execute("DELETE FROM edge_snapshot")
        finally:
            raw.close()
        self.assertEqual(self.engine.ledger.verify_snapshots(self.engine.edge_params, 1e-9).verdict, "fail")
        cleared = self.engine.ledger.rebuild_snapshots(
            "full", self.engine.edge_params, 2, context(self.engine, "op:rebuild-cleared", program_actor())
        )
        self.assertEqual(cleared.verdict, "pass")
        self.assertEqual(cleared.snapshot_rows, 3)
        self.assertEqual(cleared.mismatched_edges, ())
        for edge in edges:
            self.assertEqual(self.engine.edges.get_snapshot(edge.id), baseline[edge.id])
        # Stale incremental: removed row (full replay), current row (no events), and an
        # archive/restore edge with an old watermark (full replay) must converge to truth.
        raw = sqlite3.connect(str(self.engine.db_path), isolation_level=None)
        try:
            raw.execute("DELETE FROM edge_snapshot WHERE edge_id = ?", (edges[0].id,))
            first_seq_1 = min(
                event.seq
                for event in self.engine.ledger.read_events(edges[1].id)
                if event.kind == "edge_created"
            )
            raw.execute(
                "UPDATE edge_snapshot SET u = 0, a = 0, p = 0, weight = 0, last_event_seq = ?"
                " WHERE edge_id = ?",
                (first_seq_1, edges[1].id),
            )
            first_seq = min(
                event.seq
                for event in self.engine.ledger.read_events(edges[2].id)
                if event.kind == "edge_created"
            )
            raw.execute(
                "UPDATE edge_snapshot SET u = 0, a = 0, p = 0, weight = 0, last_event_seq = ? WHERE edge_id = ?",
                (first_seq, edges[2].id),
            )
        finally:
            raw.close()
        self.assertEqual(self.engine.ledger.verify_snapshots(self.engine.edge_params, 1e-9).verdict, "fail")
        incremental = self.engine.ledger.rebuild_snapshots(
            "incremental", self.engine.edge_params, 1, context(self.engine, "op:rebuild-inc", program_actor())
        )
        self.assertEqual(incremental.verdict, "pass", incremental.mismatched_edges)
        self.assertGreater(incremental.events_replayed, 0)
        self.assertEqual(self.engine.ledger.verify_snapshots(self.engine.edge_params, 1e-9).verdict, "pass")
        for edge in edges:
            self.assertEqual(self.engine.edges.get_snapshot(edge.id), baseline[edge.id])
        # Tolerance: a tiny cached weight drift passes within declared tolerance, fails stricter.
        raw = sqlite3.connect(str(self.engine.db_path), isolation_level=None)
        try:
            raw.execute(
                "UPDATE edge_snapshot SET weight = weight + ? WHERE edge_id = ?",
                (5e-10, edges[0].id),
            )
        finally:
            raw.close()
        self.assertEqual(self.engine.ledger.verify_snapshots(self.engine.edge_params, 1e-9).verdict, "pass")
        strict = self.engine.ledger.verify_snapshots(self.engine.edge_params, 1e-12)
        self.assertEqual(strict.verdict, "fail")
        self.assertIn(edges[0].id, strict.mismatched_edges)
        self.assertTrue(any((self.engine.reports_dir).glob("replay-*.json")))
        self.assertTrue(self.engine.store_log.verify_chain().ok)

    def test_segment_restore_recomputes_events_hash_and_rejects_tampering_zero_change(self):
        edge = self._edge()
        for channel, magnitude in (("U", 0.25), ("A", 0.2), ("P", 0.05), ("U", 0.1), ("P", 0.05)):
            self._delta(edge.id, channel, "+", magnitude)
        events = list(self.engine.ledger.read_events(edge.id))
        self.assertEqual([event.seq for event in events], [1, 2, 3, 4, 5, 6])
        raw = sqlite3.connect(str(self.engine.db_path), isolation_level=None)
        try:
            # A) Injected archive row for [2,3] with a wrong events_hash is accepted by the
            # DDL (no SQL hash check), so restore must reject it with zero state change.
            raw.execute(
                "INSERT INTO edge_event_segments(segment_id, record_kind, batch_id, rollback_of_batch_id,"
                " seq_from, seq_to, event_count, events_hash, actor_kind, actor_id, at, operation_id)"
                " VALUES (?, 'archive', ?, NULL, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    "segment:bad-hash",
                    "batch-bad-hash",
                    2,
                    3,
                    2,
                    "0" * 64,
                    "program",
                    "program:verify",
                    "2026-12-30T00:00:00.000Z",
                    "op:bad-hash-archive",
                ),
            )
            rows_before = len(self.engine.ledger.event_segments())
            log_before = len(list(self.engine.store_log.read_all()))
            ranges_before = self.engine.ledger.excluded_ranges()
            main_before = [event.seq for event in self.engine.ledger.read_events(view="main")]
            with self.assertRaises(StorageError) as err:
                self.engine.ledger.restore_event_segment(
                    "segment:bad-hash",
                    "batch-bad-hash-restore",
                    "op:bad-hash-restore",
                    program_actor(),
                    context(self.engine, "op:bad-hash-restore", program_actor()),
                )
            self.assertEqual(err.exception.code, "E_EDGE_EVENT_HASH_MISMATCH")
            self.assertEqual(len(self.engine.ledger.event_segments()), rows_before)
            self.assertEqual(len(list(self.engine.store_log.read_all())), log_before)
            self.assertEqual(self.engine.ledger.excluded_ranges(), ranges_before)
            self.assertEqual(
                [event.seq for event in self.engine.ledger.read_events(view="main")], main_before
            )
            self.assertEqual(
                [record.record_kind for record in self.engine.ledger.event_segments(segment_id="segment:bad-hash")],
                ["archive"],
            )
            # B) Tampered event content: a legitimately archived segment whose underlying event
            # row is altered afterwards must fail recomputation and append no restore row.
            seg4 = self.engine.ledger.archive_event_segment(
                4,
                4,
                "batch-seg4",
                "op:seg4",
                program_actor(),
                context(self.engine, "op:seg4", program_actor()),
            )
            raw.execute("DROP TRIGGER trg_edge_events_no_update")
            raw.execute("UPDATE edge_events SET magnitude = magnitude + 1 WHERE seq = 4")
            rows_before = len(self.engine.ledger.event_segments())
            log_before = len(list(self.engine.store_log.read_all()))
            ranges_before = self.engine.ledger.excluded_ranges()
            with self.assertRaises(StorageError) as err:
                self.engine.ledger.restore_event_segment(
                    seg4.segment_id,
                    "batch-r4",
                    "op:r4",
                    program_actor(),
                    context(self.engine, "op:r4", program_actor()),
                )
            self.assertEqual(err.exception.code, "E_EDGE_EVENT_HASH_MISMATCH")
            self.assertEqual(len(self.engine.ledger.event_segments()), rows_before)
            self.assertEqual(len(list(self.engine.store_log.read_all())), log_before)
            self.assertEqual(self.engine.ledger.excluded_ranges(), ranges_before)
            self.assertEqual(
                [record.record_kind for record in self.engine.ledger.event_segments(segment_id=seg4.segment_id)],
                ["archive"],
            )
            # C) Tampered range/count: bypass the DDL range guard in the isolated test DB and
            # inject a segment whose declared interval is not a complete existing interval.
            raw.execute("DROP TRIGGER trg_edge_event_segments_guard_archive_range")
            raw.execute(
                "INSERT INTO edge_event_segments(segment_id, record_kind, batch_id, rollback_of_batch_id,"
                " seq_from, seq_to, event_count, events_hash, actor_kind, actor_id, at, operation_id)"
                " VALUES (?, 'archive', ?, NULL, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    "segment:bad-range",
                    "batch-bad-range",
                    5,
                    8,
                    4,
                    "0" * 64,
                    "program",
                    "program:verify",
                    "2026-12-30T00:00:00.000Z",
                    "op:bad-range-archive",
                ),
            )
            rows_before = len(self.engine.ledger.event_segments())
            log_before = len(list(self.engine.store_log.read_all()))
            ranges_before = self.engine.ledger.excluded_ranges()
            with self.assertRaises(StorageError) as err:
                self.engine.ledger.restore_event_segment(
                    "segment:bad-range",
                    "batch-bad-range-restore",
                    "op:bad-range-restore",
                    program_actor(),
                    context(self.engine, "op:bad-range-restore", program_actor()),
                )
            self.assertEqual(err.exception.code, "E_EDGE_EVENT_RANGE_INVALID")
            self.assertEqual(len(self.engine.ledger.event_segments()), rows_before)
            self.assertEqual(len(list(self.engine.store_log.read_all())), log_before)
            self.assertEqual(self.engine.ledger.excluded_ranges(), ranges_before)
            self.assertEqual(
                [record.record_kind for record in self.engine.ledger.event_segments(segment_id="segment:bad-range")],
                ["archive"],
            )
            # D) A legitimate archive segment still restores successfully and stays idempotent.
            seg1 = self.engine.ledger.archive_event_segment(
                1,
                1,
                "batch-seg1",
                "op:seg1",
                program_actor(),
                context(self.engine, "op:seg1", program_actor()),
            )
            restore_ctx = context(self.engine, "op:r1", program_actor())
            restored = self.engine.ledger.restore_event_segment(
                seg1.segment_id, "batch-r1", "op:r1", program_actor(), restore_ctx
            )
            self.assertEqual((restored.record_kind, restored.events_hash), ("restore", seg1.events_hash))
            self.assertIn(1, [event.seq for event in self.engine.ledger.read_events(view="main")])
            rows_after_restore = len(self.engine.ledger.event_segments())
            log_after_restore = len(list(self.engine.store_log.read_all()))
            again = self.engine.ledger.restore_event_segment(
                seg1.segment_id,
                "batch-r1-again",
                "op:r1-again",
                program_actor(),
                context(self.engine, "op:r1-again", program_actor()),
            )
            self.assertEqual(again, restored)
            self.assertEqual(len(self.engine.ledger.event_segments()), rows_after_restore)
            self.assertEqual(len(list(self.engine.store_log.read_all())), log_after_restore)
        finally:
            raw.close()
        self.assertTrue(self.engine.store_log.verify_chain().ok)


if __name__ == "__main__":
    unittest.main()
