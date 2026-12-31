"""T-1830 silent-zero retention, threshold boundaries, recovery trajectory and low-weight visibility."""

from __future__ import annotations

import hashlib
import json
import math

from m2_memory_policy.feedback import rebuild_exposure_state
from m2_memory_policy.forgetting import (
    ForgettingService,
    SIGNAL_STRONG_NEGATIVE,
    exists_at_weight,
    resolve_forgetting_params,
    retrieval_candidate_at_weight,
    silent_boundary_met,
)
from m2_memory_policy.write import (
    CHANNEL_EVIDENCE_REQUIRED_CODE,
    PolicyError,
    evaluate_related_edge,
)

from .forgetting_test_support import ForgettingCase
from .write_test_support import bind_scene


def _sha256(value) -> str:
    return hashlib.sha256(
        json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()


class SilentZeroTests(ForgettingCase):
    def _silence_pure_p(self, a: str, b: str, prefix: str, *, rounds: int = 9):
        edge = self.make_edge(a, b, p=0.2)
        for index in range(1, rounds + 1):
            self.service.process_unused([a], feedback_event_id=f"{prefix}-{index}")
        self.assertEqual(self.raw_snapshot(edge.id), (0.0, 0.0, 0.0, 0.0))
        return edge

    # ------------------------------------------------------------------ retention / visibility
    def test_silent_zero_retains_row_default_not_recallable_and_low_weight_visible(self):
        a = self.save("静默甲")
        b = self.save("静默乙")
        edge = self.make_edge(a, b, p=0.2)
        edges_before = self.sqlite_scalar("SELECT COUNT(*) FROM edges")
        snapshot_rows_before = self.sqlite_scalar("SELECT COUNT(*) FROM edge_snapshot")
        for index in range(1, 10):
            self.service.process_unused([a], feedback_event_id=f"silent-visible-{index}")
        snapshot = self.snap(edge.id)
        self.assertEqual((snapshot.u, snapshot.a, snapshot.p, snapshot.weight), (0.0, 0.0, 0.0, 0.0))
        # Row and snapshot row retained; lifecycle state stays active (silence != archive).
        self.assertEqual(self.sqlite_scalar("SELECT COUNT(*) FROM edges"), edges_before)
        self.assertEqual(self.sqlite_scalar("SELECT COUNT(*) FROM edge_snapshot"), snapshot_rows_before)
        self.assertEqual(
            self.sqlite_scalar("SELECT COUNT(*) FROM edge_snapshot WHERE edge_id = ?", (edge.id,)), 1
        )
        self.assertEqual(
            self.sqlite_scalar("SELECT COUNT(*) FROM edges WHERE id = ?", (edge.id,)), 1
        )
        record = self.engine.edges.get(edge.id)
        self.assertIsNotNone(record)
        self.assertEqual(record.effective_state, "active")
        self.assertEqual(record.status, "active")
        report = self.service.low_weight_report()
        self.assertEqual(report["count"], 1)
        entry = report["low_weight_edges"][0]
        self.assertEqual(entry["edge_id"], edge.id)
        self.assertEqual(entry["state"], "silent")
        self.assertTrue(entry["silent"])
        self.assertEqual(entry["weight"], 0.0)
        self.assertEqual((entry["u"], entry["a"], entry["p"]), (0.0, 0.0, 0.0))
        self.assertEqual(entry["effective_state"], "active")
        self.assertFalse(entry["exists"])
        self.assertFalse(entry["retrieval_candidate"])
        self.assertFalse(entry["default_recallable"])
        self.assertEqual(entry["silent_zero_threshold"], 0.05)
        self.assertEqual(entry["existence_threshold"], 0.05)
        self.assertEqual(entry["edge_floor"], 0.0)
        self.assertEqual(report["thresholds"]["edge_floor"], 0.0)
        # Retrieval-layer composition: w=0 is below existence and filtered from candidates.
        evaluated = evaluate_related_edge(0.0, 0.0, 0.0, self.policy_params())
        self.assertFalse(evaluated["exists"])
        self.assertFalse(evaluated["retrieval_candidate"])
        self.assertEqual(evaluated["confidence"], "none")
        self.assertEqual([item["edge_id"] for item in self.service.query_low_weight_edges()], [edge.id])
        status = self.service.get_status()
        counts = status["counts"]
        self.assertEqual(counts["silent_edges"], 1)
        self.assertEqual(counts["low_weight_edges"], 1)
        self.assertEqual(counts["silence_zero_events"], 1)
        self.assertEqual(counts["exposure_tracked_edges"], 1)
        self.assertIs(status["params"]["evo_enabled"], True)
        self.assertEqual(status["params"]["edge.evo_consecutive_n"], 3)
        self.assertEqual(status["params"]["edge.silent_zero_threshold"], 0.05)
        row9 = self.engine.feedback.get_by_event_id("silent-visible-9")
        self.assertEqual(row9["attribution"]["forgetting"]["silenced"][0]["edge_id"], edge.id)
        self.assertEqual(row9["attribution"]["forgetting"]["signal"], "exposure_unadopted")
        self.assertEqual(self.exposure_count(edge.id), 9)
        self.assert_live_replay()

    # ------------------------------------------------------------------ boundary separation
    def test_silent_boundary_inclusive_existence_strict_and_edge_floor_isolated(self):
        fp = resolve_forgetting_params(self.store)
        # Pure frozen boundaries: silent uses <=, existence excludes strictly smaller values.
        self.assertTrue(silent_boundary_met(0.05, fp))
        self.assertFalse(silent_boundary_met(0.0500001, fp))
        self.assertTrue(exists_at_weight(0.05, fp))
        self.assertFalse(exists_at_weight(0.0499, fp))
        self.assertTrue(retrieval_candidate_at_weight(0.05, fp))
        self.assertFalse(retrieval_candidate_at_weight(0.0499, fp))
        a = self.save("边界甲")
        b = self.save("边界乙")
        edge = self.make_edge(a, b, u=0.15)  # w = 0.8 * 0.9 * 0.15 = 0.108
        exact_weight = self.weight(edge.id)
        below_weight = math.nextafter(exact_weight, 0.0)
        self.assertAlmostEqual(exact_weight, 0.108, places=12)
        self.fx.set_params({"edge.silent_zero_threshold": exact_weight})
        dry_equal = self.service.apply_silence(edge_ids=[edge.id], dry_run=True)
        self.assertEqual([item["edge_id"] for item in dry_equal["planned"]], [edge.id])
        self.assertFalse(dry_equal["written"])
        self.fx.set_params({"edge.silent_zero_threshold": below_weight})
        dry_below = self.service.apply_silence(edge_ids=[edge.id], dry_run=True)
        self.assertEqual(dry_below["planned"], [])
        self.assertFalse(dry_below["written"])
        self.assertEqual(dry_below["skipped"][0]["edge_id"], edge.id)
        self.assertEqual(dry_below["skipped"][0]["reason"], "above_silent_zero_threshold_or_already_zero")
        self.assertEqual(self.channels(edge.id), (0.15, 0.0, 0.0))
        # Inclusive boundary: w == threshold converts to silent zero through recorded deltas.
        self.fx.set_params({"edge.silent_zero_threshold": exact_weight})
        applied = self.service.apply_silence(edge_ids=[edge.id], event_id="fgsil-boundary-eq")
        self.assertTrue(applied["written"])
        self.assertEqual(applied["silenced"][0]["edge_id"], edge.id)
        self.assertAlmostEqual(applied["silenced"][0]["weight_before"], exact_weight, places=12)
        self.assertEqual(self.raw_snapshot(edge.id), (0.0, 0.0, 0.0, 0.0))
        # A second edge at 0.108 is NOT converted when threshold is 0.107999 (strictly above).
        c = self.save("边界丙")
        d = self.save("边界丁")
        edge2 = self.make_edge(c, d, u=0.15)
        self.fx.set_params({"edge.silent_zero_threshold": below_weight})
        ledger_before = self.engine.feedback.count()
        skipped = self.service.apply_silence(edge_ids=[edge2.id])
        self.assertFalse(skipped["written"])
        self.assertEqual(skipped["warnings"], ["no_silence_candidates"])
        self.assertAlmostEqual(self.weight(edge2.id), exact_weight, places=12)
        self.assertEqual(self.engine.feedback.count(), ledger_before)
        # edge_floor only filters retrieval candidates: storage channels and weight unchanged.
        self.fx.set_params({"edge.silent_zero_threshold": 0.05, "edge.edge_floor": 0.2})
        stored_before = self.raw_snapshot(edge2.id)
        floor_eval = evaluate_related_edge(0.15, 0.0, 0.0, self.policy_params())
        self.assertTrue(floor_eval["exists"])
        self.assertFalse(floor_eval["retrieval_candidate"])
        self.assertAlmostEqual(floor_eval["weight"], 0.108, places=12)
        self.assertEqual(self.raw_snapshot(edge2.id), stored_before)
        self.assertEqual(self.engine.feedback.count(), ledger_before)
        self.assertFalse(self.service.edge_history(edge2.id)["current"]["silent"])
        self.fx.set_params({"edge.silent_zero_threshold": 0.05, "edge.edge_floor": 0.0})
        self.assertTrue(evaluate_related_edge(0.15, 0.0, 0.0, self.policy_params())["retrieval_candidate"])
        # existence uses >= (strictly less is absent), independent from silent threshold.
        self.fx.set_params(
            {"edge.existence_threshold": math.nextafter(exact_weight, math.inf), "edge.edge_floor": 0.0}
        )
        absent = evaluate_related_edge(0.15, 0.0, 0.0, self.policy_params())
        self.assertFalse(absent["exists"])
        self.assertFalse(absent["retrieval_candidate"])
        self.assertEqual(self.raw_snapshot(edge2.id), stored_before)
        weak_entry = self.service.low_weight_report(edge_ids=[edge2.id])["low_weight_edges"][0]
        self.assertEqual(weak_entry["state"], "weak")
        self.assertFalse(weak_entry["silent"])
        self.assertFalse(weak_entry["exists"])
        self.assertFalse(weak_entry["default_recallable"])
        self.assertEqual(weak_entry["effective_state"], "active")
        self.fx.set_params({"edge.existence_threshold": exact_weight, "edge.edge_floor": 0.0})
        equal = evaluate_related_edge(0.15, 0.0, 0.0, self.policy_params())
        self.assertTrue(equal["exists"])
        self.assertTrue(equal["retrieval_candidate"])
        self.assertEqual(self.raw_snapshot(edge2.id), stored_before)
        # w_cap / w_cap_ratio participate in the read-time weight deciding silent conversion.
        # (The registry keeps edge.w_cap/w_cap_ratio non-overridable for now, so inject a
        # parameter-source view for this check; nothing is written.)
        class _CapSource:
            def __init__(self, base, overrides):
                self._base = base
                self._overrides = overrides

            def get(self, key):
                return self._overrides.get(key, self._base.get(key))

        self.fx.set_params({"edge.silent_zero_threshold": 0.1})
        before_cap = self.service.apply_silence(edge_ids=[edge2.id], dry_run=True)
        self.assertEqual(before_cap["planned"], [])
        capped = ForgettingService(self.engine, _CapSource(self.store, {"edge.w_cap": 0.5}))
        after_cap = capped.apply_silence(edge_ids=[edge2.id], dry_run=True)
        self.assertEqual([item["edge_id"] for item in after_cap["planned"]], [edge2.id])
        self.assertAlmostEqual(after_cap["planned"][0]["weight"], 0.5 * 0.9 * 0.15, places=12)
        ratio_capped = ForgettingService(
            self.engine, _CapSource(self.store, {"edge.w_cap_ratio": 0.5})
        )
        ratio_dry = ratio_capped.apply_silence(edge_ids=[edge2.id], dry_run=True)
        self.assertEqual([item["edge_id"] for item in ratio_dry["planned"]], [edge2.id])
        self.assertAlmostEqual(ratio_dry["planned"][0]["weight"], 0.8 * 0.5 * 0.15, places=12)
        self.assertEqual(self.raw_snapshot(edge2.id), stored_before)  # dry run + read-time only
        self.assertAlmostEqual(
            self.service.edge_history(edge2.id)["current"]["weight"], exact_weight, places=12
        )
        self.assert_live_replay()

    # ------------------------------------------------------------------ recovery
    def test_adoption_restores_silent_edge_with_ledger_trajectory_and_recallable(self):
        a = self.save("恢复甲")
        b = self.save("恢复乙")
        edge = self._silence_pure_p(a, b, "restore-t6")
        edges_before = self.sqlite_scalar("SELECT COUNT(*) FROM edges")
        self.assertEqual(self.exposure_count(edge.id), 9)
        ledger_before = self.engine.feedback.count()
        first = self.service.restore_on_adoption(
            [a], tier="T2", feedback_event_id="restore-t2-1"
        )
        self.assertEqual(first["tier"], "T2")
        self.assertEqual(first["effect"], "helped")
        self.assertEqual(len(first["applied_edges"]), 1)
        self.assertEqual(first["applied_edges"][0]["channel"], "U")
        self.assertEqual(first["applied_edges"][0]["before"], 0.0)
        self.assertAlmostEqual(first["applied_edges"][0]["after"], 0.06, places=9)
        self.assertEqual(first["forgetting"]["restored"], [edge.id])
        self.assertEqual(first["forgetting"]["silenced"], [])
        self.assertEqual(self.exposure_count(edge.id), 0)
        snapshot1 = self.snap(edge.id)
        self.assertEqual((round(snapshot1.u, 10), snapshot1.a, snapshot1.p), (0.06, 0.0, 0.0))
        self.assertAlmostEqual(snapshot1.weight, 0.0432, places=9)
        weak = self.service.low_weight_report(edge_ids=[edge.id])["low_weight_edges"][0]
        self.assertEqual(weak["state"], "weak")
        self.assertFalse(weak["silent"])
        self.assertFalse(weak["exists"])
        self.assertFalse(weak["default_recallable"])
        row = self.engine.feedback.get_by_event_id("restore-t2-1")
        kinds = [item.get("kind") for item in row["channel_deltas"] if item.get("applied")]
        self.assertEqual(kinds, ["adoption"])  # one adoption only; never re-silences in a positive event
        self.assertEqual(row["attribution"]["forgetting"]["restored"], [edge.id])
        # A second adoption lifts w above both thresholds: default recallable again.
        second = self.service.restore_on_adoption(
            [a], tier="T2", feedback_event_id="restore-t2-2"
        )
        self.assertEqual(second["forgetting"]["restored"], [])
        snapshot2 = self.snap(edge.id)
        self.assertAlmostEqual(snapshot2.u, 0.12, places=9)
        self.assertAlmostEqual(snapshot2.weight, 0.0864, places=9)
        self.assertEqual(self.service.low_weight_report(edge_ids=[edge.id])["low_weight_edges"], [])
        self.assertTrue(exists_at_weight(snapshot2.weight, self.service.forgetting_params()))
        self.assertTrue(
            retrieval_candidate_at_weight(snapshot2.weight, self.service.forgetting_params())
        )
        self.assertEqual(self.exposure_count(edge.id), 0)
        self.assertEqual(self.sqlite_scalar("SELECT COUNT(*) FROM edges"), edges_before)
        self.assertEqual(self.engine.feedback.count(), ledger_before + 2)
        history = self.service.edge_history(edge.id)
        self.assertEqual(
            [item["action"] for item in history["silent_transitions"]], ["silenced", "restored"]
        )
        self.assertEqual(history["silent_transitions"][0]["tier"], "T6")
        self.assertEqual(history["silent_transitions"][1]["tier"], "T2")
        phases = [item["phase"] for item in history["trajectory"]]
        self.assertIn("weaken", phases)
        self.assertIn("silence_zero", phases)
        self.assertEqual(phases.count("adoption"), 2)
        self.assertEqual(history["trajectory"][0]["before"], 0.2)
        self.assertEqual(history["trajectory"][-1]["after"], 0.12)
        recovery = self.service.restore_trajectory(edge.id)
        self.assertTrue(recovery["restored"])
        self.assertFalse(recovery["silent"])
        self.assertEqual(
            [item["phase"] for item in recovery["steps"]],
            [item["phase"] for item in history["trajectory"]],
        )
        status = self.service.get_status()
        self.assertEqual(status["counts"]["restore_events"], 1)
        self.assertEqual(status["counts"]["silence_zero_events"], 1)
        self.assertEqual(status["counts"]["silent_edges"], 0)
        self.assert_live_replay()
        # T4 (evidence required) also restores; T2+T4 combined crosses the threshold.
        c = self.save("恢复丙")
        d = self.save("恢复丁")
        edge2 = self._silence_pure_p(c, d, "restore2-t6")
        ledger_before2 = self.engine.feedback.count()
        zero_snapshot = self.raw_snapshot(edge2.id)
        with self.assertRaises(PolicyError) as missing:
            self.service.restore_on_adoption([c], tier="T4", feedback_event_id="restore-t4-missing")
        self.assertEqual(missing.exception.code, CHANNEL_EVIDENCE_REQUIRED_CODE)
        self.assertEqual(self.engine.feedback.count(), ledger_before2)
        self.assertEqual(self.raw_snapshot(edge2.id), zero_snapshot)
        t4 = self.service.restore_on_adoption(
            [c], tier="T4", evidence="显式确认恢复参考", feedback_event_id="restore-t4-1"
        )
        self.assertEqual(t4["tier"], "T4")
        self.assertEqual(t4["forgetting"]["restored"], [edge2.id])
        snapshot_t4 = self.snap(edge2.id)
        self.assertAlmostEqual(snapshot_t4.a, 0.02, places=9)
        self.assertAlmostEqual(snapshot_t4.weight, 0.8 * 0.9 * 0.02, places=9)
        weak2 = self.service.low_weight_report(edge_ids=[edge2.id])["low_weight_edges"][0]
        self.assertEqual(weak2["state"], "weak")
        self.assertFalse(weak2["silent"])
        self.service.restore_on_adoption([c], tier="T2", feedback_event_id="restore-t2-after-t4")
        snapshot3 = self.snap(edge2.id)
        self.assertAlmostEqual(snapshot3.u, 0.06, places=9)
        self.assertAlmostEqual(snapshot3.a, 0.02, places=9)
        self.assertAlmostEqual(snapshot3.weight, 0.8 * 0.9 * 0.08, places=9)
        self.assertGreater(snapshot3.weight, 0.05)
        self.assertEqual(self.service.low_weight_report(edge_ids=[edge2.id])["low_weight_edges"], [])
        self.assertEqual(self.exposure_count(edge2.id), 0)
        self.assert_live_replay()

    # ------------------------------------------------------------------ zero delete / audit
    def test_zero_delete_conservation_nodes_untouched_and_rebuilt_exposure(self):
        a = self.save("守恒甲")
        b = self.save("守恒乙")
        node_a_before = {
            name: getattr(self.engine.nodes.get(a), name)
            for name in ("title", "body", "status", "scene_id", "revision", "updated_at")
        }
        node_b_before = {
            name: getattr(self.engine.nodes.get(b), name)
            for name in ("title", "body", "status", "scene_id", "revision", "updated_at")
        }
        edge = self.make_edge(a, b, u=0.14)
        edges_before = self.sqlite_scalar("SELECT COUNT(*) FROM edges")
        snapshots_before = self.sqlite_scalar("SELECT COUNT(*) FROM edge_snapshot")
        ledger_before = self.engine.feedback.count()
        events_before = len(self.engine.ledger.read_events(edge.id))
        # T6 weakening from the 3rd round: 0.14 -> 0.12 -> 0.10 -> 0.08 -> 0.06 -> 0.04
        # (w=0.0288 <= 0.05) is silently zeroed inside that round; further rounds are ledger-only.
        for index in range(1, 13):
            self.service.process_unused([a], feedback_event_id=f"conserve-t6-{index}")
        self.assertEqual(self.raw_snapshot(edge.id), (0.0, 0.0, 0.0, 0.0))
        self.assertTrue(self.service.edge_history(edge.id)["silent"])
        self.assertEqual(self.exposure_count(edge.id), 12)
        self.service.restore_on_adoption([a], tier="T2", feedback_event_id="conserve-t2-1")
        self.service.restore_on_adoption([a], tier="T2", feedback_event_id="conserve-t2-2")
        self.assertAlmostEqual(self.snap(edge.id).u, 0.12, places=9)
        self.service.apply_feedback(
            {"tier": "T1", "used": [a], "feedback_event_id": "conserve-t1", "reason": "强负纠正"}
        )
        self.assertEqual(self.raw_snapshot(edge.id), (0.0, 0.0, 0.0, 0.0))
        self.assertEqual(self.engine.feedback.get_by_event_id("conserve-t1")["attribution"]["forgetting"]["signal"], SIGNAL_STRONG_NEGATIVE)
        # No physical deletion anywhere: edges/snapshot row counts are conserved.
        self.assertEqual(self.sqlite_scalar("SELECT COUNT(*) FROM edges"), edges_before)
        self.assertEqual(self.sqlite_scalar("SELECT COUNT(*) FROM edge_snapshot"), snapshots_before)
        self.assertEqual(self.sqlite_scalar("SELECT COUNT(*) FROM edges WHERE id = ?", (edge.id,)), 1)
        self.assertEqual(self.sqlite_scalar("SELECT COUNT(*) FROM edge_snapshot WHERE edge_id = ?", (edge.id,)), 1)
        self.assertEqual(self.engine.feedback.count(), ledger_before + 15)
        self.assertGreater(len(self.engine.ledger.read_events(edge.id)), events_before)
        record = self.engine.edges.get(edge.id)
        self.assertEqual(record.effective_state, "active")
        self.assertEqual(record.status, "active")
        # Node bodies/status/scenes/revisions are untouched by forgetting.
        for node_id, before in ((a, node_a_before), (b, node_b_before)):
            node = self.engine.nodes.get(node_id)
            after = {
                name: getattr(node, name)
                for name in ("title", "body", "status", "scene_id", "revision", "updated_at")
            }
            self.assertEqual(after, before)
        status = self.service.get_status()
        self.assertEqual(status["counts"]["ledger_events"], 15)
        self.assertEqual(status["counts"]["silent_edges"], 1)
        self.assertEqual(status["counts"]["restore_events"], 1)
        self.assert_live_replay()
        rebuilt = rebuild_exposure_state(self.engine)
        self.assertGreaterEqual(rebuilt["edges_synced"], 1)
        self.assertEqual(rebuilt["rebuilt"][edge.id], 0)
        self.assert_live_replay()
        # Production forgetting code has no physical delete / status rewrite statements.
        forgetting_dir = __import__("pathlib").Path(__file__).resolve().parents[2] / "m2_memory_policy" / "forgetting"
        for path in forgetting_dir.glob("*.py"):
            text = path.read_text(encoding="utf-8")
            self.assertNotIn("DELETE FROM", text)
            self.assertNotIn("DROP TABLE", text)
            self.assertNotIn("UPDATE edges SET status", text)

    # ------------------------------------------------------------------ params / replay
    def test_params_snapshot_and_replay_across_hot_threshold_changes(self):
        a = self.save("热改甲")
        b = self.save("热改乙")
        edge = self.make_edge(a, b, p=0.2)
        for index in range(1, 9):
            self.service.process_unused([a], feedback_event_id=f"hot-{index}")
        row8 = self.engine.feedback.get_by_event_id("hot-8")
        snapshot8 = row8["params_snapshot"]
        self.assertEqual(snapshot8["edge.silent_zero_threshold"], 0.05)
        self.assertEqual(snapshot8["edge.existence_threshold"], 0.05)
        self.assertEqual(snapshot8["edge.edge_floor"], 0.0)
        self.assertEqual(snapshot8["edge.evo_consecutive_n"], 3)
        self.assertEqual(snapshot8["edge.evo_weaken_step"], 0.02)
        self.assertEqual(snapshot8["edge.w_cap"], 0.8)
        self.assertEqual(snapshot8["edge.w_cap_ratio"], 0.9)
        self.assertIs(snapshot8["evo_enabled"], True)
        self.assertEqual(row8["params_hash"], _sha256(snapshot8))
        self.assertAlmostEqual(self.snap(edge.id).p, 0.08, places=9)
        self.fx.set_params(
            {
                "edge.evo_consecutive_n": 4,
                "edge.evo_weaken_step": 0.01,
                "edge.silent_zero_threshold": 0.04,
            }
        )
        r9 = self.service.process_unused([a], feedback_event_id="hot-9")
        self.assertEqual(len(r9["applied_edges"]), 1)
        self.assertAlmostEqual(self.snap(edge.id).p, 0.07, places=9)
        self.assertAlmostEqual(self.snap(edge.id).weight, 0.8 * 0.9 * 0.07, places=9)
        self.assertEqual(r9["forgetting"]["silenced"], [])
        row9 = self.engine.feedback.get_by_event_id("hot-9")
        snapshot9 = row9["params_snapshot"]
        self.assertEqual(snapshot9["edge.evo_consecutive_n"], 4)
        self.assertEqual(snapshot9["edge.evo_weaken_step"], 0.01)
        self.assertEqual(snapshot9["edge.silent_zero_threshold"], 0.04)
        self.assertNotEqual(row9["params_hash"], row8["params_hash"])
        self.assertEqual(row9["params_hash"], _sha256(snapshot9))
        r10 = self.service.process_unused([a], feedback_event_id="hot-10")
        self.assertEqual(len(r10["applied_edges"]), 1)
        self.assertAlmostEqual(self.snap(edge.id).p, 0.06, places=9)
        self.assertGreater(self.snap(edge.id).weight, 0.04)
        r11 = self.service.process_unused([a], feedback_event_id="hot-11")
        self.assertEqual(len(r11["applied_edges"]), 2)
        self.assertEqual(self.raw_snapshot(edge.id), (0.0, 0.0, 0.0, 0.0))
        self.assertEqual([item["edge_id"] for item in r11["forgetting"]["silenced"]], [edge.id])
        self.assertAlmostEqual(r11["forgetting"]["silenced"][0]["weight_before"], 0.8 * 0.9 * 0.05, places=9)
        # Hot parameter change moved the silent transition from w<=0.05 to w<=0.04 (round 11).
        self.assertEqual(self.exposure_count(edge.id), 11)
        status = self.service.get_status()
        self.assertEqual(status["params"]["edge.evo_consecutive_n"], 4)
        self.assertEqual(status["params"]["edge.evo_weaken_step"], 0.01)
        self.assertEqual(status["params"]["edge.silent_zero_threshold"], 0.04)
        for row in self.engine.feedback.list():
            self.assertEqual(row["params_hash"], _sha256(row["params_snapshot"]))
        self.assert_live_replay()

    # ------------------------------------------------------------------ low-weight query scopes
    def test_low_weight_query_scene_filter_limit_and_include_silent(self):
        scene2 = bind_scene(self.engine, "C:/work/forgetting-other-scene")
        a = self.save("查询甲")
        b = self.save("查询乙")
        silent = self._silence_pure_p(a, b, "query-t6")
        c = self.save("查询丙")
        d = self.save("查询丁")
        weak = self.make_edge(c, d, u=0.04)
        e = self.save("查询戊", scene_id=scene2)
        f = self.save("查询己", scene_id=scene2)
        weak2 = self.make_edge(e, f, u=0.04)
        report_all = self.service.low_weight_report()
        self.assertEqual(report_all["count"], 3)
        ids_all = {item["edge_id"] for item in report_all["low_weight_edges"]}
        self.assertEqual(ids_all, {silent.id, weak.id, weak2.id})
        report_scene1 = self.service.low_weight_report(scene_id=self.scene)
        self.assertEqual({item["edge_id"] for item in report_scene1["low_weight_edges"]}, {silent.id, weak.id})
        report_scene2 = self.service.low_weight_report(scene_id=scene2)
        self.assertEqual([item["edge_id"] for item in report_scene2["low_weight_edges"]], [weak2.id])
        self.assertEqual(len(self.service.low_weight_report(limit=1)["low_weight_edges"]), 1)
        without_silent = self.service.low_weight_report(include_silent=False)
        self.assertEqual({item["edge_id"] for item in without_silent["low_weight_edges"]}, {weak.id, weak2.id})
        by_edge = self.service.low_weight_report(edge_ids=[silent.id])
        self.assertEqual([item["state"] for item in by_edge["low_weight_edges"]], ["silent"])
        status1 = self.service.get_status(scene_id=self.scene)
        self.assertEqual(status1["counts"]["silent_edges"], 1)
        self.assertEqual(status1["counts"]["weak_edges"], 1)
        self.assertEqual(status1["counts"]["low_weight_edges"], 2)
        self.assertEqual(status1["counts"]["ledger_events"], 9)
        status2 = self.service.get_status(scene_id=scene2)
        self.assertEqual(status2["counts"]["silent_edges"], 0)
        self.assertEqual(status2["counts"]["weak_edges"], 1)
        self.assertEqual(status2["counts"]["low_weight_edges"], 1)
        self.assertEqual(status2["counts"]["ledger_events"], 0)
        self.assert_live_replay()
