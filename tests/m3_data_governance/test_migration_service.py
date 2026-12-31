import tempfile
import unittest
from pathlib import Path

from m3_data_governance.migration import DatabaseMigrationService, MigrationPlanner, RowBatch


class DatabaseMigrationServiceTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="knowu-m3-migrate-")
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.bank_dir = self.root / "banks" / "b1"
        self.db_path = self.bank_dir / "main.knowu.db"

    def test_constructor_validates_busy_timeout(self):
        for bad in (0, -1, True, "5000", 1.5):
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    DatabaseMigrationService(busy_timeout_ms=bad)

    def test_migrate_reconcile_rollback_through_m3_entry(self):
        service = DatabaseMigrationService(busy_timeout_ms=5000)
        report = service.migrate_bank(self.db_path, self.bank_dir)
        self.assertEqual(report.status, "success")
        self.assertEqual(report.to_dict()["target"]["schema_version"], 5)
        reconciled = service.reconcile_bank(self.db_path, self.bank_dir)
        self.assertTrue(reconciled["ok"], reconciled["violations"])
        self.assertEqual(reconciled["user_version"], 5)
        self.assertIn("nodes", reconciled["tables"])
        self.assertIn("edge_event_segments", reconciled["tables"])
        self.assertEqual(len(reconciled["tables"]), 16)
        self.assertEqual(len(reconciled["schema_migrations"]), 5)
        for trigger in (
            "trg_nodes_no_delete",
            "trg_edges_no_delete",
            "trg_edge_events_no_delete",
            "trg_edge_event_segments_no_delete",
            "trg_edge_event_segments_guard_archive_overlap",
            "trg_edge_revocations_guard",
            "trg_node_relation_ops_guard_history_backfill",
            "trg_feedback_events_no_delete",
            "trg_candidate_nodes_no_delete",
        ):
            self.assertIn(trigger, reconciled["triggers"])
        # Incremental target: v1 is a valid intermediate, but reconciliation flags it against the latest schema.
        other_root = self.root / "v1"
        other_bank = other_root / "banks" / "b1"
        other_db = other_bank / "main.knowu.db"
        v1_report = service.migrate_bank(other_db, other_bank, target_version=1)
        self.assertEqual(v1_report.status, "success")
        self.assertFalse(service.reconcile_bank(other_db, other_bank)["ok"])
        v5_report = service.migrate_bank(other_db, other_bank)
        self.assertEqual(v5_report.status, "success")
        self.assertEqual(
            v5_report.to_dict()["mapping"]["applied_versions"],
            [
                "0002_edge_event_archive_segments",
                "0003_edge_lifecycle_and_relations",
                "0004_feedback_ledger",
                "0005_governance_stores",
            ],
        )
        self.assertTrue(service.reconcile_bank(other_db, other_bank)["ok"])
        # Rollback returns to the verified pre-migration backup.
        manifest_path = sorted((other_bank / "backups").glob("*.manifest.json"))[-1]
        rollback = service.rollback_bank(other_db, other_bank, manifest_path)
        self.assertEqual(rollback.status, "success")
        self.assertEqual(rollback.to_dict()["schema_version_after"], 1)
        self.assertTrue(service.reconcile_bank(other_db, other_bank)["violations"])
        # Existing planner contract remains intact.
        self.assertEqual(MigrationPlanner(3).plan(7)[-1], RowBatch(2, 7, 7))


if __name__ == "__main__":
    unittest.main()
