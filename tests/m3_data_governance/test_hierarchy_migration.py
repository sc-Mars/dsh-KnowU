"""Tests for the one-time legacy hierarchy -> structural migration (5741)."""

from __future__ import annotations

import hashlib
import json
import sqlite3
import tempfile
import unittest
from pathlib import Path

from m2_memory_policy.parameters import ParameterStore
from m1_memory_core.retrieval import StructuralQueryService, StructuralSettings
from m3_data_governance.hierarchy import (
    HierarchySummaryService,
    HierarchyMigrationError,
    LegacyHierarchyMigration,
    migrate_legacy_hierarchy,
    rollback_hierarchy_migration,
)
from tests.m1_memory_core.storage_test_support import (
    MutableClock,
    context,
    make_engine,
    make_node,
    observation_evidence,
    user_actor,
)


class LegacyHierarchyMigrationTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="knowu-hier-mig-")
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.clock = MutableClock()
        self.engine = make_engine(self.root / "bank", clock=self.clock)
        self.addCleanup(self.engine.close)
        self.overrides = self.root / "parameters.json"
        self.overrides.write_text(
            json.dumps(
                {"schema_version": 1, "overrides": {"maintenance.batch_max_nodes": 2}}
            ),
            encoding="utf-8",
        )
        self.store = ParameterStore(self.overrides)
        self.actor = user_actor()

        def node(identifier, title):
            return make_node(
                self.engine,
                title=title,
                body=title + "正文",
                node_id=identifier,
                actor=self.actor,
            )

        for identifier, title in [
            ("hn1", "层级父项"),
            ("m1", "成员一"),
            ("m2", "成员二"),
            ("m3", "成员三"),
            ("childA", "子A"),
            ("parentA", "父A"),
            ("parentB", "父B"),
            ("childB", "子B"),
            ("existingA", "既有子"),
            ("existingB", "既有父"),
        ]:
            node(identifier, title)
        self.preexisting = self.engine.edges.create_structural(
            "existingA",
            "existingB",
            observation_evidence("preexisting"),
            self.actor,
            context(self.engine, "op:preexisting", self.actor),
        )
        self.legacy_path = self.root / "legacy-v4.db"
        conn = sqlite3.connect(str(self.legacy_path))
        try:
            conn.executescript(
                """
                CREATE TABLE edges (
                    id TEXT PRIMARY KEY,
                    src_id TEXT NOT NULL,
                    dst_id TEXT NOT NULL,
                    relation TEXT NOT NULL DEFAULT 'co_occurrence',
                    weight REAL NOT NULL DEFAULT 0,
                    base_weight REAL NOT NULL DEFAULT 0,
                    co_count INTEGER NOT NULL DEFAULT 1,
                    last_co_at REAL,
                    created_at REAL NOT NULL,
                    direction TEXT,
                    CHECK (src_id < dst_id)
                );
                CREATE TABLE hierarchy_nodes (
                    id TEXT PRIMARY KEY,
                    scene_id TEXT NOT NULL,
                    level INTEGER NOT NULL,
                    kind TEXT NOT NULL DEFAULT 'cluster',
                    summary TEXT NOT NULL,
                    summary_hash TEXT NOT NULL,
                    member_count INTEGER NOT NULL DEFAULT 0,
                    created_at REAL NOT NULL
                );
                CREATE TABLE hierarchy_members (
                    node_id TEXT NOT NULL,
                    card_id TEXT NOT NULL,
                    UNIQUE(node_id, card_id)
                );
                """
            )
            conn.execute(
                "INSERT INTO hierarchy_nodes VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                ("hn1", "scene-legacy", 1, "cluster", "旧层级摘要", "hash", 3, 0.0),
            )
            conn.executemany(
                "INSERT INTO hierarchy_members(node_id, card_id) VALUES (?, ?)",
                [("hn1", "m1"), ("hn1", "m2"), ("hn1", "m3"), ("hn-ghost", "m1")],
            )
            conn.executemany(
                "INSERT INTO edges(id, src_id, dst_id, relation, created_at, direction) VALUES (?, ?, ?, ?, ?, ?)",
                [
                    ("e-up", "childA", "parentA", "hierarchy", 0.0, "up"),
                    # legacy CHECK(src_id < dst_id) is honoured: with
                    # direction='down' the child sits on the dst side.
                    ("e-down", "childB", "parentB", "hierarchy", 0.0, "down"),
                    ("e-dup", "childA", "parentA", "hierarchy", 0.0, "up"),
                    ("e-invalid", "childA", "parentA", "hierarchy", 0.0, None),
                    ("e-missing", "childA", "ghost-parent", "hierarchy", 0.0, "up"),
                    ("e-related", "childA", "parentA", "related", 0.0, "up"),
                ],
            )
            conn.commit()
        finally:
            conn.close()
        self.legacy_bytes_before = self.legacy_path.read_bytes()
        self.legacy_sha_before = hashlib.sha256(self.legacy_bytes_before).hexdigest()

    def migration(self, **kwargs):
        return LegacyHierarchyMigration(self.engine, parameters=self.store, **kwargs)

    def _structural_edges(self):
        return list(self.engine.edges.list(edge_type="structural"))

    def _edge_by_pair(self, child_id, parent_id):
        for edge in self._structural_edges():
            if edge.src_id == child_id and edge.dst_id == parent_id:
                return edge
        return None

    def test_no_legacy_tables_returns_evidence_and_writes_no_hierarchy_tables(self):
        report = self.migration().run()
        self.assertTrue(report["ok"])
        self.assertEqual(report["status"], "no_legacy_tables")
        self.assertEqual(report["created_count"], 0)
        self.assertEqual(report["batch_count"], 0)
        self.assertEqual(report["legacy_tables_present"], [])
        self.assertTrue(report["legacy_read_write_stopped"])
        self.assertTrue(report["manifest_path"].startswith("reports/"))
        manifest_file = Path(self.engine.bank_dir) / report["manifest_path"]
        self.assertTrue(manifest_file.is_file())
        manifest = json.loads(manifest_file.read_text(encoding="utf-8"))
        self.assertEqual(manifest["kind"], "hierarchy-migration-manifest")
        self.assertEqual(manifest["status"], "no_legacy_tables")
        self.assertEqual(len(self._structural_edges()), 1)
        self.assertEqual(self._structural_edges()[0].id, self.preexisting.id)
        conn = sqlite3.connect(str(self.engine.db_path))
        try:
            names = {
                row[0]
                for row in conn.execute("SELECT name FROM sqlite_master WHERE type IN ('table','view')")
            }
        finally:
            conn.close()
        self.assertNotIn("hierarchy_nodes", names)
        self.assertNotIn("hierarchy_members", names)
        again = migrate_legacy_hierarchy(self.engine, parameters=self.store)
        self.assertEqual(again["status"], "no_legacy_tables")
        self.assertEqual(len(self._structural_edges()), 1)

    def test_dry_run_plans_batches_without_writing(self):
        report = self.migration().run(source_db_path=self.legacy_path, dry_run=True)
        self.assertTrue(report["ok"])
        self.assertEqual(report["status"], "dry_run")
        self.assertEqual(report["created_count"], 0)
        self.assertEqual(report["valid_candidates"], 5)
        self.assertEqual(report["candidate_count"], 6)
        self.assertEqual(report["batch_count"], 3)
        self.assertEqual([len(batch["pairs"]) for batch in report["batches"]], [2, 2, 1])
        self.assertEqual([len(batch["created"]) for batch in report["batches"]], [0, 0, 0])
        self.assertFalse(report["legacy_read_write_stopped"])
        self.assertEqual(len(self._structural_edges()), 1)
        self.assertEqual(self.engine.edges.get(self.preexisting.id).status, "active")
        self.assertEqual(self.legacy_path.read_bytes(), self.legacy_bytes_before)

    def test_apply_creates_deduped_structural_edges_with_provenance_in_batches(self):
        report = self.migration().run(source_db_path=self.legacy_path)
        self.assertTrue(report["ok"])
        self.assertEqual(report["status"], "completed")
        self.assertEqual(report["created_count"], 5)
        self.assertEqual(report["restored_count"], 0)
        self.assertEqual(report["reused_count"], 0)
        self.assertEqual(report["batch_count"], 3)
        self.assertEqual(
            [len(batch["created"]) for batch in report["batches"]], [2, 2, 1]
        )
        self.assertTrue(report["legacy_read_write_stopped"])
        skipped = report["skipped"]
        self.assertTrue(
            any(
                item.get("reason") == "invalid_or_missing_direction"
                and item.get("source") == "legacy:edges:e-invalid"
                for item in skipped
            )
        )
        self.assertTrue(
            any(
                item.get("reason") == "node_missing_in_target"
                and item.get("child") == "childA"
                and item.get("parent") == "ghost-parent"
                for item in skipped
            )
        )
        # The related legacy edge is never treated as hierarchy.
        edges = self._structural_edges()
        self.assertEqual(len(edges), 6)
        self.assertEqual(len({edge.id for edge in edges}), 6)
        expected_pairs = {
            ("m1", "hn1"), ("m2", "hn1"), ("m3", "hn1"),
            ("childA", "parentA"), ("parentB", "childB"),
        }
        created = [edge for edge in edges if edge.created_by == "program:hierarchy-migration"]
        self.assertEqual({(edge.src_id, edge.dst_id) for edge in created}, expected_pairs)
        self.assertEqual(len(created), 5)
        for edge in created:
            self.assertEqual(edge.type, "structural")
            self.assertEqual(edge.status, "active")
            self.assertIsNone(self.engine.edges.get_snapshot(edge.id))
            evidence = [dict(item) for item in edge.evidence]
            self.assertTrue(any(item["kind"] == "event" for item in evidence))
            self.assertTrue(
                any(
                    item["kind"] == "event"
                    and item["event_id"].startswith("migration:hierarchy:")
                    and item["event_id"].endswith(f"{edge.src_id}->{edge.dst_id}")
                    for item in evidence
                )
            )
            self.assertTrue(
                any(
                    item["kind"] == "observation"
                    and item["note"].startswith("legacy hierarchy source: ")
                    for item in evidence
                )
            )
            events = self.engine.ledger.read_events(edge.id)
            self.assertEqual(len(events), 1)
            self.assertEqual(events[0].kind, "edge_created")
            self.assertEqual([dict(item) for item in events[0].evidence], evidence)
        child_a_edge = self._edge_by_pair("childA", "parentA")
        notes = [item.get("note", "") for item in child_a_edge.evidence if item["kind"] == "observation"]
        self.assertIn("legacy:edges:e-up", notes[0])
        self.assertIn("legacy:edges:e-dup", notes[0])
        member_edge = self._edge_by_pair("m1", "hn1")
        notes = [item.get("note", "") for item in member_edge.evidence if item["kind"] == "observation"]
        self.assertIn("legacy:hierarchy_members:hn1/m1", notes[0])
        # Legacy source database was opened read-only and is byte-identical.
        self.assertEqual(self.legacy_path.read_bytes(), self.legacy_bytes_before)
        # No legacy tables were created in the v5 target database.
        conn = sqlite3.connect(str(self.engine.db_path))
        try:
            names = {
                row[0]
                for row in conn.execute("SELECT name FROM sqlite_master WHERE type IN ('table','view')")
            }
            edge_types = {row[0] for row in conn.execute("SELECT DISTINCT type FROM edges")}
        finally:
            conn.close()
        self.assertNotIn("hierarchy_nodes", names)
        self.assertNotIn("hierarchy_members", names)
        self.assertEqual(edge_types, {"structural"})
        manifest = json.loads(
            (Path(self.engine.bank_dir) / report["manifest_path"]).read_text(encoding="utf-8")
        )
        self.assertEqual(manifest["run_id"], report["run_id"])
        self.assertEqual(manifest["status"], "completed")
        self.assertEqual(len(manifest["batches"]), 3)

    def test_rerun_is_idempotent_by_node_pair(self):
        first = self.migration().run(source_db_path=self.legacy_path)
        self.assertEqual(first["created_count"], 5)
        second = self.migration().run(source_db_path=self.legacy_path)
        self.assertTrue(second["ok"])
        self.assertEqual(second["status"], "completed")
        self.assertEqual(second["created_count"], 0)
        self.assertEqual(second["restored_count"], 0)
        self.assertEqual(second["reused_count"], 5)
        edges = self._structural_edges()
        self.assertEqual(len(edges), 6)
        created = [edge for edge in edges if edge.created_by == "program:hierarchy-migration"]
        self.assertEqual(len(created), 5)
        for edge in created:
            self.assertEqual(len(self.engine.ledger.read_events(edge.id)), 1)

    def test_rollback_archives_only_migrated_edges_and_is_reversible(self):
        report = self.migration().run(source_db_path=self.legacy_path)
        manifest_path = report["manifest_path"]
        counts_before = self._table_counts()
        rolled = self.migration().rollback(manifest_path)
        self.assertTrue(rolled["ok"])
        self.assertEqual(rolled["status"], "rolled_back")
        self.assertEqual(rolled["archived_count"], 5)
        self.assertTrue(rolled["rows_preserved"])
        counts_after = self._table_counts()
        self.assertEqual(counts_before["edges"], counts_after["edges"])
        self.assertEqual(counts_before["nodes"], counts_after["nodes"])
        edges = self._structural_edges()
        self.assertEqual(len(edges), 6)
        migrated = [edge for edge in edges if edge.created_by == "program:hierarchy-migration"]
        self.assertTrue(all(edge.status == "archived" for edge in migrated))
        self.assertEqual(self.engine.edges.get(self.preexisting.id).status, "active")
        for edge in migrated:
            kinds = [event.kind for event in self.engine.ledger.read_events(edge.id)]
            self.assertEqual(kinds, ["edge_created", "edge_archive"])
            self.assertTrue(
                any(
                    item.get("event_id", "").startswith("migration:hierarchy_rollback:")
                    for event in self.engine.ledger.read_events(edge.id)
                    for item in (dict(ev) for ev in event.evidence)
                    if item.get("kind") == "event"
                )
            )
        # Second rollback is a no-op; nothing is physically deleted.
        again = rollback_hierarchy_migration(self.engine, manifest_path)
        self.assertEqual(again["status"], "noop")
        self.assertEqual(again["archived_count"], 0)
        self.assertEqual(self._table_counts()["edges"], counts_before["edges"])
        # Re-applying after rollback restores the same rows instead of duplicating.
        reapplied = self.migration().run(source_db_path=self.legacy_path)
        self.assertEqual(reapplied["created_count"], 0)
        self.assertEqual(reapplied["restored_count"], 5)
        self.assertEqual(reapplied["reused_count"], 0)
        active = self.engine.edges.list(edge_type="structural", status="active")
        self.assertEqual(len(active), 6)
        restored = [edge for edge in active if edge.created_by == "program:hierarchy-migration"]
        self.assertEqual(len(restored), 5)
        for edge in restored:
            kinds = [event.kind for event in self.engine.ledger.read_events(edge.id)]
            self.assertEqual(kinds, ["edge_created", "edge_archive", "edge_restore"])
        # Roll back the re-applied manifest too: the restored edges are archived again.
        second_rollback = self.migration().rollback(reapplied["manifest_path"])
        self.assertEqual(second_rollback["archived_count"], 5)
        self.assertTrue(
            all(edge.status == "archived" for edge in self._structural_edges() if edge.created_by == "program:hierarchy-migration")
        )
        self.assertEqual(self.legacy_path.read_bytes(), self.legacy_bytes_before)

    def _table_counts(self):
        conn = sqlite3.connect(str(self.engine.db_path))
        try:
            return {
                table: conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
                for table in ("nodes", "edges", "edge_events", "edge_snapshot")
            }
        finally:
            conn.close()

    def test_invalid_manifest_and_missing_source_raise_structured_errors(self):
        with self.assertRaises(HierarchyMigrationError) as caught:
            self.migration().run(source_db_path=self.root / "does-not-exist.db")
        self.assertEqual(caught.exception.code, "E_HIERARCHY_SOURCE_MISSING")
        with self.assertRaises(HierarchyMigrationError) as caught:
            self.migration().rollback(self.root / "missing-manifest.json")
        self.assertEqual(caught.exception.code, "E_HIERARCHY_MANIFEST_INVALID")
        with self.assertRaises(HierarchyMigrationError) as caught:
            self.migration().rollback({"kind": "something-else"})
        self.assertEqual(caught.exception.code, "E_HIERARCHY_MANIFEST_INVALID")

    def test_migrated_edges_feed_summary_and_structural_query(self):
        report = self.migration().run(source_db_path=self.legacy_path)
        self.assertEqual(report["created_count"], 5)
        summary = HierarchySummaryService(self.engine, parameters=self.store).summary_for("hn1")
        self.assertTrue(summary["enabled"])
        self.assertEqual(summary["member_ids"], ["m1", "m2", "m3"])
        settings = StructuralSettings(
            enabled=self.store.get_bool("search.structural.enabled"),
            max_depth=self.store.get_int("search.structural.max_depth"),
            max_display_paths=self.store.get_int("search.structural.max_display_paths"),
            up_weight=float(self.store.get("edge.structural.up_weight")),
            down_weight=float(self.store.get("edge.structural.down_weight")),
        )
        query = StructuralQueryService(self.engine, settings)
        down = query.query("hn1", "down", 1)
        self.assertEqual({item["node_id"] for item in down["results"]}, {"m1", "m2", "m3"})
        up = query.query("m1", "up", 1)
        self.assertEqual([item["node_id"] for item in up["results"]], ["hn1"])


if __name__ == "__main__":
    unittest.main()
