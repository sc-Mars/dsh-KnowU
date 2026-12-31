"""Retrieval settings loader: defaults, overrides, inactive-key discipline."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from m1_memory_core.retrieval import RetrievalError, RetrievalSettings
from m2_memory_policy.parameters import ParameterError, ParameterStore
from m2_memory_policy.retrieval import load_retrieval_settings
from tests.m1_memory_core.retrieval_test_support import load_settings


class RetrievalSettingsLoaderTests(unittest.TestCase):
    def _load(self, overrides=None):
        root = Path(tempfile.mkdtemp(prefix="knowu-retrieval-settings-"))
        self.addCleanup(lambda: __import__("shutil").rmtree(root, ignore_errors=True))
        if overrides is None:
            return load_retrieval_settings(ParameterStore())
        path = root / "overrides.json"
        path.write_text(
            json.dumps({"schema_version": 1, "overrides": overrides}), encoding="utf-8"
        )
        store = ParameterStore(path)
        try:
            return load_retrieval_settings(store)
        finally:
            store.close()

    def test_defaults_match_registry_values(self) -> None:
        store = ParameterStore()
        settings = load_retrieval_settings(store)
        mapping = {
            "semantic_enabled": "search.semantic.enabled",
            "result_top_k": "search.result.top_k",
            "max_result_top_k": "search.result.max_top_k",
            "candidate_top_k": "search.candidate.top_k",
            "keyword_weight": "search.fusion.keyword_weight",
            "semantic_weight": "search.fusion.semantic_weight",
            "min_similarity": "search.semantic.min_similarity",
            "query_timeout_ms": "search.semantic.query_timeout_ms",
            "embed_batch_size": "search.semantic.embed_batch_size",
            "backfill_batch_size": "search.semantic.backfill_batch_size",
            "snippet_head_chars": "search.snippet.head_chars",
            "snippet_tail_chars": "search.snippet.tail_chars",
            "action_window_seconds": "search.action.window_seconds",
            "pending_window_seconds": "search.feedback.pending_window_seconds",
            "hint_max_pending": "search.feedback.hint_max_pending",
            "counter_query_enabled": "search.feedback.counter_query_enabled",
            "reference_slice_max_chars": "reference.slice.max_chars",
            "prefer_natural_boundary": "reference.slice.prefer_natural_boundary",
            "verify_host": "reference.readback.verify_host",
            "host_timeout_ms": "reference.readback.host_timeout_ms",
            "rebuild_batch_size": "reference.index.rebuild_batch_size",
            "anchor_exclusion_enabled": "inject.anchor_exclusion_enabled",
            "model_id": "model.embedding.model_id",
            "model_revision": "model.embedding.revision",
            "model_precision": "model.embedding.precision",
            "model_dim": "model.embedding.dim",
            "model_manifest_file": "model.embedding.manifest_file",
            "embedding_failure_threshold": "model.embedding.circuit.failure_threshold",
            "embedding_cooldown_ms": "model.embedding.circuit.cooldown_ms",
            "embedding_probe_interval_ms": "model.embedding.probe_interval_ms",
            "embedding_batch_timeout_ms": "model.embedding.read_timeout_ms",
            "exposure_window_seconds": "feedback.exposure.window_seconds",
            "exposure_max_ids": "feedback.exposure.max_ids",
            "feedback_idempotency_window_seconds": "feedback.idempotency_window_seconds",
            "feedback_rate_limit_max_requests": "feedback.rate_limit.max_requests",
            "feedback_rate_limit_window_seconds": "feedback.rate_limit.window_seconds",
            "feedback_max_ids_per_request": "feedback.max_ids_per_request",
            "cross_scene_weight_factor": "scene.cross_scene_weight_factor",
            "keyword_enabled": "search.keyword.enabled",
            "keyword_timeout_ms": "search.keyword.timeout_ms",
            "time_enabled": "search.time.enabled",
            "time_window_days": "search.time.window_days",
            "time_decay_per_day": "search.time.decay_per_day",
            "structural_enabled": "search.structural.enabled",
            "structural_max_depth": "search.structural.max_depth",
            "structural_max_display_paths": "search.structural.max_display_paths",
            "structural_up_weight": "edge.structural.up_weight",
            "structural_down_weight": "edge.structural.down_weight",
            "time_weight": "search.fusion.time_weight",
            "structural_weight": "search.fusion.structural_weight",
            "supersede_search_enabled": "supersede_search.enabled",
            "supersede_search_max_hops": "supersede_search.max_hops",
            "scene_route_enabled": "scene.route.enabled",
            "scene_route_max_fused_scenes": "scene.route.max_fused_scenes",
            "scene_route_current_session_weight": "scene.route.current_session_weight",
            "scene_route_cross_scene_enabled": "scene.route.cross_scene_enabled",
            "query_opt_enabled": "search.query_opt.enabled",
            "query_opt_observe": "search.query_opt.observe",
            "query_opt_extract_enabled": "search.query_opt.extract_enabled",
            "query_opt_max_rewrites": "search.query_opt.max_rewrites",
            "query_opt_max_terms": "search.query_opt.max_terms",
            "query_opt_per_term_top_k": "search.query_opt.per_term_top_k",
            "rrf_k": "search.rrf.k",
        }
        for attribute, key in mapping.items():
            self.assertEqual(getattr(settings, attribute), store.get(key), attribute)
        # v5.1 T-1831 wires scene.cross_scene_weight_factor (registry default 0.8).
        self.assertEqual(store.get("scene.cross_scene_weight_factor"), 0.8)
        self.assertEqual(settings.cross_scene_weight_factor, 0.8)
        self.assertEqual(
            settings.query_opt_task_fields, tuple(store.get("search.query_opt.task_fields"))
        )

    def test_overrides_are_injected_into_settings(self) -> None:
        settings = self._load(
            {
                "search.semantic.enabled": False,
                "search.result.top_k": 3,
                "search.result.max_top_k": 12,
                "search.candidate.top_k": 8,
                "search.fusion.keyword_weight": 0.25,
                "search.fusion.semantic_weight": 1.5,
                "search.semantic.min_similarity": 0.6,
                "search.snippet.head_chars": 11,
                "search.snippet.tail_chars": 7,
                "search.feedback.hint_max_pending": 4,
                "reference.slice.max_chars": 120,
                "reference.readback.verify_host": False,
                "inject.anchor_exclusion_enabled": False,
                "feedback.rate_limit.max_requests": 9,
                "search.keyword.enabled": False,
                "search.time.enabled": False,
                "search.time.window_days": 7,
                "search.time.decay_per_day": 0.05,
                "search.fusion.time_weight": 0.4,
                "search.fusion.structural_weight": 0.2,
                "search.structural.enabled": False,
                "search.structural.max_depth": 2,
                "search.structural.max_display_paths": 4,
                "edge.structural.up_weight": 0.6,
                "edge.structural.down_weight": 0.4,
                "supersede_search.enabled": True,
                "supersede_search.max_hops": 5,
                "scene.route.enabled": False,
                "scene.route.max_fused_scenes": 2,
                "scene.route.current_session_weight": 0.5,
                "scene.route.cross_scene_enabled": False,
                "scene.cross_scene_weight_factor": 0.5,
                "search.query_opt.enabled": True,
                "search.query_opt.observe": False,
                "search.query_opt.extract_enabled": False,
                "search.query_opt.max_rewrites": 4,
                "search.query_opt.max_terms": 6,
                "search.query_opt.per_term_top_k": 5,
                "search.query_opt.task_fields": ["意图", "对象"],
                "search.rrf.k": 10,
            }
        )
        self.assertFalse(settings.semantic_enabled)
        self.assertEqual(settings.result_top_k, 3)
        self.assertEqual(settings.max_result_top_k, 12)
        self.assertEqual(settings.candidate_top_k, 8)
        self.assertEqual(settings.keyword_weight, 0.25)
        self.assertEqual(settings.semantic_weight, 1.5)
        self.assertEqual(settings.min_similarity, 0.6)
        self.assertEqual(settings.snippet_head_chars, 11)
        self.assertEqual(settings.snippet_tail_chars, 7)
        self.assertEqual(settings.hint_max_pending, 4)
        self.assertEqual(settings.reference_slice_max_chars, 120)
        self.assertFalse(settings.verify_host)
        self.assertFalse(settings.anchor_exclusion_enabled)
        self.assertEqual(settings.feedback_rate_limit_max_requests, 9)
        self.assertEqual(settings.cross_scene_weight_factor, 0.5)
        self.assertFalse(settings.keyword_enabled)
        self.assertFalse(settings.time_enabled)
        self.assertEqual(settings.time_window_days, 7)
        self.assertEqual(settings.time_decay_per_day, 0.05)
        self.assertEqual(settings.time_weight, 0.4)
        self.assertEqual(settings.structural_weight, 0.2)
        self.assertFalse(settings.structural_enabled)
        self.assertEqual(settings.structural_max_depth, 2)
        self.assertEqual(settings.structural_max_display_paths, 4)
        self.assertEqual(settings.structural_up_weight, 0.6)
        self.assertEqual(settings.structural_down_weight, 0.4)
        self.assertTrue(settings.supersede_search_enabled)
        self.assertEqual(settings.supersede_search_max_hops, 5)
        self.assertFalse(settings.scene_route_enabled)
        self.assertEqual(settings.scene_route_max_fused_scenes, 2)
        self.assertEqual(settings.scene_route_current_session_weight, 0.5)
        self.assertFalse(settings.scene_route_cross_scene_enabled)
        self.assertTrue(settings.query_opt_enabled)
        self.assertFalse(settings.query_opt_observe)
        self.assertFalse(settings.query_opt_extract_enabled)
        self.assertEqual(settings.query_opt_max_rewrites, 4)
        self.assertEqual(settings.query_opt_max_terms, 6)
        self.assertEqual(settings.query_opt_per_term_top_k, 5)
        self.assertEqual(settings.query_opt_task_fields, ("意图", "对象"))
        self.assertEqual(settings.rrf_k, 10)

    def test_cross_key_and_range_violations_fail_at_load(self) -> None:
        with self.assertRaises(ParameterError):
            self._load({"search.result.top_k": 5, "search.candidate.top_k": 2})
        with self.assertRaises(ParameterError):
            self._load({"search.fusion.keyword_weight": -1})
        with self.assertRaises(ParameterError):
            self._load({"search.semantic.min_similarity": 1.5})
        with self.assertRaises(ParameterError):
            self._load({"model.embedding.dim": 0})


class SettingsValidationTests(unittest.TestCase):
    def test_settings_validates_weights_and_top_k(self) -> None:
        settings = load_settings()
        self.assertIsInstance(settings, RetrievalSettings)
        import dataclasses

        with self.assertRaises(ValueError):
            dataclasses.replace(settings, keyword_weight=-1.0)
        with self.assertRaises(ValueError):
            dataclasses.replace(settings, candidate_top_k=1, result_top_k=2)
        with self.assertRaises(ValueError):
            dataclasses.replace(settings, max_result_top_k=1, result_top_k=2)

    def test_retrieval_error_envelope_shape(self) -> None:
        error = RetrievalError("invalid_query", "empty", {"query_id": "qid_x"})
        self.assertEqual(
            error.to_error(),
            {"code": "invalid_query", "message": "empty", "details": {"query_id": "qid_x"}},
        )


if __name__ == "__main__":
    unittest.main()
