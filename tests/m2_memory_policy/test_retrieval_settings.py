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
        }
        for attribute, key in mapping.items():
            self.assertEqual(getattr(settings, attribute), store.get(key), attribute)
        self.assertIsNone(settings.cross_scene_weight_factor)
        with self.assertRaises(ParameterError) as ctx:
            store.get("scene.cross_scene_weight_factor")
        self.assertEqual(ctx.exception.code, "PARAM_NOT_V1_ACTIVE")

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
        self.assertIsNone(settings.cross_scene_weight_factor)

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
