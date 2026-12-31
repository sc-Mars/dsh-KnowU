"""v5.1 scene soft routing / multi-workspace fan-out fusion (KU-PRD-C-5760)."""

from __future__ import annotations

import dataclasses
import unittest

from m1_memory_core.retrieval import RetrievalService
from tests.m1_memory_core.retrieval_test_support import make_node, make_stack
from tests.m1_memory_core.storage_test_support import context


class SceneRoutingTests(unittest.TestCase):
    def _fixture(self, **overrides):
        stack = make_stack(
            self,
            overrides={"search.semantic.enabled": False, **overrides},
        )
        scene_one = stack.engine.scenes.bind_workspace(
            str(stack.root / "route-ws-one"), context(stack.engine, "op:route-scene-1")
        )
        scene_two = stack.engine.scenes.bind_workspace(
            str(stack.root / "route-ws-two"), context(stack.engine, "op:route-scene-2")
        )
        scene_three = stack.engine.scenes.bind_workspace(
            str(stack.root / "route-ws-three"), context(stack.engine, "op:route-scene-3")
        )
        first = make_node(
            stack.engine,
            title="路由词A",
            body="路由词正文",
            node_id="a-primary",
            scene_id=scene_one.scene_id,
            op_id="op:route-node-1",
        )
        second = make_node(
            stack.engine,
            title="路由词B",
            body="路由词正文",
            node_id="z-other",
            scene_id=scene_two.scene_id,
            op_id="op:route-node-2",
        )
        third = make_node(
            stack.engine,
            title="路由词C",
            body="路由词正文",
            node_id="m-third",
            scene_id=scene_three.scene_id,
            op_id="op:route-node-3",
        )
        scope = (scene_one.scene_id, scene_two.scene_id, scene_three.scene_id)
        return stack, scope, (first, second, third)

    def _scores(self, result):
        return {item["node_id"]: item["score"] for item in result["matches"]}

    def test_default_routing_boosts_current_scene_and_downs_cross_scene(self):
        stack, scope, (first, second, third) = self._fixture()
        self.assertTrue(stack.settings.scene_route_enabled)
        self.assertEqual(stack.settings.scene_route_current_session_weight, 1.5)
        self.assertEqual(stack.settings.cross_scene_weight_factor, 0.8)
        result = stack.service.query(scope[0], "路由词", scene_scope=scope)
        scores = self._scores(result)
        self.assertEqual(result["scene_ids"], list(scope))
        self.assertAlmostEqual(scores[first.id], 0.5 * 1.5, places=9)
        self.assertAlmostEqual(scores[second.id], 0.5 * 0.8, places=9)
        self.assertAlmostEqual(scores[third.id], 0.5 * 0.8, places=9)
        self.assertEqual(result["matches"][0]["node_id"], first.id)
        routing = result["retrieval"]["scene_routing"]
        self.assertTrue(routing["enabled"])
        self.assertEqual(routing["fused_scene_ids"], list(scope))
        self.assertEqual(routing["fanout_scenes"], 3)
        self.assertEqual(routing["weighting"], "current_session_plus_cross_scene")
        for item in result["matches"]:
            self.assertEqual(item["score_components"]["fusion"], item["score"])

    def test_route_disabled_returns_equal_weight_multi_workspace(self):
        stack, scope, (first, second, third) = self._fixture()
        settings = dataclasses.replace(stack.settings, scene_route_enabled=False)
        service = RetrievalService(stack.engine, settings, clock=stack.clock)
        result = service.query(scope[0], "路由词", scene_scope=scope)
        scores = self._scores(result)
        self.assertEqual(set(scores), {first.id, second.id, third.id})
        for score in scores.values():
            self.assertAlmostEqual(score, 0.5, places=9)
        self.assertEqual(result["scene_ids"], list(scope))
        routing = result["retrieval"]["scene_routing"]
        self.assertFalse(routing["enabled"])
        self.assertEqual(routing["weighting"], "equal")
        self.assertEqual(routing["fused_scene_ids"], list(scope))

    def test_current_session_weight_change_changes_order(self):
        stack, scope, (first, second, third) = self._fixture()
        default_result = stack.service.query(scope[0], "路由词", scene_scope=scope)
        self.assertEqual(default_result["matches"][0]["node_id"], first.id)
        lower = RetrievalService(
            stack.engine,
            dataclasses.replace(stack.settings, scene_route_current_session_weight=0.5),
            clock=stack.clock,
        )
        changed = lower.query(scope[0], "路由词", scene_scope=scope)
        self.assertNotEqual(changed["matches"][0]["node_id"], first.id)
        self.assertEqual(
            [item["node_id"] for item in changed["matches"]],
            [third.id, second.id, first.id],
        )
        self.assertAlmostEqual(self._scores(changed)[first.id], 0.5 * 0.5, places=9)
        self.assertAlmostEqual(self._scores(changed)[second.id], 0.5 * 0.8, places=9)

    def test_cross_scene_disabled_limits_to_primary_scene(self):
        stack, scope, (first, second, third) = self._fixture()
        settings = dataclasses.replace(stack.settings, scene_route_cross_scene_enabled=False)
        service = RetrievalService(stack.engine, settings, clock=stack.clock)
        result = service.query(scope[0], "路由词", scene_scope=scope)
        self.assertEqual([item["node_id"] for item in result["matches"]], [first.id])
        self.assertEqual(result["scene_ids"], [scope[0]])
        routing = result["retrieval"]["scene_routing"]
        self.assertFalse(routing["cross_scene_enabled"])
        self.assertEqual(routing["fused_scene_ids"], [scope[0]])
        self.assertEqual(routing["fanout_scenes"], 1)

    def test_max_fused_scenes_limits_fanout_and_primary_is_first(self):
        stack, scope, (first, second, third) = self._fixture()
        limited = RetrievalService(
            stack.engine,
            dataclasses.replace(stack.settings, scene_route_max_fused_scenes=2),
            clock=stack.clock,
        )
        result = limited.query(scope[0], "路由词", scene_scope=scope)
        self.assertEqual(set(self._scores(result)), {first.id, second.id})
        self.assertEqual(result["scene_ids"], [scope[0], scope[1]])
        routing = result["retrieval"]["scene_routing"]
        self.assertEqual(routing["fused_scene_ids"], [scope[0], scope[1]])
        self.assertEqual(routing["fanout_scenes"], 2)

        # querying from scene two with max 2 fuses [scene2, scene1] and excludes scene3
        from_second = limited.query(scope[1], "路由词", scene_scope=scope)
        self.assertEqual(set(self._scores(from_second)), {first.id, second.id})
        self.assertEqual(from_second["scene_ids"], [scope[1], scope[0]])
        self.assertEqual(from_second["matches"][0]["node_id"], second.id)

    def test_cross_scene_weight_factor_change_changes_order(self):
        stack, scope, (first, second, _third) = self._fixture()
        two_scene_scope = (scope[0], scope[1])
        base = dataclasses.replace(
            stack.settings,
            scene_route_current_session_weight=0.5,
            cross_scene_weight_factor=0.8,
        )
        service_08 = RetrievalService(stack.engine, base, clock=stack.clock)
        result_08 = service_08.query(scope[0], "路由词", scene_scope=two_scene_scope)
        self.assertEqual(result_08["matches"][0]["node_id"], second.id)

        settings_05 = dataclasses.replace(base, cross_scene_weight_factor=0.5)
        service_05 = RetrievalService(stack.engine, settings_05, clock=stack.clock)
        result_05 = service_05.query(scope[0], "路由词", scene_scope=two_scene_scope)
        self.assertEqual(result_05["matches"][0]["node_id"], first.id)
        self.assertAlmostEqual(self._scores(result_05)[second.id], 0.25, places=9)
        self.assertEqual(result_05["retrieval"]["scene_routing"]["cross_scene_weight_factor"], 0.5)

    def test_legacy_direct_call_without_scene_scope_keeps_cross_scene_factor(self):
        stack, scope, (first, second, third) = self._fixture()
        result = stack.service.query(scope[0], "路由词")
        scores = self._scores(result)
        self.assertNotIn("scene_ids", result)
        self.assertIsNone(result["retrieval"]["scene_routing"]["fused_scene_ids"])
        # legacy direct calls: same scene stays 1.0 (no current-session multiplier),
        # other scenes use the configured cross-scene factor.
        self.assertAlmostEqual(scores[first.id], 0.5, places=9)
        self.assertAlmostEqual(scores[second.id], 0.5 * 0.8, places=9)
        self.assertAlmostEqual(scores[third.id], 0.5 * 0.8, places=9)


if __name__ == "__main__":
    unittest.main()
