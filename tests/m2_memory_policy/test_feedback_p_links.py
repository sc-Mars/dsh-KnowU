"""P channel six-source callbacks, 0.3 single cap, round dedupe and no result-result links."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from m2_memory_policy.feedback import (
    P_SOURCES,
    P_SOURCE_DESCRIPTIONS,
    apply_cooccurrence_p_links,
    apply_p_links,
    apply_strongest_path_p_links,
    apply_strongest_result_p_links,
    apply_term_extraction_p_links,
)
from m2_memory_policy.write import EDGE_VALIDATION_CODE, PolicyError

from .write_test_support import BankFixture, base_request, bind_scene, make_actor


class PLinksTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="knowu-feedback-p-")
        self.addCleanup(self._tmp.cleanup)
        self.fx = BankFixture(Path(self._tmp.name))
        self.addCleanup(self.fx.close)
        self.engine = self.fx.engine
        self.service = self.fx.service
        self.actor = make_actor()
        self.scene = bind_scene(self.engine, "C:/work/feedback-p")

    def save(self, title: str) -> str:
        receipt = self.service.save(
            base_request(scene_id=self.scene, title=title, body=f"这是{title}的独立正文内容。"),
            actor=self.actor,
        )
        return receipt["node_id"]

    def p_value(self, a: str, b: str) -> float:
        edge = self.engine.edges.get_related_between(a, b)
        self.assertIsNotNone(edge)
        snapshot = self.engine.edges.get_snapshot(edge.id, self.engine.edge_params)
        return snapshot.p

    def p_events(self, a: str, b: str):
        edge = self.engine.edges.get_related_between(a, b)
        return [event for event in self.engine.ledger.read_events(edge.id) if event.kind == "related_delta"]

    def test_six_p_sources_use_related_edges_and_cap_at_0_3(self):
        term = self.save("关键词甲")
        result1 = self.save("结果甲")
        result2 = self.save("结果乙")
        p1 = self.save("路径甲")
        p2 = self.save("路径乙")
        p3 = self.save("路径丙")
        u1 = self.save("用户词甲")
        u2 = self.save("用户词乙")
        u3 = self.save("用户词丙")
        u4 = self.save("用户词丁")
        u5 = self.save("用户词戊")
        self.assertEqual(
            P_SOURCES,
            (
                "user_utterance_cooccurrence",
                "llm_query_cooccurrence",
                "co_retrieval",
                "query_term_strongest_result",
                "damped_strongest_path_endpoints",
                "query_term_extraction_backlink",
                "concept_promotion",
            ),
        )

        r1 = apply_cooccurrence_p_links(
            self.service, "q-user", [(term, u1)], source="user_utterance_cooccurrence", actor=self.actor
        )
        self.assertEqual(r1["links_created"], 1)
        self.assertEqual(r1["source"], "user_utterance_cooccurrence")
        self.assertAlmostEqual(self.p_value(term, u1), 0.05, places=9)
        r2 = apply_cooccurrence_p_links(
            self.service, "q-llm", [(term, u2)], source="llm_query_cooccurrence", actor=self.actor
        )
        self.assertEqual(r2["links_created"], 1)
        r3 = apply_cooccurrence_p_links(self.service, "q-co", [(term, u3)], source="co_retrieval", actor=self.actor)
        self.assertEqual(r3["links_created"], 1)
        r4 = apply_strongest_result_p_links(
            self.service,
            "q-strong",
            query_term_node_ids=[term],
            strongest_result_id=result1,
            actor=self.actor,
        )
        self.assertEqual(r4["links_created"], 1)
        self.assertEqual(r4["source"], "query_term_strongest_result")
        self.assertAlmostEqual(self.p_value(term, result1), 0.05, places=9)
        r5 = apply_strongest_path_p_links(
            self.service, "q-path", paths=[[p1, p2, p3]], query_term_node_ids=[term], actor=self.actor
        )
        self.assertEqual(r5["links_created"], 2)
        self.assertEqual(r5["source"], "damped_strongest_path_endpoints")
        # path endpoints connect to the query-side term node, never endpoint↔endpoint
        self.assertAlmostEqual(self.p_value(term, p1), 0.05, places=9)
        self.assertAlmostEqual(self.p_value(term, p3), 0.05, places=9)
        self.assertIsNone(self.engine.edges.get_related_between(p1, p3))
        r6 = apply_term_extraction_p_links(
            self.service, "q-term", [(term, result2)], actor=self.actor
        )
        self.assertEqual(r6["links_created"], 1)
        self.assertEqual(r6["source"], "query_term_extraction_backlink")
        self.assertAlmostEqual(self.p_value(term, result2), 0.05, places=9)

        for source, result, query_id in (
            ("user_utterance_cooccurrence", r1, "q-user"),
            ("llm_query_cooccurrence", r2, "q-llm"),
            ("co_retrieval", r3, "q-co"),
            ("query_term_strongest_result", r4, "q-strong"),
            ("damped_strongest_path_endpoints", r5, "q-path"),
            ("query_term_extraction_backlink", r6, "q-term"),
        ):
            action = result["actions"][0]
            edge = self.engine.edges.get(action["edge_id"])
            self.assertEqual(edge.type, "related")
            events = [event for event in self.engine.ledger.read_events(edge.id) if event.kind == "related_delta"]
            self.assertEqual(events[-1].actor_kind, "P")
            self.assertEqual(events[-1].direction, "+")
            notes = [item["note"] for item in events[-1].evidence if item.get("kind") == "observation"]
            self.assertTrue(any(P_SOURCE_DESCRIPTIONS[source] in note for note in notes), (source, notes))
            observation = next(
                item for item in events[-1].evidence if item.get("kind") == "observation"
            )
            self.assertEqual(observation["source"], source)
            self.assertEqual(observation["query_id"], query_id)
            self.assertNotIn("query_round_id", observation)
        # only related edges exist; no term/supersede/structural edges are created
        self.assertEqual(self.engine.edges.list(edge_type="structural"), ())
        self.assertEqual(self.engine.edges.list(edge_type="supersede"), ())

        # result nodes are never interlinked
        blocked = apply_p_links(
            self.service,
            "q-interlink",
            [(result1, result2), (term, result1)],
            source="query_term_strongest_result",
            actor=self.actor,
            result_node_ids=[result1, result2],
            query_term_node_ids=[term],
        )
        self.assertEqual(blocked["links_created"], 0)
        self.assertEqual(blocked["links_strengthened"], 1)
        self.assertTrue(any(item["reason"] == "result_nodes_not_interlinked" for item in blocked["skipped"]))
        self.assertIsNone(self.engine.edges.get_related_between(result1, result2))
        # strongest-path callback only builds term↔endpoint pairs; result-result is skipped
        blocked_path = apply_p_links(
            self.service,
            "q-path-results",
            [(result1, result2)],
            source="damped_strongest_path_endpoints",
            actor=self.actor,
            result_node_ids=[result1, result2],
            query_term_node_ids=[term],
        )
        self.assertEqual(blocked_path["actions"], [])
        self.assertTrue(any(item["reason"] == "result_nodes_not_interlinked" for item in blocked_path["skipped"]))
        self.assertIsNone(self.engine.edges.get_related_between(result1, result2))
        # restricted sources require result + query-term sets (default path cannot skip the guard)
        with self.assertRaises(PolicyError) as ctx:
            apply_p_links(
                self.service,
                "q-missing-sets",
                [(result1, result2)],
                source="damped_strongest_path_endpoints",
                actor=self.actor,
            )
        self.assertEqual(ctx.exception.code, EDGE_VALIDATION_CODE)
        with self.assertRaises(PolicyError):
            apply_strongest_path_p_links(
                self.service, "q-missing-term", paths=[[result1, result2]], query_term_node_ids=[], actor=self.actor
            )
        with self.assertRaises(PolicyError):
            apply_strongest_result_p_links(
                self.service, "q-missing-term", query_term_node_ids=[], strongest_result_id=result1, actor=self.actor
            )

        # single cap 0.3: 6 increments of 0.05 apply, the 7th is a no-op (no second threshold)
        cap_term = self.save("封顶词甲")
        for index in range(8):
            result = apply_cooccurrence_p_links(
                self.service,
                f"q-cap-{index}",
                [(term, cap_term)],
                source="user_utterance_cooccurrence",
                actor=self.actor,
            )
            if index == 0:
                self.assertEqual(result["links_created"], 1, index)
            elif index < 6:
                self.assertEqual(result["links_strengthened"], 1, index)
            else:
                self.assertEqual(result["noops"], 1, index)
        self.assertAlmostEqual(self.p_value(term, cap_term), 0.3, places=9)
        self.assertEqual(len(self.p_events(term, cap_term)), 6)

        # same query round: duplicate pairs (including reversed order) add only one step
        a = self.save("轮次节点甲")
        b = self.save("轮次节点乙")
        first = apply_p_links(
            self.service,
            "q-round",
            [(a, b), (b, a), (a, b)],
            source="co_retrieval",
            actor=self.actor,
            query_round_id="round-1",
        )
        self.assertEqual(first["links_created"], 1)
        self.assertEqual(first["deduped"], 2)
        second = apply_p_links(
            self.service,
            "q-round",
            [(b, a)],
            source="co_retrieval",
            actor=self.actor,
            query_round_id="round-1",
        )
        self.assertEqual(second["links_created"], 0)
        self.assertEqual(second["links_strengthened"], 0)
        self.assertEqual(second["deduped"], 1)
        self.assertAlmostEqual(self.p_value(a, b), 0.05, places=9)
        third = apply_p_links(
            self.service,
            "q-round",
            [(a, b)],
            source="co_retrieval",
            actor=self.actor,
            query_round_id="round-2",
        )
        self.assertEqual(third["links_strengthened"], 1)
        self.assertAlmostEqual(self.p_value(a, b), 0.10, places=9)
        round_events = self.p_events(a, b)
        round_observation = next(
            item for item in round_events[0].evidence if item.get("kind") == "observation"
        )
        self.assertEqual(round_observation["source"], "co_retrieval")
        self.assertEqual(round_observation["query_id"], "q-round")
        self.assertEqual(round_observation["query_round_id"], "round-1")
        self.assertEqual(
            round_observation["note"],
            "retrieval_full_tier_p_link; 共检索/同上下文共现; query_round_id=round-1",
        )

        # hot P step parameter affects the increment
        self.fx.set_params({"edge.channel_step.p": 0.1})
        c = self.save("步长节点甲")
        d = self.save("步长节点乙")
        stepped = apply_cooccurrence_p_links(
            self.service, "q-step", [(c, d)], source="co_retrieval", actor=self.actor
        )
        self.assertAlmostEqual(stepped["actions"][0]["magnitude"], 0.1, places=9)
        self.assertAlmostEqual(self.p_value(c, d), 0.1, places=9)

        with self.assertRaises(PolicyError) as ctx:
            apply_p_links(self.service, "q-bad", [(a, c)], source="bogus-source", actor=self.actor)
        self.assertEqual(ctx.exception.code, EDGE_VALIDATION_CODE)

    def test_concept_promotion_source_label_and_round_structured_evidence(self):
        a = self.save("概念源卡甲")
        b = self.save("概念节点乙")
        self.assertEqual(P_SOURCE_DESCRIPTIONS["concept_promotion"], "概念升格规则 P 连边")
        result = apply_p_links(
            self.service,
            "concept_promote:opA",
            [(a, b)],
            source="concept_promotion",
            actor=self.actor,
            query_round_id="opA:promote",
        )
        self.assertEqual(result["source"], "concept_promotion")
        self.assertEqual(result["links_created"], 1)
        self.assertEqual(result["query_round_id"], "opA:promote")
        edge = self.engine.edges.get_related_between(a, b)
        events = [
            event
            for event in self.engine.ledger.read_events(edge.id, view="all")
            if event.kind == "related_delta"
        ]
        self.assertEqual(len(events), 1)
        event = events[0]
        self.assertEqual(event.actor_kind, "P")
        self.assertEqual(event.direction, "+")
        self.assertEqual(
            event.evidence[0], {"kind": "event", "event_id": "concept_promote:opA"}
        )
        observation = next(
            item for item in event.evidence if item.get("kind") == "observation"
        )
        self.assertEqual(observation["source"], "concept_promotion")
        self.assertEqual(observation["query_id"], "concept_promote:opA")
        self.assertEqual(observation["query_round_id"], "opA:promote")
        self.assertEqual(
            observation["note"],
            "retrieval_full_tier_p_link; source=concept_promotion; 概念升格规则 P 连边; query_round_id=opA:promote",
        )
        snapshot = self.engine.edges.get_snapshot(edge.id, self.engine.edge_params)
        self.assertAlmostEqual(snapshot.p, 0.05, places=9)
        self.assertEqual(snapshot.u, 0.0)
        self.assertEqual(snapshot.a, 0.0)


if __name__ == "__main__":
    unittest.main()
