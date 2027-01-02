"""M4 engine facade component tests: settings channel and frozen tool dispatch."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from composition import create_app
from composition.engine import build_engine_facade
from m2_memory_policy.parameters import ParameterStore
from m4_channels_hosts.engine import EngineFacade, SettingsService
from m4_channels_hosts.mcp import ToolError
from tests.m4_channels_hosts.support import free_port


def free_port_window(width: int, attempts: int = 16) -> int:
    """Return a free loopback base port whose ``width`` following ports stay <= 65535."""
    for _ in range(attempts):
        base = free_port()
        if base + width <= 65535:
            return base
    raise AssertionError(f"no free loopback port with a {width}-port window below 65536")


class SettingsChannelTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="knowu-settings-channel-")
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.params_path = self.root / "parameters.json"
        self.params_path.write_text(
            json.dumps({"schema_version": 1, "overrides": {}}),
            encoding="utf-8",
        )
        self.audit_path = self.root / "settings-audit.jsonl"
        self.service = SettingsService(ParameterStore(self.params_path), audit_path=self.audit_path)

    def test_list_set_confirm_reset_and_audit_semantics(self):
        listed = self.service.list({})
        self.assertGreater(listed["total"], 50)
        item = self.service.get({"key": "inject.max_titles"})
        self.assertEqual(item["current"], 20)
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

    def test_wired_false_reserved_keys_are_read_only_and_marked_in_settings_list(self):
        listed = {item["key"]: item for item in self.service.list({})["items"]}
        unwired = (
            "engine.heartbeat.failure_threshold",
            "engine.heartbeat.interval_ms",
            "engine.reconnect.backoff_ms",
            "engine.reconnect.max_attempts",
            "engine.restart.backoff_ms",
            "engine.restart.max_in_window",
            "engine.restart.window_seconds",
        )
        for key in unwired:
            self.assertIn(key, listed)
            self.assertFalse(listed[key]["wired"], key)
            self.assertFalse(listed[key]["overridable"], key)
            with self.assertRaises(ToolError, msg=key) as read_only:
                self.service.set({"key": key, "value": listed[key]["current"]})
            self.assertEqual(read_only.exception.code, "SETTINGS_READ_ONLY", key)
        for key in (
            "edge.structural.up_weight",
            "edge.structural.down_weight",
            "prompt.feedback.retry_max",
        ):
            self.assertIn(key, listed)
            self.assertTrue(listed[key]["wired"], key)
            self.assertTrue(listed[key]["overridable"], key)
        self.assertTrue(listed["prompt.stable_core.max_chars"]["wired"])
        self.assertTrue(listed["prompt.stable_core.max_chars"]["overridable"])


class EngineFacadeComponentTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="knowu-engine-facade-")
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        base = free_port_window(4)
        config_path = self.root / "app.json"
        config_path.write_text(
            json.dumps(
                {
                    "schema_version": 1,
                    "data_root": "data",
                    "parameters_file": "parameters.json",
                    "bank_file_name": "main.knowu.db",
                    "bank_dir_pattern": "banks/{bank_id}",
                    "archive_confirmation_ttl_seconds": 300,
                }
            ),
            encoding="utf-8",
        )
        (self.root / "parameters.json").write_text(
            json.dumps(
                {
                    "schema_version": 1,
                    "overrides": {
                        "engine.port.start": base,
                        "engine.port.end": base + 4,
                        "search.semantic.enabled": False,
                    },
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        self.app = create_app(config_path)
        self.addCleanup(self.app.stop)
        self.facade = build_engine_facade(self.app)

    def test_facade_is_the_m4_engine_facade_with_the_frozen_handler_set(self):
        self.assertIsInstance(self.facade, EngineFacade)
        tools = set(self.facade.handled_tools)
        self.assertEqual(
            tools,
            {
                "list_scenes",
                "create_scene",
                "settings_list",
                "settings_get",
                "settings_history",
                "settings_set",
                "settings_confirm",
                "settings_reset",
                "list_memory",
                "memory_status",
                "save_memory",
                "update_memory",
                "restore_memory",
                "archive_memory",
                "memory_merge",
                "memory_split",
                "memory_duplicate_check",
                "maintenance_preview",
                "maintenance_apply",
                "maintenance_rollback",
                "label_pending",
                "label_submit",
                "label_confirm",
                "consolidate",
                "log_search",
                "promote_concept",
            },
        )

    def test_unknown_tool_fails_with_capability_envelope(self):
        with self.assertRaises(ToolError) as ctx:
            self.facade.invoke("export_memory", {"scene_id": "x"})
        self.assertEqual(ctx.exception.code, "internal_error")
        self.assertIn("尚未接入", ctx.exception.message)
        self.assertEqual(ctx.exception.details["capability"], "export_memory")

    def test_scene_save_list_status_roundtrip(self):
        from tests.m4_channels_hosts.support import DEFAULT_TEST_WORKSPACE

        created = self.facade.ensure_scene(str(DEFAULT_TEST_WORKSPACE))
        self.assertTrue(created["scene_id"])
        again = self.facade.ensure_scene(str(DEFAULT_TEST_WORKSPACE))
        self.assertEqual(again["scene_id"], created["scene_id"])
        saved = self.facade.invoke(
            "save_memory",
            {
                "scene_id": created["scene_id"],
                "title": "门面组件测试节点",
                "content": "门面组件测试正文内容足够长以通过写入质量门。",
                "source_ref": "test:facade:1",
            },
        )
        self.assertTrue(saved.get("card_id"))
        listing = self.facade.invoke("list_memory", {"scene_id": created["scene_id"]})
        self.assertEqual(listing["total"], 1)
        status = self.facade.invoke("memory_status", {"scene_id": created["scene_id"]})
        self.assertEqual(status["card_count"], 1)
        self.assertEqual(status["knowledge_nodes"] + status["anchor_nodes"], status["active_total"])


if __name__ == "__main__":
    unittest.main()
