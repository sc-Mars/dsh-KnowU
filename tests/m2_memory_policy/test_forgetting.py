"""T-1830 forgetting: four signals, default-on evo, consecutive n, pure-P, zero-delete."""

from __future__ import annotations

import dataclasses
import hashlib
import json
from pathlib import Path
from unittest.mock import patch

from m1_memory_core.storage import StorageError
from m2_memory_policy.forgetting import (
    ForgettingService,
    SIGNAL_ADOPTION,
    SIGNAL_EXPOSURE_UNADOPTED,
    SIGNAL_STRONG_NEGATIVE,
    SIGNAL_UNEXPOSED_SILENCE,
    classify_signal,
    compose_forgetting_weight,
    exists_at_weight,
    resolve_forgetting_params,
    restore_candidates,
    retrieval_candidate_at_weight,
    silence_candidates,
    silence_deltas,
    silent_boundary_met,
    weakening_deltas,
)
from m2_memory_policy.write import (
    CHANNEL_EVIDENCE_REQUIRED_CODE,
    FEEDBACK_EVENT_INVALID_CODE,
    PolicyError,
)
from m2_memory_policy.write import resolve_policy_params

from .forgetting_test_support import ForgettingCase

ROOT = Path(__file__).resolve().parents[2]


def _sha256(value) -> str:
    return hashlib.sha256(
        json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()


class ForgettingPolicyTests(ForgettingCase):
    def test_defaults_registry_and_static_no_calendar_decay_tokens(self):
        fp = resolve_forgetting_params(self.store)
        self.assertIs(fp.evo_enabled, True)
        self.assertEqual(fp.consecutive_n, 3)
        self.assertAlmostEqual(fp.weaken_step, 0.02, places=12)
        self.assertAlmostEqual(fp.silent_zero_threshold, 0.05, places=12)
        self.assertAlmostEqual(fp.existence_threshold, 0.05, places=12)
        self.assertAlmostEqual(fp.edge_floor, 0.0, places=12)
        self.assertAlmostEqual(fp.w_cap, 0.8, places=12)
        self.assertAlmostEqual(fp.w_cap_ratio, 0.9, places=12)
        # Boundary semantics are frozen on the pure functions.
        self.assertTrue(silent_boundary_met(0.05, fp))
        self.assertFalse(silent_boundary_met(0.0500001, fp))
        self.assertTrue(exists_at_weight(0.05, fp))
        self.assertFalse(exists_at_weight(0.0499, fp))
        self.assertTrue(retrieval_candidate_at_weight(0.05, fp))
        self.assertFalse(retrieval_candidate_at_weight(0.0499, fp))
        # Signal classes: unexposed=T7/no feedback, T6=exposure, T1/rejected/T3-=strong, T2/T4=adoption.
        self.assertEqual(classify_signal(None, has_feedback=False), SIGNAL_UNEXPOSED_SILENCE)
        self.assertEqual(classify_signal("T7", has_feedback=False), SIGNAL_UNEXPOSED_SILENCE)
        self.assertEqual(classify_signal("T6"), SIGNAL_EXPOSURE_UNADOPTED)
        self.assertEqual(classify_signal("T1"), SIGNAL_STRONG_NEGATIVE)
        self.assertEqual(classify_signal("T3", rejected=["x"]), SIGNAL_STRONG_NEGATIVE)
        self.assertEqual(classify_signal("T3", direction="-"), SIGNAL_STRONG_NEGATIVE)
        self.assertEqual(classify_signal("T2"), SIGNAL_ADOPTION)
        self.assertEqual(classify_signal("T4"), SIGNAL_ADOPTION)
        # Registry: only evo_enabled is the kill switch; calendar/observe-only keys never registered.
        registry = json.loads(
            (ROOT / "m2_memory_policy" / "parameters" / "registry.json").read_text(encoding="utf-8")
        )
        keys = {item["key"] for item in registry["keys"]}
        for forbidden in (
            "decay_half_life_days",
            "half_life",
            "edge.evo_observe_only",
            "observe_only",
            "edge.silent_floor",
            "edge.zero_threshold",
        ):
            self.assertNotIn(forbidden, keys)
        self.assertIn("evo_enabled", keys)
        # Static scan of the forgetting production code: no calendar decay / legacy hard values.
        paths = list((ROOT / "m2_memory_policy" / "forgetting").glob("*.py")) + [
            ROOT / "m4_channels_hosts" / "engine" / "forgetting_tools.py"
        ]
        tokens = ("decay_half_life_days", "half_life", "180", "5000", "0.85", "observe_only", "DELETE FROM")
        for path in paths:
            text = path.read_text(encoding="utf-8")
            for token in tokens:
                self.assertNotIn(token, text, f"{path.name}: forbidden token {token}")

    def test_180_day_silence_keeps_weights_bitwise_and_t7_zero_diff(self):
        a = self.save("长期不动节点甲")
        b = self.save("长期不动节点乙")
        edge = self.make_edge(a, b, u=0.11, a_value=0.03, p=0.05)
        clock = {"now": 1_700_000_000.0}
        service = ForgettingService(self.engine, self.store, clock=lambda: clock["now"])
        before = self.raw_snapshot(edge.id)
        ledger_before = self.engine.feedback.count()
        exposure_before = self.engine.feedback.exposure_state()
        clock["now"] += 180 * 86400  # no feedback / no interaction during this period
        # Observability reads must not write or decay anything.
        self.assertIsInstance(service.query_low_weight_edges(), list)
        service.get_status()
        self.assertEqual(self.raw_snapshot(edge.id), before)
        self.assertEqual(self.engine.feedback.count(), ledger_before)
        self.assertEqual(self.engine.feedback.exposure_state(), exposure_before)
        # A T7 event (explicit unexposed silence) is ledger-only with exact zero channel diff.
        receipt = service.apply_feedback({"tier": "T7", "used": [a], "feedback_event_id": "t7-unexposed"})
        self.assertEqual(receipt["applied_edges"], [])
        self.assertEqual(receipt["tier"], "T7")
        self.assertEqual(receipt["forgetting"]["signal"], SIGNAL_UNEXPOSED_SILENCE)
        self.assertEqual(self.raw_snapshot(edge.id), before)
        self.assertEqual(self.engine.feedback.exposure_state(), exposure_before)
        self.assertEqual(self.engine.feedback.count(), ledger_before + 1)
        self.assert_live_replay()

    def test_evo_enabled_false_counts_exposure_but_keeps_channels_and_strong_feedback(self):
        self.fx.set_params({"evo_enabled": False})
        a = self.save("关开关节点甲")
        b = self.save("关开关节点乙")
        edge = self.make_edge(a, b, u=0.2)
        for index in range(1, 6):
            receipt = self.service.process_unused([a], feedback_event_id=f"t6-off-{index}")
            self.assertEqual(receipt["tier"], "T6")
            self.assertEqual(receipt["applied_edges"], [])
            self.assertFalse(receipt["forgetting"]["evo_enabled"])
            self.assertIs(receipt["observe_only"], False)
            self.assertEqual(self.channels(edge.id), (0.2, 0.0, 0.0))
            self.assertEqual(self.exposure_count(edge.id), index)
        # Strong Tier-1/Tier-2 feedback still applies with the kill switch off.
        t2 = self.service.restore_on_adoption([a], tier="T2", feedback_event_id="t2-off")
        self.assertEqual(t2["tier"], "T2")
        self.assertEqual(self.channels(edge.id), (0.26, 0.0, 0.0))
        # A T1 crossing the silent threshold must NOT append silent-zero deltas while evo is off.
        c = self.save("关开关节点丙")
        d = self.save("关开关节点丁")
        edge2 = self.make_edge(c, d, u=0.14)
        t1 = self.service.apply_feedback(
            {"tier": "T1", "used": [c], "feedback_event_id": "t1-off", "reason": "纠正"}
        )
        self.assertEqual(t1["tier"], "T1")
        self.assertEqual(len(t1["applied_edges"]), 1)
        self.assertEqual(t1["forgetting"]["silenced"], [])
        self.assertEqual(self.channels(edge2.id), (0.04, 0.0, 0.0))
        self.assertLess(self.weight(edge2.id), 0.05)
        # Adoption reset the counter, so after hot re-enable three T6 rounds count 1..3 and
        # weakening starts on the third round (n=3).
        self.fx.set_params({"evo_enabled": True})
        for index in range(1, 3):
            pre = self.service.process_unused([a], feedback_event_id=f"t6-on-{index}")
            self.assertEqual(pre["applied_edges"], [])
        enabled = self.service.process_unused([a], feedback_event_id="t6-on-3")
        self.assertTrue(enabled["forgetting"]["evo_enabled"])
        self.assertEqual(self.channels(edge.id), (0.24, 0.0, 0.0))
        self.assertEqual(enabled["forgetting"]["weakened_edges"], [edge.id])
        self.assert_live_replay()

    def test_consecutive_n_3_vs_4_and_hot_switch_step_change(self):
        # n=3 (default): only from the 3rd consecutive unadopted exposure does P decrease.
        a = self.save("连续甲")
        b = self.save("连续乙")
        edge = self.make_edge(a, b, p=0.2)
        applied_counts = []
        p_values = []
        for index in range(1, 5):
            receipt = self.service.process_unused([a], feedback_event_id=f"t6-n3-{index}")
            applied_counts.append(len(receipt["applied_edges"]))
            p_values.append(round(self.snap(edge.id).p, 10))
            self.assertEqual(self.exposure_count(edge.id), index)
        self.assertEqual(applied_counts, [0, 0, 1, 1])
        self.assertEqual(p_values, [0.2, 0.2, 0.18, 0.16])
        # n=4 (hot): rounds 1..3 only count; weakening starts on the 4th round.
        c = self.save("连续丙")
        d = self.save("连续丁")
        edge2 = self.make_edge(c, d, p=0.2)
        self.fx.set_params({"edge.evo_consecutive_n": 4})
        counts = []
        values = []
        for index in range(1, 6):
            receipt = self.service.process_unused([c], feedback_event_id=f"t6-n4-{index}")
            counts.append(len(receipt["applied_edges"]))
            values.append(round(self.snap(edge2.id).p, 10))
        self.assertEqual(counts, [0, 0, 0, 1, 1])
        self.assertEqual(values, [0.2, 0.2, 0.2, 0.18, 0.16])
        self.assertEqual(self.engine.feedback.get_by_event_id("t6-n4-4")["params_snapshot"]["edge.evo_consecutive_n"], 4)
        # Changing n mid-sequence takes effect on the next round (3 counts then n=3 -> weaken at 4th).
        e = self.save("连续戊")
        f = self.save("连续己")
        edge3 = self.make_edge(e, f, p=0.2)
        self.fx.set_params({"edge.evo_consecutive_n": 4})
        for index in range(1, 4):
            receipt = self.service.process_unused([e], feedback_event_id=f"t6-mid-{index}")
            self.assertEqual(receipt["applied_edges"], [])
        self.fx.set_params({"edge.evo_consecutive_n": 3})
        receipt = self.service.process_unused([e], feedback_event_id="t6-mid-4")
        self.assertEqual(len(receipt["applied_edges"]), 1)
        self.assertEqual(round(self.snap(edge3.id).p, 10), 0.18)
        self.assertEqual(receipt["forgetting"]["consecutive_n"], 3)
        # Step hot change 0.02 -> 0.05 changes the decrement amount.
        g = self.save("连续庚")
        h = self.save("连续辛")
        edge4 = self.make_edge(g, h, p=0.2)
        self.fx.set_params({"edge.evo_weaken_step": 0.05})
        for index in range(1, 4):
            receipt = self.service.process_unused([g], feedback_event_id=f"t6-step-{index}")
        self.assertEqual(round(self.snap(edge4.id).p, 10), 0.15)
        self.assertEqual(len(receipt["applied_edges"]), 1)
        self.assertAlmostEqual(receipt["applied_edges"][0]["magnitude"], 0.05, places=9)
        self.assertAlmostEqual(receipt["forgetting"]["weaken_step"], 0.05, places=12)
        self.assert_live_replay()

    def test_pure_p_weakens_to_silence_on_ninth_round_and_t1_crosses_threshold(self):
        a = self.save("纯P甲")
        b = self.save("纯P乙")
        edge = self.make_edge(a, b, p=0.2)
        edges_before = self.sqlite_scalar("SELECT COUNT(*) FROM edges")
        for index in range(1, 9):
            self.service.process_unused([a], feedback_event_id=f"t6-p-{index}")
        snapshot8 = self.snap(edge.id)
        self.assertAlmostEqual(snapshot8.p, 0.08, places=9)
        self.assertAlmostEqual(snapshot8.weight, 0.8 * 0.9 * 0.08, places=9)
        self.assertGreater(snapshot8.weight, 0.05)
        self.assertEqual(self.service.get_status()["counts"]["silent_edges"], 0)
        receipt9 = self.service.process_unused([a], feedback_event_id="t6-p-9")
        applied = [(item["channel"], item["direction"], item["before"], item["after"]) for item in receipt9["applied_edges"]]
        self.assertEqual(len(applied), 2)
        self.assertEqual(applied[0][0], "P")
        self.assertEqual(applied[0][1], "-")
        self.assertAlmostEqual(applied[0][2], 0.08, places=9)
        self.assertAlmostEqual(applied[0][3], 0.06, places=9)
        self.assertEqual(applied[1], ("P", "-", applied[1][2], 0.0))
        self.assertAlmostEqual(applied[1][2], 0.06, places=9)
        # Exact zero (not merely within tolerance): row retained, weight 0, silent state.
        snapshot9 = self.snap(edge.id)
        self.assertEqual((snapshot9.u, snapshot9.a, snapshot9.p, snapshot9.weight), (0.0, 0.0, 0.0, 0.0))
        self.assertEqual(self.sqlite_scalar("SELECT COUNT(*) FROM edges"), edges_before)
        row9 = self.engine.feedback.get_by_event_id("t6-p-9")
        kinds = [item.get("kind") for item in row9["channel_deltas"] if item.get("applied")]
        self.assertEqual(kinds, ["exposure_weaken", "silence_zero"])
        self.assertEqual([item["edge_id"] for item in receipt9["forgetting"]["silenced"]], [edge.id])
        self.assertAlmostEqual(receipt9["forgetting"]["silenced"][0]["weight_before"], 0.0432, places=9)
        self.assertEqual(row9["params_snapshot"]["edge.silent_zero_threshold"], 0.05)
        self.assertEqual(row9["params_hash"], _sha256(row9["params_snapshot"]))
        self.assertEqual(self.exposure_count(edge.id), 9)
        # T1 strong negative (independent of the consecutive counter) also silences in the same row.
        c = self.save("T1甲")
        d = self.save("T1乙")
        edge2 = self.make_edge(c, d, u=0.14)
        t1 = self.service.apply_feedback({"tier": "T1", "used": [c], "feedback_event_id": "t1-silence"})
        self.assertTrue(t1["correction_required"])
        self.assertEqual(t1["tier"], "T1")
        self.assertEqual(t1["effect"], "wrong")
        self.assertEqual(len(t1["applied_edges"]), 2)
        self.assertAlmostEqual(t1["applied_edges"][0]["magnitude"], 0.10, places=9)
        self.assertAlmostEqual(t1["applied_edges"][0]["after"], 0.04, places=9)
        self.assertEqual(t1["applied_edges"][1]["after"], 0.0)
        self.assertEqual(self.channels(edge2.id), (0.0, 0.0, 0.0))
        self.assertEqual([item["edge_id"] for item in t1["forgetting"]["silenced"]], [edge2.id])
        self.assertEqual(self.engine.edges.list(edge_type="supersede"), ())
        # T3 negative (correction with evidence) also lowers A and can cross the silent boundary.
        g = self.save("T3甲")
        h = self.save("T3乙")
        edge3 = self.make_edge(g, h, a_value=0.08)
        self.assertAlmostEqual(self.weight(edge3.id), 0.8 * 0.9 * 0.08, places=9)
        t3 = self.service.apply_feedback(
            {
                "tier": "T3",
                "tier_direction": "-",
                "used": [g],
                "evidence": "证据显示原判断不准确",
                "feedback_event_id": "t3-silence",
            }
        )
        self.assertEqual((t3["tier"], t3["effect"], t3["direction"]), ("T3", "referenced", "-"))
        self.assertEqual([item["edge_id"] for item in t3["forgetting"]["silenced"]], [edge3.id])
        self.assertEqual(len(t3["applied_edges"]), 2)
        self.assertAlmostEqual(t3["applied_edges"][0]["after"], 0.04, places=9)
        self.assertEqual(t3["applied_edges"][1]["after"], 0.0)
        self.assertEqual(self.channels(edge3.id), (0.0, 0.0, 0.0))
        self.assertEqual(self.sqlite_scalar("SELECT COUNT(*) FROM edges"), edges_before + 2)
        self.assert_live_replay()

    def test_single_unadopted_low_edge_only_counts_until_n_then_weaken_and_silence(self):
        a = self.save("单次甲")
        b = self.save("单次乙")
        edge = self.make_edge(a, b, u=0.04)  # already below the silent threshold
        self.assertLess(self.weight(edge.id), 0.05)
        ledger_before = self.engine.feedback.count()
        for index in (1, 2):
            receipt = self.service.process_unused([a], feedback_event_id=f"single-low-{index}")
            self.assertEqual(receipt["applied_edges"], [])  # single unadopted: exposure count only
            self.assertEqual(receipt["forgetting"]["silenced"], [])
            self.assertEqual(self.channels(edge.id), (0.04, 0.0, 0.0))
            self.assertEqual(self.exposure_count(edge.id), index)
            self.assertFalse(self.service.edge_history(edge.id)["silent"])
        receipt3 = self.service.process_unused([a], feedback_event_id="single-low-3")
        self.assertEqual(len(receipt3["applied_edges"]), 2)  # n=3: weaken U 0.04 -> 0.02, then silence
        self.assertEqual([item["edge_id"] for item in receipt3["forgetting"]["silenced"]], [edge.id])
        self.assertEqual(self.raw_snapshot(edge.id), (0.0, 0.0, 0.0, 0.0))
        self.assertEqual(self.engine.feedback.count(), ledger_before + 3)
        self.assertEqual(self.exposure_count(edge.id), 3)
        self.assert_live_replay()

    def test_structural_and_supersede_edges_are_never_weakened_or_scored(self):
        a = self.save("结构甲")
        b = self.save("结构乙")
        c = self.save("结构丙")
        d = self.save("结构丁")
        related = self.make_edge(a, b, u=0.2)
        structural = self.engine.edges.create_structural(
            b, c, [{"kind": "observation", "note": "下位到上位的结构依据"}], self.actor, self.ctx()
        )
        supersede = self.engine.edges.create_supersede(
            a, d, [{"kind": "observation", "note": "旧到新替代依据"}], self.actor, self.ctx()
        )
        structural_events = len(self.engine.ledger.read_events(structural.id))
        supersede_events = len(self.engine.ledger.read_events(supersede.id))
        self.assertIsNone(self.snap(structural.id))
        self.assertIsNone(self.snap(supersede.id))
        # Exposure/weakening/T1/T2 sequences touching nodes on both non-related edges.
        for index in range(1, 13):
            self.service.process_unused([a, c], feedback_event_id=f"t6-struct-{index}")
        self.service.apply_feedback(
            {"tier": "T1", "used": [a], "rejected": [c], "feedback_event_id": "t1-struct"}
        )
        self.service.restore_on_adoption([b], tier="T2", feedback_event_id="t2-struct")
        self.assertEqual(len(self.engine.ledger.read_events(structural.id)), structural_events)
        self.assertEqual(len(self.engine.ledger.read_events(supersede.id)), supersede_events)
        self.assertEqual(structural.effective_state, "active")
        self.assertEqual(supersede.effective_state, "active")
        self.assertIsNone(self.snap(structural.id))
        self.assertIsNone(self.snap(supersede.id))
        for row in self.engine.feedback.list():
            touched = {item["edge_id"] for item in row["channel_deltas"]}
            self.assertNotIn(structural.id, touched)
            self.assertNotIn(supersede.id, touched)
            self.assertNotIn(structural.id, row["attribution"].get("forgetting", {}).get("silenced", []))
            self.assertNotIn(supersede.id, [item.get("edge_id") for item in row["attribution"].get("forgetting", {}).get("silenced", [])])
        # Only related edges ever appear in low-weight observability.
        low_ids = {item["edge_id"] for item in self.service.query_low_weight_edges()}
        self.assertNotIn(structural.id, low_ids)
        self.assertNotIn(supersede.id, low_ids)
        self.assertIn(related.id, {item["edge_id"] for item in self.service.query_low_weight_edges(edge_ids=[related.id])})
        self.assert_live_replay()

    def test_apply_silence_dry_run_idempotency_kill_switch_and_skip_reasons(self):
        a = self.save("显式甲")
        b = self.save("显式乙")
        low = self.make_edge(a, b, u=0.04)  # w = 0.0288 <= 0.05
        self.assertAlmostEqual(self.weight(low.id), 0.0288, places=9)
        ledger_before = self.engine.feedback.count()
        dry = self.service.apply_silence(dry_run=True)
        self.assertTrue(dry["dry_run"])
        self.assertFalse(dry["written"])
        self.assertEqual([item["edge_id"] for item in dry["planned"]], [low.id])
        self.assertEqual(self.engine.feedback.count(), ledger_before)
        self.assertEqual(self.channels(low.id), (0.04, 0.0, 0.0))
        applied = self.service.apply_silence(
            event_id="fgsil-test-0001", reason="显式静默转换测试"
        )
        self.assertTrue(applied["written"])
        self.assertEqual(applied["ledger_event_id"], "fgsil-test-0001")
        self.assertEqual(applied["tier"], "T6")
        self.assertEqual(applied["effect"], "irrelevant")
        self.assertEqual([item["edge_id"] for item in applied["silenced"]], [low.id])
        self.assertEqual(self.engine.feedback.count(), ledger_before + 1)
        self.assertEqual(self.channels(low.id), (0.0, 0.0, 0.0))
        self.assertEqual(self.snap(low.id).weight, 0.0)
        self.assertEqual(self.engine.edges.get(low.id).effective_state, "active")
        row = self.engine.feedback.get_by_event_id("fgsil-test-0001")
        self.assertEqual(row["attribution"]["forgetting"]["signal"], "silence_sweep")
        self.assertTrue(row["attribution"]["forgetting"]["explicit"])
        self.assertAlmostEqual(row["params_snapshot"]["edge.silent_zero_threshold"], 0.05, places=12)
        # Same event id replays from the ledger without any further write.
        duplicate = self.service.apply_silence(event_id="fgsil-test-0001")
        self.assertTrue(duplicate["duplicate"])
        self.assertFalse(duplicate["written"])
        self.assertEqual(self.engine.feedback.count(), ledger_before + 1)
        again = self.service.apply_silence(event_id="fgsil-test-0002")
        self.assertEqual(again["warnings"], ["no_silence_candidates"])
        self.assertFalse(again["written"])
        self.assertEqual(self.engine.feedback.count(), ledger_before + 1)
        # Kill switch: explicit conversion is also a no-op while evo_enabled=false.
        c = self.save("显式丙")
        d = self.save("显式丁")
        low2 = self.make_edge(c, d, u=0.04)
        self.fx.set_params({"evo_enabled": False})
        off = self.service.apply_silence()
        self.assertEqual(off["warnings"], ["evo_disabled"])
        self.assertFalse(off["written"])
        self.assertEqual(self.engine.feedback.count(), ledger_before + 1)
        self.assertEqual(self.channels(low2.id), (0.04, 0.0, 0.0))
        self.fx.set_params({"evo_enabled": True})
        # Explicit edge_ids above threshold are skipped with an auditable reason.
        e = self.save("显式戊")
        f = self.save("显式己")
        high = self.make_edge(e, f, u=0.5)
        skipped = self.service.apply_silence(edge_ids=[high.id])
        self.assertFalse(skipped["written"])
        self.assertEqual(skipped["warnings"], ["no_silence_candidates"])
        self.assertEqual(skipped["skipped"][0]["edge_id"], high.id)
        self.assertEqual(skipped["skipped"][0]["reason"], "above_silent_zero_threshold_or_already_zero")
        self.assertAlmostEqual(self.weight(high.id), 0.8 * 0.9 * 0.5, places=9)
        self.assert_live_replay()

    def test_atomic_rollback_when_silence_delta_mismatches_plan(self):
        a = self.save("原子甲")
        b = self.save("原子乙")
        edge = self.make_edge(a, b, p=0.2)
        for index in range(1, 9):
            self.service.process_unused([a], feedback_event_id=f"t6-atomic-{index}")
        ledger_before = self.engine.feedback.count()
        edge_events_before = len(self.engine.ledger.read_events(edge.id))
        snapshot_before = self.raw_snapshot(edge.id)

        def bad_silence(edge_id, channels, fp):
            return [
                {
                    "edge_id": edge_id,
                    "channel": "P",
                    "direction": "-",
                    "magnitude": 0.08,
                    "before": 0.0001,  # deliberately mismatched against the real 0.08
                    "after": 0.0,
                    "applied": True,
                    "kind": "silence_zero",
                }
            ]

        with patch("m2_memory_policy.forgetting.service.silence_deltas", side_effect=bad_silence):
            with self.assertRaises(StorageError) as raised:
                self.service.process_unused([a], feedback_event_id="t6-atomic-9")
        self.assertEqual(raised.exception.code, "E_FEEDBACK_PLAN_MISMATCH")
        # Whole transaction rolled back: ledger row, edge events, snapshot and exposure cache unchanged.
        self.assertEqual(self.engine.feedback.count(), ledger_before)
        self.assertEqual(len(self.engine.ledger.read_events(edge.id)), edge_events_before)
        self.assertEqual(self.raw_snapshot(edge.id), snapshot_before)
        self.assertEqual(self.exposure_count(edge.id), 8)
        # Without the injected mismatch the same round weakens then silently zeroes in one row.
        receipt = self.service.process_unused([a], feedback_event_id="t6-atomic-9")
        self.assertEqual(len(receipt["applied_edges"]), 2)
        self.assertEqual(self.raw_snapshot(edge.id), (0.0, 0.0, 0.0, 0.0))
        self.assertEqual(self.engine.feedback.count(), ledger_before + 1)
        self.assertEqual(self.exposure_count(edge.id), 9)
        self.assert_live_replay()

    def test_process_exposure_process_unused_and_restore_helpers(self):
        a = self.save("入口甲")
        b = self.save("入口乙")
        c = self.save("入口丙")
        e_ab = self.make_edge(a, b, u=0.12)
        e_ac = self.make_edge(a, c, u=0.08)
        receipt = self.service.process_exposure(
            [b, c], query_id="q-exposure-1", feedback_event_id="exposure-1"
        )
        self.assertEqual(receipt["tier"], "T6")
        self.assertEqual(receipt["effect"], "irrelevant")
        self.assertEqual(receipt["applied_edges"], [])
        self.assertEqual(self.exposure_count(e_ab.id), 1)
        self.assertEqual(self.exposure_count(e_ac.id), 1)
        self.assertEqual(self.channels(e_ab.id), (0.12, 0.0, 0.0))
        second = self.service.process_unused([b], query_id="q-unused-1", feedback_event_id="unused-1")
        self.assertEqual(second["tier"], "T6")
        self.assertEqual(self.exposure_count(e_ab.id), 2)
        self.assertEqual(self.exposure_count(e_ac.id), 1)
        ledger_before = self.engine.feedback.count()
        with self.assertRaises(PolicyError) as missing:
            self.service.restore_on_adoption([b], tier="T4", feedback_event_id="t4-missing-evidence")
        self.assertEqual(missing.exception.code, CHANNEL_EVIDENCE_REQUIRED_CODE)
        self.assertEqual(self.engine.feedback.count(), ledger_before)
        t4 = self.service.restore_on_adoption(
            [b], tier="T4", evidence="显式确认参考", feedback_event_id="t4-helpers"
        )
        self.assertEqual(t4["tier"], "T4")
        self.assertEqual(self.exposure_count(e_ab.id), 0)
        self.assertAlmostEqual(self.snap(e_ab.id).a, 0.02, places=9)
        self.assertAlmostEqual(self.snap(e_ab.id).u, 0.12, places=9)
        self.assertAlmostEqual(self.snap(e_ac.id).a, 0.0, places=9)
        with self.assertRaises(PolicyError) as bad_tier:
            self.service.restore_on_adoption([b], tier="T1")
        self.assertEqual(bad_tier.exception.code, FEEDBACK_EVENT_INVALID_CODE)
        with self.assertRaises(PolicyError):
            self.service.process_exposure([])
        with self.assertRaises(PolicyError):
            self.service.process_unused([])
        self.assert_live_replay()

    def test_engine_handler_module_for_t1834(self):
        from m4_channels_hosts.engine.forgetting_tools import (
            FEEDBACK_KEYS,
            ForgettingTools,
            handler_names,
        )
        from m4_channels_hosts.mcp import ToolError

        self.assertEqual(
            set(handler_names()),
            {"feedback", "status", "low_weight", "edge_history", "restore_trajectory", "apply_silence"},
        )
        self.assertIn("tier", FEEDBACK_KEYS)
        self.assertIn("exposed_ids", FEEDBACK_KEYS)
        tools = ForgettingTools(self.service, self.actor)
        a = self.save("处理器甲")
        b = self.save("处理器乙")
        edge = self.make_edge(a, b, p=0.2)
        for index in range(1, 10):
            self.service.process_unused([a], feedback_event_id=f"t6-handler-{index}")
        status = tools.status({"scene_id": self.scene})
        self.assertEqual(status["counts"]["silent_edges"], 1)
        low = tools.low_weight({"scene_id": self.scene, "limit": 5})
        self.assertEqual(low["low_weight_edges"][0]["edge_id"], edge.id)
        self.assertEqual(low["low_weight_edges"][0]["state"], "silent")
        history = tools.edge_history({"edge_id": edge.id})
        self.assertTrue(history["silent"])
        self.assertTrue(any(item["phase"] == "silence_zero" for item in history["trajectory"]))
        trajectory = tools.restore_trajectory({"edge_id": edge.id})
        self.assertTrue(trajectory["silent"])
        with self.assertRaises(ToolError) as missing:
            tools.feedback({"used": [a]})
        self.assertEqual(missing.exception.code, "invalid_argument")
        with self.assertRaises(ToolError) as no_edge:
            tools.edge_history({})
        self.assertEqual(no_edge.exception.code, "invalid_argument")
        restored = tools.feedback({"tier": "T2", "used": [a], "feedback_event_id": "handler-t2"})
        self.assertEqual(restored["tier"], "T2")
        self.assertEqual(restored["forgetting"]["restored"], [edge.id])
        self.assertAlmostEqual(self.snap(edge.id).u, 0.06, places=9)
        # apply_silence without confirm previews only; confirm=true performs the ledger write.
        c = self.save("处理器丙")
        d = self.save("处理器丁")
        low2 = self.make_edge(c, d, u=0.04)
        ledger_before = self.engine.feedback.count()
        preview = tools.apply_silence({"edge_ids": [low2.id]})
        self.assertTrue(preview["dry_run"])
        self.assertFalse(preview["written"])
        self.assertEqual(self.engine.feedback.count(), ledger_before)
        written = tools.apply_silence({"edge_ids": [low2.id], "confirm": True, "reason": "handler"})
        self.assertTrue(written["written"])
        self.assertEqual(self.engine.feedback.count(), ledger_before + 1)
        self.assertEqual(self.channels(low2.id), (0.0, 0.0, 0.0))
        self.assert_live_replay()

    def test_pure_planners_mirror_step_and_caps(self):
        fp = resolve_forgetting_params(self.store)
        channels = {"U": 0.0, "A": 0.0, "P": 0.2}
        # Before the n-th consecutive round there is no weakening.
        self.assertEqual(weakening_deltas("e1", channels, fp, consecutive_after=2), [])
        weak = weakening_deltas("e1", channels, fp, consecutive_after=3)
        self.assertEqual([item["channel"] for item in weak], ["P"])
        self.assertAlmostEqual(weak[0]["magnitude"], 0.02, places=12)
        self.assertAlmostEqual(weak[0]["after"], 0.18, places=12)
        # Zero channels are never touched; pure-P reaches exact zero once the threshold is met.
        self.assertEqual([item["channel"] for item in weakening_deltas("e1", {"U": 0.1, "A": 0.0, "P": 0.0}, fp, consecutive_after=5)], ["U"])
        fp_low = dataclasses.replace(fp, silent_zero_threshold=0.15)
        zeroed = silence_deltas("e1", {"U": 0.0, "A": 0.0, "P": 0.18}, fp_low)
        self.assertEqual(len(zeroed), 1)
        self.assertEqual(zeroed[0]["kind"], "silence_zero")
        self.assertAlmostEqual(zeroed[0]["magnitude"], 0.18, places=12)
        self.assertEqual(zeroed[0]["after"], 0.0)
        self.assertEqual(silence_deltas("e1", {"U": 0.0, "A": 0.0, "P": 0.18}, fp), [])
        # Candidate selection uses read-time composition (w_cap/ratio), inclusive boundary.
        weight_18 = compose_forgetting_weight(0.0, 0.0, 0.18, fp)
        fp_hit = dataclasses.replace(fp, silent_zero_threshold=weight_18)
        candidates = silence_candidates({"e1": {"U": 0.0, "A": 0.0, "P": 0.18}}, fp_hit)
        self.assertEqual([item["edge_id"] for item in candidates], ["e1"])
        self.assertAlmostEqual(candidates[0]["weight"], weight_18, places=12)
        self.assertEqual(silence_candidates({"e1": {"U": 0.0, "A": 0.0, "P": 0.18}}, fp), [])
        self.assertEqual(restore_candidates(["e1", "e2"], ["e2", "e3"]), ["e2"])
        self.assertAlmostEqual(
            compose_forgetting_weight(0.0, 0.0, 0.18, fp), 0.8 * 0.9 * 0.18, places=12
        )
        self.assertAlmostEqual(fp.w_cap_ratio, resolve_policy_params(self.store).w_cap_ratio, places=12)
