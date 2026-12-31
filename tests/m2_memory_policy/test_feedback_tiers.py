"""T1–T7 feedback tiers, U/A/P caps, attribution/edge cap, T1 correction confirmation (T-1829)."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from m1_memory_core.storage import RelatedDeltaSpec
from m2_memory_policy.feedback import (
    build_save_supersede_decision,
    apply_confirmed_supersede,
    compute_g_t,
)
from m2_memory_policy.feedback.correction import correction_candidates
from m2_memory_policy.relation_ops import RelationOpsService
from m2_memory_policy.write import (
    CHANNEL_EVIDENCE_REQUIRED_CODE,
    FEEDBACK_EVENT_INVALID_CODE,
    PolicyError,
)

from .write_test_support import BankFixture, base_request, bind_scene, make_actor

SEED = {"kind": "event", "event_id": "seed"}


class FeedbackTierTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="knowu-feedback-tiers-")
        self.addCleanup(self._tmp.cleanup)
        self.fx = BankFixture(Path(self._tmp.name))
        self.addCleanup(self.fx.close)
        self.engine = self.fx.engine
        self.service = self.fx.service
        self.actor = make_actor()
        self.scene = bind_scene(self.engine, "C:/work/feedback-tiers")

    # ------------------------------------------------------------------ helpers
    def save(self, title: str, body: str | None = None, **overrides) -> str:
        receipt = self.service.save(
            base_request(scene_id=self.scene, title=title, body=body or f"这是{title}的独立正文内容。", **overrides),
            actor=self.actor,
        )
        self.assertIn(receipt["decision"], ("allowed", "allowed_with_warnings"), receipt)
        return receipt["node_id"]

    def make_edge(self, a: str, b: str, *, u: float = 0.0, a_value: float = 0.0, p: float = 0.0):
        ctx = self.engine.issue_context(operation_id=self.engine.id_factory.new("op"), actor=self.actor)
        deltas = []
        if u:
            deltas.append(RelatedDeltaSpec("U", "+", u, [SEED]))
        if a_value:
            deltas.append(RelatedDeltaSpec("A", "+", a_value, [{"kind": "observation", "note": "seed a"}]))
        if p:
            deltas.append(RelatedDeltaSpec("P", "+", p, [SEED]))
        return self.engine.edges.get_or_create_related(a, b, self.actor, ctx, initial_deltas=deltas)

    def snap(self, edge_id: str):
        return self.engine.edges.get_snapshot(edge_id, self.engine.edge_params)

    def feedback(self, event_id: str, **fields):
        event = {"feedback_event_id": event_id, "unused": [], "rejected": []}
        event.update(fields)
        return self.service.apply_feedback(event, actor=self.actor)

    def rows(self):
        return self.engine.feedback.list()

    def channel_values(self, edge_id: str):
        s = self.snap(edge_id)
        return (round(s.u, 10), round(s.a, 10), round(s.p, 10))

    # ------------------------------------------------------------------ T1–T7 sequence
    def test_t1_to_t7_sequence_and_ledger_rows(self):
        a = self.save("节点甲标题")
        b = self.save("节点乙标题")
        c = self.save("节点丙标题")
        e_ab = self.make_edge(a, b)
        e_ac = self.make_edge(a, c)
        rows_before = len(self.rows())

        r = self.feedback("t2-1", tier="T2", used=[a])
        self.assertEqual((r["tier"], r["effect"], r["direction"]), ("T2", "helped", "+"))
        self.assertEqual(self.channel_values(e_ab.id), (0.06, 0.0, 0.0))
        self.assertEqual(self.channel_values(e_ac.id), (0.06, 0.0, 0.0))
        self.assertEqual(r["edges_strengthened"], 2)
        self.assertEqual(r["recorded"]["used"], 1)

        r = self.feedback("t4-1", tier="T4", used=[a], evidence="显式参考")
        self.assertEqual((r["tier"], r["effect"], r["direction"]), ("T4", "referenced", "+"))
        self.assertEqual(self.channel_values(e_ab.id), (0.06, 0.02, 0.0))

        r = self.feedback("t3-1", tier="T3", tier_direction="-", used=[a], evidence="证据显示不准确")
        self.assertEqual((r["tier"], r["effect"], r["direction"]), ("T3", "referenced", "-"))
        # v5.1 silent-zero: the negative A action drops w to 0.0432 <= 0.05, so the
        # same transaction records ledger channel deltas zeroing U as well.
        self.assertEqual(self.channel_values(e_ab.id), (0.0, 0.0, 0.0))
        self.assertAlmostEqual(r["applied_edges"][0]["magnitude"], 0.02, places=9)
        self.assertIn(
            e_ab.id, [item["edge_id"] for item in r["forgetting"]["silenced"]]
        )
        self.assertTrue(any(item["channel"] == "U" and item["magnitude"] == 0.06 for item in r["applied_edges"]))

        r = self.feedback("t3-2", tier="T3", used=[a], evidence="证据确认")
        self.assertEqual(r["direction"], "+")
        self.assertEqual(self.channel_values(e_ab.id), (0.0, 0.04, 0.0))

        r = self.feedback("t1-1", tier="T1", used=[a])
        self.assertEqual((r["tier"], r["effect"], r["direction"]), ("T1", "wrong", "-"))
        self.assertTrue(r["correction_required"])
        self.assertEqual(r["supersede_candidate_node_ids"], [a])
        self.assertEqual(self.channel_values(e_ab.id), (0.0, 0.0, 0.0))
        self.assertEqual(self.engine.edges.list(edge_type="supersede"), ())
        self.assertTrue(any(item["channel"] == "A" and item["magnitude"] == 0.04 for item in r["applied_edges"]))

        # T5 ledger-only: exact zero diff (channels, weight, events, exposure)
        before_snap = self.snap(e_ab.id)
        before_events = len(self.engine.ledger.read_events(e_ab.id))
        before_exposure = self.engine.feedback.exposure_state()
        r = self.feedback("t5-1", tier="T5", used=[a], reason="noop ledger")
        after_snap = self.snap(e_ab.id)
        self.assertEqual((after_snap.u, after_snap.a, after_snap.p, after_snap.weight), (before_snap.u, before_snap.a, before_snap.p, before_snap.weight))
        self.assertEqual(len(self.engine.ledger.read_events(e_ab.id)), before_events)
        self.assertEqual(self.engine.feedback.exposure_state(), before_exposure)
        self.assertEqual(r["applied_edges"], [])
        self.assertEqual((r["tier"], r["effect"], r["direction"]), ("T5", "irrelevant", None))

        # T6 (3 rounds): first two only increment exposure counters; 3rd reaches n=3 and
        # weakens non-zero channels (channels are 0 here so no channel write happens).
        counts = []
        for index in range(3):
            r = self.feedback(f"t6-{index}", tier="T6", unused=[a])
            self.assertEqual((r["tier"], r["effect"], r["direction"]), ("T6", "irrelevant", None))
            counts.append({item["edge_id"]: item["consecutive_unadopted"] for item in self.engine.feedback.exposure_state()})
        self.assertEqual(counts[0][e_ab.id], 1)
        self.assertEqual(counts[1][e_ab.id], 2)
        self.assertEqual(counts[2][e_ab.id], 3)
        self.assertEqual(self.channel_values(e_ab.id), (0.0, 0.0, 0.0))

        # T7 silence: exact zero diff, no exposure update, ledger row still appended
        before_snap = self.snap(e_ab.id)
        before_exposure = self.engine.feedback.exposure_state()
        before_events = len(self.engine.ledger.read_events(e_ab.id))
        r = self.feedback("t7-1", tier="T7", used=[a])
        after_snap = self.snap(e_ab.id)
        self.assertEqual((after_snap.u, after_snap.a, after_snap.p, after_snap.weight), (before_snap.u, before_snap.a, before_snap.p, before_snap.weight))
        self.assertEqual(self.engine.feedback.exposure_state(), before_exposure)
        self.assertEqual(len(self.engine.ledger.read_events(e_ab.id)), before_events)
        self.assertEqual(r["applied_edges"], [])
        self.assertEqual((r["tier"], r["effect"], r["direction"]), ("T7", "irrelevant", None))
        self.assertEqual(r["attribution"]["targets"][0]["node_id"], a)

        # 10 rows written: T2,T4,T3-,T3+,T1,T5,T6*3,T7
        rows = self.rows()
        self.assertEqual(len(rows), rows_before + 10)
        self.assertEqual(
            [row["tier"] for row in rows],
            ["T2", "T4", "T3", "T3", "T1", "T5", "T6", "T6", "T6", "T7"],
        )
        self.assertEqual(
            [row["effect"] for row in rows],
            ["helped", "referenced", "referenced", "referenced", "wrong", "irrelevant", "irrelevant", "irrelevant", "irrelevant", "irrelevant"],
        )
        for row in rows:
            self.assertEqual(len(row["params_hash"]), 64)
            self.assertIsNone(row["batch_id"])
            self.assertTrue(row["tier"] and row["effect"])
            self.assertIn("targets", row["attribution"])
            self.assertIn("max_edges_applied", row["attribution"])
            self.assertIn("feedback.tier.t1.magnitude", row["params_snapshot"])
            self.assertIn("edge.channel_cap.a", row["params_snapshot"])
        # T5/T7 have no applied channel deltas; T1 ledger row records correction flag
        by_tier = {}
        for row in rows:
            by_tier.setdefault(row["tier"], []).append(row)
        for row in by_tier["T5"] + by_tier["T7"]:
            self.assertFalse(any(item.get("applied") for item in row["channel_deltas"]))
        self.assertTrue(by_tier["T1"][0]["attribution"]["correction_required"])
        self.assertEqual(by_tier["T1"][0]["attribution"]["supersede_candidate_node_ids"], [a])

    # ------------------------------------------------------------------ validation
    def test_tier_effect_validation_and_direction_rules(self):
        a = self.save("节点甲标题")
        b = self.save("节点乙标题")
        e = self.make_edge(a, b, u=0.5)
        with self.assertRaises(PolicyError) as ctx:
            self.feedback("bad-1", used=[a])
        self.assertEqual(ctx.exception.code, FEEDBACK_EVENT_INVALID_CODE)
        with self.assertRaises(PolicyError) as ctx:
            self.feedback("bad-2", effect="bogus", used=[a])
        self.assertEqual(ctx.exception.code, FEEDBACK_EVENT_INVALID_CODE)
        for tier, direction in (("T1", "+"), ("T2", "-"), ("T4", "-"), ("T5", "+"), ("T6", "-"), ("T7", "+")):
            with self.subTest(tier=tier, direction=direction):
                with self.assertRaises(PolicyError) as ctx:
                    self.feedback(f"bad-dir-{tier}", tier=tier, tier_direction=direction, used=[a], evidence="x")
                self.assertEqual(ctx.exception.code, FEEDBACK_EVENT_INVALID_CODE)
        # A tiers require evidence/reason
        for tier in ("T3", "T4"):
            with self.assertRaises(PolicyError) as ctx:
                self.feedback(f"noev-{tier}", tier=tier, used=[a])
            self.assertEqual(ctx.exception.code, CHANNEL_EVIDENCE_REQUIRED_CODE)
            # reason alone does not satisfy the A evidence gate (5723)
            with self.assertRaises(PolicyError) as ctx:
                self.feedback(f"reason-only-{tier}", tier=tier, used=[a], reason="仅原因不算证据")
            self.assertEqual(ctx.exception.code, CHANNEL_EVIDENCE_REQUIRED_CODE)
        self.assertEqual(len(self.rows()), 0)
        self.assertEqual(self.channel_values(e.id), (0.5, 0.0, 0.0))
        # explicit tier wins over legacy effect (ledger effect derived from tier)
        r = self.feedback("conflict-1", effect="helped", tier="T1", used=[a])
        self.assertEqual((r["tier"], r["effect"]), ("T1", "wrong"))
        self.assertAlmostEqual(self.channel_values(e.id)[0], 0.4, places=9)
        # legacy effect mapping: helped->T2, referenced->T4, irrelevant->T6, wrong->T1
        for effect, tier in (("helped", "T2"), ("referenced", "T4"), ("irrelevant", "T6"), ("wrong", "T1")):
            r = self.feedback(
                f"legacy-{effect}",
                effect=effect,
                used=[a],
                evidence="证据" if effect == "referenced" else "",
            )
            self.assertEqual(r["tier"], tier, effect)

    # ------------------------------------------------------------------ caps & magnitudes
    def test_u_a_caps_saturation_and_parameter_driven_magnitudes(self):
        a = self.save("节点甲标题")
        b = self.save("节点乙标题")
        c = self.save("节点丙标题")
        d = self.save("节点丁标题")
        e = self.make_edge(a, b, u=0.98, a_value=0.69)
        r = self.feedback("cap-u-1", tier="T2", used=[a])
        self.assertEqual(self.channel_values(e.id)[0], 1.0)
        self.assertAlmostEqual(r["applied_edges"][0]["magnitude"], 0.02, places=9)
        r2 = self.feedback("cap-u-2", tier="T2", used=[a])
        self.assertEqual(r2["applied_edges"], [])
        self.assertTrue(
            any(item.get("skipped_reason") == "at_cap" and not item["applied"] for item in self.rows()[-1]["channel_deltas"])
        )
        r3 = self.feedback("cap-a-1", tier="T4", used=[a], evidence="证据")
        self.assertEqual(self.channel_values(e.id)[1], 0.7)
        self.assertAlmostEqual(r3["applied_edges"][0]["magnitude"], 0.01, places=9)
        self.feedback("cap-a-2", tier="T4", used=[a], evidence="证据")
        self.assertEqual(self.channel_values(e.id)[1], 0.7)
        # hot override of tier magnitudes changes the next feedback and params_hash
        hash_before = self.rows()[-1]["params_hash"]
        self.fx.set_params({"feedback.tier.t2.magnitude": 0.08})
        e2 = self.make_edge(c, d, u=0.0)
        r4 = self.feedback("param-t2", tier="T2", used=[c])
        self.assertAlmostEqual(self.channel_values(e2.id)[0], 0.08, places=9)
        self.assertNotEqual(self.rows()[-1]["params_hash"], hash_before)
        self.assertEqual(self.rows()[-1]["params_snapshot"]["feedback.tier.t2.magnitude"], 0.08)
        # T1 magnitude hot override within 0.08–0.12
        e3 = self.make_edge(a, c, u=0.5)
        self.fx.set_params({"feedback.tier.t1.magnitude": 0.12})
        r5 = self.feedback("param-t1", tier="T1", used=[a])
        self.assertAlmostEqual(r5["applied_edges"][0]["magnitude"], 0.12, places=9)
        self.assertAlmostEqual(self.channel_values(e3.id)[0], 0.38, places=9)

    def test_negative_feedback_saturates_and_never_writes_negative(self):
        a = self.save("节点甲标题")
        b = self.save("节点乙标题")
        c = self.save("节点丙标题")
        e1 = self.make_edge(a, b, u=0.03, a_value=0.02, p=0.02)
        e2 = self.make_edge(a, c, u=0.0, a_value=0.5)
        r = self.feedback("neg-1", tier="T1", used=[a])
        self.assertEqual(self.channel_values(e1.id), (0.0, 0.0, 0.0))
        self.assertAlmostEqual(self.channel_values(e2.id)[1], 0.4, places=9)  # 0.5 - 0.10, not -0.20
        for action in r["applied_edges"]:
            self.assertGreaterEqual(action["before"] - action["after"], 0.0)
            self.assertGreaterEqual(action["after"], 0.0)
            self.assertGreater(action["magnitude"], 0)
        deltas = [item for item in self.rows()[-1]["channel_deltas"] if item["applied"]]
        self.assertTrue(all(item["after"] >= 0 for item in deltas))
        # T2 on the zeroed edge only adds to U; A/P stay zero
        self.feedback("pos-after-neg", tier="T2", used=[a])
        self.assertEqual(self.channel_values(e1.id), (0.06, 0.0, 0.0))

    def test_ten_t1_correction_groups_lower_weight_and_never_auto_supersede(self):
        groups = []
        for index in range(10):
            old = self.save(f"纠正样本{index:02d}旧节点")
            other = self.save(f"纠正样本{index:02d}对照节点")
            edge = self.make_edge(old, other, u=0.2, a_value=0.1, p=0.05)
            groups.append((old, edge))
        for index, (old, edge) in enumerate(groups):
            before = self.snap(edge.id)
            receipt = self.feedback(f"t1-group-{index}", tier="T1", used=[old], reason=f"纠正样本 {index}")
            self.assertEqual(receipt["tier"], "T1")
            self.assertTrue(receipt["correction_required"])
            self.assertEqual(receipt["supersede_candidate_node_ids"], [old])
            after = self.snap(edge.id)
            self.assertGreaterEqual(after.u, 0.0)
            self.assertGreaterEqual(after.a, 0.0)
            self.assertGreaterEqual(after.p, 0.0)
            self.assertAlmostEqual(after.u, 0.1, places=9)
            self.assertEqual(after.a, 0.0)
            self.assertEqual(after.p, 0.0)
            self.assertLess(after.weight, before.weight)
            row = self.rows()[-1]
            self.assertEqual(row["tier"], "T1")
            self.assertEqual(row["reason"], f"纠正样本 {index}")
            self.assertTrue(row["attribution"]["correction_required"])
            self.assertEqual(row["attribution"]["supersede_candidate_node_ids"], [old])
        # 10 correction samples never created supersede edges by themselves
        self.assertEqual(self.engine.edges.list(edge_type="supersede"), ())
        # and the supersede candidates are still resolvable (explicit confirmation still required)
        self.assertEqual(len({old for old, _edge in groups}), 10)

    # ------------------------------------------------------------------ edge cap / attribution
    def test_single_event_edge_limit_and_attribution_paths(self):
        hub = self.save("中心节点标题")
        leaves = [self.save(f"叶子节点{index:02d}") for index in range(25)]
        edges = [self.make_edge(hub, leaf) for leaf in leaves]
        r = self.feedback("cap-25", tier="T2", used=[hub])
        self.assertEqual(len(r["applied_edges"]), 20)
        applied_edge_ids = {item["edge_id"] for item in r["applied_edges"]}
        self.assertEqual(len({item["edge_id"] for item in r["attribution"]["skipped"]}), 5)
        self.assertTrue(all(item["reason"] == "max_edges_per_update" for item in r["attribution"]["skipped"]))
        self.assertEqual(r["attribution"]["max_edges_applied"], 20)
        skipped_ids = {item["edge_id"] for item in r["attribution"]["skipped"]}
        self.assertEqual(applied_edge_ids | skipped_ids, {edge.id for edge in edges})
        for edge in edges:
            expected = 0.06 if edge.id in applied_edge_ids else 0.0
            self.assertAlmostEqual(self.channel_values(edge.id)[0], expected, places=9)
        ledger_row = self.rows()[-1]
        self.assertEqual(len([item for item in ledger_row["channel_deltas"] if item["applied"]]), 20)
        self.assertEqual(len([item for item in ledger_row["channel_deltas"] if item.get("skipped_reason") == "max_edges_per_update"]), 5)
        # hot param: max edges per update = 5 -> only 5 more updates
        self.fx.set_params({"feedback.max_edges_per_update": 5})
        r2 = self.feedback("cap-5", tier="T2", used=[hub])
        self.assertEqual(len({item["edge_id"] for item in r2["applied_edges"]}), 5)
        self.assertEqual(len(r2["attribution"]["skipped"]), 20)
        self.assertEqual(r2["attribution"]["max_edges_applied"], 5)

        # attribution paths: no used_nodes -> credit = path_decay ** hops; not averaged
        p0, p1, p2, p3 = (self.save(f"路径节点{i}") for i in range(4))
        p01 = self.make_edge(p0, p1)
        p12 = self.make_edge(p1, p2)
        p23 = self.make_edge(p2, p3)
        r3 = self.feedback(
            "path-1",
            tier="T2",
            used=[],
            attribution_paths=[{"nodes": [p0, p1, p2], "from": p0, "to": p2}],
        )
        self.assertEqual(r3["attribution"]["paths"][0]["hops"], 2)
        self.assertAlmostEqual(r3["attribution"]["paths"][0]["credit"], 0.25, places=9)
        self.assertAlmostEqual(self.channel_values(p01.id)[0], 0.06 * 0.25, places=9)
        self.assertAlmostEqual(self.channel_values(p12.id)[0], 0.06 * 0.25, places=9)
        self.assertEqual(self.channel_values(p23.id)[0], 0.0)
        # used_nodes has priority over paths: only edges incident to explicit used node, full credit
        r4 = self.feedback(
            "path-2",
            tier="T2",
            used=[p0],
            attribution_paths=[{"nodes": [p0, p1, p2], "from": p0, "to": p2}],
        )
        self.assertEqual(r4["attribution"]["paths"], [])
        self.assertAlmostEqual(self.channel_values(p01.id)[0], 0.06 * 0.25 + 0.06, places=9)
        self.assertAlmostEqual(self.channel_values(p12.id)[0], 0.06 * 0.25, places=9)
        # path exceeding max_hops=4 is skipped (no actions, recorded in skipped_paths)
        chain = [self.save(f"长路径{i}") for i in range(6)]
        for left, right in zip(chain, chain[1:]):
            self.make_edge(left, right)
        r5 = self.feedback("path-3", tier="T2", used=[], attribution_paths=[{"nodes": chain}])
        self.assertEqual(r5["applied_edges"], [])
        self.assertEqual(r5["attribution"]["skipped_paths"][0]["reason"], "path_hops_exceeds_max_hops")

    # ------------------------------------------------------------------ T6 count / weaken
    def test_t6_consecutive_unadopted_weakening_and_reset(self):
        a = self.save("节点甲标题")
        b = self.save("节点乙标题")
        c = self.save("节点丙标题")
        d = self.save("节点丁标题")
        e_ab = self.make_edge(a, b, u=0.10)
        e_bc = self.make_edge(b, c, u=0.10, p=0.20)
        structural = self.engine.edges.create_structural(
            a,
            d,
            [{"kind": "event", "event_id": "program:struct"}],
            self.actor,
            self.engine.issue_context(operation_id="op:struct", actor=self.actor),
        )
        for index in range(2):
            r = self.feedback(f"t6-round-{index}", tier="T6", unused=[a, b, c], exposed_ids=[a, b, c])
            self.assertEqual(r["applied_edges"], [])
            self.assertEqual(self.channel_values(e_ab.id), (0.10, 0.0, 0.0))
        counts = {item["edge_id"]: item["consecutive_unadopted"] for item in self.engine.feedback.exposure_state()}
        self.assertEqual(counts[e_ab.id], 2)
        self.assertEqual(counts[e_bc.id], 2)
        # 3rd exposure reaches n=3 -> each non-zero channel decreases by evo_weaken_step 0.02
        r3 = self.feedback("t6-round-2", tier="T6", unused=[a, b, c], exposed_ids=[a, b, c])
        self.assertAlmostEqual(self.channel_values(e_ab.id)[0], 0.08, places=9)
        self.assertAlmostEqual(self.channel_values(e_bc.id)[0], 0.08, places=9)
        self.assertAlmostEqual(self.channel_values(e_bc.id)[2], 0.18, places=9)
        self.assertEqual(len(r3["applied_edges"]), 3)
        self.assertTrue(all(item["direction"] == "-" for item in r3["applied_edges"]))
        self.assertEqual(sorted(item["channel"] for item in r3["applied_edges"]), ["P", "U", "U"])
        self.assertEqual(r3["attribution"]["exposure_weaken_edges"], sorted([e_ab.id, e_bc.id]))
        # 4th -> continues weakening
        self.feedback("t6-round-3", tier="T6", unused=[a, b, c], exposed_ids=[a, b, c])
        # e_ab U 0.08 -> 0.06 gives w=0.0432 <= 0.05 in the same negative event,
        # so v5.1 silent-zero zeroes its remaining channels; e_bc stays above.
        self.assertAlmostEqual(self.channel_values(e_ab.id)[0], 0.0, places=9)
        self.assertAlmostEqual(self.channel_values(e_bc.id)[2], 0.16, places=9)
        # explicit adoption (T2) resets counters and raises U
        reset = self.feedback("t2-reset", tier="T2", used=[b])
        counts = {item["edge_id"]: item["consecutive_unadopted"] for item in self.engine.feedback.exposure_state()}
        self.assertEqual(counts[e_ab.id], 0)
        self.assertEqual(counts[e_bc.id], 0)
        # restored from silence by adoption: one T2 adds 0.06 to a zeroed U (weak,
        # no longer silent) while e_bc rises from 0.08 to 0.14.
        self.assertAlmostEqual(self.channel_values(e_ab.id)[0], 0.06, places=9)
        self.assertAlmostEqual(self.channel_values(e_bc.id)[0], 0.12, places=9)
        self.assertIn(e_ab.id, reset["forgetting"]["restored"])
        # evo_enabled=false: counters still increment but no weakening happens
        self.fx.set_params({"evo_enabled": False})
        before = self.channel_values(e_ab.id)
        for index in range(4):
            r = self.feedback(f"t6-off-{index}", tier="T6", unused=[a, b, c], exposed_ids=[a, b, c])
            self.assertEqual(r["applied_edges"], [])
        self.assertEqual(self.channel_values(e_ab.id), before)
        counts = {item["edge_id"]: item["consecutive_unadopted"] for item in self.engine.feedback.exposure_state()}
        self.assertEqual(counts[e_ab.id], 4)
        # structural edge untouched (no snapshot, no related_delta events)
        self.assertIsNone(self.snap(structural.id))
        self.assertFalse(any(event.kind == "related_delta" for event in self.engine.ledger.read_events(structural.id)))

    # ------------------------------------------------------------------ T1 correction flow
    def test_t1_correction_confirmation_flow_and_rollback(self):
        x = self.save("旧结论甲标题")
        y = self.save("旧结论乙标题")
        self.make_edge(x, y, u=0.2)
        receipt = self.feedback("t1-confirm", effect="wrong", used=[x, y], reason="用户否定旧结论")
        self.assertTrue(receipt["correction_required"])
        self.assertEqual(sorted(receipt["supersede_candidate_node_ids"]), sorted([x, y]))
        self.assertEqual(correction_candidates(receipt), sorted([x, y]))
        self.assertEqual(self.engine.edges.list(edge_type="supersede"), ())
        self.assertTrue(self.rows()[-1]["attribution"]["correction_required"])

        relation_ops = RelationOpsService(self.engine, ttl_seconds=300)
        result_payload = {
            "title": "修正后的结论标题",
            "content": "这是经用户显式确认后的修正结论正文。",
        }
        preview = relation_ops.preview_merge(
            source_node_ids=receipt["supersede_candidate_node_ids"],
            result=result_payload,
            basis="T1 纠正：用户确认替代",
        )
        token = preview["confirm_token"]
        with self.assertRaises(PolicyError) as ctx:
            apply_confirmed_supersede(
                relation_ops, receipt, result_payload, basis="T1 纠正：用户确认替代", confirm_token=token, confirm=False, confirmed_by="user:alice"
            )
        self.assertEqual(ctx.exception.code, "E_WRITE_REQUEST_INVALID")
        with self.assertRaises(PolicyError):
            apply_confirmed_supersede(
                relation_ops, receipt, result_payload, basis="T1 纠正：用户确认替代", confirm_token=token, confirm=True, confirmed_by=None
            )
        self.assertEqual(self.engine.edges.list(edge_type="supersede"), ())
        applied = apply_confirmed_supersede(
            relation_ops, receipt, result_payload, basis="T1 纠正：用户确认替代", confirm_token=token, confirm=True, confirmed_by="user:alice"
        )
        self.assertEqual(applied["status"], "applied")
        new_id = applied["result_node_id"]
        self.assertEqual(len(applied["supersede_edges"]), 2)
        self.assertEqual(self.engine.nodes.get(new_id).status, "active")
        self.assertEqual(self.engine.nodes.get(x).status, "archived")
        self.assertEqual(self.engine.nodes.get(y).status, "archived")
        self.assertEqual(self.engine.nodes.effective_status(x), "archived")
        op_id = applied["operation_id"]
        ops = self.engine.relation_ops.list(action="merge")
        self.assertEqual([record.op_id for record in ops], [op_id])

        rollback_preview = relation_ops.preview_rollback(op_id)
        rolled = relation_ops.apply_rollback(
            op_id, confirm_token=rollback_preview["confirm_token"], confirm=True, confirmed_by="user:alice"
        )
        self.assertEqual(rolled["status"], "applied")
        self.assertEqual(self.engine.nodes.get(x).status, "active")
        self.assertEqual(self.engine.nodes.get(y).status, "active")
        self.assertEqual(self.engine.nodes.get(x).title, "旧结论甲标题")
        self.assertEqual(self.engine.nodes.get(y).title, "旧结论乙标题")
        self.assertEqual(self.engine.nodes.get(new_id).status, "archived")
        for edge in self.engine.edges.list(edge_type="supersede"):
            self.assertEqual(self.engine.edges.effective_state(edge.id), "revoked")

        # single candidate correction via explicit save_memory(supersede)
        old = self.save("单候选旧标题")
        t1 = self.feedback("t1-single", effect="wrong", used=[old], reason="单候选否定")
        self.assertEqual(t1["supersede_candidate_node_ids"], [old])
        decision = build_save_supersede_decision(t1, reason="用户确认替代单候选")
        self.assertEqual(decision["action"], "supersede")
        self.assertEqual(decision["candidate_card_id"], old)
        replaced = self.service.save(
            base_request(scene_id=self.scene, title="单候选旧标题", body="单候选修正后的新正文内容。", duplicate_decision=decision),
            actor=self.actor,
        )
        self.assertEqual(replaced["decision"], "allowed", replaced)
        self.assertEqual(replaced["chosen_action"], "supersede")
        new_single = replaced["node_id"]
        edges = [edge for edge in self.engine.edges.list(edge_type="supersede", status="active") if edge.src_id == old]
        self.assertEqual(len(edges), 1)
        self.assertEqual(edges[0].dst_id, new_single)
        self.assertEqual(self.engine.nodes.effective_status(old), "superseded")


if __name__ == "__main__":
    unittest.main()
