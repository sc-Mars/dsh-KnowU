"""SettingsService channel tests (T-1864).

Covers the normal settings list/get/set/confirm/reset path plus the v5.1.2
retirement of ``capture.log_layer``:
- hidden from settings_list;
- readable via settings_get with deprecated:true and a replacement note
  pointing at the DSH plugin settings page (no mapping / no dual-write);
- set / confirm / reset rejected with SETTINGS_KEY_DEPRECATED, zero write,
  no confirmation token issued;
- the old key still defaults to false and loads when explicitly overridden;
- files not carrying the legacy anchor override are never rewritten.
"""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from m2_memory_policy.parameters import ParameterStore, load_registry_document
from m4_channels_hosts.engine import SettingsService
from m4_channels_hosts.engine.settings_channel import migrate_legacy_anchor_overflow
from m4_channels_hosts.mcp import ToolError

LEGACY_KEY = "capture.log_layer"


class _SettingsChannelBase(unittest.TestCase):
    initial_overrides: dict = {}

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="knowu-t1864-settings-channel-")
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.params_path = self.root / "parameters.json"
        self.audit_path = self.root / "settings-audit.jsonl"
        self.params_path.write_text(
            json.dumps(
                {"schema_version": 1, "overrides": self.initial_overrides},
                ensure_ascii=False,
                indent=2,
            ),
            encoding="utf-8",
        )
        self.initial_bytes = self.params_path.read_bytes()
        self.store = ParameterStore(self.params_path)
        self.service = SettingsService(self.store, audit_path=self.audit_path)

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

    def _assert_no_write_side_effects(self, before: bytes) -> None:
        self.assertEqual(self.params_path.read_bytes(), before, "参数文件字节必须保持不变")
        self.assertEqual(self._backups(), [], "被拒写入不应产生备份文件")
        self.assertEqual(self._audit_entries(), [], "被拒写入不应追加设置审计")


class SettingsChannelTests(_SettingsChannelBase):
    def test_list_set_confirm_reset_and_audit_semantics(self):
        listed = self.service.list({})
        self.assertGreater(listed["total"], 50)
        item = self.service.get({"key": "inject.max_titles"})
        self.assertEqual(item["current"], 20)
        self.assertFalse(item["deprecated"])
        receipt = self.service.set(
            {"key": "inject.max_titles", "value": 12, "expected_current": 20}
        )
        self.assertTrue(receipt["ok"])
        self.assertEqual(receipt["effective_current"], 12)
        self.assertTrue(receipt["backups"])
        with self.assertRaises(ToolError) as invalid:
            self.service.set({"key": "inject.max_titles", "value": 100000})
        self.assertEqual(invalid.exception.code, "SETTINGS_INVALID_VALUE")
        with self.assertRaises(ToolError) as conflict:
            self.service.set(
                {"key": "inject.max_titles", "value": 13, "expected_current": 999}
            )
        self.assertEqual(conflict.exception.code, "CONFLICT")
        with self.assertRaises(ToolError) as challenge:
            self.service.set({"key": "reference.readback.verify_host", "value": False})
        self.assertEqual(challenge.exception.code, "confirmation_required")
        token = challenge.exception.details["confirm_token"]
        with self.assertRaises(ToolError) as mismatch:
            self.service.confirm({"confirm_token": token, "value": True})
        self.assertEqual(mismatch.exception.code, "CONFIRMATION_INVALID")
        confirmed = self.service.confirm({"confirm_token": token, "value": False})
        self.assertTrue(confirmed["ok"])
        self.assertEqual(confirmed["effective_current"], False)
        with self.assertRaises(ToolError) as reused:
            self.service.confirm({"confirm_token": token, "value": False})
        self.assertEqual(reused.exception.code, "CONFIRMATION_INVALID")
        reset = self.service.reset({"key": "reference.readback.verify_host", "to": "default"})
        self.assertEqual(reset["effective_current"], True)
        history = self.service.history({"key": "inject.max_titles", "limit": 10})
        self.assertGreaterEqual(history["total"], 1)
        self.assertTrue(self.audit_path.is_file())
        with self.assertRaises(ToolError) as unknown:
            self.service.get({"key": "no.such.setting"})
        self.assertEqual(unknown.exception.code, "SETTINGS_KEY_NOT_FOUND")

    def test_capture_log_layer_hidden_from_list_but_readable_as_deprecated(self):
        registry = load_registry_document()
        active = [spec for spec in registry["keys"] if spec.get("v1_active")]
        listed = self.service.list({})
        listed_keys = [item["key"] for item in listed["items"]]
        self.assertNotIn(LEGACY_KEY, listed_keys)
        self.assertEqual(listed["total"], len(listed_keys))
        self.assertEqual(listed["total"], len(active) - 1)

        got = self.service.get({"key": LEGACY_KEY})
        self.assertFalse(got["current"], "旧键默认值保持 false")
        self.assertFalse(got["default"])
        self.assertTrue(got["deprecated"])
        self.assertTrue(got["item"]["deprecated"])
        self.assertFalse(got["overridable"])
        self.assertFalse(got["item"]["overridable"])
        self.assertEqual(got["access"], "read-only")
        self.assertEqual(got["item"]["access"], "read-only")
        self.assertIsNone(got["writable_by"])
        self.assertFalse(got["confirm_required"])
        detail = got["deprecated_message"] + " " + got["replacement"]
        self.assertIn("DSH", detail)
        self.assertIn("dshSourceLogEnabled", detail)
        self.assertIn("迁移输入", detail)
        self.assertIn("不写入", detail)
        self.assertIn("不双写", detail)
        # history stays readable (it is a read path).
        history = self.service.history({"key": LEGACY_KEY})
        self.assertEqual(history["key"], LEGACY_KEY)
        self.assertEqual(history["items"], [])

    def test_capture_log_layer_set_confirm_reset_rejected_without_token_or_write(self):
        before = self.params_path.read_bytes()
        for value in (True, False):
            with self.assertRaises(ToolError, msg=f"value={value!r}") as ctx:
                self.service.set({"key": LEGACY_KEY, "value": value})
            self.assertEqual(ctx.exception.code, "SETTINGS_KEY_DEPRECATED")
            self.assertTrue(ctx.exception.details["deprecated"])
            self.assertEqual(ctx.exception.details["key"], LEGACY_KEY)
            self.assertIn("dshSourceLogEnabled", ctx.exception.message)
            self.assertIn("dshSourceLogEnabled", ctx.exception.details["replacement"])
            self.assertFalse(ctx.exception.details["writable"])
            self.assertEqual(self.service._pending, {}, "不得签发确认令牌")
        # Even a token issued before the retirement (simulated pending entry)
        # must not be honoured for a retired key.
        self.service._pending["setc_legacy_probe"] = {
            "key": LEGACY_KEY,
            "value": True,
            "current": False,
            "request_id": "legacy-probe",
        }
        with self.assertRaises(ToolError) as confirm:
            self.service.confirm(
                {"confirm_token": "setc_legacy_probe", "value": True, "request_id": "legacy-probe"}
            )
        self.assertEqual(confirm.exception.code, "SETTINGS_KEY_DEPRECATED")
        self.assertIn("setc_legacy_probe", self.service._pending, "被拒确认不应消费令牌/产生状态变更")
        self.service._previous[LEGACY_KEY] = True
        with self.assertRaises(ToolError) as reset_default:
            self.service.reset({"key": LEGACY_KEY, "to": "default"})
        self.assertEqual(reset_default.exception.code, "SETTINGS_KEY_DEPRECATED")
        with self.assertRaises(ToolError) as reset_previous:
            self.service.reset({"key": LEGACY_KEY, "to": "previous"})
        self.assertEqual(reset_previous.exception.code, "SETTINGS_KEY_DEPRECATED")
        self._assert_no_write_side_effects(before)

    def test_migration_noop_does_not_rewrite_file_without_legacy_anchor_value(self):
        before = self.params_path.read_bytes()
        result = migrate_legacy_anchor_overflow(self.service)
        self.assertTrue(result["ok"])
        self.assertFalse(result["migrated"])
        self.assertEqual(result["reason"], "no_legacy_override")
        self.assertEqual(result["backups"], [])
        self.assertEqual(self.params_path.read_bytes(), before)
        self._assert_no_write_side_effects(before)


class LegacyCaptureOverrideTests(_SettingsChannelBase):
    initial_overrides = {LEGACY_KEY: False, "inject.max_titles": 12}

    def test_legacy_capture_override_loads_hidden_readable_and_never_rewritten(self):
        before = self.initial_bytes
        self.assertFalse(self.store.get(LEGACY_KEY), "旧显式 false 仍可加载")
        got = self.service.get({"key": LEGACY_KEY})
        self.assertFalse(got["current"])
        self.assertTrue(got["deprecated"])
        listed_keys = [item["key"] for item in self.service.list({})["items"]]
        self.assertNotIn(LEGACY_KEY, listed_keys)

        with self.assertRaises(ToolError) as ctx:
            self.service.set({"key": LEGACY_KEY, "value": True})
        self.assertEqual(ctx.exception.code, "SETTINGS_KEY_DEPRECATED")
        with self.assertRaises(ToolError) as reset:
            self.service.reset({"key": LEGACY_KEY, "to": "default"})
        self.assertEqual(reset.exception.code, "SETTINGS_KEY_DEPRECATED")

        result = migrate_legacy_anchor_overflow(self.service)
        self.assertTrue(result["ok"])
        self.assertFalse(result["migrated"])
        self.assertEqual(result["reason"], "no_legacy_override")
        # Old key override + other params + file bytes all stay untouched.
        self.assertEqual(self.params_path.read_bytes(), before)
        self.assertEqual(self.store.get(LEGACY_KEY), False)
        self.assertEqual(self.store.get("inject.max_titles"), 12)
        self.assertEqual(self._backups(), [])
        self.assertEqual(self._audit_entries(), [])


if __name__ == "__main__":
    unittest.main()
