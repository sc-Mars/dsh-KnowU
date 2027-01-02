import json
import tempfile
import unittest
from pathlib import Path

from m2_memory_policy.parameters import ParameterError, ParameterStore, load_registry_document
from m2_memory_policy.parameters.constraints import ConstraintViolation, check_value
from m2_memory_policy.parameters.registry import load_registry

V51_NEW_KEYS = {
    "feedback.tier.t1.magnitude", "feedback.tier.t2.magnitude", "feedback.tier.t3.magnitude",
    "feedback.tier.t4.magnitude", "feedback.max_edges_per_update", "feedback.attribution.path_decay",
    "feedback.attribution.max_hops", "evo_enabled", "edge.evo_consecutive_n",
    "edge.evo_weaken_step", "edge.history_u_cap", "edge.structural.auto_maintain_enabled",
    "search.keyword.enabled", "search.keyword.timeout_ms", "search.fusion.time_weight",
    "search.fusion.structural_weight", "search.time.enabled", "search.time.window_days",
    "search.time.decay_per_day", "search.structural.enabled", "search.structural.max_depth",
    "search.structural.max_display_paths", "search.related.enabled", "search.related.restart_alpha",
    "search.related.max_iters", "search.related.epsilon", "search.related.fanout",
    "search.related.lambda", "search.related.mu", "search.related.diversity_weight",
    "search.related.validity_weight", "search.related.max_nodes", "search.assoc.budget_ms",
    "search.assoc.damping_budget_ms", "search.assoc.a_budget_ms", "search.candidate.threshold",
    "search.candidate.cap", "search.explore.enabled", "search.explore.quota_ratio",
    "search.explore.budget_ms", "search.query_opt.enabled", "search.query_opt.observe",
    "search.query_opt.extract_enabled", "search.query_opt.max_rewrites", "search.query_opt.max_terms",
    "search.query_opt.per_term_top_k", "search.query_opt.task_fields", "search.rrf.k",
    "supersede_search.enabled", "supersede_search.max_hops", "scene.route.enabled",
    "scene.route.max_fused_scenes", "scene.route.current_session_weight", "scene.route.cross_scene_enabled",
    "retrieval.writeback_terms_enabled", "retrieval.writeback_terms_first_round_enabled",
    "term_extract.max_terms_per_query", "term_extract.normalize.traditional_simplified",
    "concept.promote_enabled", "concept.promote_min_refs", "concept.promote_edge_type",
    "capture.log_layer", "candidate.queue_max", "candidate.expire_warn_days",
    "candidate.batch_confirm_max", "candidate.batch_submit_max", "consolidate.enabled",
    "consolidate.on_exit_enabled", "consolidate.batch_size", "consolidate.max_extract",
    "consolidate.max_concurrency", "consolidate.timeout_ms", "consolidate.dedupe_window_seconds",
    "anchor.max_per_session", "anchor.max_per_ide", "anchor.max_per_global",
    "anchor.create_rate_per_day", "anchor.overflow_policy", "dup_check.patrol_enabled",
    "dup_check.patrol_interval_days", "dup_check.report_dir", "dup_check.review_sample_groups",
    "dup_check.review_agreement_threshold", "maintenance.batch_max_nodes", "inject.hierarchy.enabled",
    "inject.hierarchy.max_items", "inject.hierarchy.max_members", "inject.hierarchy.max_levels",
}

V51_CALIBRATABLE_ADDED = {
    "scene.cross_scene_weight_factor",
    "search.fusion.time_weight",
    "search.fusion.structural_weight",
    "search.time.window_days",
    "search.time.decay_per_day",
    "search.related.restart_alpha",
    "search.related.fanout",
    "search.candidate.threshold",
    "search.candidate.cap",
    "search.explore.quota_ratio",
    "anchor.max_per_session",
    "anchor.max_per_ide",
    "anchor.max_per_global",
}

FORBIDDEN_KEYS = {
    "edge.silent_floor",
    "edge.zero_threshold",
    "struct.up_diffuse_factor",
    "struct.down_diffuse_factor",
    "anchor.exclude_from_recall",
    "promote_bias",
    "cap_A_normal",
    "cap_A_experience",
    "a_experience_enabled",
    "decay_half_life_days",
    "half_life",
    "beta_A",
    "beta_P",
    "w_max",
    "edge.evo_observe_only",
    "observe_only",
    "damping_max_iters",
    "damping_epsilon",
    "damping_fanout",
    "damping_max_nodes",
    "damping_budget_ms",
    "assoc_budget_ms",
    "a_budget_ms",
    "restart_alpha",
    "assoc_lambda",
    "assoc_mu",
    "diversity_weight",
    "validity_weight",
    "candidate_threshold",
    "candidate_cap",
    "feedback.max_edges",
    "edge.enabled",
    "build_edges_enabled",
    "write.title_max_chars",
    "write.body_max_chars",
    "deterministic_enabled",
    "edge.max_project_anchors_per_scene",
}


class RegistryDocumentTests(unittest.TestCase):
    def setUp(self):
        self.document = load_registry_document()
        self.by_key = {spec["key"]: spec for spec in self.document["keys"]}

    def test_dedupe_counts_and_origin_lineage(self):
        dedupe = self.document["lineage"]["dedupe"]
        self.assertEqual(self.document["registry_version"], "1.2.0")
        self.assertEqual(len(self.document["keys"]), 238)
        self.assertEqual(len(self.by_key), 238)
        self.assertEqual(dedupe["raw_rows"], 167)
        self.assertEqual(dedupe["unique_keys"], 149)
        self.assertEqual(dedupe["duplicate_rows_collapsed"], 18)
        self.assertEqual(dedupe["active_keys"], 238)
        self.assertEqual(dedupe["inactive_keys"], [])
        self.assertEqual(dedupe["calibration_pending_keys"], [])
        self.assertEqual(dedupe["reserved_v2_keys"], [])
        self.assertEqual(len(dedupe["duplicate_key_set"]), 18)
        self.assertEqual(
            self.document["lineage"]["v5_1_delta"],
            {"added": 88, "activated": 2, "re_defaulted": 1, "re_wired": 3, "total": 237},
        )
        self.assertEqual(
            self.document["lineage"]["v5_1_2_delta"],
            {
                "added": 1,
                "re_defaulted": 5,
                "enum_changed": 2,
                "re_described": 10,
                "calibratable_removed": 1,
                "total": 238,
            },
        )
        self.assertEqual(len(self.document["lineage"]["imported_contracts"]), 6)
        origins = {}
        for spec in self.document["keys"]:
            origins[spec["origin"]] = origins.get(spec["origin"], 0) + 1
        self.assertEqual(
            origins,
            {
                "memory-storage": 18,
                "write-policy": 55,
                "retrieval": 37,
                "runtime-interface": 34,
                "plugin-access": 5,
                "v5.1-spec": 88,
                "v5.1.2-spec": 1,
            },
        )
        self.assertEqual(
            {spec["key"] for spec in self.document["keys"] if spec["origin"] == "v5.1-spec"},
            V51_NEW_KEYS,
        )
        self.assertEqual(
            {spec["key"] for spec in self.document["keys"] if spec["origin"] == "v5.1.2-spec"},
            {"anchor.host_auto_create_enabled"},
        )

    def test_registry_has_required_fields_and_no_forbidden_legacy_keys(self):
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
            self.assertNotIn(spec["key"], FORBIDDEN_KEYS)
            self.assertFalse(spec["key"].startswith("struct."), spec["key"])
            self.assertFalse(spec["key"].startswith("exploration."), spec["key"])
            self.assertNotIn("term_edge", spec["key"])
            self.assertEqual(spec["owner"], "m2_memory_policy")
            if spec["v1_active"]:
                self.assertIsNotNone(spec["default"])
            else:
                self.assertFalse(spec["overridable"])
        for key in FORBIDDEN_KEYS:
            self.assertNotIn(key, self.by_key)

    def test_v51_new_keys_metadata_matches_spec(self):
        new_specs = [self.by_key[key] for key in sorted(V51_NEW_KEYS)]
        self.assertEqual(len(new_specs), 88)
        for spec in new_specs:
            key = spec["key"]
            self.assertEqual(spec["status"], "initial", key)
            self.assertEqual(spec["origin"], "v5.1-spec", key)
            self.assertTrue(spec["v1_active"], key)
            self.assertTrue(spec["overridable"], key)
            self.assertTrue(spec.get("wired", True), key)
            self.assertEqual(spec["owner"], "m2_memory_policy", key)
            expected_reload = "restart" if key == "consolidate.max_concurrency" else "hot"
            self.assertEqual(spec["reloadable"], expected_reload, key)
        self.assertEqual(self.by_key["feedback.tier.t1.magnitude"]["default"], 0.1)
        self.assertEqual(self.by_key["feedback.tier.t1.magnitude"]["constraints"], {"min": 0.08, "max": 0.12})
        self.assertEqual(self.by_key["edge.evo_consecutive_n"]["constraints"], {"min": 2, "max": 20})
        self.assertEqual(self.by_key["edge.structural.auto_maintain_enabled"]["default"], True)
        self.assertEqual(
            self.by_key["search.query_opt.task_fields"]["default"],
            ["意图", "动作", "对象", "约束", "角色", "风险"],
        )
        self.assertEqual(
            self.by_key["search.query_opt.task_fields"]["constraints"],
            {
                "items": {"type": "enum", "enum": ["意图", "动作", "对象", "约束", "角色", "风险"]},
                "min_items": 1,
                "max_items": 6,
                "unique": True,
            },
        )
        self.assertEqual(self.by_key["concept.promote_edge_type"]["default"], "related")
        self.assertEqual(
            self.by_key["concept.promote_edge_type"]["constraints"],
            {"enum": ["related", "none"]},
        )
        self.assertEqual(self.by_key["anchor.overflow_policy"]["default"], "archive_lru")
        self.assertEqual(
            self.by_key["anchor.overflow_policy"]["constraints"],
            {"enum": ["archive_lru"]},
        )
        self.assertEqual(self.by_key["dup_check.report_dir"]["default"], "{data_root}/patrol")
        self.assertFalse(self.by_key["capture.log_layer"]["default"])
        self.assertFalse(self.by_key["search.query_opt.enabled"]["default"])
        self.assertFalse(self.by_key["supersede_search.enabled"]["default"])
        self.assertFalse(self.by_key["term_extract.normalize.traditional_simplified"]["default"])
        self.assertEqual(self.by_key["anchor.max_per_session"]["default"], 256)
        self.assertEqual(self.by_key["anchor.max_per_ide"]["default"], 16)
        self.assertEqual(self.by_key["anchor.max_per_global"]["default"], 8)
        self.assertEqual(self.by_key["anchor.create_rate_per_day"]["default"], 50)
        self.assertEqual(self.by_key["search.related.max_nodes"]["default"], 20000)
        self.assertEqual(self.by_key["search.related.epsilon"]["constraints"], {"exclusive_min": 0, "max": 0.1})

    def test_v51_new_key_defaults_satisfy_constraints_and_invalid_values_fail(self):
        active = {spec["key"]: spec["default"] for spec in self.document["keys"] if spec["v1_active"]}
        for key in sorted(V51_NEW_KEYS):
            check_value(self.by_key[key], self.by_key[key]["default"], active)
        invalid = [
            ("feedback.tier.t1.magnitude", 0.07),
            ("feedback.tier.t1.magnitude", 0.13),
            ("feedback.attribution.path_decay", 0),
            ("edge.evo_consecutive_n", 1),
            ("search.related.epsilon", 0),
            ("search.explore.quota_ratio", 0.25),
            ("search.query_opt.task_fields", []),
            ("search.query_opt.task_fields", ["意图", "意图"]),
            ("search.query_opt.task_fields", ["无关"]),
            ("concept.promote_edge_type", "structural"),
            ("concept.promote_edge_type", "term"),
            ("anchor.overflow_policy", "drop"),
            ("anchor.overflow_policy", "reject_new"),
            ("consolidate.max_concurrency", 0),
            ("search.time.window_days", 0),
        ]
        for key, value in invalid:
            with self.subTest(key=key, value=value):
                with self.assertRaises(ConstraintViolation):
                    check_value(self.by_key[key], value, active)

    def test_enabled_and_fixed_keys_are_explicit(self):
        self.assertEqual(self.document["lineage"]["dedupe"]["inactive_keys"], [])
        self.assertTrue(all(spec["v1_active"] for spec in self.document["keys"]))
        factor = self.by_key["scene.cross_scene_weight_factor"]
        self.assertEqual(factor["status"], "initial")
        self.assertEqual(factor["default"], 0.8)
        self.assertTrue(factor["v1_active"])
        self.assertTrue(factor["overridable"])
        self.assertTrue(factor["calibratable"])
        self.assertTrue(factor.get("wired", True))
        self.assertEqual(factor["constraints"], {"exclusive_min": 0, "max": 1})
        self.assertEqual(factor["reloadable"], "restart")
        silent = self.by_key["edge.silent_zero_threshold"]
        self.assertEqual(silent["status"], "initial")
        self.assertTrue(silent["v1_active"])
        self.assertTrue(silent["overridable"])
        self.assertTrue(silent.get("wired", True))
        self.assertEqual(silent["default"], 0.05)
        self.assertEqual(silent["constraints"], {"min": 0, "lte_param": "edge.w_cap"})
        for key, default in (
            ("edge.structural.up_weight", 0.8),
            ("edge.structural.down_weight", 0.3),
            ("prompt.feedback.retry_max", 1),
        ):
            spec = self.by_key[key]
            self.assertEqual(spec["default"], default, key)
            self.assertTrue(spec.get("wired", True), key)
            self.assertTrue(spec["overridable"], key)
            self.assertNotIn("未接线", spec["description"], key)
        window = self.by_key["feedback.idempotency_window_seconds"]
        self.assertEqual(window["default"], 86400)
        self.assertEqual(window["constraints"], {"min": 1, "max": 604800})
        self.assertEqual(window["reloadable"], "restart")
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
        } | V51_CALIBRATABLE_ADDED
        self.assertEqual(len(expected), 27)
        self.assertEqual(set(self.document["calibratable_keys"]), expected)
        marked = {spec["key"] for spec in self.document["keys"] if spec.get("calibratable")}
        self.assertEqual(marked, expected)
        self.assertNotIn("anchor.overflow_policy", self.document["calibratable_keys"])
        self.assertFalse(self.by_key["anchor.overflow_policy"].get("calibratable", False))

    def test_registered_but_unwired_keys_are_honestly_marked(self):
        unwired = {
            "engine.heartbeat.failure_threshold",
            "engine.heartbeat.interval_ms",
            "engine.reconnect.backoff_ms",
            "engine.reconnect.max_attempts",
            "engine.restart.backoff_ms",
            "engine.restart.max_in_window",
            "engine.restart.window_seconds",
        }
        actual_unwired = {
            spec["key"] for spec in self.document["keys"] if spec.get("wired", True) is False
        }
        self.assertEqual(actual_unwired, unwired)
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
        self.assertEqual(len(registry.specs), 238)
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
        self.assertAlmostEqual(store.get("feedback.tier.t1.magnitude"), 0.1)
        self.assertAlmostEqual(store.get("feedback.tier.t2.magnitude"), 0.06)
        self.assertAlmostEqual(store.get("feedback.tier.t3.magnitude"), 0.04)
        self.assertAlmostEqual(store.get("feedback.tier.t4.magnitude"), 0.02)
        self.assertEqual(store.get("scene.cross_scene_weight_factor"), 0.8)
        self.assertEqual(store.get("edge.silent_zero_threshold"), 0.05)
        self.assertEqual(store.get_int("feedback.idempotency_window_seconds"), 86400)
        self.assertEqual(
            store.get_list("search.query_opt.task_fields"),
            ["意图", "动作", "对象", "约束", "角色", "风险"],
        )
        self.assertEqual(store.get_int("anchor.max_per_session"), 256)
        self.assertEqual(store.get_int("anchor.max_per_ide"), 16)
        self.assertEqual(store.get_int("anchor.max_per_global"), 8)
        self.assertEqual(store.get_int("anchor.create_rate_per_day"), 50)
        self.assertTrue(store.get_bool("anchor.host_auto_create_enabled"))
        self.assertEqual(store.get_str("anchor.overflow_policy"), "archive_lru")
        self.assertEqual(store.get_str("concept.promote_edge_type"), "related")
        self.assertEqual(store.get_int("concept.promote_min_refs"), 2)
        self.assertEqual(store.get_int("search.related.max_iters"), 64)
        self.assertTrue(store.get_bool("retrieval.writeback_terms_enabled"))
        self.assertTrue(store.get_bool("retrieval.writeback_terms_first_round_enabled"))
        self.assertFalse(store.get_bool("capture.log_layer"))
        self.assertEqual(store.alerts, ())

    def test_v512_registry_contract_changes(self):
        self.assertEqual(self.document["registry_version"], "1.2.0")
        self.assertEqual(len(self.by_key), 238)
        anchor = {
            "anchor.max_per_session": 256,
            "anchor.max_per_ide": 16,
            "anchor.max_per_global": 8,
            "anchor.create_rate_per_day": 50,
        }
        for key, default in anchor.items():
            spec = self.by_key[key]
            self.assertEqual(spec["default"], default, key)
            self.assertEqual(spec["reloadable"], "hot", key)
            self.assertTrue(spec["overridable"], key)
            self.assertTrue(spec["v1_active"], key)
        rate = self.by_key["anchor.create_rate_per_day"]
        for token in ("全库每日新建锚点告警阈值", "场景/会话/IDE/全局合计", "UTC", "只追加告警不拒绝"):
            self.assertIn(token, rate["description"])
        for key, token in (
            ("anchor.max_per_session", "256"),
            ("anchor.max_per_ide", "16"),
            ("anchor.max_per_global", "8"),
        ):
            self.assertIn(token, self.by_key[key]["description"], key)

        overflow = self.by_key["anchor.overflow_policy"]
        self.assertEqual(overflow["default"], "archive_lru")
        self.assertEqual(overflow["constraints"], {"enum": ["archive_lru"]})
        self.assertEqual(overflow["contract_constraints"], "enum(archive_lru)")
        self.assertEqual(overflow["reloadable"], "hot")
        self.assertFalse(overflow.get("calibratable", False))
        check_value(overflow, "archive_lru")
        with self.assertRaises(ConstraintViolation):
            check_value(overflow, "reject_new")

        host = self.by_key["anchor.host_auto_create_enabled"]
        self.assertEqual(host["group"], "anchor")
        self.assertEqual(host["type"], "boolean")
        self.assertIs(host["default"], True)
        self.assertEqual(host["constraints"], {})
        self.assertEqual(host["contract_constraints"], "true|false")
        self.assertEqual(host["reloadable"], "hot")
        self.assertEqual(host["status"], "initial")
        self.assertTrue(host["v1_active"])
        self.assertTrue(host["overridable"])
        self.assertTrue(host.get("wired", True))
        self.assertFalse(host.get("calibratable", False))
        for token in ("IDE/全局", "kill switch", "只停 IDE/全局新建", "不删除已有锚点"):
            self.assertIn(token, host["description"])
        check_value(host, True)
        check_value(host, False)
        for invalid in (1, "false", None):
            with self.subTest(key=host["key"], value=invalid):
                with self.assertRaises(ConstraintViolation):
                    check_value(host, invalid)

        edge = self.by_key["concept.promote_edge_type"]
        self.assertEqual(edge["default"], "related")
        self.assertEqual(edge["constraints"], {"enum": ["related", "none"]})
        self.assertEqual(edge["contract_constraints"], "enum(related,none)")
        self.assertEqual(edge["reloadable"], "hot")
        self.assertTrue(edge["overridable"])
        for valid in ("related", "none"):
            check_value(edge, valid)
        for invalid in ("structural", "term", ""):
            with self.subTest(key=edge["key"], value=invalid):
                with self.assertRaises(ConstraintViolation):
                    check_value(edge, invalid)
        refs = self.by_key["concept.promote_min_refs"]
        self.assertEqual(refs["default"], 2)
        self.assertEqual(refs["constraints"], {"min": 2, "max": 20})
        self.assertEqual(refs["reloadable"], "hot")
        for valid in (2, 20):
            check_value(refs, valid)
        for invalid in (1, 21):
            with self.subTest(key=refs["key"], value=invalid):
                with self.assertRaises(ConstraintViolation):
                    check_value(refs, invalid)

        for key, tokens in (
            ("retrieval.writeback_terms_enabled", ("默认开", "首轮与完整档")),
            ("retrieval.writeback_terms_first_round_enabled", ("默认开", "首轮也运行", "长期口径")),
        ):
            spec = self.by_key[key]
            self.assertIs(spec["default"], True, key)
            self.assertEqual(spec["reloadable"], "hot", key)
            self.assertTrue(spec["overridable"], key)
            self.assertNotIn("暂定", spec["description"], key)
            self.assertNotIn("M-160", spec["description"], key)
            for token in tokens:
                self.assertIn(token, spec["description"], key)

        iters = self.by_key["search.related.max_iters"]
        self.assertEqual(iters["default"], 64)
        self.assertIs(type(iters["default"]), int)
        self.assertEqual(iters["constraints"], {"min": 1, "max": 200})
        self.assertEqual(iters["contract_constraints"], "1..200")
        self.assertEqual(iters["reloadable"], "hot")
        self.assertTrue(iters["overridable"])
        self.assertTrue(iters["v1_active"])
        for token in ("固定为 64", "不按运行参数派生"):
            self.assertIn(token, iters["description"])
        for valid in (1, 64, 200):
            check_value(iters, valid)
        for invalid in (0, 201, True, 64.0):
            with self.subTest(key=iters["key"], value=invalid):
                with self.assertRaises(ConstraintViolation):
                    check_value(iters, invalid)

        retired = self.by_key["capture.log_layer"]
        self.assertEqual(retired["type"], "boolean")
        self.assertIs(retired["default"], False)
        self.assertEqual(retired["status"], "initial")
        self.assertTrue(retired["v1_active"])
        self.assertTrue(retired["overridable"])
        self.assertEqual(retired["reloadable"], "hot")
        for token in ("已退役", "deprecated", "迁移输入", "默认值保持 false"):
            self.assertIn(token, retired["description"])
        check_value(retired, False)

    def test_v512_synthetic_overrides_read_back(self):
        overrides = {
            "anchor.max_per_session": 300,
            "anchor.max_per_ide": 20,
            "anchor.max_per_global": 10,
            "anchor.create_rate_per_day": 60,
            "anchor.host_auto_create_enabled": False,
            "anchor.overflow_policy": "archive_lru",
            "concept.promote_edge_type": "none",
            "concept.promote_min_refs": 3,
            "retrieval.writeback_terms_enabled": False,
            "retrieval.writeback_terms_first_round_enabled": False,
            "search.related.max_iters": 128,
            "capture.log_layer": True,
        }
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "parameters.json"
            path.write_text(
                json.dumps({"schema_version": 1, "overrides": overrides}),
                encoding="utf-8",
            )
            store = ParameterStore(path)
            self.assertEqual(store.alerts, ())
            for key, value in overrides.items():
                with self.subTest(key=key):
                    self.assertEqual(store.get(key), value)

    def test_unknown_key_is_rejected_and_all_registered_keys_are_active(self):
        store = ParameterStore()
        with self.assertRaises(ParameterError) as ctx:
            store.get("no.such.key")
        self.assertEqual(ctx.exception.code, "PARAM_UNKNOWN_KEY")
        self.assertEqual(set(store.active_keys()), set(self.by_key))
        for key in ("scene.cross_scene_weight_factor", "edge.silent_zero_threshold"):
            store.get(key)
