# -*- coding: utf-8 -*-
"""v5.1.2 E4 (T-1865): helped observability D1-D10 regressions.

Every test builds an isolated TemporaryDirectory bank; no user data is touched.
Additive receipt fields (weight_before/weight_after/weight_cap/weight_saturated/
weight_delta + top-level not_effective_reasons) are response-only: feedback_events
rows and their channel_deltas JSON stay byte-compatible with the pre-E4 ledger.
"""

from __future__ import annotations

import json
import math
import shutil
import tempfile
import unittest
import uuid
from dataclasses import replace
from pathlib import Path
from unittest import mock

from m1_memory_core.retrieval import RetrievalService
from m1_memory_core.retrieval.assoc import (
    RelatedExpansionAdapter,
    config_from_parameters,
    run_damping,
)
from m1_memory_core.storage import Actor, RelatedDeltaSpec, StorageError
from m1_memory_core.storage.pure import compose_related_weight
from m2_memory_policy.feedback import compute_g_t, replay_feedback_ledger
from m2_memory_policy.retrieval import load_retrieval_settings
from m2_memory_policy.write import WriteFeedbackPort
from m4_channels_hosts.mcp import McpServer
from tests.m2_memory_policy.write_test_support import (
    BankFixture,
    base_request,
    bind_scene,
    make_actor,
)
from tests.m4_channels_hosts.support import free_port, test_caller

KEY = "HELPKW7788"
SEED = {"kind": "event", "event_id": "e4-seed"}
WEIGHT_KEYS = ("weight_before", "weight_after", "weight_cap", "weight_saturated", "weight_delta")
BASE_OVERRIDES = {
    "model.embedding.dim": 2,
    "search.semantic.enabled": False,
    "search.time.enabled": False,
    "search.structural.enabled": False,
}


class _Harness:
    """Isolated helped graph: A seed (matches KEY), B/C related targets, D unrelated."""

    def __init__(self, overrides: dict | None = None) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="knowu-v512-e4-")
        self.root = Path(self._tmp.name)
        self.overrides = dict(BASE_OVERRIDES)
        self.overrides.update(overrides or {})
        self.fx = BankFixture(self.root, dict(self.overrides))
        self.engine = self.fx.engine
        self.store = self.fx.store
        self.actor = make_actor()
        self.scene = bind_scene(self.engine, "C:/work/v512-e4-helped")
        self.retrieval: RetrievalService | None = None
        self.nodes: dict[str, str] = {}
        self.edges: dict[str, str] = {}

    def close(self) -> None:
        try:
            self.fx.close()
        except Exception:  # noqa: BLE001 - cleanup is best effort
            pass
        try:
            self._tmp.cleanup()
        except Exception:  # noqa: BLE001
            pass

    def save(self, title: str, body: str) -> str:
        receipt = self.fx.service.save(base_request(scene_id=self.scene, title=title, body=body), actor=self.actor)
        assert receipt.get("ok"), receipt
        return receipt["node_id"]

    def build_retrieval(self) -> RetrievalService:
        self.retrieval = RetrievalService(
            self.engine,
            load_retrieval_settings(self.store),
            related_port=RelatedExpansionAdapter(self.engine, self.store),
            feedback_port=WriteFeedbackPort(self.fx.service, self.actor),
        )
        return self.retrieval

    def main_graph(self) -> dict:
        """A-B P=0.15 (3 rounds), A-C P=0.05 (1 round); D has no edges."""
        self.nodes["A"] = self.save(
            "种子甲说明", "%s 是本次受控查询的唯一种子词，用于核验相关边权重贡献。" % KEY
        )
        self.nodes["B"] = self.save(
            "目标乙说明", "目标乙的正文只讨论自身结论，不包含任何检索种子标记。"
        )
        self.nodes["C"] = self.save(
            "其他丙说明", "其他丙的正文与目标乙不同，用于分流扩散能量。"
        )
        self.nodes["D"] = self.save(
            "无关丁说明", "无关丁不连边，也不包含检索种子标记。"
        )
        a, b, c = self.nodes["A"], self.nodes["B"], self.nodes["C"]
        for index in range(3):
            self.fx.service.apply_retrieval_p_links(
                "qid-e4-setup-ab-%d" % index, [[a, b]], actor=self.actor
            )
        self.fx.service.apply_retrieval_p_links("qid-e4-setup-ac-0", [[a, c]], actor=self.actor)
        self.edges["AB"] = self.engine.edges.get_related_between(a, b).id
        self.edges["AC"] = self.engine.edges.get_related_between(a, c).id
        self.build_retrieval()
        return self.nodes

    def seed_rises_graph(self) -> dict:
        """A-B P=0.05 (1 round) and A-C P=0.15 (3 rounds): helped A shifts share to B."""
        self.nodes["A"] = self.save(
            "种子甲说明", "%s 是本次受控查询的唯一种子词，用于核验相关边权重贡献。" % KEY
        )
        self.nodes["B"] = self.save(
            "目标乙说明", "目标乙的正文只讨论自身结论，不包含任何检索种子标记。"
        )
        self.nodes["C"] = self.save(
            "其他丙说明", "其他丙的正文与目标乙不同，用于分流扩散能量。"
        )
        a, b, c = self.nodes["A"], self.nodes["B"], self.nodes["C"]
        self.fx.service.apply_retrieval_p_links("qid-e4-rise-ab-0", [[a, b]], actor=self.actor)
        for index in range(3):
            self.fx.service.apply_retrieval_p_links(
                "qid-e4-rise-ac-%d" % index, [[a, c]], actor=self.actor
            )
        self.edges["AB"] = self.engine.edges.get_related_between(a, b).id
        self.edges["AC"] = self.engine.edges.get_related_between(a, c).id
        self.build_retrieval()
        return self.nodes

    def snapshot(self, edge_id: str) -> dict:
        snap = self.engine.edges.get_snapshot(edge_id, self.engine.edge_params)
        return {"u": float(snap.u), "a": float(snap.a), "p": float(snap.p), "weight": float(snap.weight)}

    def helped(self, event_id: str, used: list[str], **extra) -> dict:
        event = {
            "feedback_event_id": event_id,
            "tier": "T2",
            "used": list(used),
            "unused": [],
            "rejected": [],
        }
        event.update(extra)
        return self.fx.service.apply_feedback(event, actor=self.actor)

    def query(self, **kwargs) -> dict:
        assert self.retrieval is not None
        return self.retrieval.query(self.scene, KEY, read_only=True, **kwargs)

    def reopen(self) -> None:
        self.fx.close()
        self.fx = BankFixture(self.root, dict(self.overrides))
        self.engine = self.fx.engine
        self.store = self.fx.store
        self.actor = make_actor()
        self.build_retrieval()

    def adapter_weights(self, seed_id: str, target_id: str) -> list[float]:
        result = RelatedExpansionAdapter(self.engine, self.store).propagate(
            query="",
            seeds={seed_id: 1.0},
            graph_nodes=list(self.engine.nodes.list(status="active")),
            anchor_exclusion_enabled=False,
            query_id="qid-e4-adapter",
        )
        candidate = next((item for item in result["candidates"] if item["node_id"] == target_id), None)
        assert candidate is not None, result
        return [float(weight) for weight in candidate.get("edge_weights") or []]


def _match(result: dict, node_id: str) -> dict:
    return next(item for item in result["matches"] if item["node_id"] == node_id)


def _related(result: dict, node_id: str) -> float:
    return float(_match(result, node_id)["score_components"]["related"])


def _score(result: dict, node_id: str) -> float:
    return float(_match(result, node_id)["score"])


def _delta_for(receipt: dict, edge_id: str, channel: str = "U") -> dict:
    return next(
        item
        for item in receipt["channel_deltas"]
        if item["edge_id"] == edge_id and item["channel"] == channel
    )


class HelpedObservabilityTests(unittest.TestCase):
    maxDiff = None

    def harness(self, overrides: dict | None = None) -> _Harness:
        harness = _Harness(overrides)
        self.addCleanup(harness.close)
        return harness

    def assert_weight_fields(self, delta: dict) -> None:
        for key in ("weight_before", "weight_after", "weight_cap", "weight_delta"):
            self.assertIsInstance(delta[key], float, (key, delta))
            self.assertFalse(isinstance(delta[key], bool))
            self.assertTrue(math.isfinite(delta[key]))
        self.assertIsInstance(delta["weight_saturated"], bool)
        self.assertAlmostEqual(
            delta["weight_delta"], delta["weight_after"] - delta["weight_before"], places=12
        )

    # ------------------------------------------------------------------ D1
    def test_d1_unsaturated_target_edge_ledger_weight_gt_and_query_rise(self) -> None:
        h = self.harness()
        h.main_graph()
        a, b = h.nodes["A"], h.nodes["B"]
        ab_id, ac_id = h.edges["AB"], h.edges["AC"]

        snap_ab0, snap_ac0 = h.snapshot(ab_id), h.snapshot(ac_id)
        self.assertAlmostEqual(snap_ab0["weight"], 0.8 * 0.9 * 0.15, places=12)
        self.assertAlmostEqual(snap_ac0["weight"], 0.8 * 0.9 * 0.05, places=12)
        self.assertEqual(len(h.engine.feedback.list()), 0)
        self.assertAlmostEqual(compute_g_t(h.engine)["g_t"], 0.0, places=12)

        before = h.query()
        b_related0 = _related(before, b)
        b_score0 = _score(before, b)
        self.assertAlmostEqual(_score(before, a), 0.5, places=12)
        self.assertEqual(_related(before, a), 0.0)

        receipt = h.helped("e4-d1-b", [b])
        delta = _delta_for(receipt, ab_id)
        self.assertTrue(delta["applied"])
        self.assertEqual(delta["direction"], "+")
        self.assertEqual(delta["channel"], "U")
        self.assertAlmostEqual(delta["before"], 0.0, places=12)
        self.assertAlmostEqual(delta["after"], 0.06, places=12)
        self.assert_weight_fields(delta)
        self.assertAlmostEqual(delta["weight_before"], 0.8 * min(1.0, 0.9 * (0.0 + 0.0 + 0.15)), places=12)
        self.assertAlmostEqual(
            delta["weight_after"],
            0.8 * min(1.0, 0.9 * (0.06 + 0.0 + 0.15)),
            places=12,
        )
        self.assertGreater(delta["weight_after"], delta["weight_before"])
        self.assertAlmostEqual(delta["weight_cap"], 0.8, places=12)
        self.assertFalse(delta["weight_saturated"])
        self.assertEqual(receipt["not_effective_reasons"], {})
        self.assertEqual(receipt["edges_strengthened"], 1)
        self.assertTrue(receipt["ok"])

        snap_ab1, snap_ac1 = h.snapshot(ab_id), h.snapshot(ac_id)
        self.assertAlmostEqual(snap_ab1["u"], snap_ab0["u"] + 0.06, places=9)
        self.assertAlmostEqual(snap_ab1["weight"], 0.8 * min(1.0, 0.9 * (snap_ab1["u"] + snap_ab1["a"] + snap_ab1["p"])), places=12)
        self.assertGreater(snap_ab1["weight"], snap_ab0["weight"])
        self.assertEqual(snap_ac1, snap_ac0)

        rows = h.engine.feedback.list()
        self.assertEqual(len(rows), 1)
        row = rows[0]
        self.assertEqual(row["effect"], "helped")
        self.assertEqual(row["tier"], "T2")
        self.assertEqual(row["direction"], "+")
        self.assertEqual(len(row["channel_deltas"]), 1)
        ledger_delta = row["channel_deltas"][0]
        self.assertFalse(any(key.startswith("weight_") for key in ledger_delta))
        self.assertNotIn("not_effective_reasons", row)
        self.assertEqual(
            {key: value for key, value in delta.items() if key not in WEIGHT_KEYS},
            ledger_delta,
        )
        self.assertAlmostEqual(compute_g_t(h.engine)["g_t"], 0.06, places=9)

        after = h.query()
        self.assertGreater(_related(after, b), b_related0)
        self.assertGreater(_score(after, b), b_score0)
        self.assertNotEqual(_score(after, b), b_score0)
        assoc = after["retrieval"]["assoc"]
        self.assertEqual(assoc["level"], "L0")
        self.assertEqual(assoc["method"], "B")
        self.assertIsInstance(assoc["residual"], float)
        self.assertLessEqual(assoc["residual"], 1e-4)

    # ------------------------------------------------------------------ D2
    def test_d2_u_cap_at_cap_no_g_t_inflation_and_reason(self) -> None:
        h = self.harness()
        h.main_graph()
        a, b = h.nodes["A"], h.nodes["B"]
        ab_id = h.edges["AB"]

        h.helped("e4-d2-a", [a])
        self.assertAlmostEqual(h.snapshot(ab_id)["u"], 0.06, places=9)
        for index in range(1, 17):
            receipt = h.helped("e4-d2-b%d" % index, [b])
            self.assertEqual(receipt["edges_strengthened"], 1, index)
            delta = _delta_for(receipt, ab_id)
            self.assertTrue(delta["applied"], index)
            self.assert_weight_fields(delta)
        snap_cap = h.snapshot(ab_id)
        self.assertAlmostEqual(snap_cap["u"], 1.0, places=9)
        self.assertAlmostEqual(snap_cap["weight"], 0.8, places=9)
        self.assertAlmostEqual(compute_g_t(h.engine)["g_t"], 1.06, places=9)

        before_count = len(h.engine.feedback.list())
        before_query = h.query()
        before_related = _related(before_query, b)
        g_before = compute_g_t(h.engine)["g_t"]

        receipt = h.helped("e4-d2-b17", [b])
        delta = _delta_for(receipt, ab_id)
        self.assertFalse(delta["applied"])
        self.assertEqual(delta["skipped_reason"], "at_cap")
        self.assertAlmostEqual(delta["magnitude"], 0.0, places=12)
        self.assertAlmostEqual(delta["before"], 1.0, places=12)
        self.assertAlmostEqual(delta["after"], 1.0, places=12)
        self.assert_weight_fields(delta)
        self.assertAlmostEqual(delta["weight_before"], 0.8, places=12)
        self.assertAlmostEqual(delta["weight_after"], 0.8, places=12)
        self.assertAlmostEqual(delta["weight_delta"], 0.0, places=12)
        self.assertFalse(delta["weight_saturated"])
        self.assertEqual(receipt["not_effective_reasons"], {"at_cap": [ab_id]})
        self.assertEqual(receipt["edges_strengthened"], 0)
        self.assertEqual(receipt["edges_weakened"], 0)

        self.assertEqual(h.snapshot(ab_id), snap_cap)
        self.assertAlmostEqual(compute_g_t(h.engine)["g_t"], g_before, places=12)
        after_query = h.query()
        self.assertEqual(_related(after_query, b), before_related)

        rows = h.engine.feedback.list()
        self.assertEqual(len(rows), before_count + 1)
        row = rows[-1]
        self.assertEqual(row["effect"], "helped")
        self.assertEqual(row["tier"], "T2")
        self.assertEqual(row["direction"], "+")
        ledger_delta = row["channel_deltas"][0]
        self.assertFalse(ledger_delta["applied"])
        self.assertEqual(ledger_delta["skipped_reason"], "at_cap")
        self.assertFalse(any(key.startswith("weight_") for key in ledger_delta))
        self.assertNotIn("not_effective_reasons", row)
        report = replay_feedback_ledger(h.engine, include_event_weights=True)
        self.assertEqual(report["verdict"], "pass", report)

    # ------------------------------------------------------------------ D3
    def test_d3_weight_cap_saturated_reason_with_u_still_effective(self) -> None:
        h = self.harness()
        a = h.save("种子甲说明", "%s 是本次受控查询的唯一种子词。" % KEY)
        b = h.save("目标乙说明", "目标乙的正文只讨论自身结论，不含检索种子标记。")
        c = h.save("其他丙说明", "其他丙的正文与目标乙不同，用于分流扩散能量。")
        ctx = h.engine.issue_context(operation_id=h.engine.id_factory.new("op"), actor=h.actor)
        ab = h.engine.edges.get_or_create_related(
            a,
            b,
            h.actor,
            ctx,
            initial_deltas=[
                RelatedDeltaSpec("A", "+", 0.7, [{"kind": "observation", "note": "e4 wcap A"}]),
                RelatedDeltaSpec("P", "+", 0.3, [SEED]),
                RelatedDeltaSpec("U", "+", 0.12, [SEED]),
            ],
        )
        ac = h.engine.edges.get_or_create_related(
            a,
            c,
            h.actor,
            h.engine.issue_context(operation_id=h.engine.id_factory.new("op"), actor=h.actor),
            initial_deltas=[RelatedDeltaSpec("P", "+", 0.05, [SEED])],
        )
        h.build_retrieval()
        before_snap = h.snapshot(ab.id)
        self.assertAlmostEqual(before_snap["u"], 0.12, places=9)
        self.assertAlmostEqual(before_snap["a"], 0.7, places=9)
        self.assertAlmostEqual(before_snap["p"], 0.3, places=9)
        self.assertAlmostEqual(before_snap["weight"], 0.8, places=12)
        self.assertLess(before_snap["u"], 1.0)
        g_before = compute_g_t(h.engine)["g_t"]
        self.assertAlmostEqual(g_before, 0.12, places=9)
        ac_before = h.snapshot(ac.id)
        query_before = h.query()
        related_before = _related(query_before, b)
        score_before = _score(query_before, b)

        receipt = h.helped("e4-d3-wcap", [b])
        delta = _delta_for(receipt, ab.id)
        self.assertTrue(delta["applied"])
        self.assertEqual(delta["direction"], "+")
        self.assertAlmostEqual(delta["before"], 0.12, places=12)
        self.assertAlmostEqual(delta["after"], 0.18, places=12)
        self.assert_weight_fields(delta)
        self.assertAlmostEqual(delta["weight_before"], 0.8, places=12)
        self.assertAlmostEqual(delta["weight_after"], 0.8, places=12)
        self.assertAlmostEqual(delta["weight_cap"], 0.8, places=12)
        self.assertAlmostEqual(delta["weight_delta"], 0.0, places=12)
        self.assertTrue(delta["weight_saturated"])
        self.assertEqual(receipt["not_effective_reasons"], {"weight_saturated": [ab.id]})
        self.assertEqual(receipt["edges_strengthened"], 1)

        after_snap = h.snapshot(ab.id)
        self.assertAlmostEqual(after_snap["u"], 0.18, places=9)
        self.assertAlmostEqual(after_snap["weight"], 0.8, places=12)
        self.assertEqual(h.snapshot(ac.id), ac_before)
        self.assertAlmostEqual(compute_g_t(h.engine)["g_t"], g_before + 0.06, places=9)
        self.assertAlmostEqual(compute_g_t(h.engine)["g_t"], 0.18, places=9)
        query_after = h.query()
        self.assertEqual(_related(query_after, b), related_before)
        self.assertEqual(_score(query_after, b), score_before)
        row = h.engine.feedback.list()[-1]
        self.assertFalse(any(key.startswith("weight_") for key in row["channel_deltas"][0]))

    # ------------------------------------------------------------------ D4
    def test_d4_seed_itself_unchanged_target_moves_with_weight(self) -> None:
        h = self.harness()
        h.seed_rises_graph()
        a, b = h.nodes["A"], h.nodes["B"]
        ab_id, ac_id = h.edges["AB"], h.edges["AC"]
        before = h.query()
        a_before = _match(before, a)
        a_components_before = dict(a_before["score_components"])
        self.assertEqual(float(a_before["score_components"]["related"]), 0.0)
        self.assertGreater(float(a_before["score_components"]["keyword"]), 0.0)
        b_related0 = _related(before, b)
        b_score0 = _score(before, b)
        snap_ab0, snap_ac0 = h.snapshot(ab_id), h.snapshot(ac_id)
        self.assertAlmostEqual(snap_ab0["weight"], 0.036, places=12)
        self.assertAlmostEqual(snap_ac0["weight"], 0.108, places=12)

        receipt = h.helped("e4-d4-a", [a])
        self.assertEqual(receipt["edges_strengthened"], 2)
        self.assertEqual(receipt["not_effective_reasons"], {})
        for edge_id in (ab_id, ac_id):
            delta = _delta_for(receipt, edge_id)
            self.assertTrue(delta["applied"])
            self.assert_weight_fields(delta)
            self.assertGreater(delta["weight_after"], delta["weight_before"])
            self.assertFalse(delta["weight_saturated"])
        snap_ab1, snap_ac1 = h.snapshot(ab_id), h.snapshot(ac_id)
        self.assertAlmostEqual(snap_ab1["u"], 0.06, places=9)
        self.assertAlmostEqual(snap_ac1["u"], 0.06, places=9)
        self.assertAlmostEqual(snap_ab1["weight"], 0.8 * 0.9 * (0.06 + 0.05), places=12)
        self.assertAlmostEqual(snap_ac1["weight"], 0.8 * 0.9 * (0.06 + 0.15), places=12)

        after = h.query()
        a_after = _match(after, a)
        self.assertAlmostEqual(float(a_after["score"]), float(a_before["score"]), places=12)
        for key, value in a_components_before.items():
            self.assertAlmostEqual(float(a_after["score_components"][key]), float(value), places=12, msg=key)
        self.assertEqual(float(a_after["score_components"]["related"]), 0.0)
        # seed A's own score does not need to rise; the reachable target B follows the weights.
        self.assertGreater(_related(after, b), b_related0)
        self.assertGreater(_score(after, b), b_score0)
        self.assertAlmostEqual(_related(after, b), _score(after, b), places=12)

    # ------------------------------------------------------------------ D5
    def test_d5_unrelated_no_incident_edges_no_used_nodes_no_path_credit(self) -> None:
        h = self.harness()
        h.main_graph()
        b, d = h.nodes["B"], h.nodes["D"]
        before = h.query()
        before_scores = {item["node_id"]: float(item["score"]) for item in before["matches"]}
        before_related = {item["node_id"]: float(item["score_components"]["related"]) for item in before["matches"]}
        g_before = compute_g_t(h.engine)["g_t"]

        receipt = h.helped("e4-d5-d", [d])
        self.assertEqual(receipt["edges_strengthened"], 0)
        self.assertEqual(receipt["edges_weakened"], 0)
        self.assertEqual(receipt["channel_deltas"], [])
        self.assertEqual(receipt["not_effective_reasons"], {"no_incident_edges": [d]})
        after = h.query()
        self.assertEqual({item["node_id"]: float(item["score"]) for item in after["matches"]}, before_scores)
        self.assertEqual(
            {item["node_id"]: float(item["score_components"]["related"]) for item in after["matches"]},
            before_related,
        )
        self.assertAlmostEqual(compute_g_t(h.engine)["g_t"], g_before, places=12)
        row = h.engine.feedback.list()[-1]
        self.assertEqual(row["effect"], "helped")
        self.assertEqual(row["used_ids"], [d])
        self.assertEqual(row["channel_deltas"], [])
        self.assertNotIn("not_effective_reasons", row)

        no_used = h.helped("e4-d5-noused", [], unused=[d])
        self.assertEqual(no_used["channel_deltas"], [])
        self.assertEqual(no_used["not_effective_reasons"], {"no_used_nodes": [d]})
        self.assertEqual(no_used["edges_strengthened"], 0)

        no_path = h.helped(
            "e4-d5-nopath",
            [],
            unused=[d],
            attribution_paths=[{"nodes": [d, b]}],
        )
        self.assertEqual(no_path["channel_deltas"], [])
        self.assertEqual(
            no_path["not_effective_reasons"], {"no_path_credit": [0], "no_used_nodes": [d]}
        )
        self.assertEqual(no_path["attribution"]["skipped_paths"][0]["reason"], "path_no_related_edges")
        self.assertAlmostEqual(compute_g_t(h.engine)["g_t"], g_before, places=12)

    # ------------------------------------------------------------------ D6
    def test_d6_single_out_edge_normalization_vs_competing_edge(self) -> None:
        # (a) L0 damping: sole out-edge weight rise cancels in the outgoing normalization.
        sole = self.harness()
        a = sole.save("种子甲说明", "%s 是本次受控查询的唯一种子词。" % KEY)
        b = sole.save("目标乙说明", "目标乙的正文只讨论自身结论，不含检索种子标记。")
        sole.nodes, sole.edges = {"A": a, "B": b}, {}
        for index in range(3):
            sole.fx.service.apply_retrieval_p_links("qid-e4-sole-ab-%d" % index, [[a, b]], actor=sole.actor)
        ab_id = sole.engine.edges.get_related_between(a, b).id
        sole.edges["AB"] = ab_id
        sole.build_retrieval()
        before = sole.query()
        self.assertEqual(before["retrieval"]["assoc"]["level"], "L0")
        self.assertEqual(before["retrieval"]["assoc"]["method"], "B")
        related0 = _related(before, b)
        snap0 = sole.snapshot(ab_id)
        self.assertAlmostEqual(snap0["weight"], 0.108, places=12)

        receipt = sole.helped("e4-d6-sole", [a])
        delta = _delta_for(receipt, ab_id)
        self.assertTrue(delta["applied"])
        self.assert_weight_fields(delta)
        self.assertAlmostEqual(delta["weight_before"], 0.108, places=12)
        self.assertAlmostEqual(delta["weight_after"], 0.1512, places=12)
        self.assertGreater(delta["weight_delta"], 0.04)
        snap1 = sole.snapshot(ab_id)
        self.assertAlmostEqual(snap1["weight"], 0.1512, places=12)
        after = sole.query()
        # Legal: the only outgoing edge's absolute weight cancels in w / sum(w_out).
        self.assertEqual(_related(after, b), related0)
        self.assertAlmostEqual(_related(after, b), 0.3480880376299153, places=9)

        # Pure-graph L0 fixture with explicit max_iters=200 (fixture only; defaults untouched).
        cfg = replace(config_from_parameters(sole.store), max_iters=200)

        def graph(wb: float, wc: float | None = None) -> dict:
            adjacency = {
                "A": [("B", wb, "related")],
                "B": [("A", wb, "related")],
            }
            if wc is not None:
                adjacency["A"].append(("C", wc, "related"))
                adjacency["C"] = [("A", wc, "related")]
            return adjacency

        low = run_damping({"A": 1.0}, graph(0.108), cfg, deadline=float("inf"))
        high = run_damping({"A": 1.0}, graph(0.1512), cfg, deadline=float("inf"))
        self.assertAlmostEqual(low["energies"]["B"], high["energies"]["B"], places=12)
        self.assertTrue(low["converged"] and high["converged"])

        # (b) competing out-edges: raising only A-B's weight changes B's damped energy.
        comp = self.harness()
        comp.main_graph()
        cb, cbid, cid = comp.nodes["B"], comp.edges["AB"], comp.nodes["C"]
        comp_before = comp.query()
        comp_related0 = _related(comp_before, cb)
        comp_receipt = comp.helped("e4-d6-compete", [cb])
        cdelta = _delta_for(comp_receipt, cbid)
        self.assertTrue(cdelta["applied"])
        self.assert_weight_fields(cdelta)
        self.assertGreater(cdelta["weight_delta"], 0.0)
        comp_after = comp.query()
        self.assertGreater(_related(comp_after, cb), comp_related0)
        # C is a redistribution loser here: its related score may legitimately fall.
        self.assertLessEqual(_related(comp_after, cid), _related(comp_before, cid))
        low2 = run_damping({"A": 1.0}, graph(0.108, 0.036), cfg, deadline=float("inf"))
        high2 = run_damping({"A": 1.0}, graph(0.1512, 0.036), cfg, deadline=float("inf"))
        self.assertGreater(high2["energies"]["B"], low2["energies"]["B"])
        self.assertAlmostEqual(low2["energies"]["B"], comp_related0, places=6)
        self.assertAlmostEqual(high2["energies"]["B"], _related(comp_after, cb), places=6)

    # ------------------------------------------------------------------ D7
    def test_d7_read_path_fresh_same_process_reopen_adapter(self) -> None:
        h = self.harness()
        h.main_graph()
        a, b = h.nodes["A"], h.nodes["B"]
        ab_id = h.edges["AB"]
        baseline_query = h.query()
        baseline_related = _related(baseline_query, b)

        receipt = h.helped("e4-d7-b", [b])
        delta = _delta_for(receipt, ab_id)
        self.assertTrue(delta["applied"])
        snap = h.snapshot(ab_id)
        composed = compose_related_weight(snap["u"], snap["a"], snap["p"], h.engine.edge_params)
        self.assertAlmostEqual(snap["weight"], composed, places=12)
        self.assertAlmostEqual(snap["weight"], delta["weight_after"], places=12)

        same_process = h.query()
        same_related = _related(same_process, b)
        self.assertGreater(same_related, baseline_related)
        adapter_same = h.adapter_weights(a, b)
        self.assertEqual(len(adapter_same), 1)
        self.assertAlmostEqual(adapter_same[0], snap["weight"], places=12)

        h.reopen()
        reopened = h.query()
        reopened_related = _related(reopened, b)
        self.assertAlmostEqual(reopened_related, same_related, places=12)
        self.assertGreater(reopened_related, baseline_related)
        snap_after = h.snapshot(ab_id)
        self.assertAlmostEqual(snap_after["weight"], snap["weight"], places=12)
        self.assertAlmostEqual(
            snap_after["weight"],
            compose_related_weight(snap_after["u"], snap_after["a"], snap_after["p"], h.engine.edge_params),
            places=12,
        )
        adapter_reopen = h.adapter_weights(a, b)
        self.assertEqual(len(adapter_reopen), 1)
        self.assertAlmostEqual(adapter_reopen[0], snap_after["weight"], places=12)
        self.assertAlmostEqual(adapter_reopen[0], composed, places=12)

    # ------------------------------------------------------------------ D8 (idempotency)
    def test_d8_duplicate_event_id_no_double_apply(self) -> None:
        h = self.harness()
        h.main_graph()
        b = h.nodes["B"]
        ab_id = h.edges["AB"]
        h.helped("e4-d8-dup", [b])
        snap = h.snapshot(ab_id)
        rows = h.engine.feedback.list()
        self.assertEqual(len(rows), 1)
        g_after = compute_g_t(h.engine)["g_t"]
        self.assertAlmostEqual(g_after, 0.06, places=9)
        query_after = h.query()
        related_after = _related(query_after, b)

        replay = h.helped("e4-d8-dup", [b])
        self.assertEqual(replay["duplicate"], 1)
        self.assertTrue(replay["idempotent_replay"])
        self.assertFalse(replay["written"])
        self.assertEqual(len(h.engine.feedback.list()), 1)
        self.assertEqual(h.snapshot(ab_id), snap)
        self.assertAlmostEqual(compute_g_t(h.engine)["g_t"], g_after, places=12)
        self.assertEqual(_related(h.query(), b), related_after)
        # Existing duplicate contract: the receipt replays the stored applied edges for
        # observability (edges_strengthened reflects the stored row), but nothing new is
        # written: the snapshot/g_t/ledger assertions above prove no second U was applied.
        self.assertEqual(replay.get("edges_strengthened"), 1)

    # ------------------------------------------------------------------ D8 (rollback)
    def test_d8_failed_delta_rolls_back_ledger_and_edges(self) -> None:
        import m1_memory_core.storage.write_feedback as write_feedback

        h = self.harness()
        h.main_graph()
        a, b = h.nodes["A"], h.nodes["B"]
        ab_id, ac_id = h.edges["AB"], h.edges["AC"]
        snap_ab0, snap_ac0 = h.snapshot(ab_id), h.snapshot(ac_id)
        before_rows = h.engine.feedback.list()
        g0 = compute_g_t(h.engine)["g_t"]
        before_query = h.query()
        before_related = _related(before_query, b)

        real_apply = write_feedback._apply_feedback_delta
        calls = {"count": 0}

        def flaky(env, spec, *, tolerance, drafts):
            calls["count"] += 1
            if calls["count"] == 2:
                raise StorageError("E_E4_INJECTED_FAILURE", "injected delta failure for rollback test")
            return real_apply(env, spec, tolerance=tolerance, drafts=drafts)

        with mock.patch.object(write_feedback, "_apply_feedback_delta", side_effect=flaky):
            with self.assertRaises(StorageError) as caught:
                h.helped("e4-d8-rollback", [a])
        self.assertEqual(getattr(caught.exception, "code", None), "E_E4_INJECTED_FAILURE")
        self.assertEqual(calls["count"], 2)
        # Ledger row, edge snapshots, g_t and query result all rolled back together.
        self.assertEqual(h.engine.feedback.list(), before_rows)
        self.assertEqual(h.snapshot(ab_id), snap_ab0)
        self.assertEqual(h.snapshot(ac_id), snap_ac0)
        self.assertAlmostEqual(compute_g_t(h.engine)["g_t"], g0, places=12)
        self.assertEqual(_related(h.query(), b), before_related)

        # After the fault disappears the same event applies exactly once.
        receipt = h.helped("e4-d8-rollback", [a])
        self.assertFalse(receipt["idempotent_replay"])
        self.assertEqual(receipt["edges_strengthened"], 2)
        self.assertEqual(len(h.engine.feedback.list()), 1)
        after_snap = h.snapshot(ab_id)
        self.assertAlmostEqual(after_snap["u"], 0.06, places=9)
        self.assertAlmostEqual(h.snapshot(ac_id)["u"], 0.06, places=9)
        # helped A raises both A-B and A-C; B may legally fall by outgoing redistribution.
        self.assertNotEqual(_related(h.query(), b), before_related)

    # ------------------------------------------------------------------ D9 (engine contract)
    def test_d9_engine_query_feedback_receipt_assoc_and_pending_types(self) -> None:
        h = self.harness()
        h.main_graph()
        a, b = h.nodes["A"], h.nodes["B"]
        ab_id = h.edges["AB"]
        retrieval = h.build_retrieval()
        g0 = compute_g_t(h.engine)["g_t"]

        plain = retrieval.query(h.scene, KEY)
        self.assertNotIn("feedback_receipt", plain)
        self.assertNotIn("pending_feedback", plain)
        query_id = plain["query_id"]
        self.assertIsInstance(query_id, str)
        self.assertTrue(query_id.startswith("qid_"))
        for item in plain["matches"]:
            self.assertIsInstance(item["score"], float)
            self.assertIsInstance(item["score_components"]["related"], float)
        assoc = plain["retrieval"]["assoc"]
        self.assertIsInstance(assoc["level"], str)
        self.assertIsInstance(assoc["method"], str)
        self.assertIsInstance(assoc["iterations"], int)
        self.assertIsInstance(assoc["converged"], bool)
        self.assertTrue(assoc["stop_reason"] is None or isinstance(assoc["stop_reason"], str))
        residual = assoc["residual"]
        if assoc["level"] == "L0" and assoc["method"] == "B":
            self.assertIsInstance(residual, float)
            self.assertTrue(math.isfinite(residual))
            self.assertGreaterEqual(residual, 0.0)
        else:
            self.assertIsNone(residual)
        self.assertEqual((assoc["level"], assoc["method"]), ("L0", "B"))

        pending = retrieval.read_node(a, query_id=query_id)
        pending_feedback = pending["pending_feedback"]
        self.assertIsInstance(pending_feedback, dict)
        self.assertIsInstance(pending_feedback["count"], int)
        self.assertIsInstance(pending_feedback["shown_ids"], list)
        self.assertTrue(all(isinstance(item, str) for item in pending_feedback["shown_ids"]))
        self.assertIsInstance(pending_feedback["hint_max_pending"], int)
        self.assertIsInstance(pending_feedback["shown_ids_truncated"], bool)
        self.assertIsInstance(pending_feedback["feedback_hint"], dict)
        self.assertEqual(pending["query_id"], query_id)

        queried = retrieval.query(
            h.scene,
            KEY,
            feedback={
                "scene_id": h.scene,
                "query_id": query_id,
                "used": [b],
                "effect": "helped",
                "evidence": "e4 engine feedback",
            },
        )
        self.assertIn("feedback_receipt", queried)
        receipt = queried["feedback_receipt"]
        self.assertTrue(receipt["applied"])
        self.assertIsNone(receipt["error_code"])
        self.assertIsInstance(receipt["channel_deltas"], list)
        self.assertGreaterEqual(len(receipt["channel_deltas"]), 1)
        for delta in receipt["channel_deltas"]:
            self.assert_weight_fields(delta)
        self.assertIsInstance(receipt["not_effective_reasons"], dict)
        self.assertEqual(receipt["not_effective_reasons"], {})
        self.assertIsInstance(receipt["pending_feedback"], dict)
        self.assertIsInstance(receipt["pending_feedback"]["count"], int)
        delta_ab = _delta_for(receipt, ab_id)
        self.assertTrue(delta_ab["applied"])
        self.assertGreater(delta_ab["weight_after"], delta_ab["weight_before"])
        # Piggyback feedback is applied after retrieval: the next query reads the new weight.
        following = h.query()
        self.assertGreater(_related(following, b), _related(plain, b))
        self.assertGreater(compute_g_t(h.engine)["g_t"], g0)

    # ------------------------------------------------------------------ D9 (MCP public contract)
    def test_d9_mcp_public_receipts_and_pending_contract(self) -> None:
        from composition import CompositionEngineFacade, build_runtime, create_app

        tmp = tempfile.TemporaryDirectory(prefix="knowu-v512-e4-mcp-")
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        base_port = free_port()
        config_path = root / "app.json"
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
        overrides = {
            "engine.port.start": base_port,
            "engine.port.end": base_port + 4,
            "search.semantic.enabled": False,
            "search.time.enabled": False,
            "search.structural.enabled": False,
            "model.embedding.dim": 2,
            "inject.source_allow": ["user_direct", "user_confirmed", "agent_inferred"],
            "feedback.rate_limit.max_requests": 100,
            # Keep the fixture graph closed (no T10 term writeback creating extra edges).
            "retrieval.writeback_terms_enabled": False,
            "retrieval.writeback_terms_first_round_enabled": False,
        }
        (root / "parameters.json").write_text(
            json.dumps({"schema_version": 1, "overrides": overrides}, ensure_ascii=False),
            encoding="utf-8",
        )
        app = create_app(config_path)
        self.addCleanup(app.stop)
        facade = CompositionEngineFacade(app)
        workspace_root = Path(__file__).resolve().parents[2] / ".knowu-test-workspaces"
        workspace_root.mkdir(parents=True, exist_ok=True)
        workspace = workspace_root / f"e4-mcp-{uuid.uuid4().hex}"
        workspace.mkdir(parents=True, exist_ok=True)
        self.addCleanup(shutil.rmtree, workspace, True)
        scene = facade.bind_workspace(str(workspace))
        bundle = build_runtime(app, facade)
        server = McpServer(bundle.dispatcher)
        caller = test_caller(workspace, session="e4-mcp")
        counter = {"n": 0}

        def rpc(name: str, arguments: dict) -> tuple[bool, dict]:
            counter["n"] += 1
            call_caller = test_caller(workspace, session="e4-mcp", turn_id=counter["n"])
            response = server.handle(
                {
                    "jsonrpc": "2.0",
                    "id": counter["n"],
                    "method": "tools/call",
                    "params": {"name": name, "arguments": arguments},
                },
                session_id="e4-mcp",
                caller=call_caller,
            )
            result = response["result"]
            return result["isError"], json.loads(result["content"][0]["text"])

        def save(title: str, body: str) -> str:
            is_error, saved = rpc(
                "save_memory",
                {"scene_id": scene, "title": title, "content": body, "source_ref": "ref:e4-" + title},
            )
            self.assertFalse(is_error, saved)
            self.assertIn(saved["decision"], ("allowed", "allowed_with_warnings"), saved)
            return saved["card_id"]

        a = save(
            "种子甲说明",
            f"{KEY} 是本次受控查询的唯一种子词，用于核验相关边权重贡献，正文内容足够长并通过质量门。"
            "这一条是种子节点的独立事实描述，讨论受控图的起点与相关边。",
        )
        b = save(
            "目标乙说明",
            "目标乙的正文只讨论自身结论，不包含任何检索种子标记，内容足够长并通过质量门。"
            "这一条是目标节点的独立事实描述，讨论经相关边到达的终点。",
        )
        c = save(
            "其他丙说明",
            "其他丙的正文与目标乙不同，用于分流扩散能量，内容足够长并通过质量门。"
            "这一条是分流节点的独立事实描述，用于对照竞争边的再分配。",
        )
        d = save(
            "无关丁说明",
            f"{KEY} 也是关键词命中节点，但没有任何相关连边，内容足够长并通过质量门。"
            "这一条是无关节点的独立事实描述，用于验证无 incident 边的可复现原因。",
        )
        actor = Actor("agent", "agent:e4-mcp-fixture")
        ctx = facade.engine.issue_context(operation_id=facade.engine.id_factory.new("op"), actor=actor)
        ab = facade.engine.edges.get_or_create_related(
            a, b, actor, ctx, initial_deltas=[RelatedDeltaSpec("P", "+", 0.15, [SEED])]
        )
        facade.engine.edges.get_or_create_related(
            a,
            c,
            actor,
            facade.engine.issue_context(operation_id=facade.engine.id_factory.new("op"), actor=actor),
            initial_deltas=[RelatedDeltaSpec("P", "+", 0.05, [SEED])],
        )

        # plain query: no forced receipt/pending keys
        is_error, plain = rpc("query_memory", {"scene_id": scene, "query": KEY})
        self.assertFalse(is_error, plain)
        self.assertNotIn("feedback_receipt", plain)
        self.assertNotIn("pending_feedback", plain)
        matched_ids = {item["node_id"] for item in plain["matches"]}
        self.assertTrue({a, d} <= matched_ids, matched_ids)
        query_id = plain["query_id"]
        self.assertIsInstance(query_id, str)

        # read_memory + query_id: pending_feedback type contract
        is_error, detail = rpc("read_memory", {"scene_id": scene, "card_id": a, "query_id": query_id})
        self.assertFalse(is_error, detail)
        pending = detail["pending_feedback"]
        self.assertIsInstance(pending["count"], int)
        self.assertIsInstance(pending["shown_ids"], list)
        self.assertIsInstance(pending["hint_max_pending"], int)
        self.assertIsInstance(pending["shown_ids_truncated"], bool)
        self.assertIsInstance(pending["feedback_hint"], dict)

        # memory_feedback for an exposed unrelated node: real reason reaches the public receipt
        is_error, unrelated = rpc(
            "memory_feedback",
            {"scene_id": scene, "query_id": query_id, "used": [d], "effect": "helped", "evidence": "e4 mcp d"},
        )
        self.assertFalse(is_error, unrelated)
        self.assertTrue(unrelated["ok"])
        self.assertEqual(unrelated["channel_deltas"], [])
        self.assertEqual(unrelated["not_effective_reasons"], {"no_incident_edges": [d]})
        self.assertEqual(unrelated["edges_strengthened"], 0)

        # memory_feedback for the exposed seed A: inline weight observability reaches MCP response
        is_error, fresh = rpc("query_memory", {"scene_id": scene, "query": KEY})
        self.assertFalse(is_error, fresh)
        query_id2 = fresh["query_id"]
        is_error, helped = rpc(
            "memory_feedback",
            {"scene_id": scene, "query_id": query_id2, "used": [a], "effect": "helped", "evidence": "e4 mcp a"},
        )
        self.assertFalse(is_error, helped)
        self.assertTrue(helped["ok"])
        self.assertIsInstance(helped["channel_deltas"], list)
        delta_ab = _delta_for(helped, ab.id)
        self.assertTrue(delta_ab["applied"])
        self.assert_weight_fields(delta_ab)
        self.assertGreater(delta_ab["weight_after"], delta_ab["weight_before"])
        self.assertEqual(delta_ab["weight_cap"], 0.8)
        self.assertIsInstance(helped["not_effective_reasons"], dict)
        self.assertGreaterEqual(helped["edges_strengthened"], 1)

        # query_memory piggyback: feedback_receipt carries the same additive fields
        is_error, plain2 = rpc("query_memory", {"scene_id": scene, "query": KEY})
        self.assertFalse(is_error, plain2)
        self.assertNotIn("feedback_receipt", plain2)
        is_error, piggy = rpc(
            "query_memory",
            {
                "scene_id": scene,
                "query": KEY,
                "feedback": {
                    "query_id": plain2["query_id"],
                    "used": [d],
                    "effect": "helped",
                    "evidence": "e4 mcp piggyback",
                },
            },
        )
        self.assertFalse(is_error, piggy)
        self.assertIn("feedback_receipt", piggy)
        receipt = piggy["feedback_receipt"]
        self.assertTrue(receipt["applied"])
        self.assertIsNone(receipt["error_code"])
        self.assertEqual(receipt["channel_deltas"], [])
        self.assertEqual(receipt["not_effective_reasons"], {"no_incident_edges": [d]})
        self.assertIsInstance(receipt["pending_feedback"], dict)
        self.assertIsInstance(receipt["pending_feedback"]["count"], int)

        # ledger rows stay free of receipt-only observability fields
        for row in facade.engine.feedback.list():
            self.assertNotIn("not_effective_reasons", row)
            for delta in row["channel_deltas"]:
                self.assertFalse(any(key.startswith("weight_") for key in delta))
        # the MCP-side JSONL mirror ledger also stays free of receipt-only fields
        mirror_lines = [
            json.loads(line)
            for line in bundle.ledger_path.read_text(encoding="utf-8").strip().splitlines()
            if line.strip()
        ]
        self.assertGreaterEqual(len(mirror_lines), 1)
        for entry in mirror_lines:
            self.assertNotIn("channel_deltas", entry)
            self.assertNotIn("not_effective_reasons", entry)
            self.assertNotIn("weight_before", json.dumps(entry, ensure_ascii=False))

    # ------------------------------------------------------------------ D10
    def test_d10_ledger_row_json_unchanged_replay_consistent(self) -> None:
        h = self.harness()
        h.main_graph()
        b = h.nodes["B"]
        ab_id = h.edges["AB"]
        receipt = h.helped("e4-d10-b", [b])
        rows = h.engine.feedback.list()
        self.assertEqual(len(rows), 1)
        row = rows[0]
        expected_row_keys = {
            "seq",
            "event_id",
            "idempotency_key",
            "scene_id",
            "session_id",
            "query_id",
            "rcpt",
            "effect",
            "tier",
            "direction",
            "used_ids",
            "unused_ids",
            "rejected_ids",
            "exposed_snapshot",
            "channel_deltas",
            "attribution",
            "params_hash",
            "params_snapshot",
            "evidence",
            "reason",
            "confidence",
            "actor_id",
            "created_at",
            "operation_id",
            "batch_id",
            "rollback_of_event_id",
        }
        self.assertEqual(set(row), expected_row_keys)
        ledger_delta = row["channel_deltas"][0]
        self.assertEqual(
            set(ledger_delta),
            {"edge_id", "channel", "direction", "magnitude", "before", "after", "applied", "kind"},
        )
        self.assertFalse(any(key.startswith("weight_") for key in ledger_delta))
        raw = json.dumps(row, ensure_ascii=False, sort_keys=True)
        for key in (*WEIGHT_KEYS, "not_effective_reasons", "receipt_channel_deltas"):
            self.assertNotIn('"%s"' % key, raw, key)
        # The response receipt = ledger delta + receipt-only weight keys (nothing ledger-side moved).
        delta = _delta_for(receipt, ab_id)
        self.assertEqual(
            {key: value for key, value in delta.items() if key not in WEIGHT_KEYS}, ledger_delta
        )
        self.assertEqual(set(delta) - set(ledger_delta), set(WEIGHT_KEYS))
        self.assertEqual(receipt["not_effective_reasons"], {})
        # Ledger row JSON is stable across replay/recompute; g_t reflects only the effective U delta.
        self.assertNotIn("weight_before", json.dumps(row["channel_deltas"], ensure_ascii=False))
        report = replay_feedback_ledger(h.engine, include_event_weights=True)
        self.assertEqual(report["verdict"], "pass", report)
        self.assertEqual(report["events_replayed"], 1)
        self.assertEqual(report["mismatched_edges"], [])
        self.assertLessEqual(report["max_abs_diff_channels"], 1e-9)
        self.assertLessEqual(report["max_abs_diff_weight"], 1e-9)
        self.assertEqual(report["params_hash_mismatches"], [])
        self.assertAlmostEqual(compute_g_t(h.engine)["g_t"], 0.06, places=9)
        self.assertAlmostEqual(compute_g_t(h.engine)["g_t"], row["channel_deltas"][0]["magnitude"], places=9)
        # Deterministic: same ledger read twice yields identical JSON.
        again = h.engine.feedback.list()[0]
        self.assertEqual(json.dumps(again, ensure_ascii=False, sort_keys=True), raw)


if __name__ == "__main__":
    unittest.main()
