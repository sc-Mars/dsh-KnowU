import json
import tempfile
import unittest
from pathlib import Path

from m2_memory_policy.parameters import ParameterError, ParameterStore


class ParameterStoreTestBase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="knowu-params-")
        self.addCleanup(self._tmp.cleanup)
        self.addCleanup(self._cleanup_dir)
        self.tmp_path = Path(self._tmp.name)
        self.overrides_path = self.tmp_path / "parameters.json"

    def _cleanup_dir(self):
        if hasattr(self, "tmp_path") and self.tmp_path.exists():
            self._tmp.cleanup()

    def write_overrides(self, payload):
        self.overrides_path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
        return self.overrides_path

    def store_with(self, overrides):
        return ParameterStore(self.write_overrides({"schema_version": 1, "overrides": overrides}))


class OverrideLoadingTests(ParameterStoreTestBase):
    def test_overrides_change_effective_values_without_code_changes(self):
        store = self.store_with(
            {
                "storage.migration.batch_rows": 7,
                "inject.max_titles": 5,
                "search.fusion.keyword_weight": 0.6,
                "write.title.generic_titles": ["空泛", "占位"],
                "engine.port.start": 8800,
                "engine.port.end": 8810,
                "model.embedding.sources": ["https://mirror.example.invalid/models"],
            }
        )
        self.assertEqual(store.get_int("storage.migration.batch_rows"), 7)
        self.assertEqual(store.get_int("inject.max_titles"), 5)
        self.assertAlmostEqual(store.get("search.fusion.keyword_weight"), 0.6)
        self.assertEqual(store.get("write.title.generic_titles"), ["空泛", "占位"])
        self.assertEqual(store.get_int("engine.port.start"), 8800)
        self.assertEqual(store.get("model.embedding.sources"), ["https://mirror.example.invalid/models"])
        self.assertEqual(store.alerts, ())

    def test_empty_overrides_file_is_valid(self):
        store = self.store_with({})
        self.assertEqual(store.get_int("inject.max_titles"), 20)
        self.assertEqual(store.alerts, ())

    def test_missing_file_warns_and_uses_authoritative_defaults(self):
        missing = self.tmp_path / "does-not-exist.json"
        store = ParameterStore(missing)
        self.assertEqual(store.get_int("inject.max_titles"), 20)
        self.assertEqual(len(store.alerts), 1)
        alert = store.alerts[0]
        self.assertEqual(alert.code, "PARAM_FILE_MISSING")
        self.assertEqual(alert.severity, "warning")
        self.assertEqual(alert.details["key"], None)
        self.assertEqual(alert.details["actual"], "missing")
        self.assertEqual(alert.details["action"], "using authoritative defaults")
        self.assertEqual(alert.details["file"], str(missing))

    def test_get_returns_a_deep_copy(self):
        store = self.store_with({})
        titles = store.get_list("write.title.generic_titles")
        titles.append("mutated")
        self.assertNotIn("mutated", store.get("write.title.generic_titles"))


class InvalidInputTests(ParameterStoreTestBase):
    def assert_param_error(self, overrides, code):
        with self.assertRaises(ParameterError) as ctx:
            self.store_with(overrides)
        self.assertEqual(ctx.exception.code, code)
        return ctx.exception

    def test_corrupt_json_reports_structured_error(self):
        self.overrides_path.write_text('{"schema_version": 1, "overrides": {', encoding="utf-8")
        with self.assertRaises(ParameterError) as ctx:
            ParameterStore(self.overrides_path)
        error = ctx.exception
        self.assertEqual(error.code, "PARAM_FILE_INVALID")
        self.assertEqual(error.details["file"], str(self.overrides_path))
        self.assertIn("JSONDecodeError", error.details["actual"])
        json.dumps(error.to_dict())

    def test_wrong_envelope_is_rejected(self):
        self.write_overrides({"schema_version": 2, "overrides": {}})
        with self.assertRaises(ParameterError) as ctx:
            ParameterStore(self.overrides_path)
        self.assertEqual(ctx.exception.code, "PARAM_FILE_INVALID")
        self.write_overrides({"schema_version": 1, "overrides": {}, "extra": True})
        with self.assertRaises(ParameterError) as ctx:
            ParameterStore(self.overrides_path)
        self.assertEqual(ctx.exception.code, "PARAM_FILE_INVALID")
        self.overrides_path.write_text("[1, 2, 3]", encoding="utf-8")
        with self.assertRaises(ParameterError):
            ParameterStore(self.overrides_path)

    def test_unknown_key_override_is_rejected(self):
        error = self.assert_param_error({"no.such.key": 1}, "PARAM_UNKNOWN_KEY")
        self.assertEqual(error.key, "no.such.key")
        self.assertEqual(error.details["expected"], "registered M2 parameter key")
        self.assertEqual(error.details["action"], "fail")
        self.assertEqual(error.details["file"], str(self.overrides_path))

    def test_read_only_key_is_rejected(self):
        error = self.assert_param_error({"engine.bind_host": "0.0.0.0"}, "PARAM_READ_ONLY")
        self.assertEqual(error.key, "engine.bind_host")

    def test_v51_formerly_inactive_keys_are_active_and_overridable(self):
        store = self.store_with(
            {"scene.cross_scene_weight_factor": 0.9, "edge.silent_zero_threshold": 0.1}
        )
        self.assertEqual(store.get("scene.cross_scene_weight_factor"), 0.9)
        self.assertEqual(store.get("edge.silent_zero_threshold"), 0.1)
        defaults = ParameterStore()
        self.assertEqual(defaults.get("scene.cross_scene_weight_factor"), 0.8)
        self.assertEqual(defaults.get("edge.silent_zero_threshold"), 0.05)

    def test_type_errors_are_reported(self):
        cases = [
            ({"inject.max_titles": "20"}, "PARAM_INVALID_TYPE"),
            ({"inject.max_titles": True}, "PARAM_INVALID_TYPE"),
            ({"inject.visible_enabled": "true"}, "PARAM_INVALID_TYPE"),
            ({"edge.w_cap": True}, "PARAM_INVALID_TYPE"),
            ({"write.title.generic_titles": "not-a-list"}, "PARAM_INVALID_TYPE"),
            ({"write.title.generic_titles": [1, 2]}, "PARAM_INVALID_TYPE"),
        ]
        for overrides, expected_code in cases:
            with self.subTest(overrides=overrides):
                self.assert_param_error(overrides, expected_code)

    def test_range_enum_and_array_constraints_are_enforced(self):
        cases = [
            ("inject.max_titles", 0, "PARAM_INVALID_VALUE"),
            ("inject.max_titles", 201, "PARAM_INVALID_VALUE"),
            ("dedupe.similarity_threshold", 1.1, "PARAM_INVALID_VALUE"),
            ("dedupe.similarity_threshold", 0.92, None),
            ("write.title.min_chars", 40, "PARAM_INVALID_VALUE"),
            ("gate.pre_write.same_title.level", "fatal", "PARAM_INVALID_VALUE"),
            ("selfcheck.handshake", "websocket", "PARAM_INVALID_VALUE"),
            ("write.granularity.sentence_delimiters", [], "PARAM_INVALID_VALUE"),
            ("write.title.generic_titles", ["空泛", "空泛"], "PARAM_INVALID_VALUE"),
            ("write.granularity.sentence_delimiters", [""], "PARAM_INVALID_VALUE"),
            ("inject.source_allow", [], "PARAM_INVALID_VALUE"),
            ("inject.source_allow", ["bogus"], "PARAM_INVALID_VALUE"),
            ("inject.source_allow", ["user_direct", "user_direct"], "PARAM_INVALID_VALUE"),
            ("inject.source_allow", ["user_direct", "user_confirmed"], None),
            ("model.embedding.sources", ["http://insecure.example.invalid"], "PARAM_INVALID_VALUE"),
            ("model.embedding.sources", ["https://ok.example.invalid"], None),
            ("model.embedding.sources", [], None),
            # Unwired engine.* reserved keys stay read-only in v5.1 (rejected before value validation).
            ("engine.reconnect.backoff_ms", [-1, 100], "PARAM_READ_ONLY"),
        ]
        for key, value, expected_code in cases:
            with self.subTest(key=key, value=value):
                store_path = self.overrides_path
                store_path.write_text(
                    json.dumps({"schema_version": 1, "overrides": {key: value}}), encoding="utf-8"
                )
                if expected_code is None:
                    store = ParameterStore(store_path)
                    self.assertEqual(store.get(key), value)
                else:
                    with self.assertRaises(ParameterError) as ctx:
                        ParameterStore(store_path)
                    self.assertEqual(ctx.exception.code, expected_code)
                    self.assertEqual(ctx.exception.key, key)

    def test_cross_key_constraints_are_enforced(self):
        cases = [
            ({"search.result.top_k": 40}, "CKC-01"),
            ({"node.reference_text.max_chars": 1500}, "CKC-02"),
            ({"feedback.exposure.window_seconds": 3600}, "CKC-03"),
            (
                {"feedback.exposure.window_seconds": 3600, "search.action.window_seconds": 3600},
                "CKC-04",
            ),
            ({"model.embedding.retry_backoff_base_ms": 40000}, "CKC-05"),
            ({"engine.port.start": 9000}, "CKC-06"),
        ]
        for overrides, rule_id in cases:
            with self.subTest(rule_id=rule_id):
                error = self.assert_param_error(overrides, "PARAM_CROSS_CONSTRAINT")
                self.assertIn(rule_id, error.expected)

    def test_error_message_is_json_serialisable(self):
        error = self.assert_param_error({"inject.max_titles": -1}, "PARAM_INVALID_VALUE")
        payload = json.loads(json.dumps(error.to_dict(), default=str))
        self.assertEqual(payload["details"]["key"], "inject.max_titles")
        self.assertEqual(payload["details"]["expected"], "1..200")
        self.assertEqual(payload["details"]["actual"], -1)


class ReloadAndLifecycleTests(ParameterStoreTestBase):
    def test_reload_updates_hot_keys_and_keeps_restart_keys(self):
        self.write_overrides(
            {
                "schema_version": 1,
                "overrides": {"inject.max_titles": 5, "engine.port.start": 8700, "engine.port.end": 8790},
            }
        )
        store = ParameterStore(self.overrides_path)
        self.assertEqual(store.get_int("inject.max_titles"), 5)
        self.write_overrides(
            {
                "schema_version": 1,
                "overrides": {"inject.max_titles": 6, "engine.port.start": 8701, "engine.port.end": 8790},
            }
        )
        alerts = store.reload()
        self.assertEqual(store.get_int("inject.max_titles"), 6)
        self.assertEqual(store.get_int("engine.port.start"), 8700)
        restart_alerts = [alert for alert in alerts if alert.code == "PARAM_RESTART_REQUIRED"]
        self.assertEqual(len(restart_alerts), 1)
        self.assertEqual(restart_alerts[0].details["key"], "engine.port.start")

    def test_reload_reverts_removed_hot_override_to_default(self):
        self.write_overrides({"schema_version": 1, "overrides": {"inject.max_titles": 5}})
        store = ParameterStore(self.overrides_path)
        self.write_overrides({"schema_version": 1, "overrides": {}})
        store.reload()
        self.assertEqual(store.get_int("inject.max_titles"), 20)

    def test_failed_reload_is_atomic(self):
        self.write_overrides({"schema_version": 1, "overrides": {"inject.max_titles": 5}})
        store = ParameterStore(self.overrides_path)
        self.write_overrides({"schema_version": 1, "overrides": {"inject.max_titles": 999}})
        with self.assertRaises(ParameterError) as ctx:
            store.reload()
        self.assertEqual(ctx.exception.code, "PARAM_INVALID_VALUE")
        self.assertEqual(store.get_int("inject.max_titles"), 5)

    def test_close_is_idempotent_and_blocks_further_access(self):
        store = ParameterStore()
        store.close()
        store.close()
        with self.assertRaises(RuntimeError):
            store.get("inject.max_titles")


class LegacyAnchorOverflowTests(ParameterStoreTestBase):
    def test_legacy_reject_new_normalizes_in_memory_without_rewriting_file(self):
        self.write_overrides(
            {
                "schema_version": 1,
                "overrides": {
                    "anchor.overflow_policy": "reject_new",
                    "anchor.max_per_session": 7,
                },
            }
        )
        raw_before = self.overrides_path.read_bytes()
        store = ParameterStore(self.overrides_path)
        # Loads cleanly: legacy value is mapped to archive_lru in memory only.
        self.assertEqual(store.get_str("anchor.overflow_policy"), "archive_lru")
        migrated = [alert for alert in store.alerts if alert.code == "PARAM_LEGACY_MIGRATED"]
        self.assertEqual(len(migrated), 1)
        self.assertEqual(migrated[0].severity, "warning")
        self.assertEqual(migrated[0].details["file"], str(self.overrides_path))
        self.assertEqual(migrated[0].details["key"], "anchor.overflow_policy")
        self.assertEqual(migrated[0].details["old_value"], "reject_new")
        self.assertEqual(migrated[0].details["new_value"], "archive_lru")
        # Other explicit overrides are untouched.
        self.assertEqual(store.get_int("anchor.max_per_session"), 7)
        # The parameter file is never rewritten by the store.
        self.assertEqual(self.overrides_path.read_bytes(), raw_before)

        # Hot reload of the same legacy file stays normalized and diagnostic.
        alerts = store.reload()
        self.assertEqual(store.get_str("anchor.overflow_policy"), "archive_lru")
        reload_migrated = [alert for alert in alerts if alert.code == "PARAM_LEGACY_MIGRATED"]
        self.assertEqual(len(reload_migrated), 1)
        self.assertFalse(any(alert.severity == "error" for alert in alerts))
        self.assertEqual(self.overrides_path.read_bytes(), raw_before)

    def test_other_invalid_overflow_values_are_still_rejected(self):
        error = self.assert_param_error(
            {"anchor.overflow_policy": "hard_reject"}, "PARAM_INVALID_VALUE"
        )
        self.assertEqual(error.key, "anchor.overflow_policy")

    def assert_param_error(self, overrides, code):
        with self.assertRaises(ParameterError) as ctx:
            self.store_with(overrides)
        self.assertEqual(ctx.exception.code, code)
        return ctx.exception
