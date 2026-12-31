import unittest

from m2_memory_policy.parameters import ParameterError, ParameterStore, load_registry_document
from m2_memory_policy.parameters.registry import load_registry


class RegistryDocumentTests(unittest.TestCase):
    def setUp(self):
        self.document = load_registry_document()
        self.by_key = {spec["key"]: spec for spec in self.document["keys"]}

    def test_dedupe_counts_and_origin_lineage(self):
        dedupe = self.document["lineage"]["dedupe"]
        self.assertEqual(len(self.document["keys"]), 149)
        self.assertEqual(len(self.by_key), 149)
        self.assertEqual(dedupe["raw_rows"], 167)
        self.assertEqual(dedupe["unique_keys"], 149)
        self.assertEqual(dedupe["duplicate_rows_collapsed"], 18)
        self.assertEqual(dedupe["active_keys"], 147)
        self.assertEqual(
            dedupe["inactive_keys"],
            ["edge.silent_zero_threshold", "scene.cross_scene_weight_factor"],
        )
        self.assertEqual(len(dedupe["duplicate_key_set"]), 18)
        origins = {}
        for spec in self.document["keys"]:
            origins[spec["origin"]] = origins.get(spec["origin"], 0) + 1
        self.assertEqual(origins, {"memory-storage": 18, "write-policy": 55, "retrieval": 37, "runtime-interface": 34, "plugin-access": 5})

    def test_registry_has_required_fields_and_no_forbidden_legacy_keys(self):
        forbidden = {
            "deterministic_enabled",
            "promote_bias",
            "cap_A_normal",
            "cap_A_experience",
            "a_experience_enabled",
            "decay_half_life_days",
            "beta_A",
            "beta_P",
            "w_max",
            "edge.silent_floor",
            "edge.zero_threshold",
            "write.title_max_chars",
            "write.body_max_chars",
            "edge.enabled",
            "build_edges_enabled",
        }
        required = (
            "key",
            "group",
            "type",
            "default",
            "constraints",
            "description",
            "reloadable",
            "status",
            "v1_active",
            "overridable",
            "owner",
            "origin",
        )
        for spec in self.document["keys"]:
            for field in required:
                self.assertIn(field, spec)
            self.assertNotIn(spec["key"], forbidden)
            self.assertEqual(spec["owner"], "m2_memory_policy")
            if spec["v1_active"]:
                self.assertIsNotNone(spec["default"])
            else:
                self.assertFalse(spec["overridable"])

    def test_inactive_and_fixed_keys_are_explicit(self):
        factor = self.by_key["scene.cross_scene_weight_factor"]
        self.assertEqual(factor["status"], "pending_calibration")
        self.assertIsNone(factor["default"])
        self.assertFalse(factor["v1_active"])
        self.assertFalse(factor["overridable"])
        self.assertEqual(factor["constraints"], {"exclusive_min": 0, "max": 1})
        silent = self.by_key["edge.silent_zero_threshold"]
        self.assertEqual(silent["status"], "reserved_v2")
        self.assertFalse(silent["v1_active"])
        bind = self.by_key["engine.bind_host"]
        self.assertFalse(bind["overridable"])
        self.assertEqual(bind["constraints"], {"fixed": "127.0.0.1"})

    def test_calibratable_keys_are_marked(self):
        expected = {
            "search.semantic.min_similarity",
            "search.fusion.keyword_weight",
            "search.fusion.semantic_weight",
            "search.snippet.head_chars",
            "search.snippet.tail_chars",
            "search.candidate.top_k",
            "search.result.top_k",
            "reference.slice.max_chars",
            "prompt.stable_core.max_chars",
            "prompt.feedback.retry_max",
            "chat.list.preview_items",
            "access.lock.timeout_ms",
            "selfcheck.rw_scene_id",
            "node.reference_text.max_chars",
        }
        self.assertEqual(set(self.document["calibratable_keys"]), expected)
        marked = {spec["key"] for spec in self.document["keys"] if spec["calibratable"]}
        self.assertEqual(marked, expected)

    def test_registered_but_unwired_keys_are_honestly_marked(self):
        unwired = {
            "edge.structural.down_weight",
            "edge.structural.up_weight",
            "engine.heartbeat.failure_threshold",
            "engine.heartbeat.interval_ms",
            "engine.reconnect.backoff_ms",
            "engine.reconnect.max_attempts",
            "engine.restart.backoff_ms",
            "engine.restart.max_in_window",
            "engine.restart.window_seconds",
            "prompt.feedback.retry_max",
        }
        for key in unwired:
            spec = self.by_key[key]
            self.assertFalse(spec.get("wired", True), key)
            self.assertFalse(spec["overridable"], key)
            self.assertIn("未接线", spec["description"], key)
        prompt_limit = self.by_key["prompt.stable_core.max_chars"]
        self.assertTrue(prompt_limit.get("wired", True))
        self.assertTrue(prompt_limit["overridable"])
        self.assertIn("截断", prompt_limit["description"])
        self.assertEqual(prompt_limit["reloadable"], "hot")

    def test_loaded_registry_defaults_pass_all_constraints(self):
        registry = load_registry()
        self.assertEqual(len(registry.specs), 149)
        self.assertEqual(len(registry.cross_key_constraints), 7)

    def test_default_store_resolves_sample_defaults(self):
        store = ParameterStore()
        self.assertEqual(store.get_int("inject.max_titles"), 20)
        self.assertEqual(store.get_int("storage.migration.batch_rows"), 1000)
        self.assertAlmostEqual(store.get("edge.w_cap"), 0.8)
        self.assertEqual(store.get_str("engine.bind_host"), "127.0.0.1")
        self.assertTrue(store.get_bool("inject.visible_enabled"))
        self.assertEqual(store.get_int("search.result.top_k"), 30)
        self.assertEqual(store.get_int("search.result.max_top_k"), 500)
        self.assertEqual(store.get_int("search.candidate.top_k"), 30)
        self.assertEqual(store.get_str("model.embedding.model_id"), "BAAI/bge-m3")
        self.assertEqual(store.alerts, ())

    def test_unknown_and_inactive_keys_are_rejected(self):
        store = ParameterStore()
        with self.assertRaises(ParameterError) as ctx:
            store.get("no.such.key")
        self.assertEqual(ctx.exception.code, "PARAM_UNKNOWN_KEY")
        for key in ("scene.cross_scene_weight_factor", "edge.silent_zero_threshold"):
            with self.assertRaises(ParameterError) as ctx:
                store.get(key)
            self.assertEqual(ctx.exception.code, "PARAM_NOT_V1_ACTIVE")
            self.assertEqual(ctx.exception.key, key)
