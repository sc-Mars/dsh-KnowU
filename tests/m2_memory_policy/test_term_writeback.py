"""T-1828 T10 integration: RetrievalService hook + TermWritebackPort + write API."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from m1_memory_core.retrieval import RetrievalService
from m2_memory_policy.retrieval import load_retrieval_settings
from m2_memory_policy.terms import TermWritebackPort

from .write_test_support import BankFixture, base_request, bind_scene, make_actor


BASE_OVERRIDES = {
    "model.embedding.dim": 2,
    "search.semantic.enabled": False,
}


class TermWritebackIntegrationTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="knowu-t1828-wb-")
        self.addCleanup(self._tmp.cleanup)
        self.fx = BankFixture(Path(self._tmp.name), dict(BASE_OVERRIDES))
        self.addCleanup(self.fx.close)
        self.engine = self.fx.engine
        self.actor = make_actor()
        self.scene = bind_scene(self.engine, "C:/work/t1828-writeback")
        self.port = TermWritebackPort(self.fx.service, self.actor)
        self.retrieval = RetrievalService(
            self.engine,
            load_retrieval_settings(self.fx.store),
            terms_port=self.port,
        )
        self.hit = self.fx.service.save(
            base_request(
                scene_id=self.scene,
                title="记忆架构说明",
                body="这里讨论记忆架构的设计要点，以及检索回写方案。",
            ),
            actor=self.actor,
        )["node_id"]

    def _set(self, extra: dict) -> None:
        overrides = dict(BASE_OVERRIDES)
        overrides.update(extra)
        self.fx.set_params(overrides)

    def _p(self, a: str, b: str) -> float:
        edge = self.engine.edges.get_related_between(a, b)
        self.assertIsNotNone(edge)
        snapshot = self.engine.edges.get_snapshot(edge.id, self.engine.edge_params)
        return snapshot.p

    def _title_node(self, title: str):
        matches = [n for n in self.engine.nodes.list() if n.title == title]
        self.assertTrue(matches, title)
        return matches[-1]

    def test_default_query_writes_real_term_nodes_and_related_p_links(self) -> None:
        before_nodes = self.engine.nodes.count()
        before_edges = len(self.engine.edges.list())
        result = self.retrieval.query(self.scene, "记忆 架构")
        self.assertGreaterEqual(len(result["matches"]), 1)
        wb = result["retrieval"]["term_writeback"]
        self.assertTrue(wb["enabled"])
        self.assertFalse(wb["skipped"])
        self.assertEqual(wb["round_kind"], "first")
        self.assertEqual([item["term"] for item in wb["terms"]], ["记忆", "架构"])
        self.assertEqual(len(wb["node_ids"]), 2)
        self.assertEqual(wb["links_created"], 2)
        self.assertEqual(wb["pairs"], 2)
        self.assertEqual(wb["p_source"], "query_term_extraction_backlink")
        # Real ordinary nodes (no new type/table, no shadow rows).
        self.assertEqual(self.engine.nodes.count(), before_nodes + 2)
        term_ids = wb["node_ids"]
        for term_id, title in zip(term_ids, ("记忆", "架构")):
            node = self.engine.nodes.get(term_id)
            self.assertEqual(node.title, title)
            self.assertEqual(node.body, "")
            self.assertIsNone(node.type)
            self.assertEqual(node.source_kind, "retrieval_event")
            self.assertIn(
                {"kind": "event", "event_id": result["query_id"]},
                list(node.source_refs),
            )
        # Result node and both term nodes are linked through ordinary related P=.05.
        for term_id in term_ids:
            edge = self.engine.edges.get_related_between(term_id, self.hit)
            self.assertIsNotNone(edge, term_id)
            self.assertEqual(edge.type, "related")
            snapshot = self.engine.edges.get_snapshot(edge.id, self.engine.edge_params)
            self.assertAlmostEqual(snapshot.p, 0.05, places=9)
            self.assertEqual(snapshot.u, 0.0)
            self.assertEqual(snapshot.a, 0.0)
            events = [
                event
                for event in self.engine.ledger.read_events(edge.id)
                if event.kind == "related_delta"
            ]
            self.assertEqual(events[-1].actor_kind, "P")
            self.assertEqual(events[-1].direction, "+")
            notes = [
                item.get("note", "") for item in events[-1].evidence if item.get("kind") == "observation"
            ]
            self.assertTrue(any("检索句抽词建边/回连" in note for note in notes), notes)
            self.assertTrue(any(f"query_round_id={result['query_id']}:first" in note for note in notes), notes)
        # No term↔term edge, no result-result edge; still only related edges.
        self.assertIsNone(self.engine.edges.get_related_between(term_ids[0], term_ids[1]))
        self.assertEqual(
            len(self.engine.edges.list()), before_edges + 2
        )
        self.assertTrue(all(edge.type == "related" for edge in self.engine.edges.list()))
        self.assertEqual(self.engine.edges.list(edge_type="structural"), ())
        self.assertEqual(self.engine.edges.list(edge_type="supersede"), ())

    def test_repeated_queries_reuse_terms_and_cap_p_at_0_3(self) -> None:
        first = self.retrieval.query(self.scene, "记忆 架构")
        wb1 = first["retrieval"]["term_writeback"]
        term_ids = wb1["node_ids"]
        self.assertEqual([item["created"] for item in wb1["terms"]], [True, True])
        nodes_after_first = self.engine.nodes.count()
        second = self.retrieval.query(self.scene, "记忆 架构")
        wb2 = second["retrieval"]["term_writeback"]
        self.assertEqual(wb2["node_ids"], term_ids)
        self.assertEqual([item["created"] for item in wb2["terms"]], [False, False])
        self.assertEqual([item["reused"] for item in wb2["terms"]], [True, True])
        self.assertEqual(self.engine.nodes.count(), nodes_after_first)
        self.assertEqual(wb2["links_created"], 0)
        self.assertEqual(wb2["links_strengthened"], 2)
        self.assertAlmostEqual(self._p(term_ids[0], self.hit), 0.10, places=9)
        self.assertAlmostEqual(self._p(term_ids[1], self.hit), 0.10, places=9)

        # Five more queries: 7 total * 0.05 = 0.35 -> capped at 0.30.
        for _ in range(5):
            self.retrieval.query(self.scene, "记忆 架构")
        self.assertAlmostEqual(self._p(term_ids[0], self.hit), 0.30, places=9)
        self.assertAlmostEqual(self._p(term_ids[1], self.hit), 0.30, places=9)
        capped = self.retrieval.query(self.scene, "记忆 架构")
        wb_cap = capped["retrieval"]["term_writeback"]
        self.assertEqual(wb_cap["links_created"], 0)
        self.assertEqual(wb_cap["links_strengthened"], 0)
        self.assertEqual(wb_cap["noops"], 2)
        self.assertAlmostEqual(self._p(term_ids[0], self.hit), 0.30, places=9)
        self.assertLessEqual(self._p(term_ids[0], self.hit), 0.3 + 1e-9)

    def test_multiple_results_never_interlink_each_other(self) -> None:
        hit2 = self.fx.service.save(
            base_request(
                scene_id=self.scene,
                title="记忆架构补充",
                body="补充说明记忆架构与检索回写的设计边界。",
            ),
            actor=self.actor,
        )["node_id"]
        result = self.retrieval.query(self.scene, "记忆 架构")
        self.assertGreaterEqual(len(result["matches"]), 2)
        wb = result["retrieval"]["term_writeback"]
        term_ids = wb["node_ids"]
        self.assertEqual(len(term_ids), 2)
        self.assertEqual(wb["pairs"], 4)
        self.assertEqual(wb["links_created"], 4)
        for term_id in term_ids:
            for hit_id in (self.hit, hit2):
                self.assertIsNotNone(self.engine.edges.get_related_between(term_id, hit_id))
                self.assertAlmostEqual(self._p(term_id, hit_id), 0.05, places=9)
        self.assertIsNone(self.engine.edges.get_related_between(self.hit, hit2))
        self.assertIsNone(self.engine.edges.get_related_between(term_ids[0], term_ids[1]))
        self.assertEqual(len(self.engine.edges.list()), 4)
        self.assertTrue(all(edge.type == "related" for edge in self.engine.edges.list()))

    def test_disable_switch_stops_writeback_but_query_still_returns_matches(self) -> None:
        first = self.retrieval.query(self.scene, "记忆 架构")
        term_ids = first["retrieval"]["term_writeback"]["node_ids"]
        self._set({"retrieval.writeback_terms_enabled": False})
        before_nodes = self.engine.nodes.count()
        before_edges = len(self.engine.edges.list())
        before_p = self._p(term_ids[0], self.hit)
        disabled = self.retrieval.query(self.scene, "记忆 架构")
        self.assertGreaterEqual(len(disabled["matches"]), 1)
        wb = disabled["retrieval"]["term_writeback"]
        self.assertFalse(wb["enabled"])
        self.assertTrue(wb["skipped"])
        self.assertEqual(wb["reason"], "writeback_terms_disabled")
        self.assertEqual(wb["terms"], [])
        self.assertEqual(wb["links_created"], 0)
        self.assertEqual(self.engine.nodes.count(), before_nodes)
        self.assertEqual(len(self.engine.edges.list()), before_edges)
        self.assertAlmostEqual(self._p(term_ids[0], self.hit), before_p, places=9)
        # Hot re-enable.
        self._set({"retrieval.writeback_terms_enabled": True})
        enabled = self.retrieval.query(self.scene, "记忆 架构")
        wb2 = enabled["retrieval"]["term_writeback"]
        self.assertTrue(wb2["enabled"])
        self.assertFalse(wb2["skipped"])
        self.assertEqual(wb2["links_strengthened"], 2)

    def test_first_round_switch_and_full_tier_drill_trigger(self) -> None:
        self._set({"retrieval.writeback_terms_first_round_enabled": False})
        before_nodes = self.engine.nodes.count()
        result = self.retrieval.query(self.scene, "记忆 架构")
        self.assertGreaterEqual(len(result["matches"]), 1)
        wb = result["retrieval"]["term_writeback"]
        self.assertTrue(wb["enabled"])
        self.assertTrue(wb["skipped"])
        self.assertEqual(wb["reason"], "first_round_writeback_disabled")
        self.assertEqual(self.engine.nodes.count(), before_nodes)
        self.assertEqual(self.engine.edges.list(), ())
        # Drill/full tier still runs T10 even though first round is disabled.
        drilled = self.retrieval.read_node(self.hit, query_id=result["query_id"])
        self.assertEqual(drilled["retrieval_tier"], "full")
        wb_full = drilled["term_writeback"]
        self.assertFalse(wb_full["skipped"])
        self.assertEqual(wb_full["round_kind"], "full")
        self.assertEqual([item["term"] for item in wb_full["terms"]], ["记忆", "架构"])
        self.assertEqual(wb_full["links_created"], 2)
        term_ids = wb_full["node_ids"]
        self.assertEqual(self.engine.nodes.count(), before_nodes + 2)
        for term_id in term_ids:
            self.assertAlmostEqual(self._p(term_id, self.hit), 0.05, places=9)
            node = self.engine.nodes.get(term_id)
            self.assertIn(
                {"kind": "event", "event_id": result["query_id"]},
                list(node.source_refs),
            )
        # Same query/full round repeated: pairs dedupe, P does not grow again.
        again = self.retrieval.read_node(self.hit, query_id=result["query_id"])
        wb_again = again["term_writeback"]
        self.assertEqual(wb_again["links_created"], 0)
        self.assertEqual(wb_again["links_strengthened"], 0)
        self.assertEqual(wb_again["deduped"], 2)
        for term_id in term_ids:
            self.assertAlmostEqual(self._p(term_id, self.hit), 0.05, places=9)

    def test_max_terms_per_query_limits_written_terms_in_query_path(self) -> None:
        self._set({"term_extract.max_terms_per_query": 2})
        self.fx.service.save(
            base_request(
                scene_id=self.scene,
                title="组合命中",
                body="alpha beta gamma delta 是四个候选词的组合正文句子。",
            ),
            actor=self.actor,
        )
        before_nodes = self.engine.nodes.count()
        result = self.retrieval.query(self.scene, "alpha beta gamma delta")
        self.assertGreaterEqual(len(result["matches"]), 1)
        wb = result["retrieval"]["term_writeback"]
        self.assertEqual(wb["max_terms_per_query"], 2)
        self.assertEqual([item["term"] for item in wb["terms"]], ["alpha", "beta"])
        self.assertEqual(self.engine.nodes.count(), before_nodes + 2)
        titles = {node.title for node in self.engine.nodes.list()}
        self.assertIn("alpha", titles)
        self.assertIn("beta", titles)
        self.assertNotIn("gamma", titles)
        self.assertNotIn("delta", titles)

    def test_without_terms_port_query_is_unchanged(self) -> None:
        retrieval = RetrievalService(
            self.engine, load_retrieval_settings(self.fx.store)
        )
        before_nodes = self.engine.nodes.count()
        before_edges = len(self.engine.edges.list())
        result = retrieval.query(self.scene, "记忆 架构")
        self.assertGreaterEqual(len(result["matches"]), 1)
        self.assertNotIn("term_writeback", result["retrieval"])
        self.assertEqual(self.engine.nodes.count(), before_nodes)
        self.assertEqual(len(self.engine.edges.list()), before_edges)

    def test_port_failure_never_breaks_query(self) -> None:
        class _BrokenPort:
            def request_writeback(self, request):
                raise RuntimeError("writeback down")

        retrieval = RetrievalService(
            self.engine,
            load_retrieval_settings(self.fx.store),
            terms_port=_BrokenPort(),
        )
        before_nodes = self.engine.nodes.count()
        result = retrieval.query(self.scene, "记忆 架构")
        self.assertGreaterEqual(len(result["matches"]), 1)
        wb = result["retrieval"]["term_writeback"]
        self.assertTrue(wb["skipped"])
        self.assertEqual(wb["reason"], "term_writeback_failed")
        self.assertEqual(wb["error"]["code"], "term_writeback_failed")
        self.assertEqual(self.engine.nodes.count(), before_nodes)
        self.assertEqual(retrieval.observations()["term_writeback_failures"], 1)

    def test_restart_degrades_full_tier_writeback_without_faking_context(self) -> None:
        result = self.retrieval.query(self.scene, "记忆 架构")
        self.assertGreaterEqual(len(result["matches"]), 1)
        before_nodes = self.engine.nodes.count()
        before_edges = len(self.engine.edges.list())
        restarted = RetrievalService(
            self.engine,
            load_retrieval_settings(self.fx.store),
            terms_port=self.port,
        )
        drilled = restarted.read_node(self.hit, query_id=result["query_id"])
        self.assertEqual(drilled["retrieval_tier"], "full")
        self.assertEqual(
            drilled["term_writeback"],
            {"enabled": True, "skipped": True, "reason": "query_context_unavailable"},
        )
        self.assertEqual(
            restarted.observations()["term_writeback_context_unavailable"], 1
        )
        self.assertEqual(restarted.observations()["term_writeback_failures"], 0)
        self.assertEqual(self.engine.nodes.count(), before_nodes)
        self.assertEqual(len(self.engine.edges.list()), before_edges)

    def test_reuse_substantive_card_keeps_knowledge_fields_and_still_writes_p(self) -> None:
        """v5.1.2 KU-PRD-C-6030: old "reuse appends source_refs/revision+1"
        assertions are rewritten: substantive reuse only binds term_keys (and
        existing P edges still write); the knowledge card stays untouched."""

        card_id = self.fx.service.save(
            base_request(
                scene_id=self.scene,
                title="架构约定乙",
                body="架构约定乙：抽词回写不得改写这张实质卡的正文与来源。",
            ),
            actor=self.actor,
        )["node_id"]
        before = self.engine.nodes.get(card_id)
        before_snapshot = (
            before.revision,
            before.updated_at,
            list(before.source_refs),
            before.body,
            before.title,
            before.type,
            before.source_kind,
            before.reference_text,
            list(before.reference_pointers),
            before.status,
        )
        result = self.retrieval.query(self.scene, "架构约定乙")
        wb = result["retrieval"]["term_writeback"]
        self.assertTrue(wb["enabled"])
        self.assertFalse(wb["skipped"])
        self.assertEqual(wb["node_ids"], [card_id])
        self.assertTrue(wb["terms"][0]["reused"])
        self.assertFalse(wb["terms"][0]["created"])
        after = self.engine.nodes.get(card_id)
        self.assertEqual(
            (
                after.revision,
                after.updated_at,
                list(after.source_refs),
                after.body,
                after.title,
                after.type,
                after.source_kind,
                after.reference_text,
                list(after.reference_pointers),
                after.status,
            ),
            before_snapshot,
        )
        self.assertEqual(
            self.engine.term_keys.node_id_for(self.scene, "架构约定乙"), card_id
        )
        # direct T10 entry: source_refs_added == 0, no NodeUpdateOp/revision bump
        event = {"kind": "event", "event_id": "q-reuse-substantive"}
        again = self.port.terms.get_or_create_term(
            "架构约定乙",
            scene_id=self.scene,
            source_refs=[event],
            evidence=[event],
            actor=self.actor,
        )
        self.assertEqual(again["node_id"], card_id)
        self.assertTrue(again["reused"])
        self.assertEqual(again["source_refs_added"], 0)
        after2 = self.engine.nodes.get(card_id)
        self.assertEqual(after2.revision, before.revision)
        self.assertEqual(list(after2.source_refs), list(before.source_refs))


if __name__ == "__main__":
    unittest.main()
