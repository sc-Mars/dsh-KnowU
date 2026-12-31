import hashlib
import json
import sqlite3
import tempfile
import unittest
from pathlib import Path

from m1_memory_core.storage import (
    LATEST_SCHEMA_VERSION,
    Migration,
    SchemaMigrator,
    StorageError,
    load_migrations,
)
from m1_memory_core.storage.migrations import split_sql_statements
from tests.m1_memory_core.storage_test_support import (
    MutableClock,
    default_limits,
    make_engine,
    user_actor,
)

ROOT = Path(__file__).resolve().parents[2]


class SchemaMigrationTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="knowu-migrate-")
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.bank_dir = self.root / "banks" / "b1"
        self.db_path = self.bank_dir / "main.knowu.db"
        self.clock = MutableClock()

    def migrator(self, target_error=None):
        return SchemaMigrator(
            self.db_path,
            self.bank_dir,
            busy_timeout_ms=5000,
            clock=self.clock,
        )

    def test_migration_catalog_matches_frozen_sql_byte_for_byte(self):
        migrations = load_migrations()
        self.assertEqual([m.version for m in migrations], [1, 2])
        self.assertEqual([m.name for m in migrations], ["0001_initial_v5", "0002_edge_event_archive_segments"])
        docs = {
            1: ROOT / "spec" / "memory-storage.ddl.sql",
            2: ROOT / "spec" / "archive-governance.segments.sql",
        }
        for migration in migrations:
            raw = docs[migration.version].read_bytes()
            self.assertEqual(migration.checksum, hashlib.sha256(raw).hexdigest())
            self.assertEqual(migration.sql.encode("utf-8"), raw)
        statements = split_sql_statements(migrations[0].sql)
        self.assertGreater(len(statements), 20)
        self.assertTrue(any("CREATE TRIGGER trg_nodes_no_delete" in item for item in statements))
        self.assertTrue(any(item.rstrip().endswith("END;") for item in statements))

    def test_fresh_bank_runs_0001_and_0002_with_backup_report_and_idempotent_reopen(self):
        report = self.migrator().migrate()
        self.assertEqual(report.status, "success")
        data = report.to_dict()
        required = {
            "report_id",
            "status",
            "started_at",
            "finished_at",
            "duration_ms",
            "source",
            "target",
            "backup",
            "counts_before",
            "counts_after",
            "checksums_before",
            "checksums_after",
            "samples",
            "mapping",
            "unmapped",
            "warnings",
            "rollback",
        }
        self.assertTrue(required.issubset(data))
        self.assertEqual(data["source"]["schema_version"], 0)
        self.assertEqual(data["target"]["schema_version"], LATEST_SCHEMA_VERSION)
        self.assertEqual(data["mapping"]["applied_versions"], ["0001_initial_v5", "0002_edge_event_archive_segments"])
        backup_path = self.bank_dir / data["backup"]["path"]
        manifest_path = self.bank_dir / data["backup"]["manifest_path"]
        self.assertTrue(backup_path.is_file())
        self.assertTrue(manifest_path.is_file())
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        self.assertEqual(manifest["sha256"], hashlib.sha256(backup_path.read_bytes()).hexdigest())
        self.assertEqual(manifest["bytes"], backup_path.stat().st_size)
        self.assertEqual(manifest["from_version"], 0)
        self.assertEqual(manifest["to_version"], 2)
        backup_conn = sqlite3.connect(str(backup_path))
        self.assertEqual(backup_conn.execute("PRAGMA integrity_check").fetchone()[0], "ok")
        self.assertEqual(backup_conn.execute("PRAGMA user_version").fetchone()[0], 0)
        backup_conn.close()
        self.assertEqual(len(list((self.bank_dir / "reports").glob("migration-*.json"))), 1)
        conn = sqlite3.connect(str(self.db_path))
        self.assertEqual(conn.execute("PRAGMA user_version").fetchone()[0], 2)
        self.assertEqual(conn.execute("PRAGMA journal_mode").fetchone()[0], "wal")
        rows = conn.execute("SELECT version, name, checksum FROM schema_migrations ORDER BY version").fetchall()
        self.assertEqual([row[0] for row in rows], [1, 2])
        self.assertEqual(rows[1][2], load_migrations()[1].checksum)
        tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        self.assertTrue(
            {"schema_migrations", "nodes", "scenes", "edges", "edge_events", "edge_snapshot", "edge_event_segments"}
            <= tables
        )
        conn.close()
        backups_before = len(list((self.bank_dir / "backups").iterdir()))
        reports_before = len(list((self.bank_dir / "reports").iterdir()))
        noop = self.migrator().migrate()
        self.assertEqual(noop.status, "success")
        self.assertEqual(noop.to_dict()["mapping"]["applied_versions"], [])
        self.assertIsNone(noop.to_dict()["backup"])
        self.assertEqual(len(list((self.bank_dir / "backups").iterdir())), backups_before)
        self.assertEqual(len(list((self.bank_dir / "reports").iterdir())), reports_before)
        reconcile = self.migrator().reconcile()
        self.assertTrue(reconcile["ok"], reconcile["violations"])
        self.assertEqual(reconcile["user_version"], 2)
        self.assertEqual(len(reconcile["schema_migrations"]), 2)

    def test_v1_to_v2_backup_contains_committed_wal_rows_and_report_matches(self):
        first = self.migrator().migrate(None, 1)
        self.assertEqual(first.status, "success")
        writer = sqlite3.connect(str(self.db_path), isolation_level=None)
        writer.execute("PRAGMA foreign_keys = ON")
        writer.execute("PRAGMA journal_mode = WAL")
        writer.execute("BEGIN IMMEDIATE")
        t0 = "2026-12-30T00:00:00.000Z"
        anchor = "anchor:v1:scene:" + "a" * 32
        writer.execute(
            "INSERT INTO nodes(id, title, body, source_kind, source_refs, evidence, created_at, updated_at)"
            " VALUES (?, '场景锚点', '{}', 'system', ?, ?, ?, ?)",
            (anchor, json.dumps([{"kind": "uri", "uri": "workspace:/x"}]), json.dumps([{"kind": "observation", "note": "x"}]), t0, t0),
        )
        writer.execute(
            "INSERT INTO scenes(scene_id, workspace_path, scene_anchor_id, created_at, updated_at)"
            " VALUES ('scene:1', '/x', ?, ?, ?)",
            (anchor, t0, t0),
        )
        writer.execute(
            "INSERT INTO nodes(id, scene_id, title, body, source_kind, source_refs, evidence, created_at, updated_at)"
            " VALUES ('node:wal', 'scene:1', '节点甲', '内容', 'user', ?, ?, ?, ?)",
            (json.dumps([{"kind": "uri", "uri": "u"}]), json.dumps([{"kind": "observation", "note": "e"}]), t0, t0),
        )
        writer.execute("COMMIT")
        report = self.migrator().migrate()
        self.assertEqual(report.status, "success")
        data = report.to_dict()
        self.assertEqual(data["source"]["schema_version"], 1)
        self.assertEqual(data["target"]["schema_version"], 2)
        self.assertEqual(data["counts_before"]["nodes"], 2)
        self.assertEqual(data["counts_after"]["nodes"], 2)
        self.assertEqual(data["counts_after"]["edge_event_segments"], 0)
        self.assertTrue(all(sample["match"] for sample in data["samples"]))
        backup_conn = sqlite3.connect(str(self.bank_dir / data["backup"]["path"]))
        self.assertEqual(backup_conn.execute("PRAGMA user_version").fetchone()[0], 1)
        self.assertEqual(backup_conn.execute("SELECT COUNT(*) FROM nodes WHERE id = 'node:wal'").fetchone()[0], 1)
        tables = {row[0] for row in backup_conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        self.assertNotIn("edge_event_segments", tables)
        backup_conn.close()
        writer.close()
        current = sqlite3.connect(str(self.db_path))
        self.assertEqual(current.execute("PRAGMA user_version").fetchone()[0], 2)
        self.assertEqual(current.execute("SELECT COUNT(*) FROM nodes WHERE id = 'node:wal'").fetchone()[0], 1)
        current.close()

    def test_future_version_and_checksum_mismatch_are_rejected(self):
        self.migrator().migrate()
        conn = sqlite3.connect(str(self.db_path))
        conn.execute("PRAGMA user_version = 99")
        conn.commit()
        conn.close()
        with self.assertRaises(StorageError) as ctx:
            self.migrator().migrate()
        self.assertEqual(ctx.exception.code, "E_SCHEMA_FUTURE")
        conn = sqlite3.connect(str(self.db_path))
        conn.execute("PRAGMA user_version = 2")
        conn.execute("UPDATE schema_migrations SET checksum = ? WHERE version = 1", ("0" * 64,))
        conn.commit()
        conn.close()
        with self.assertRaises(StorageError) as ctx:
            self.migrator().migrate()
        self.assertEqual(ctx.exception.code, "E_SCHEMA_CHECKSUM_MISMATCH")
        with self.assertRaises(StorageError) as ctx:
            SchemaMigrator(self.db_path, self.bank_dir, busy_timeout_ms=5000, clock=self.clock).migrate(None, 3)
        self.assertIn(ctx.exception.code, ("E_SCHEMA_TARGET_INVALID", "E_SCHEMA_FUTURE"))

    def test_failed_migration_restores_backup_and_writes_rolled_back_report(self):
        self.migrator().migrate(None, 1)
        writer = sqlite3.connect(str(self.db_path), isolation_level=None)
        t0 = "2026-12-30T00:00:00.000Z"
        writer.execute(
            "INSERT INTO nodes(id, title, body, source_kind, source_refs, evidence, created_at, updated_at)"
            " VALUES ('node:keep', '保留节点', '保留正文', 'user', ?, ?, ?, ?)",
            (json.dumps([{"kind": "uri", "uri": "u"}]), json.dumps([{"kind": "observation", "note": "e"}]), t0, t0),
        )
        writer.close()

        class FailingMigrator(SchemaMigrator):
            def __init__(self, *args, **kwargs):
                super().__init__(*args, **kwargs)
                self._migrations = (
                    load_migrations()[0],
                    Migration(
                        version=2,
                        name="0002_edge_event_archive_segments",
                        filename="broken.sql",
                        sql="CREATE TABLE broken_table (",
                        checksum=load_migrations()[1].checksum,
                    ),
                )

        report = FailingMigrator(
            self.db_path, self.bank_dir, busy_timeout_ms=5000, clock=self.clock
        ).migrate()
        self.assertEqual(report.status, "rolled_back")
        data = report.to_dict()
        self.assertEqual(data["counts_after"]["nodes"], 1)
        self.assertEqual(data["counts_after"]["schema_migrations"], 1)
        self.assertTrue(any(warning["code"] == "migration_failed" for warning in data["warnings"]))
        conn = sqlite3.connect(str(self.db_path))
        self.assertEqual(conn.execute("PRAGMA user_version").fetchone()[0], 1)
        self.assertEqual(conn.execute("SELECT COUNT(*) FROM nodes WHERE id='node:keep'").fetchone()[0], 1)
        tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        self.assertNotIn("edge_event_segments", tables)
        self.assertNotIn("broken_table", tables)
        conn.close()
        self.assertGreaterEqual(len(list((self.bank_dir / "reports").glob("migration-*.json"))), 1)

    def test_rollback_restores_backup_and_verifies_manifest(self):
        self.migrator().migrate()
        manifest_path = sorted((self.bank_dir / "backups").glob("*.manifest.json"))[0]
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        conn = sqlite3.connect(str(self.db_path))
        t0 = "2026-12-30T00:00:00.000Z"
        conn.execute(
            "INSERT INTO nodes(id, title, body, source_kind, source_refs, evidence, created_at, updated_at)"
            " VALUES ('node:new', '新节点', '正文', 'user', ?, ?, ?, ?)",
            (json.dumps([{"kind": "uri", "uri": "u"}]), json.dumps([{"kind": "observation", "note": "e"}]), t0, t0),
        )
        conn.commit()
        conn.close()
        report = self.migrator().rollback(manifest_path)
        self.assertEqual(report.status, "success")
        self.assertEqual(report.to_dict()["schema_version_after"], manifest["from_version"])
        after = sqlite3.connect(str(self.db_path))
        try:
            self.assertEqual(after.execute("PRAGMA user_version").fetchone()[0], 0)
            tables = {row[0] for row in after.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            self.assertNotIn("nodes", tables)
        finally:
            after.close()
        self.assertGreaterEqual(len(list((self.bank_dir / "reports").glob("rollback-*.json"))), 1)
        manifest["sha256"] = "0" * 64
        manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
        with self.assertRaises(StorageError) as ctx:
            self.migrator().rollback(manifest_path)
        self.assertEqual(ctx.exception.code, "E_BACKUP_VERIFICATION_FAILED")

    def test_schema_guards_reject_bypass_writes(self):
        engine = make_engine(self.root, clock=self.clock)
        self.addCleanup(engine.close)
        actor = user_actor()
        ctx = engine.issue_context(operation_id="op:s", actor=actor)
        scene = engine.scenes.bind_workspace("/work/proj", ctx)
        ctx = engine.issue_context(operation_id="op:n1", actor=actor)
        from m1_memory_core.storage import NodeCreate

        node_kwargs = dict(
            title="节点一",
            body="正文一",
            source_kind="user",
            source_refs=[{"kind": "uri", "uri": "u"}],
            evidence=[{"kind": "observation", "note": "e"}],
        )
        n1 = engine.nodes.insert(NodeCreate(**node_kwargs), ctx)
        ctx = engine.issue_context(operation_id="op:n2", actor=actor)
        second_kwargs = dict(node_kwargs)
        second_kwargs["title"] = "节点二"
        second_kwargs["body"] = "正文二"
        n2 = engine.nodes.insert(NodeCreate(**second_kwargs), ctx)
        ctx = engine.issue_context(operation_id="op:e1", actor=actor)
        edge = engine.edges.get_or_create_related(n1.id, n2.id, actor, ctx)
        ctx = engine.issue_context(operation_id="op:e2", actor=actor)
        structural = engine.edges.create_structural(
            n1.id, n2.id, [{"kind": "observation", "note": "s"}], actor, ctx
        )
        raw = sqlite3.connect(str(engine.db_path), isolation_level=None)
        raw.execute("PRAGMA foreign_keys = ON")
        self.addCleanup(raw.close)
        statements = [
            ("DELETE FROM nodes", "physical_delete_forbidden:nodes"),
            (f"UPDATE nodes SET created_at = created_at WHERE id = '{n1.id}'", "immutable_column:nodes"),
            ("DELETE FROM edges", "physical_delete_forbidden:edges"),
            ("UPDATE edges SET type = 'semantic'", "immutable_column:edges"),
            ("UPDATE edges SET status = 'deleted'", "CHECK constraint"),
            ("UPDATE edge_events SET magnitude = 1", "append_only:edge_events"),
            ("DELETE FROM edge_events", "physical_delete_forbidden:edge_events"),
            ("UPDATE edge_snapshot SET u = -1", "CHECK constraint"),
            ("UPDATE nodes SET status = 'superseded'", "CHECK constraint"),
            (f"UPDATE nodes SET type = 'x' WHERE id = '{scene.scene_anchor_id}'", "anchor_type_must_be_null"),
        ]
        for sql, expected in statements:
            with self.subTest(sql=sql):
                with self.assertRaises(sqlite3.DatabaseError) as ctx:
                    raw.execute(sql)
                if expected is not None:
                    self.assertIn(expected, str(ctx.exception))
        with self.assertRaises(sqlite3.DatabaseError) as ctx:
            raw.execute(
                "INSERT INTO edges(id, type, src_id, dst_id, evidence, created_by, created_at, updated_at, status)"
                " VALUES ('edge:bad', 'related', ?, ?, '[]', 'x', ?, ?, 'active')",
                (max(n1.id, n2.id), min(n1.id, n2.id), "2026-12-30T00:00:00.000Z", "2026-12-30T00:00:00.000Z"),
            )
        self.assertIn("CHECK constraint", str(ctx.exception))
        structural_seq = raw.execute(
            "SELECT MAX(seq) FROM edge_events WHERE edge_id = ?", (structural.id,)
        ).fetchone()[0]
        with self.assertRaises(sqlite3.DatabaseError) as ctx:
            raw.execute(
                "INSERT INTO edge_snapshot(edge_id, u, a, p, weight, params_hash, last_event_seq, updated_at)"
                " VALUES (?, 0, 0, 0, 0, ?, ?, ?)",
                (structural.id, "0" * 64, structural_seq, "2026-12-30T00:00:00.000Z"),
            )
        self.assertIn("snapshot_only_for_related_edges", str(ctx.exception))
        raw.close()


if __name__ == "__main__":
    unittest.main()
