"""Semantic degradation, circuit breaker, automatic recovery and non-blocking writes."""

from __future__ import annotations

import unittest

from tests.m1_memory_core.retrieval_test_support import (
    FakeEmbedder,
    make_node,
    make_stack,
)


class DegradationTests(unittest.TestCase):
    def _assert_degraded(self, stack, result, reason: str) -> None:
        self.assertFalse(result["empty"])
        self.assertEqual(result["retrieval"]["modes_used"], ["keyword"])
        self.assertEqual(result["retrieval"]["modes_requested"], ["keyword", "semantic"])
        self.assertTrue(result["retrieval"]["degraded"])
        self.assertEqual(result["retrieval"]["degraded_from"], ["semantic"])
        self.assertEqual(result["retrieval"]["degraded_reason_code"], reason)
        self.assertEqual(result["matches"][0]["hit_channels"], ["keyword"])
        self.assertGreaterEqual(stack.service.observations()["degraded_queries"], 1)

    def _single_node_stack(self, embedder, overrides=None):
        stack = make_stack(self, embedder=embedder, overrides=overrides)
        make_node(
            stack.engine,
            title="关键词节点",
            body="关键词内容",
            scene_id=stack.scene_id,
        )
        return stack

    def test_absent_and_warming_models_degrade_keyword_only(self) -> None:
        for embedder in (
            None,
            FakeEmbedder(state="absent"),
            FakeEmbedder(state="warming"),
        ):
            stack = self._single_node_stack(embedder)
            result = stack.service.query(stack.scene_id, "关键词")
            self._assert_degraded(stack, result, "embedding_not_ready")

    def test_failed_status_reason_mapping(self) -> None:
        cases = (
            ("download_failed", "embedding_download_failed"),
            ("embedding_load_failed", "embedding_load_failed"),
            ("load_failed", "embedding_load_failed"),
            ("something_weird", "embedding_load_failed"),
        )
        for code, expected in cases:
            stack = self._single_node_stack(
                FakeEmbedder(state="failed", reason_code=code)
            )
            result = stack.service.query(stack.scene_id, "关键词")
            self._assert_degraded(stack, result, expected)
        stack = self._single_node_stack(
            FakeEmbedder(status_error=RuntimeError("status broken"))
        )
        result = stack.service.query(stack.scene_id, "关键词")
        self._assert_degraded(stack, result, "embedding_load_failed")

    def test_inference_error_wrong_dimension_and_timeout(self) -> None:
        stack = self._single_node_stack(
            FakeEmbedder(query_error=RuntimeError("inference failed"))
        )
        self._assert_degraded(
            stack,
            stack.service.query(stack.scene_id, "关键词"),
            "embedding_inference_error",
        )
        stack = self._single_node_stack(FakeEmbedder(query_vector=[1.0, 2.0, 3.0]))
        self._assert_degraded(
            stack,
            stack.service.query(stack.scene_id, "关键词"),
            "embedding_inference_error",
        )
        stack = self._single_node_stack(
            FakeEmbedder(delay=0.25),
            overrides={"search.semantic.query_timeout_ms": 50},
        )
        self._assert_degraded(
            stack,
            stack.service.query(stack.scene_id, "关键词"),
            "embedding_timeout",
        )

    def test_config_disabled_is_not_degraded(self) -> None:
        stack = self._single_node_stack(
            None, overrides={"search.semantic.enabled": False}
        )
        result = stack.service.query(stack.scene_id, "关键词")
        self.assertFalse(result["empty"])
        self.assertEqual(result["retrieval"]["modes_requested"], ["keyword"])
        self.assertEqual(result["retrieval"]["modes_used"], ["keyword"])
        self.assertFalse(result["retrieval"]["degraded"])
        self.assertEqual(result["retrieval"]["degraded_from"], [])
        self.assertIsNone(result["retrieval"]["degraded_reason_code"])

    def test_circuit_opens_then_recovers_after_cooldown(self) -> None:
        embedder = FakeEmbedder(
            query_error=RuntimeError("boom"),
            query_vector=[1.0, 0.0],
            default_vector=[1.0, 0.0],
        )
        stack = self._single_node_stack(
            embedder,
            overrides={
                "model.embedding.circuit.failure_threshold": 2,
                "model.embedding.circuit.cooldown_ms": 100,
            },
        )
        first = stack.service.query(stack.scene_id, "关键词")
        self._assert_degraded(stack, first, "embedding_inference_error")
        second = stack.service.query(stack.scene_id, "关键词")
        self._assert_degraded(stack, second, "embedding_inference_error")
        calls_before = embedder.embed_query_calls
        third = stack.service.query(stack.scene_id, "关键词")
        self._assert_degraded(stack, third, "embedding_circuit_open")
        self.assertEqual(embedder.embed_query_calls, calls_before)
        embedder.query_error = None
        stack.clock.advance(milliseconds=150)
        recovered = stack.service.query(stack.scene_id, "关键词")
        self.assertFalse(recovered["retrieval"]["degraded"])
        self.assertEqual(
            recovered["retrieval"]["modes_used"], ["keyword", "semantic"]
        )
        self.assertEqual(recovered["retrieval"]["degraded_from"], [])
        self.assertIsNone(recovered["retrieval"]["degraded_reason_code"])
        channels = [item["hit_channels"] for item in recovered["matches"]]
        self.assertTrue(any("semantic" in item for item in channels))

    def test_model_recovery_restores_semantic_without_restart(self) -> None:
        embedder = FakeEmbedder(
            state="failed",
            reason_code="embedding_download_failed",
            query_vector=[1.0, 0.0],
            default_vector=[1.0, 0.0],
        )
        stack = self._single_node_stack(embedder)
        degraded = stack.service.query(stack.scene_id, "关键词")
        self._assert_degraded(stack, degraded, "embedding_download_failed")
        embedder.state = "ready"
        embedder.reason_code = None
        recovered = stack.service.query(stack.scene_id, "关键词")
        self.assertFalse(recovered["retrieval"]["degraded"])
        self.assertEqual(
            recovered["retrieval"]["modes_used"], ["keyword", "semantic"]
        )
        match = next(
            item
            for item in recovered["matches"]
            if any("semantic" in channel for channel in item["hit_channels"])
        )
        self.assertIn("semantic", match["hit_channels"])

    def test_model_state_never_blocks_keyword_or_write(self) -> None:
        embedder = FakeEmbedder(query_error=RuntimeError("model down"))
        stack = self._single_node_stack(embedder)
        degraded = stack.service.query(stack.scene_id, "关键词")
        self._assert_degraded(stack, degraded, "embedding_inference_error")
        created = make_node(
            stack.engine,
            title="模型故障时新增",
            body="写入不应等待模型",
            scene_id=stack.scene_id,
        )
        result = stack.service.query(stack.scene_id, "模型故障时新增")
        self.assertFalse(result["empty"])
        self.assertIn(created.id, [item["node_id"] for item in result["matches"]])
        self.assertTrue(result["retrieval"]["degraded"])

    def test_backfill_failure_does_not_break_search_or_claim_semantic(self) -> None:
        embedder = FakeEmbedder(
            docs_error=RuntimeError("batch embedding failed"),
            query_vector=[1.0, 0.0],
        )
        stack = self._single_node_stack(embedder)
        result = stack.service.query(stack.scene_id, "关键词")
        self.assertFalse(result["empty"])
        self.assertFalse(result["retrieval"]["degraded"])
        self.assertEqual(
            result["retrieval"]["modes_used"], ["keyword", "semantic"]
        )
        self.assertGreaterEqual(stack.service.observations()["backfill_failures"], 1)
        self.assertTrue(
            all(item["hit_channels"] == ["keyword"] for item in result["matches"])
        )
        embedder.docs_error = None
        embedder.default_vector = [1.0, 0.0]
        recovered = stack.service.query(stack.scene_id, "关键词")
        self.assertTrue(
            any("semantic" in item["hit_channels"] for item in recovered["matches"])
        )


if __name__ == "__main__":
    unittest.main()
