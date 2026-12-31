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
    compose_params_hash,
    load_migrations,
)
from m1_memory_core.storage.migrations import split_sql_statements
from tests.m1_memory_core.storage_test_support import (
    MutableClock,
    default_limits,
    default_params,
    make_engine,
    user_actor,
)

ROOT = Path(__file__).resolve().parents[2]
T0 = "2026-12-30T00:00:00.000Z"
FROZEN_CHECKSUMS = {
    1: "c8bab8aa4857938912f42ba631ef09b60e20780331e018af6ce4863cb89119e8",
    2: "7bd7f46fb878de55e19ad413e6760cfe24f68e8eef2b03a6443e2ffa4331a686",
}
EDGE_RETAINED_COLUMNS = (
    "id",
    "type",
    "src_id",
    "dst_id",
    "evidence",
    "created_by",
    "created_at",
    "updated_at",
)
NODE_LEGACY_COLUMNS = (
    "id",
    "scene_id",
    "title",
    "body",
    "source_kind",
    "source_refs",
    "evidence",
    "reference_text",
    "reference_pointers",
    "original_index_refs",
    "type",
    "status",
    "created_at",
    "updated_at",
    "revision",
)


def digest_rows(rows):
    payload = [dict(row) for row in rows]
    data = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(data.encode("utf-8")).hexdigest()


def fetch_digest(conn, table, columns, order_by):
    rows = conn.execute(
        f"SELECT {', '.join(columns)} FROM {table} ORDER BY {order_by}"
    ).fetchall()
    return len(rows), digest_rows(rows)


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

    # ------------------------------------------------------------------ catalog/DDL
    def test_migration_catalog_checksums_and_v5_reference_ddl_consistency(self):
        migrations = load_migrations()
        self.assertEqual([m.version for m in migrations], [1, 2, 3, 4, 5])
        self.assertEqual(
            [m.name for m in migrations],
            [
                "0001_initial_v5",
                "0002_edge_event_archive_segments",
                "0003_edge_lifecycle_and_relations",
                "0004_feedback_ledger",
                "0005_governance_stores",
            ],
        )
        self.assertEqual(
            [m.requires_fk_off for m in migrations], [False, False, True, False, False]
        )
        for migration in migrations:
            raw = migration.sql.encode("utf-8")
            self.assertEqual(migration.checksum, hashlib.sha256(raw).hexdigest())
        for version, expected in FROZEN_CHECKSUMS.items():
            migration = migrations[version - 1]
            self.assertEqual(migration.checksum, expected)
        archive_doc = (ROOT / "spec" / "archive-governance.segments.sql").read_bytes()
        self.assertEqual(migrations[1].checksum, hashlib.sha256(archive_doc).hexdigest())
        self.assertEqual(migrations[1].sql.encode("utf-8"), archive_doc)
        statements = split_sql_statements(migrations[0].sql)
        self.assertGreater(len(statements), 20)
        self.assertTrue(any("CREATE TRIGGER trg_nodes_no_delete" in item for item in statements))
        self.assertTrue(any(item.rstrip().endswith("END;") for item in statements))
        # spec/memory-storage.ddl.sql is the consolidated target schema v5: it must
        # create exactly the same tables/views/triggers/indexes and columns as the
        # migration chain produces.
        report = self.migrator().migrate()
        self.assertEqual(report.status, "success")
        migrated = sqlite3.connect(str(self.db_path))
        reference = sqlite3.connect(":memory:")
        try:
            ddl = (ROOT / "spec" / "memory-storage.ddl.sql").read_text(encoding="utf-8")
            for statement in split_sql_statements(ddl):
                reference.execute(statement)
            migrated_objects = {
                (row[0], row[1], row[2])
                for row in migrated.execute(
                    "SELECT type, name, tbl_name FROM sqlite_master WHERE name NOT LIKE 'sqlite_%'"
                )
            }
            reference_objects = {
                (row[0], row[1], row[2])
                for row in reference.execute(
                    "SELECT type, name, tbl_name FROM sqlite_master WHERE name NOT LIKE 'sqlite_%'"
                )
            }
            self.assertEqual(migrated_objects, reference_objects)
            tables = sorted(
                row[0]
                for row in migrated.execute(
                    "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
                )
            )
            for table in tables:
                migrated_columns = [
                    (row[1], row[2], row[3], row[4], row[5])
                    for row in migrated.execute(f"PRAGMA table_info({table})")
                ]
                reference_columns = [
                    (row[1], row[2], row[3], row[4], row[5])
                    for row in reference.execute(f"PRAGMA table_info({table})")
                ]
                self.assertEqual(migrated_columns, reference_columns, table)
            self.assertNotIn(
                "status",
                [row[1] for row in migrated.execute("PRAGMA table_info(edges)")],
            )
        finally:
            migrated.close()
            reference.close()

    def test_frozen_sql_contracts_use_lf_line_endings(self):
        # Migration checksums are SHA-256 over exact LF bytes (FROZEN_CHECKSUMS).
        # Root .gitattributes keeps these SQL contracts LF even on Windows
        # checkouts where core.autocrlf=true; CRLF here means that contract broke.
        paths = [
            *sorted((ROOT / "m1_memory_core" / "storage" / "migrations").glob("*.sql")),
            ROOT / "spec" / "archive-governance.segments.sql",
            ROOT / "spec" / "memory-storage.ddl.sql",
        ]
        self.assertEqual(len(paths), 7)
        for path in paths:
            raw = path.read_bytes()
            self.assertEqual(
                raw.count(b"\r"),
                0,
                f"{path.relative_to(ROOT).as_posix()} must use LF line endings; check .gitattributes",
            )

    def test_fresh_bank_runs_0001_to_0005_with_backup_report_and_idempotent_reopen(self):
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
        self.assertEqual(
            data["mapping"]["applied_versions"],
            [
                "0001_initial_v5",
                "0002_edge_event_archive_segments",
                "0003_edge_lifecycle_and_relations",
                "0004_feedback_ledger",
                "0005_governance_stores",
            ],
        )
        backup_path = self.bank_dir / data["backup"]["path"]
        manifest_path = self.bank_dir / data["backup"]["manifest_path"]
        self.assertTrue(backup_path.is_file())
        self.assertTrue(manifest_path.is_file())
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        self.assertEqual(manifest["sha256"], hashlib.sha256(backup_path.read_bytes()).hexdigest())
        self.assertEqual(manifest["bytes"], backup_path.stat().st_size)
        self.assertEqual(manifest["from_version"], 0)
        self.assertEqual(manifest["to_version"], 5)
        backup_conn = sqlite3.connect(str(backup_path))
        self.assertEqual(backup_conn.execute("PRAGMA integrity_check").fetchone()[0], "ok")
        self.assertEqual(backup_conn.execute("PRAGMA user_version").fetchone()[0], 0)
        backup_conn.close()
        self.assertEqual(len(list((self.bank_dir / "reports").glob("migration-*.json"))), 1)
        conn = sqlite3.connect(str(self.db_path))
        self.assertEqual(conn.execute("PRAGMA user_version").fetchone()[0], 5)
        self.assertEqual(conn.execute("PRAGMA journal_mode").fetchone()[0], "wal")
        self.assertEqual(conn.execute("PRAGMA foreign_key_check").fetchall(), [])
        rows = conn.execute("SELECT version, name, checksum FROM schema_migrations ORDER BY version").fetchall()
        self.assertEqual([row[0] for row in rows], [1, 2, 3, 4, 5])
        for index, row in enumerate(rows):
            self.assertEqual(row[2], load_migrations()[index].checksum)
        tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        self.assertTrue(
            {
                "schema_migrations",
                "nodes",
                "scenes",
                "edges",
                "edge_events",
                "edge_snapshot",
                "edge_event_segments",
                "node_relation_ops",
                "edge_revocations",
                "feedback_events",
                "edge_exposure_state",
                "candidate_nodes",
                "candidate_events",
                "term_keys",
                "anchor_bindings",
                "consolidation_jobs",
            }
            <= tables
        )
        self.assertNotIn("_v2_edge_status", tables)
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
        self.assertEqual(reconcile["user_version"], 5)
        self.assertEqual(len(reconcile["schema_migrations"]), 5)

    def test_v1_upgrade_to_latest_keeps_committed_wal_rows(self):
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
        self.assertEqual(data["target"]["schema_version"], 5)
        self.assertEqual(data["counts_before"]["nodes"], 2)
        self.assertEqual(data["counts_after"]["nodes"], 2)
        self.assertEqual(data["counts_after"]["edge_event_segments"], 0)
        self.assertEqual(data["counts_after"]["node_relation_ops"], 0)
        self.assertTrue(all(sample["match"] for sample in data["samples"]))
        backup_conn = sqlite3.connect(str(self.bank_dir / data["backup"]["path"]))
        self.assertEqual(backup_conn.execute("PRAGMA user_version").fetchone()[0], 1)
        self.assertEqual(backup_conn.execute("SELECT COUNT(*) FROM nodes WHERE id = 'node:wal'").fetchone()[0], 1)
        tables = {row[0] for row in backup_conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        self.assertNotIn("edge_event_segments", tables)
        backup_conn.close()
        writer.close()
        current = sqlite3.connect(str(self.db_path))
        self.assertEqual(current.execute("PRAGMA user_version").fetchone()[0], 5)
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
        conn.execute("PRAGMA user_version = 5")
        conn.execute("UPDATE schema_migrations SET checksum = ? WHERE version = 1", ("0" * 64,))
        conn.commit()
        conn.close()
        with self.assertRaises(StorageError) as ctx:
            self.migrator().migrate()
        self.assertEqual(ctx.exception.code, "E_SCHEMA_CHECKSUM_MISMATCH")
        with self.assertRaises(StorageError) as ctx:
            self.migrator().migrate(None, 6)
        self.assertEqual(ctx.exception.code, "E_SCHEMA_TARGET_INVALID")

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

    # ------------------------------------------------------------------ v2 fixture -> v5
    def _build_v2_fixture(self):
        first = self.migrator().migrate(None, 2)
        self.assertEqual(first.status, "success")
        conn = sqlite3.connect(str(self.db_path), isolation_level=None)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
        conn.execute("BEGIN IMMEDIATE")
        anchor = "anchor:v1:scene:" + "a" * 32
        node_sql = (
            "INSERT INTO nodes(id, scene_id, title, body, source_kind, source_refs, evidence,"
            " created_at, updated_at) VALUES (?, ?, ?, ?, 'user', ?, ?, ?, ?)"
        )
        src = json.dumps([{"kind": "uri", "uri": "u"}], ensure_ascii=False)
        evd = json.dumps([{"kind": "observation", "note": "e"}], ensure_ascii=False)
        conn.execute(
            "INSERT INTO nodes(id, title, body, source_kind, source_refs, evidence, created_at, updated_at)"
            " VALUES (?, '场景锚点', '{}', 'system', ?, ?, ?, ?)",
            (
                anchor,
                json.dumps([{"kind": "uri", "uri": "workspace:/work/v2"}]),
                json.dumps([{"kind": "observation", "note": "anchor"}]),
                T0,
                T0,
            ),
        )
        conn.execute(
            "INSERT INTO scenes(scene_id, workspace_path, scene_anchor_id, created_at, updated_at)"
            " VALUES ('scene:1', '/work/v2', ?, ?, ?)",
            (anchor, T0, T0),
        )
        for node_id, title in (("node:A", "节点A"), ("node:B", "节点B"), ("node:C", "节点C"), ("node:D", "节点D")):
            conn.execute(node_sql, (node_id, "scene:1", title, "正文" + title, src, evd, T0, T0))
        edge_evidence = json.dumps([{"kind": "observation", "note": "edge"}], ensure_ascii=False)
        archive_evidence = json.dumps([{"kind": "observation", "note": "v2 archive"}], ensure_ascii=False)

        def add_edge(edge_id, edge_type, src_id, dst_id, status="active", evidence=edge_evidence):
            conn.execute(
                "INSERT INTO edges(id, type, src_id, dst_id, evidence, created_by, created_at, updated_at, status)"
                " VALUES (?, ?, ?, ?, ?, 'user:x', ?, ?, ?)",
                (edge_id, edge_type, src_id, dst_id, evidence, T0, T0, status),
            )
            cur = conn.execute(
                "INSERT INTO edge_events(event_id, edge_id, kind, actor_kind, direction, magnitude, evidence, time, operation_id)"
                " VALUES (?, ?, 'edge_created', NULL, 'none', 0, ?, ?, 'op:seed')",
                (f"event:created:{edge_id}", edge_id, evidence, T0),
            )
            return int(cur.lastrowid)

        def add_delta(edge_id, channel, magnitude):
            cur = conn.execute(
                "INSERT INTO edge_events(event_id, edge_id, kind, actor_kind, direction, magnitude, evidence, time, operation_id)"
                " VALUES (?, ?, 'related_delta', ?, '+', ?, '[]', ?, 'op:seed')",
                (f"event:delta:{edge_id}:{channel}", edge_id, channel, magnitude, T0),
            )
            return int(cur.lastrowid)

        def add_archive(edge_id, kind="edge_archive"):
            cur = conn.execute(
                "INSERT INTO edge_events(event_id, edge_id, kind, actor_kind, direction, magnitude, evidence, time, operation_id)"
                " VALUES (?, ?, ?, NULL, 'none', 0, ?, ?, 'op:seed')",
                (f"event:{kind}:{edge_id}", edge_id, kind, archive_evidence, T0),
            )
            return int(cur.lastrowid)

        params_hash = compose_params_hash(default_params())
        weight_ab = 0.576
        # related active with U/A/P channels
        add_edge("edge:rel:ab", "related", "node:A", "node:B")
        add_delta("edge:rel:ab", "U", 0.5)
        add_delta("edge:rel:ab", "A", 0.2)
        last = add_delta("edge:rel:ab", "P", 0.1)
        conn.execute(
            "INSERT INTO edge_snapshot(edge_id, u, a, p, weight, params_hash, last_event_seq, updated_at)"
            " VALUES ('edge:rel:ab', 0.5, 0.2, 0.1, ?, ?, ?, ?)",
            (weight_ab, params_hash, last, T0),
        )
        # related archived in v2 (has archive event + zero snapshot)
        add_edge("edge:rel:ac", "related", "node:A", "node:C")
        add_delta("edge:rel:ac", "U", 0.4)
        last_ac = add_archive("edge:rel:ac")
        conn.execute("UPDATE edges SET status = 'archived' WHERE id = 'edge:rel:ac'")
        conn.execute(
            "INSERT INTO edge_snapshot(edge_id, u, a, p, weight, params_hash, last_event_seq, updated_at)"
            " VALUES ('edge:rel:ac', 0, 0, 0, 0, ?, ?, ?)",
            (params_hash, last_ac, T0),
        )
        # structural active / archived
        add_edge("edge:struct:ad", "structural", "node:A", "node:D")
        add_edge("edge:struct:bd", "structural", "node:B", "node:D")
        add_archive("edge:struct:bd")
        conn.execute("UPDATE edges SET status = 'archived' WHERE id = 'edge:struct:bd'")
        # supersede active
        add_edge("edge:sup:bc", "supersede", "node:B", "node:C")
        conn.execute("COMMIT")
        conn.close()
        return anchor

    def _open_ro(self):
        conn = sqlite3.connect(f"file:{self.db_path.resolve().as_posix()}?mode=ro", uri=True)
        conn.row_factory = sqlite3.Row
        return conn

    def _v2_digests(self, conn):
        return {
            "edges": fetch_digest(conn, "edges", EDGE_RETAINED_COLUMNS, "id"),
            "nodes": fetch_digest(conn, "nodes", NODE_LEGACY_COLUMNS, "id"),
            "edge_events": fetch_digest(
                conn,
                "edge_events",
                (
                    "seq",
                    "event_id",
                    "edge_id",
                    "kind",
                    "actor_kind",
                    "direction",
                    "magnitude",
                    "evidence",
                    "time",
                    "operation_id",
                ),
                "seq",
            ),
            "edge_snapshot": fetch_digest(
                conn,
                "edge_snapshot",
                ("edge_id", "u", "a", "p", "weight", "params_hash", "last_event_seq", "updated_at"),
                "edge_id",
            ),
        }

    def test_v2_fixture_to_v5_preserves_rows_projection_and_normalizes_status(self):
        self._build_v2_fixture()
        before_conn = self._open_ro()
        before = self._v2_digests(before_conn)
        before_conn.close()
        self.assertEqual(before["edges"][0], 5)
        self.assertEqual(before["nodes"][0], 5)
        self.assertEqual(before["edge_snapshot"][0], 2)

        report = self.migrator().migrate()
        self.assertEqual(report.status, "success")
        data = report.to_dict()
        self.assertEqual(data["source"]["schema_version"], 2)
        self.assertEqual(data["target"]["schema_version"], 5)
        self.assertEqual(
            data["mapping"]["applied_versions"],
            [
                "0003_edge_lifecycle_and_relations",
                "0004_feedback_ledger",
                "0005_governance_stores",
            ],
        )
        self.assertEqual(data["warnings"], [])
        self.assertEqual(data["counts_before"]["edges"], data["counts_after"]["edges"])
        self.assertEqual(data["counts_before"]["nodes"], data["counts_after"]["nodes"])
        after_conn = self._open_ro()
        try:
            after = self._v2_digests(after_conn)
            # normal fixture rows are untouched (retained-column projection for edges,
            # legacy columns for nodes, full rows for edge_events/edge_snapshot).
            self.assertEqual(before, after)
            self.assertEqual(after_conn.execute("PRAGMA user_version").fetchone()[0], 5)
            self.assertEqual(after_conn.execute("PRAGMA foreign_key_check").fetchall(), [])
            columns = [row[1] for row in after_conn.execute("PRAGMA table_info(edges)")]
            self.assertNotIn("status", columns)
            self.assertEqual(
                columns,
                ["id", "type", "src_id", "dst_id", "evidence", "created_by", "created_at", "updated_at"],
            )
            node_columns = [row[1] for row in after_conn.execute("PRAGMA table_info(nodes)")]
            self.assertEqual(node_columns[-2:], ["valid_from", "valid_until"])
            rows = after_conn.execute(
                "SELECT valid_from, valid_until FROM nodes"
            ).fetchall()
            self.assertTrue(all(row[0] is None and row[1] is None for row in rows))
            views = {row[0] for row in after_conn.execute("SELECT name FROM sqlite_master WHERE type='view'")}
            self.assertIn("edge_effective_state", views)
            states = dict(
                after_conn.execute("SELECT edge_id, state FROM edge_effective_state").fetchall()
            )
            self.assertEqual(states["edge:rel:ab"], "active")
            self.assertEqual(states["edge:rel:ac"], "archived")
            self.assertEqual(states["edge:struct:ad"], "active")
            self.assertEqual(states["edge:struct:bd"], "archived")
            self.assertEqual(states["edge:sup:bc"], "active")
            for table in (
                "node_relation_ops",
                "edge_revocations",
                "feedback_events",
                "edge_exposure_state",
                "candidate_nodes",
                "candidate_events",
                "term_keys",
                "anchor_bindings",
                "consolidation_jobs",
            ):
                self.assertEqual(
                    after_conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0], 0, table
                )
            rows = after_conn.execute(
                "SELECT version FROM schema_migrations ORDER BY version"
            ).fetchall()
            self.assertEqual([row[0] for row in rows], [1, 2, 3, 4, 5])
        finally:
            after_conn.close()
        reconcile = self.migrator().reconcile()
        self.assertTrue(reconcile["ok"], reconcile["violations"])
        # idempotent re-run: no new backup/report, no schema rewrite
        backups = len(list((self.bank_dir / "backups").iterdir()))
        reports = len(list((self.bank_dir / "reports").iterdir()))
        again = self.migrator().migrate()
        self.assertEqual(again.status, "success")
        self.assertEqual(again.to_dict()["mapping"]["applied_versions"], [])
        self.assertEqual(len(list((self.bank_dir / "backups").iterdir())), backups)
        self.assertEqual(len(list((self.bank_dir / "reports").iterdir())), reports)

    def test_v2_anomalies_get_normalization_events_warning_and_reconcile(self):
        first = self.migrator().migrate(None, 2)
        self.assertEqual(first.status, "success")
        conn = sqlite3.connect(str(self.db_path), isolation_level=None)
        conn.execute("PRAGMA foreign_keys = ON")
        conn.execute("BEGIN IMMEDIATE")
        t0 = T0
        anchor = "anchor:v1:scene:" + "b" * 32
        conn.execute(
            "INSERT INTO nodes(id, title, body, source_kind, source_refs, evidence, created_at, updated_at)"
            " VALUES (?, '场景锚点', '{}', 'system', ?, ?, ?, ?)",
            (anchor, json.dumps([{"kind": "uri", "uri": "workspace:/w"}]), json.dumps([{"kind": "observation", "note": "a"}]), t0, t0),
        )
        conn.execute(
            "INSERT INTO scenes(scene_id, workspace_path, scene_anchor_id, created_at, updated_at)"
            " VALUES ('scene:1', '/w', ?, ?, ?)",
            (anchor, t0, t0),
        )
        for node_id in ("node:A", "node:B", "node:C"):
            conn.execute(
                "INSERT INTO nodes(id, scene_id, title, body, source_kind, source_refs, evidence, created_at, updated_at)"
                " VALUES (?, 'scene:1', ?, '正文', 'user', ?, ?, ?, ?)",
                (node_id, "标题" + node_id, json.dumps([{"kind": "uri", "uri": "u"}]), json.dumps([{"kind": "observation", "note": "e"}]), t0, t0),
            )
        evidence = json.dumps([{"kind": "observation", "note": "edge"}])

        def add_edge(edge_id, dst_id, status, with_archive_event):
            conn.execute(
                "INSERT INTO edges(id, type, src_id, dst_id, evidence, created_by, created_at, updated_at, status)"
                " VALUES (?, 'related', 'node:A', ?, ?, 'user:x', ?, ?, 'active')",
                (edge_id, dst_id, evidence, t0, t0),
            )
            cur = conn.execute(
                "INSERT INTO edge_events(event_id, edge_id, kind, actor_kind, direction, magnitude, evidence, time, operation_id)"
                " VALUES (?, ?, 'edge_created', NULL, 'none', 0, ?, ?, 'op:seed')",
                ("ev:c:" + edge_id, edge_id, evidence, t0),
            )
            conn.execute(
                "INSERT INTO edge_events(event_id, edge_id, kind, actor_kind, direction, magnitude, evidence, time, operation_id)"
                " VALUES (?, ?, 'related_delta', 'U', '+', 0.5, '[]', ?, 'op:seed')",
                ("ev:d:" + edge_id, edge_id, t0),
            )
            if with_archive_event:
                conn.execute(
                    "INSERT INTO edge_events(event_id, edge_id, kind, actor_kind, direction, magnitude, evidence, time, operation_id)"
                    " VALUES (?, ?, 'edge_archive', NULL, 'none', 0, ?, ?, 'op:seed')",
                    ("ev:a:" + edge_id, edge_id, evidence, t0),
                )
            if status == "archived":
                conn.execute("UPDATE edges SET status = 'archived' WHERE id = ?", (edge_id,))
            last = conn.execute(
                "SELECT MAX(seq) FROM edge_events WHERE edge_id = ?", (edge_id,)
            ).fetchone()[0]
            conn.execute(
                "INSERT INTO edge_snapshot(edge_id, u, a, p, weight, params_hash, last_event_seq, updated_at)"
                " VALUES (?, 0, 0, 0, 0, ?, ?, ?)",
                (edge_id, compose_params_hash(default_params()), last, t0),
            )

        # anomaly 1: old status active, but latest lifecycle event is edge_archive.
        add_edge("edge:anom:active", "node:B", "active", with_archive_event=True)
        # anomaly 2: old status archived, but no archive event exists.
        add_edge("edge:anom:archived", "node:C", "archived", with_archive_event=False)
        conn.execute("COMMIT")
        conn.close()
        report = self.migrator().migrate()
        self.assertEqual(report.status, "success")
        data = report.to_dict()
        warnings = [item for item in data["warnings"] if item.get("code") == "edge_snapshot_reconcile_required"]
        self.assertEqual(len(warnings), 1)
        self.assertEqual(warnings[0]["edge_ids"], ["edge:anom:active"])
        conn = sqlite3.connect(str(self.db_path))
        conn.row_factory = sqlite3.Row
        events = conn.execute(
            "SELECT event_id, kind, operation_id FROM edge_events WHERE edge_id IN"
            " ('edge:anom:active', 'edge:anom:archived') AND operation_id = 'migration:0003'"
            " ORDER BY seq"
        ).fetchall()
        states = dict(conn.execute("SELECT edge_id, state FROM edge_effective_state"))
        normalized_rows = [(row["kind"], row["event_id"]) for row in events]
        conn.close()
        self.assertEqual(
            normalized_rows,
            [
                ("edge_archive", "migration:0003:archive:edge:anom:archived"),
                ("edge_restore", "migration:0003:restore:edge:anom:active"),
            ],
        )
        self.assertEqual(
            states,
            {"edge:anom:active": "active", "edge:anom:archived": "archived"},
        )
        # The contradictory related edge snapshot requires replay reconciliation.
        engine = make_engine(self.root, clock=self.clock)
        self.addCleanup(engine.close)
        verified = engine.ledger.verify_snapshots(engine.edge_params, 1e-9)
        self.assertEqual(verified.verdict, "fail")
        self.assertEqual(verified.mismatched_edges, ("edge:anom:active",))
        rebuilt = engine.ledger.rebuild_snapshots(
            "full",
            engine.edge_params,
            10,
            engine.issue_context(operation_id="op:reconcile", actor=user_actor()),
        )
        # full rebuild rewrites stale cache; its before/after diff reports the row it reconciled.
        self.assertEqual(rebuilt.verdict, "fail")
        self.assertEqual(rebuilt.mismatched_edges, ("edge:anom:active",))
        self.assertEqual(engine.ledger.verify_snapshots(engine.edge_params, 1e-9).verdict, "pass")

    def test_failed_0003_restores_v2_backup_byte_for_byte(self):
        self._build_v2_fixture()
        before_conn = self._open_ro()
        before = self._v2_digests(before_conn)
        before_conn.close()
        original = load_migrations()[2]
        broken = Migration(
            version=3,
            name=original.name,
            filename="broken-0003.sql",
            sql="CREATE TABLE broken_v3 (;\nDROP TABLE _v2_edge_status;",
            checksum=original.checksum,
            requires_fk_off=True,
        )

        class Failing0003(SchemaMigrator):
            def __init__(self, *args, **kwargs):
                super().__init__(*args, **kwargs)
                self._migrations = (
                    load_migrations()[0],
                    load_migrations()[1],
                    broken,
                    load_migrations()[3],
                    load_migrations()[4],
                )

        report = Failing0003(
            self.db_path, self.bank_dir, busy_timeout_ms=5000, clock=self.clock
        ).migrate()
        self.assertEqual(report.status, "rolled_back")
        data = report.to_dict()
        self.assertEqual(data["counts_after"]["edges"], 5)
        self.assertEqual(data["counts_after"]["nodes"], 5)
        self.assertEqual(data["counts_after"]["schema_migrations"], 2)
        after_conn = self._open_ro()
        try:
            self.assertEqual(after_conn.execute("PRAGMA user_version").fetchone()[0], 2)
            tables = {row[0] for row in after_conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            self.assertNotIn("node_relation_ops", tables)
            self.assertNotIn("_v2_edge_status", tables)
            self.assertIn("status", [row[1] for row in after_conn.execute("PRAGMA table_info(edges)")])
            self.assertEqual(self._v2_digests(after_conn), before)
        finally:
            after_conn.close()
        self.assertTrue(any(item["code"] == "migration_failed" for item in data["warnings"]))

    def test_rollback_manifest_drill_restores_v2_and_documents_data_loss_boundary(self):
        self._build_v2_fixture()
        before_conn = self._open_ro()
        before = self._v2_digests(before_conn)
        before_conn.close()
        report = self.migrator().migrate()
        self.assertEqual(report.status, "success")
        data = report.to_dict()
        manifest_path = self.bank_dir / data["backup"]["manifest_path"]
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        self.assertEqual(manifest["from_version"], 2)
        self.assertEqual(manifest["to_version"], 5)
        conn = sqlite3.connect(str(self.db_path))
        conn.execute(
            "INSERT INTO nodes(id, title, body, source_kind, source_refs, evidence, created_at, updated_at)"
            " VALUES ('node:after-migrate', '迁移后新写入', '正文', 'user', ?, ?, ?, ?)",
            (json.dumps([{"kind": "uri", "uri": "u"}]), json.dumps([{"kind": "observation", "note": "e"}]), T0, T0),
        )
        conn.commit()
        conn.close()
        rollback = self.migrator().rollback(manifest_path)
        self.assertEqual(rollback.status, "success")
        self.assertEqual(rollback.to_dict()["schema_version_after"], 2)
        after_conn = self._open_ro()
        try:
            self.assertEqual(after_conn.execute("PRAGMA user_version").fetchone()[0], 2)
            self.assertEqual(
                after_conn.execute("SELECT COUNT(*) FROM nodes WHERE id = 'node:after-migrate'").fetchone()[0],
                0,
            )
            self.assertEqual(self._v2_digests(after_conn), before)
        finally:
            after_conn.close()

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
        ctx = engine.issue_context(operation_id="op:e3", actor=actor)
        supersede = engine.edges.create_supersede(
            n1.id, n2.id, [{"kind": "observation", "note": "sup"}], actor, ctx
        )
        raw = sqlite3.connect(str(engine.db_path), isolation_level=None)
        raw.execute("PRAGMA foreign_keys = ON")
        self.addCleanup(raw.close)
        raw.execute(
            "INSERT INTO node_relation_ops(op_id, action, actor_id, created_at, operation_id,"
            " source_node_ids, target_node_ids, basis, before_snapshot, after_snapshot, evidence)"
            " VALUES ('op:rawrollback', 'rollback', 'user:x', ?, 'op:rawrollback', '[]', '[]', NULL,"
            " '{}', '{}', '[{\"kind\":\"event\",\"event_id\":\"e\"}]')",
            (T0,),
        )
        raw.execute(
            "INSERT INTO edge_revocations(edge_id, created_by_op_id, rollback_op_id, actor_id, evidence, created_at)"
            " VALUES (?, 'op:x', 'op:rawrollback', 'user:x', '[{\"kind\":\"event\",\"event_id\":\"e\"}]', ?)",
            (supersede.id, T0),
        )
        columns = [row[1] for row in raw.execute("PRAGMA table_info(edges)")]
        self.assertNotIn("status", columns)
        statements = [
            ("DELETE FROM nodes", "physical_delete_forbidden:nodes"),
            (f"UPDATE nodes SET created_at = created_at WHERE id = '{n1.id}'", "immutable_column:nodes"),
            ("DELETE FROM edges", "physical_delete_forbidden:edges"),
            ("UPDATE edges SET type = 'semantic'", "immutable_column:edges"),
            ("UPDATE edge_events SET magnitude = 1", "append_only:edge_events"),
            ("DELETE FROM edge_events", "physical_delete_forbidden:edge_events"),
            ("UPDATE edge_snapshot SET u = -1", "CHECK constraint"),
            ("UPDATE nodes SET status = 'superseded'", "CHECK constraint"),
            (f"UPDATE nodes SET type = 'x' WHERE id = '{scene.scene_anchor_id}'", "anchor_type_must_be_null"),
            ("DELETE FROM node_relation_ops", "append_only:node_relation_ops"),
            ("UPDATE node_relation_ops SET basis = 'x'", "append_only:node_relation_ops"),
            ("DELETE FROM edge_revocations", "append_only:edge_revocations"),
            ("UPDATE edge_revocations SET actor_id = 'user:y'", "append_only:edge_revocations"),
        ]
        for sql, expected in statements:
            with self.subTest(sql=sql):
                with self.assertRaises(sqlite3.DatabaseError) as ctx:
                    raw.execute(sql)
                if expected is not None:
                    self.assertIn(expected, str(ctx.exception))
        with self.assertRaises(sqlite3.DatabaseError) as ctx:
            raw.execute(
                "INSERT INTO edge_revocations(edge_id, created_by_op_id, rollback_op_id, actor_id, evidence, created_at)"
                " VALUES (?, 'op:x', 'op:rawrollback', 'user:x', '[{\"kind\":\"event\",\"event_id\":\"e\"}]', ?)",
                (edge.id, T0),
            )
        self.assertIn("revoke_only_for_supersede", str(ctx.exception))
        with self.assertRaises(sqlite3.DatabaseError) as ctx:
            raw.execute(
                "INSERT INTO edges(id, type, src_id, dst_id, evidence, created_by, created_at, updated_at)"
                " VALUES ('edge:bad', 'related', ?, ?, '[]', 'x', ?, ?)",
                (max(n1.id, n2.id), min(n1.id, n2.id), T0, T0),
            )
        self.assertIn("CHECK constraint", str(ctx.exception))
        structural_seq = raw.execute(
            "SELECT MAX(seq) FROM edge_events WHERE edge_id = ?", (structural.id,)
        ).fetchone()[0]
        with self.assertRaises(sqlite3.DatabaseError) as ctx:
            raw.execute(
                "INSERT INTO edge_snapshot(edge_id, u, a, p, weight, params_hash, last_event_seq, updated_at)"
                " VALUES (?, 0, 0, 0, 0, ?, ?, ?)",
                (structural.id, "0" * 64, structural_seq, T0),
            )
        self.assertIn("snapshot_only_for_related_edges", str(ctx.exception))
        raw.close()


if __name__ == "__main__":
    unittest.main()
