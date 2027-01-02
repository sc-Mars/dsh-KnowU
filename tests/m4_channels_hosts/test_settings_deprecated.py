"""T-1864 legacy ``anchor.overflow_policy=reject_new`` persistence migration tests.

All files live in an isolated temp directory; no real user configuration or
database is read or written.  The tests cover:
- loading an old file never fails and normalizes to archive_lru in memory only;
- ``migrate_legacy_anchor_overflow()``: validate -> backup -> atomic replace ->
  audit(action="migrate:legacy", reason="reject_new_disabled") -> reload;
- only ``anchor.overflow_policy`` changes; other overrides (incl. the retired
  capture.log_layer) keep their values; files without the old value stay
  byte-identical with no backup and no audit;
- a failed write keeps the in-memory normalization and is retried on the next
  call/startup with backup + failure audit evidence;
- a second call / second startup never migrates or audits again;
- new writes of reject_new are rejected with SETTINGS_INVALID_VALUE.
"""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from m2_memory_policy.parameters import ParameterError, ParameterStore
from m4_channels_hosts.engine import SettingsService
from m4_channels_hosts.engine.settings_channel import migrate_legacy_anchor_overflow
from m4_channels_hosts.mcp import ToolError

POLICY_KEY = "anchor.overflow_policy"
LEGACY_CAPTURE_KEY = "capture.log_layer"


class LegacyAnchorOverflowMigrationTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="knowu-t1864-settings-migration-")
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.params_path = self.root / "parameters.json"
        self.audit_path = self.root / "settings-audit.jsonl"
        self.overrides = {
            POLICY_KEY: "reject_new",
            "inject.max_titles": 12,
            "capture.log_layer": False,
            "search.result.top_k": 17,
        }
        self.params_path.write_text(
            json.dumps({"schema_version": 1, "overrides": self.overrides}, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        self.legacy_bytes = self.params_path.read_bytes()
        self.store = ParameterStore(self.params_path)
        self.service = SettingsService(self.store, audit_path=self.audit_path)

    # ------------------------------------------------------------- helpers
    def _audit_entries(self) -> list[dict]:
        if not self.audit_path.exists():
            return []
        return [
            json.loads(line)
            for line in self.audit_path.read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]

    def _backups(self) -> list[Path]:
        return sorted(
            path
            for path in self.root.iterdir()
            if path.name.startswith(self.params_path.name + ".bak_knowu_")
        )

    def _file_document(self) -> dict:
        return json.loads(self.params_path.read_text(encoding="utf-8"))

    def _temp_files(self) -> list[Path]:
        return sorted(self.root.glob(".knowu.tmp.params.*"))

    def _new_startup(self) -> tuple[ParameterStore, SettingsService]:
        store = ParameterStore(self.params_path)
        return store, SettingsService(store, audit_path=self.audit_path)

    # ------------------------------------------------------------- load path
    def test_legacy_file_loads_in_memory_as_archive_lru_without_rewriting_bytes(self):
        self.assertEqual(self.store.get(POLICY_KEY), "archive_lru")
        codes = [alert.code for alert in self.store.alerts]
        self.assertIn("PARAM_LEGACY_MIGRATED", codes)
        self.assertEqual(self.params_path.read_bytes(), self.legacy_bytes)
        self.assertEqual(self._backups(), [])
        self.assertEqual(self._audit_entries(), [])
        # other explicit overrides survive untouched in memory
        self.assertEqual(self.store.get("inject.max_titles"), 12)
        self.assertFalse(self.store.get(LEGACY_CAPTURE_KEY))
        self.assertEqual(self.store.get("search.result.top_k"), 17)

    # ------------------------------------------------------ successful migration
    def test_startup_migration_backs_up_atomically_rewrites_audits_and_reloads(self):
        result = self.service.migrate_legacy_anchor_overflow()

        self.assertTrue(result["ok"], result)
        self.assertTrue(result["migrated"], result)
        self.assertEqual(result["action"], "migrate:legacy")
        self.assertEqual(result["reason"], "reject_new_disabled")
        self.assertEqual(result["key"], POLICY_KEY)
        self.assertEqual(result["old"], "reject_new")
        self.assertEqual(result["new"], "archive_lru")
        self.assertEqual(result["effective_current"], "archive_lru")

        # backup carries the exact pre-migration bytes
        self.assertEqual(len(result["backups"]), 1)
        backup = Path(result["backups"][0])
        self.assertTrue(backup.is_file())
        self.assertEqual(backup.read_bytes(), self.legacy_bytes)
        self.assertIn(".bak_knowu_", backup.name)
        self.assertEqual(self._backups(), [backup])

        # atomic replace: only the legacy key changed; other overrides intact
        document = self._file_document()
        self.assertEqual(document["schema_version"], 1)
        self.assertEqual(
            document["overrides"],
            {
                POLICY_KEY: "archive_lru",
                "inject.max_titles": 12,
                LEGACY_CAPTURE_KEY: False,
                "search.result.top_k": 17,
            },
        )
        self.assertNotEqual(self.params_path.read_bytes(), self.legacy_bytes)
        self.assertEqual(self._temp_files(), [], "原子写后不应残留临时文件")

        # reload happened: memory matches the rewritten file, legacy alert gone
        self.assertEqual(self.store.get(POLICY_KEY), "archive_lru")
        self.assertNotIn("PARAM_LEGACY_MIGRATED", [alert.code for alert in self.store.alerts])

        entries = self._audit_entries()
        self.assertEqual(len(entries), 1)
        entry = entries[0]
        self.assertEqual(entry["action"], "migrate:legacy")
        self.assertEqual(entry["reason"], "reject_new_disabled")
        self.assertEqual(entry["key"], POLICY_KEY)
        self.assertEqual(entry["old"], "reject_new")
        self.assertEqual(entry["new"], "archive_lru")
        self.assertEqual(entry["result"], "applied")
        self.assertEqual(entry["backups"], [str(backup)])
        self.assertTrue(entry.get("at"))

    def test_second_call_and_second_startup_do_not_rewrite_backup_or_audit_again(self):
        first = self.service.migrate_legacy_anchor_overflow()
        self.assertTrue(first["ok"] and first["migrated"])
        migrated_bytes = self.params_path.read_bytes()
        backups_after_first = self._backups()
        self.assertEqual(len(self._audit_entries()), 1)

        second = self.service.migrate_legacy_anchor_overflow()
        self.assertTrue(second["ok"])
        self.assertFalse(second["migrated"])
        self.assertEqual(second["reason"], "no_legacy_override")
        self.assertEqual(second["backups"], [])
        self.assertEqual(self.params_path.read_bytes(), migrated_bytes)
        self.assertEqual(self._backups(), backups_after_first)
        self.assertEqual(len(self._audit_entries()), 1)

        # Simulated engine restart: fresh ParameterStore + SettingsService on
        # the already-migrated file must not migrate again.
        store2, service2 = self._new_startup()
        third = migrate_legacy_anchor_overflow(service2)
        self.assertTrue(third["ok"])
        self.assertFalse(third["migrated"])
        self.assertEqual(third["reason"], "no_legacy_override")
        self.assertEqual(self.params_path.read_bytes(), migrated_bytes)
        self.assertEqual(self._backups(), backups_after_first)
        self.assertEqual(len(self._audit_entries()), 1)
        self.assertEqual(store2.get(POLICY_KEY), "archive_lru")
        self.assertNotIn("PARAM_LEGACY_MIGRATED", [alert.code for alert in store2.alerts])

    def test_files_without_legacy_value_are_never_rewritten(self):
        for overrides in (
            {POLICY_KEY: "archive_lru", "inject.max_titles": 12, LEGACY_CAPTURE_KEY: False},
            {"inject.max_titles": 12, LEGACY_CAPTURE_KEY: False},
            {},
        ):
            with self.subTest(overrides=overrides):
                self.params_path.write_text(
                    json.dumps({"schema_version": 1, "overrides": overrides}, ensure_ascii=False, indent=2),
                    encoding="utf-8",
                )
                before = self.params_path.read_bytes()
                store = ParameterStore(self.params_path)
                service = SettingsService(store, audit_path=self.audit_path)
                result = migrate_legacy_anchor_overflow(service)
                self.assertTrue(result["ok"])
                self.assertFalse(result["migrated"])
                self.assertEqual(result["reason"], "no_legacy_override")
                self.assertEqual(result["backups"], [])
                self.assertEqual(self.params_path.read_bytes(), before)
                self.assertEqual(self._backups(), [])
                self.assertEqual(self._audit_entries(), [])

    def test_missing_override_file_or_path_is_a_noop(self):
        missing = self.root / "does-not-exist.json"
        store = ParameterStore(missing)
        service = SettingsService(store, audit_path=self.audit_path)
        result = service.migrate_legacy_anchor_overflow()
        self.assertTrue(result["ok"])
        self.assertFalse(result["migrated"])
        self.assertEqual(result["reason"], "no_override_file")
        self.assertFalse(missing.exists(), "迁移不得创建原本不存在的覆盖文件")
        self.assertEqual(self._audit_entries(), [])

        no_path_store = ParameterStore(None)
        no_path_service = SettingsService(no_path_store, audit_path=self.audit_path)
        result = no_path_service.migrate_legacy_anchor_overflow()
        self.assertTrue(result["ok"])
        self.assertFalse(result["migrated"])
        self.assertEqual(result["reason"], "no_override_file_path")
        self.assertEqual(self._audit_entries(), [])

    def test_invalid_override_file_returns_structured_error_without_rewrite(self):
        self.params_path.write_text("{not valid json", encoding="utf-8")
        before = self.params_path.read_bytes()
        result = self.service.migrate_legacy_anchor_overflow()
        self.assertFalse(result["ok"])
        self.assertFalse(result["migrated"])
        self.assertEqual(result["reason"], "override_file_invalid")
        self.assertEqual(result["error"]["code"], "SETTINGS_FILE_INVALID")
        self.assertEqual(self.params_path.read_bytes(), before)
        self.assertEqual(self._backups(), [])
        self.assertEqual(self._audit_entries(), [])

    # -------------------------------------------------------- failure + retry
    def test_write_failure_keeps_memory_normalized_then_next_startup_retries(self):
        with mock.patch(
            "m4_channels_hosts.engine.settings_channel.os.replace",
            side_effect=OSError("injected-replace-failure"),
        ):
            failed = self.service.migrate_legacy_anchor_overflow()

        self.assertFalse(failed["ok"], failed)
        self.assertFalse(failed["migrated"])
        self.assertEqual(failed["reason"], "write_failed")
        self.assertIn("injected-replace-failure", failed["error"]["message"])
        self.assertEqual(failed["error"]["code"], "SETTINGS_MIGRATION_FAILED")
        # memory stays normalized to archive_lru even though the disk write failed
        self.assertEqual(self.store.get(POLICY_KEY), "archive_lru")
        # original file untouched; atomic temp cleaned up; backup kept as evidence
        self.assertEqual(self.params_path.read_bytes(), self.legacy_bytes)
        self.assertEqual(self._temp_files(), [])
        backups = self._backups()
        self.assertEqual(len(backups), 1)
        self.assertEqual(backups[0].read_bytes(), self.legacy_bytes)
        self.assertEqual(failed["backups"], [str(backups[0])])

        entries = self._audit_entries()
        self.assertEqual(len(entries), 1)
        self.assertEqual(entries[0]["action"], "migrate:legacy")
        self.assertEqual(entries[0]["reason"], "reject_new_disabled")
        self.assertEqual(entries[0]["result"], "failed")
        self.assertEqual(entries[0]["error"]["code"], "SETTINGS_MIGRATION_FAILED")
        self.assertEqual(entries[0]["backups"], [str(backups[0])])

        # Next startup (fresh store/service) retries and succeeds.
        store2, service2 = self._new_startup()
        retried = migrate_legacy_anchor_overflow(service2)
        self.assertTrue(retried["ok"], retried)
        self.assertTrue(retried["migrated"], retried)
        self.assertEqual(retried["effective_current"], "archive_lru")
        self.assertEqual(self._file_document()["overrides"][POLICY_KEY], "archive_lru")
        self.assertEqual(self._file_document()["overrides"]["inject.max_titles"], 12)
        self.assertEqual(self._file_document()["overrides"][LEGACY_CAPTURE_KEY], False)
        backups_after_retry = self._backups()
        self.assertEqual(len(backups_after_retry), 2)
        for backup in backups_after_retry:
            self.assertEqual(backup.read_bytes(), self.legacy_bytes)
        entries = self._audit_entries()
        self.assertEqual(len(entries), 2)
        self.assertEqual([entry["result"] for entry in entries], ["failed", "applied"])
        self.assertEqual(entries[1]["backups"], [retried["backups"][0]])
        self.assertEqual(store2.get(POLICY_KEY), "archive_lru")
        self.assertNotIn("PARAM_LEGACY_MIGRATED", [alert.code for alert in store2.alerts])

        # No third rewrite after the retry succeeded.
        again = service2.migrate_legacy_anchor_overflow()
        self.assertTrue(again["ok"])
        self.assertFalse(again["migrated"])
        self.assertEqual(len(self._backups()), 2)
        self.assertEqual(len(self._audit_entries()), 2)

    # --------------------------------------------------- reject new writes
    def test_new_write_of_reject_new_is_rejected_as_invalid_value(self):
        before = self.params_path.read_bytes()
        for value, key in (("reject_new", "reject_new"), ("nope", "nope")):
            with self.assertRaises(ToolError) as ctx:
                self.service.set({"key": POLICY_KEY, "value": value})
            self.assertEqual(ctx.exception.code, "SETTINGS_INVALID_VALUE")
            self.assertEqual(ctx.exception.details["key"], POLICY_KEY)
            self.assertEqual(ctx.exception.details["actual"], key)
        self.assertEqual(self.params_path.read_bytes(), before)
        self.assertEqual(self._backups(), [])
        self.assertEqual(self._audit_entries(), [])

    def test_confirm_and_reset_cannot_write_reject_new(self):
        before = self.params_path.read_bytes()
        self.service._pending["setc_policy_probe"] = {
            "key": POLICY_KEY,
            "value": "reject_new",
            "current": "archive_lru",
            "request_id": None,
        }
        with self.assertRaises(ToolError) as confirm:
            self.service.confirm({"confirm_token": "setc_policy_probe"})
        self.assertEqual(confirm.exception.code, "SETTINGS_INVALID_VALUE")
        self.assertEqual(confirm.exception.details["actual"], "reject_new")
        self.assertEqual(self.params_path.read_bytes(), before)
        self.assertEqual(self._audit_entries(), [])

        # reset to a previously stored value can never reintroduce reject_new
        # (make the file currently hold the accepted explicit value first)
        self.service.set({"key": POLICY_KEY, "value": "archive_lru"})
        self.service._previous[POLICY_KEY] = "reject_new"
        bytes_before_reset = self.params_path.read_bytes()
        audits_before_reset = len(self._audit_entries())
        with self.assertRaises(ToolError) as reset:
            self.service.reset({"key": POLICY_KEY, "to": "previous"})
        self.assertEqual(reset.exception.code, "SETTINGS_INVALID_VALUE")
        self.assertEqual(reset.exception.details["actual"], "reject_new")
        self.assertEqual(self.params_path.read_bytes(), bytes_before_reset)
        self.assertEqual(len(self._audit_entries()), audits_before_reset)

    # ------------------------------------------------------- wrapper entrypoint
    def test_module_entry_point_accepts_service_or_parameters(self):
        direct = migrate_legacy_anchor_overflow(self.service)
        self.assertTrue(direct["ok"] and direct["migrated"])

        # second isolated file via the ParameterStore + audit_path convenience form
        second_path = self.root / "second" / "parameters.json"
        second_path.parent.mkdir(parents=True)
        second_path.write_text(
            json.dumps({"schema_version": 1, "overrides": {POLICY_KEY: "reject_new"}}),
            encoding="utf-8",
        )
        second_audit = self.root / "second" / "settings-audit.jsonl"
        store = ParameterStore(second_path)
        result = migrate_legacy_anchor_overflow(store, audit_path=second_audit)
        self.assertTrue(result["ok"] and result["migrated"])
        self.assertEqual(store.get(POLICY_KEY), "archive_lru")
        entries = [
            json.loads(line)
            for line in second_audit.read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]
        self.assertEqual(len(entries), 1)
        self.assertEqual(entries[0]["action"], "migrate:legacy")
        with self.assertRaises(TypeError):
            migrate_legacy_anchor_overflow(store)  # audit_path required with ParameterStore
        with self.assertRaises(TypeError):
            migrate_legacy_anchor_overflow("not-a-service")  # type: ignore[arg-type]


if __name__ == "__main__":
    unittest.main()
