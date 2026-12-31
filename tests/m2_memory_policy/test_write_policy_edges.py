"""Pure U/A/P edge policy tests: evidence, saturation, composition, thresholds, feedback routing."""

from __future__ import annotations

import dataclasses
import tempfile
import unittest
from pathlib import Path

from m1_memory_core.storage import EdgeComposeParams
from m2_memory_policy.parameters import ParameterError
from m2_memory_policy.write import (
    CHANNEL_EVIDENCE_REQUIRED_CODE,
    EDGE_VALIDATION_CODE,
    FEEDBACK_EVENT_INVALID_CODE,
    PolicyError,
    channel_evidence_ok,
    channel_step,
    compose_related_weight,
    confidence_label,
    edge_exists,
    edge_floor_pass,
    evaluate_related_edge,
    plan_feedback_edges,
    retrieval_p_evidence,
    validate_creation_signals,
)

from .write_test_support import PTR, ParameterFixture

ROOT = Path(__file__).resolve().parents[2]


class EdgePolicyPureTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="knowu-edge-policy-")
        self.addCleanup(self._tmp.cleanup)
        self.fixture = ParameterFixture(Path(self._tmp.name))
        self.p = self.fixture.params()

    def test_formula_samples_with_1e9_tolerance(self):
        samples = [
            (0.5, 0.2, 0.1, 0.8, 0.9, 0.576),
            (0.0, 0.0, 0.3, 0.8, 0.9, 0.216),
            (0.0, 0.7, 0.0, 0.8, 0.9, 0.504),
            (1.0, 0.0, 0.0, 0.8, 0.9, 0.72),
            (1.0, 0.7, 0.3, 0.8, 0.9, 0.8),
            (0.5, 0.2, 0.1, 0.7, 0.9, 0.504),
            (0.0, 0.0, 0.05, 0.8, 0.9, 0.036),
            (0.07, 0.0, 0.0, 0.8, 0.9, 0.0504),
        ]
        for u, a, p_value, w_cap, ratio, expected in samples:
            computed = compose_related_weight(u, a, p_value, EdgeComposeParams(w_cap, ratio, 1.0, 0.7, 0.3))
            self.assertLessEqual(abs(computed - expected), 1e-9, (u, a, p_value, w_cap))
        self.assertLessEqual(abs(compose_related_weight(0.5, 0.2, 0.1, self.p) - 0.576), 1e-9)
        self.assertLessEqual(abs(compose_related_weight(1.0, 0.7, 0.3, self.p) - 0.8), 1e-9)

    def test_formula_parameters_come_from_source(self):
        self.fixture.restart({"edge.w_cap": 0.7})
        self.p = self.fixture.params()
        self.assertLessEqual(abs(compose_related_weight(0.5, 0.2, 0.1, self.p) - 0.504), 1e-9)
        self.fixture.restart({"edge.w_cap_ratio": 0.5})
        self.p = self.fixture.params()
        self.assertLessEqual(abs(compose_related_weight(0.5, 0.2, 0.1, self.p) - 0.32), 1e-9)
        with self.assertRaises(ValueError):
            compose_related_weight(-0.1, 0.0, 0.0, self.p)
        with self.assertRaises(ValueError):
            compose_related_weight(float("nan"), 0.0, 0.0, self.p)

    def run_channel(self, channel, directions):
        value = 0.0
        log = []
        for direction in directions:
            step = channel_step(channel, direction, value, self.p)
            log.append(step)
            if not step["noop"]:
                value = step["next"]
        return value, log

    def test_saturation_sequences(self):
        value, log = self.run_channel("U", ["+"] * 5)
        self.assertLessEqual(abs(value - 1.0), 1e-9)
        self.assertEqual([entry["noop"] for entry in log], [False, False, False, False, True])
        value, log = self.run_channel("A", ["+"] * 5)
        self.assertLessEqual(abs(value - 0.7), 1e-9)
        self.assertEqual([entry["noop"] for entry in log], [False, False, False, False, True])
        value, log = self.run_channel("P", ["+"] * 7)
        self.assertLessEqual(abs(value - 0.3), 1e-9)
        self.assertEqual([entry["noop"] for entry in log], [False, False, False, False, False, False, True])

    def test_negative_steps_clamp_to_zero_and_non_negative(self):
        at_zero = channel_step("U", "-", 0.0, self.p)
        self.assertTrue(at_zero["noop"])
        self.assertEqual(at_zero["magnitude"], 0.0)
        clipped = channel_step("U", "-", 0.2, self.p)
        self.assertFalse(clipped["noop"])
        self.assertLessEqual(abs(clipped["magnitude"] - 0.2), 1e-9)
        self.assertEqual(clipped["next"], 0.0)
        plus_from_over_cap = channel_step("P", "+", 0.3, self.p)
        self.assertTrue(plus_from_over_cap["noop"])
        with self.assertRaises(ValueError):
            channel_step("X", "+", 0.0, self.p)
        with self.assertRaises(ValueError):
            channel_step("U", "*", 0.0, self.p)
        with self.assertRaises(ValueError):
            channel_step("U", "-", -0.1, self.p)

    def test_channel_step_and_caps_are_parameter_driven(self):
        self.assertEqual(self.p.channel_cap("U"), 1.0)
        self.assertEqual(self.p.channel_cap("A"), 0.7)
        self.assertEqual(self.p.channel_cap("P"), 0.3)
        self.assertEqual(self.p.channel_step("U"), 0.25)
        self.assertEqual(self.p.channel_step("A"), 0.2)
        self.assertEqual(self.p.channel_step("P"), 0.05)
        self.fixture.restart({"edge.channel_step.u": 0.5})
        self.p = self.fixture.params()
        step = channel_step("U", "+", 0.0, self.p)
        self.assertLessEqual(abs(step["magnitude"] - 0.5), 1e-9)
        self.assertLessEqual(abs(step["next"] - 0.5), 1e-9)

    def test_evidence_rules_per_channel(self):
        self.assertTrue(channel_evidence_ok("U", [{"kind": "event", "event_id": "fb-1"}]))
        self.assertTrue(channel_evidence_ok("U", [{"kind": "citation", "source_ref": PTR}]))
        self.assertFalse(channel_evidence_ok("U", []))
        self.assertFalse(channel_evidence_ok("U", [{"kind": "observation", "note": "agent guessed"}]))
        self.assertFalse(channel_evidence_ok("U", [{"kind": "event", "event_id": "  "}]))
        self.assertFalse(
            channel_evidence_ok(
                "U",
                [{"kind": "citation", "source_ref": {"kind": "uri", "uri": "doc:1"}}],
            )
        )
        self.assertTrue(channel_evidence_ok("A", [{"kind": "observation", "note": "semantic basis"}]))
        self.assertFalse(channel_evidence_ok("A", []))
        self.assertFalse(channel_evidence_ok("A", [{"kind": "observation", "note": ""}]))
        self.assertFalse(channel_evidence_ok("A", [{"kind": "reference_text"}]))
        self.assertTrue(
            channel_evidence_ok("A", [{"kind": "reference_text"}], {"reference_text": "原文片段"})
        )
        self.assertTrue(channel_evidence_ok("P", [{"kind": "event", "event_id": "query-42"}]))
        self.assertTrue(channel_evidence_ok("P", [{"kind": "observation", "note": "cooccurrence_window=w1; query_id=q1"}]))
        self.assertFalse(channel_evidence_ok("P", [{"kind": "reference_text"}]))
        self.assertFalse(channel_evidence_ok("P", [{"kind": "citation", "source_ref": PTR}]))
        self.assertFalse(channel_evidence_ok("P", []))
        self.assertFalse(channel_evidence_ok("Z", [{"kind": "event", "event_id": "x"}]))

    def test_three_thresholds_are_distinct_layers(self):
        self.assertFalse(edge_exists(0.036, self.p))
        self.assertTrue(edge_exists(0.0504, self.p))
        custom = dataclasses.replace(self.p, existence_threshold=0.216)
        self.assertTrue(edge_exists(0.216, custom))
        stricter = dataclasses.replace(self.p, existence_threshold=0.3)
        self.assertFalse(edge_exists(0.216, stricter))
        self.assertTrue(edge_floor_pass(0.216, self.p))
        floor_kept = dataclasses.replace(self.p, edge_floor=0.2)
        self.assertTrue(edge_floor_pass(0.216, floor_kept))
        floor_filtered = dataclasses.replace(self.p, edge_floor=0.25)
        self.assertFalse(edge_floor_pass(0.216, floor_filtered))
        # edge_floor never mutates the composed weight
        w = compose_related_weight(0.0, 0.0, 0.3, self.p)
        self.assertLessEqual(abs(w - 0.216), 1e-9)
        self.assertTrue(edge_floor_pass(w, floor_kept))
        self.assertFalse(edge_floor_pass(w, floor_filtered))
        with self.assertRaises(ParameterError) as ctx:
            self.fixture.store.get("edge.silent_zero_threshold")
        self.assertEqual(ctx.exception.code, "PARAM_NOT_V1_ACTIVE")
        self.assertFalse(hasattr(self.p, "silent_zero_threshold"))
        low_p = evaluate_related_edge(0.0, 0.0, 0.05, self.p)
        self.assertFalse(low_p["exists"])
        self.assertFalse(low_p["retrieval_candidate"])
        self.assertEqual(low_p["confidence"], "none")
        low_p["weight"] = round(low_p["weight"], 6)
        self.assertEqual(low_p["weight"], 0.036)
        high_u = evaluate_related_edge(0.07, 0.0, 0.0, self.p)
        self.assertTrue(high_u["exists"])
        self.assertTrue(high_u["retrieval_candidate"])
        self.assertEqual(high_u["confidence"], "high")
        self.assertLessEqual(abs(high_u["weight"] - 0.0504), 1e-9)
        only_p = evaluate_related_edge(0.0, 0.0, 0.3, dataclasses.replace(self.p, edge_floor=0.25))
        self.assertTrue(only_p["exists"])
        self.assertFalse(only_p["retrieval_candidate"])
        self.assertEqual(only_p["confidence"], "low")
        self.assertLessEqual(abs(only_p["weight"] - 0.216), 1e-9)
        self.assertEqual((only_p["u"], only_p["a"], only_p["p"]), (0.0, 0.0, 0.3))
        only_p_kept = evaluate_related_edge(0.0, 0.0, 0.3, dataclasses.replace(self.p, edge_floor=0.2))
        self.assertTrue(only_p_kept["retrieval_candidate"])

    def test_forbidden_global_switches_and_legacy_params_absent_in_source(self):
        forbidden = (
            "deterministic_enabled",
            "edge.enabled",
            "build_edges_enabled",
            "edge.silent_zero_threshold",
            "decay_half_life_days",
            "beta_A",
            "beta_P",
        )
        write_dir = ROOT / "m2_memory_policy" / "write"
        for path in sorted(write_dir.glob("*.py")):
            text = path.read_text(encoding="utf-8")
            for token in forbidden:
                self.assertNotIn(token, text, f"{path.name} must not mention {token}")

    def test_confidence_labels(self):
        self.assertEqual(confidence_label(0.01, 0.0, 0.0), "high")
        self.assertEqual(confidence_label(0.0, 0.01, 0.0), "medium")
        self.assertEqual(confidence_label(0.0, 0.0, 0.01), "low")
        self.assertEqual(confidence_label(0.0, 0.0, 0.0), "none")

    def feedback_edges(self):
        return [
            {"id": "e1", "src_id": "node:A", "dst_id": "node:X", "status": "active", "type": "related"},
            {"id": "e2", "src_id": "node:B", "dst_id": "node:Y", "status": "active", "type": "related"},
            {"id": "e3", "src_id": "node:C", "dst_id": "node:Z", "status": "active", "type": "related"},
            {"id": "e4", "src_id": "node:D", "dst_id": "node:W", "status": "active", "type": "related"},
            {"id": "e_ab", "src_id": "node:A", "dst_id": "node:B", "status": "active", "type": "related"},
            {"id": "e_ac", "src_id": "node:A", "dst_id": "node:C", "status": "active", "type": "related"},
        ]

    def action_set(self, plan):
        return {
            f"{item.get('edge_id') or (item['src_id'] + '|' + item['dst_id'])}:{item['channel']}{item['direction']}"
            for item in plan["actions"]
        }

    def test_feedback_routing_helped_referenced_wrong_irrelevant(self):
        edges = self.feedback_edges()
        helped = plan_feedback_edges(
            {
                "feedback_event_id": "fb-1",
                "effect": "helped",
                "used": ["node:A", "node:B"],
                "unused": ["node:D"],
                "rejected": ["node:C"],
            },
            edges,
            self.p,
        )
        self.assertEqual(self.action_set(helped), {"e1:U+", "e2:U+", "e3:U-", "e_ab:U+", "e_ac:U-"})
        self.assertEqual(helped["nodes_touched"], 3)
        self.assertEqual(helped["created_pairs"], [])
        self.assertEqual(helped["sets"], {"U": ["node:A", "node:B"], "R": ["node:C"], "N": ["node:D"]})
        for action in helped["actions"]:
            self.assertIn({"kind": "event", "event_id": "fb-1"}, action["evidence"])
        # edge e_ac was touched by both positive A and negative C -> negative only, once
        e_ac_actions = [item for item in helped["actions"] if item["edge_id"] == "e_ac"]
        self.assertEqual(len(e_ac_actions), 1)
        self.assertEqual(e_ac_actions[0]["direction"], "-")
        self.assertEqual(e_ac_actions[0]["channel"], "U")
        # e4 unused-only edge untouched
        self.assertFalse(any(item["edge_id"] == "e4" for item in helped["actions"]))

        referenced = plan_feedback_edges(
            {"feedback_event_id": "fb-2", "effect": "referenced", "used": ["node:A"], "unused": [], "rejected": [], "reason": "用户采纳了该记忆"},
            edges,
            self.p,
        )
        self.assertEqual(self.action_set(referenced), {"e1:A+", "e_ab:A+", "e_ac:A+"})
        for action in referenced["actions"]:
            notes = [item for item in action["evidence"] if item["kind"] == "observation"]
            self.assertTrue(notes)
            self.assertIn("用户采纳了该记忆", notes[0]["note"])

        wrong = plan_feedback_edges(
            {"feedback_event_id": "fb-3", "effect": "wrong", "used": ["node:A"], "unused": [], "rejected": ["node:C"]},
            edges,
            self.p,
        )
        self.assertEqual(self.action_set(wrong), {"e1:A-", "e_ab:A-", "e_ac:A-", "e3:U-", "e_ac:U-"})
        self.assertEqual(wrong["nodes_touched"], 2)
        self.assertEqual(wrong["created_pairs"], [])

        irrelevant = plan_feedback_edges(
            {"feedback_event_id": "fb-4", "effect": "irrelevant", "used": ["node:A"], "unused": ["node:D"], "rejected": []},
            edges,
            self.p,
        )
        self.assertEqual(irrelevant["actions"], [])
        self.assertEqual(irrelevant["nodes_touched"], 1)
        self.assertEqual(irrelevant["sets"]["N"], ["node:D"])

    def test_feedback_co_used_creates_pair_edge_and_single_node_does_not(self):
        co = plan_feedback_edges(
            {"feedback_event_id": "fb-5", "effect": "helped", "used": ["node:B", "node:A"], "unused": [], "rejected": []},
            [],
            self.p,
        )
        self.assertEqual(co["created_pairs"], [("node:A", "node:B")])
        self.assertEqual(self.action_set(co), {"node:A|node:B:U+"})
        single = plan_feedback_edges(
            {"feedback_event_id": "fb-6", "effect": "helped", "used": ["node:ISOLATED"], "unused": [], "rejected": []},
            [],
            self.p,
        )
        self.assertEqual(single["actions"], [])
        self.assertEqual(single["created_pairs"], [])
        self.assertEqual(single["nodes_touched"], 1)

    def test_feedback_invalid_inputs_raise_structured_errors(self):
        with self.assertRaises(PolicyError) as ctx:
            plan_feedback_edges({"feedback_event_id": "", "effect": "helped", "used": [], "unused": [], "rejected": []}, [], self.p)
        self.assertEqual(ctx.exception.code, FEEDBACK_EVENT_INVALID_CODE)
        with self.assertRaises(PolicyError) as ctx:
            plan_feedback_edges({"feedback_event_id": "fb", "effect": "bogus", "used": [], "unused": [], "rejected": []}, [], self.p)
        self.assertEqual(ctx.exception.code, FEEDBACK_EVENT_INVALID_CODE)
        with self.assertRaises(PolicyError):
            plan_feedback_edges({"feedback_event_id": "fb", "effect": "helped", "used": "node:A"}, [], self.p)

    def test_retrieval_p_evidence_and_creation_signal_validation(self):
        evidence = retrieval_p_evidence("q1")
        self.assertEqual(evidence[0], {"kind": "event", "event_id": "q1"})
        self.assertTrue(channel_evidence_ok("P", evidence))
        with self.assertRaises(PolicyError) as ctx:
            retrieval_p_evidence("  ")
        self.assertEqual(ctx.exception.code, CHANNEL_EVIDENCE_REQUIRED_CODE)
        self.assertEqual(ctx.exception.details["channel"], "P")
        valid_signals = [
            {
                "target_node_id": "node:T",
                "channel": "A",
                "evidence": [{"kind": "observation", "note": "semantic relation"}, {"kind": "event", "event_id": "evt"}],
            }
        ]
        normalized = validate_creation_signals(valid_signals, self.p, node={"reference_text": None}, node_exists=lambda _: True)
        self.assertEqual(normalized[0]["direction"], "+")
        self.assertEqual(normalized[0]["channel"], "A")
        with self.assertRaises(PolicyError) as ctx:
            validate_creation_signals(
                [{"target_node_id": "node:T", "channel": "U", "evidence": [{"kind": "observation", "note": "guess"}]}],
                self.p,
                node={"reference_text": None},
                node_exists=lambda _: True,
            )
        self.assertEqual(ctx.exception.code, CHANNEL_EVIDENCE_REQUIRED_CODE)
        self.assertEqual(ctx.exception.details["channel"], "U")
        with self.assertRaises(PolicyError) as ctx:
            validate_creation_signals(
                [{"target_node_id": "node:T", "channel": "U", "evidence": [{"kind": "event", "event_id": "e1"}]}],
                self.p,
                node_exists=lambda _: False,
            )
        self.assertEqual(ctx.exception.code, EDGE_VALIDATION_CODE)
        with self.assertRaises(PolicyError) as ctx:
            validate_creation_signals([{"target_node_id": "node:T", "channel": "Z", "evidence": []}], self.p)
        self.assertEqual(ctx.exception.code, EDGE_VALIDATION_CODE)
        self.assertEqual(validate_creation_signals(None, self.p), [])


if __name__ == "__main__":
    unittest.main()
