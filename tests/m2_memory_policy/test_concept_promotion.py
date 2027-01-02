"""v5.1.2 M-F1 concept promotion: default related edges, threshold, evidence and reuse.

Default ``concept.promote_edge_type=related`` reuses one ordinary upper node and
ordinary ``related`` edges; ``none`` remains the closed/don't-write-edges value.
The shared reference eligibility predicate, hot threshold, explicit re-promote
backfill and P ledger details are covered in ``test_concept_promotion_edges.py``.
"""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from m2_memory_policy.concepts import ConceptPromotionService
from m2_memory_policy.terms import TermExtractionService
from m2_memory_policy.write import PolicyError

from .write_test_support import BankFixture, base_request, bind_scene, make_actor


EVENT = {"kind": "event", "event_id": "q-concept-term"}


class ConceptPromotionTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="knowu-mf1-concept-")
        self.addCleanup(self._tmp.cleanup)
        self.fx = BankFixture(Path(self._tmp.name))
        self.addCleanup(self.fx.close)
        self.engine = self.fx.engine
        self.actor = make_actor()
        self.scene = bind_scene(self.engine, "C:/work/mf1-concept")
        self.service = ConceptPromotionService(
            self.engine, self.fx.store, write_service=self.fx.service
        )

    # ------------------------------------------------------------------ helpers
    def _save_fact(self, scene: str, title: str, body: str) -> str:
        receipt = self.fx.service.save(
            base_request(scene_id=scene, title=title, body=body), actor=self.actor
        )
        self.assertEqual(receipt["decision"], "allowed")
        return receipt["node_id"]

    def _two_facts(self, scene: str, name: str, prefix: str) -> tuple[str, str]:
        first = self._save_fact(
            scene,
            f"{prefix}事实甲",
            f"这是{prefix}的第一条具体事实，内容提到{name}并保留完整正文。",
        )
        second = self._save_fact(
            scene,
            f"{prefix}事实乙",
            f"这是{prefix}的第二条具体事实，也引用{name}作为抽象线索。",
        )
        return first, second

    def _related_edges(self) -> list:
        return list(self.engine.edges.list(edge_type="related"))

    def _p(self, a: str, b: str) -> float:
        edge = self.engine.edges.get_related_between(a, b)
        self.assertIsNotNone(edge)
        return self.engine.edges.get_snapshot(edge.id, self.engine.edge_params).p

    # ------------------------------------------------------------------ default related
    def test_default_related_creates_ordinary_concept_with_related_edges(self) -> None:
        self.assertEqual(self.fx.store.get("concept.promote_edge_type"), "related")
        self.assertEqual(self.fx.store.get("concept.promote_min_refs"), 2)
        first, second = self._two_facts(self.scene, "记忆", "默认边")
        nodes_before = self.engine.nodes.count()
        facts_before = {
            nid: (self.engine.nodes.get(nid).title, self.engine.nodes.get(nid).body)
            for nid in (first, second)
        }
        result = self.service.promote("记忆", self.scene, actor=self.actor)
        self.assertTrue(result["promoted"])
        self.assertFalse(result["idempotent"])
        self.assertEqual(result["reason"], "promoted")
        self.assertEqual(result["edge_type"], "related")
        self.assertEqual(result["edges_written"], 2)
        self.assertEqual(len(result["edge_ids"]), 2)
        self.assertEqual(result["p_links"]["source"], "concept_promotion")
        self.assertEqual(result["p_links"]["links_created"], 2)
        self.assertEqual(result["ignored_reference_ids"], [])
        self.assertEqual(result["source_node_ids"], sorted([first, second]))
        self.assertEqual(result["ref_count"], 2)
        node_id = result["node_id"]
        self.assertEqual(result["target_node_ids"], [node_id])
        self.assertTrue(result["node_created"])
        self.assertFalse(result["node_reused"])

        node = self.engine.nodes.get(node_id)
        self.assertEqual(node.title, "记忆")
        self.assertEqual(node.body, "")
        self.assertIsNone(node.type)
        self.assertEqual(node.source_kind, "retrieval_event")
        self.assertEqual(node.scene_id, self.scene)
        source_uris = [
            item.get("uri") for item in node.source_refs if item.get("kind") == "uri"
        ]
        self.assertEqual(
            source_uris, [f"knowu://node/{rid}" for rid in sorted([first, second])]
        )
        self.assertIn(
            {"kind": "event", "event_id": f"concept_promote:{result['op_id']}"},
            list(node.source_refs),
        )
        self.assertEqual(
            self.engine.term_keys.node_id_for(self.scene, "记忆"), node_id
        )
        # Concrete facts and sources are untouched.
        for nid, (title, body) in facts_before.items():
            current = self.engine.nodes.get(nid)
            self.assertEqual(current.title, title)
            self.assertEqual(current.body, body)
        self.assertEqual(self.engine.nodes.count(), nodes_before + 1)

        # Exactly one ordinary related edge per (source, concept) pair.
        edges = self._related_edges()
        self.assertEqual(len(edges), 2)
        pair_edges = {}
        for src in (first, second):
            edge = self.engine.edges.get_related_between(src, node_id)
            self.assertIsNotNone(edge)
            self.assertEqual(edge.type, "related")
            pair_edges[src] = edge
        self.assertEqual(set(pair_edges), {first, second})
        self.assertEqual({e.id for e in pair_edges.values()}, set(result["edge_ids"]))
        self.assertEqual(
            pair_edges[first].id != pair_edges[second].id, True
        )
        self.assertEqual(self.engine.edges.list(edge_type="structural"), ())
        self.assertEqual(self.engine.edges.list(edge_type="supersede"), ())
        for src, edge in pair_edges.items():
            snapshot = self.engine.edges.get_snapshot(edge.id, self.engine.edge_params)
            self.assertAlmostEqual(snapshot.p, 0.05, places=9)
            self.assertEqual(snapshot.u, 0.0)
            self.assertEqual(snapshot.a, 0.0)
            events = [
                event
                for event in self.engine.ledger.read_events(edge.id, view="all")
                if event.kind == "related_delta"
            ]
            self.assertEqual(len(events), 1)
            self.assertEqual(events[0].actor_kind, "P")
            self.assertEqual(events[0].direction, "+")
            self.assertEqual(
                events[0].evidence[0],
                {"kind": "event", "event_id": f"concept_promote:{result['op_id']}"},
            )
            observation = next(
                item for item in events[0].evidence if item.get("kind") == "observation"
            )
            self.assertEqual(observation["source"], "concept_promotion")
            self.assertEqual(
                observation["query_id"], f"concept_promote:{result['op_id']}"
            )
            self.assertEqual(
                observation["query_round_id"], f"{result['op_id']}:promote"
            )

        ops = self.engine.relation_ops.list(action="promote")
        self.assertEqual(len(ops), 1)
        op = ops[0]
        self.assertEqual(op.op_id, result["op_id"])
        self.assertEqual(op.action, "promote")
        self.assertEqual(op.actor_id, self.actor.id)
        self.assertEqual(op.target_node_ids, (node_id,))
        self.assertEqual(op.source_node_ids, tuple(sorted([first, second])))
        self.assertEqual(op.reviewer_kind, "rule")
        self.assertEqual(op.reviewer, "concept_promotion")
        self.assertIn("concept.promote_min_refs=2", op.basis or "")
        self.assertIn("name=记忆", op.basis or "")
        self.assertIn("concept.promote_edge_type=related", op.basis or "")
        self.assertEqual(
            op.evidence[0],
            {"kind": "event", "event_id": f"concept_promote:{op.op_id}"},
        )
        self.assertEqual(set(op.before_snapshot["nodes"].keys()), set([first, second]))
        self.assertIn(node_id, op.after_snapshot["nodes"])
        self.assertEqual(op.after_snapshot["edges"], [])
        self.assertEqual(op.metadata.get("edge_type"), "related")
        self.assertEqual(op.metadata.get("discovery"), "auto")
        self.assertEqual(op.metadata.get("p_source"), "concept_promotion")
        self.assertEqual(op.metadata.get("edge_pair_count"), 2)
        self.assertEqual(op.after_snapshot["concept"]["edge_type"], "related")
        self.assertEqual(
            op.after_snapshot["concept_pairs"],
            [[rid, node_id] for rid in sorted([first, second])],
        )

    def test_repeat_promote_is_idempotent_and_new_references_are_not_absorbed(self) -> None:
        first, second = self._two_facts(self.scene, "抽象名", "幂等")
        result = self.service.promote("抽象名", self.scene, actor=self.actor)
        self.assertTrue(result["promoted"])
        self.assertEqual(result["edges_written"], 2)
        nodes_after = self.engine.nodes.count()
        edges_after = len(self.engine.edges.list())
        events_after = self.engine.ledger.latest_seq()
        p_after = self._p(first, result["node_id"])

        again = self.service.promote("抽象名", self.scene, actor=self.actor)
        self.assertTrue(again["promoted"])
        self.assertTrue(again["idempotent"])
        self.assertEqual(again["reason"], "already_promoted")
        self.assertEqual(again["node_id"], result["node_id"])
        self.assertEqual(again["op_id"], result["op_id"])
        self.assertEqual(again["edge_type"], "related")
        self.assertEqual(again["edges_written"], 0)
        self.assertEqual(again["edge_ids"], [])
        self.assertEqual(again["p_links"]["deduped"], 2)
        self.assertEqual(again["source_node_ids"], sorted([first, second]))
        self.assertEqual(self.engine.nodes.count(), nodes_after)
        self.assertEqual(len(self.engine.edges.list()), edges_after)
        self.assertEqual(self.engine.ledger.latest_seq(), events_after)
        self.assertEqual(self._p(first, result["node_id"]), p_after)
        self.assertEqual(len(self.engine.relation_ops.list(action="promote")), 1)

        # A brand-new service instance (same bank) is still idempotent: the exact
        # (query_id, query_round_id) receipt is persisted in the edge ledger.
        restarted = ConceptPromotionService(self.engine, self.fx.store)
        restarted_result = restarted.promote("抽象名", self.scene, actor=self.actor)
        self.assertTrue(restarted_result["idempotent"])
        self.assertEqual(restarted_result["edges_written"], 0)
        self.assertEqual(self.engine.ledger.latest_seq(), events_after)
        self.assertEqual(self._p(first, result["node_id"]), p_after)

        # Saving a third referencing card alone adds no edges, and a later
        # explicit promote never expands the fixed snapshot (even when the new
        # card is passed explicitly).
        edges_after_save = len(self.engine.edges.list())
        third = self._save_fact(
            self.scene, "幂等事实丙", "后来又出现一条引用抽象名的新事实。"
        )
        self.assertEqual(len(self.engine.edges.list()), edges_after_save)
        self.assertEqual(self.engine.ledger.latest_seq(), events_after)
        self.assertEqual(self.engine.nodes.count(), nodes_after + 1)
        third_result = self.service.promote(
            "抽象名",
            self.scene,
            actor=self.actor,
            referenced_node_ids=[first, second, third],
        )
        self.assertTrue(third_result["idempotent"])
        self.assertEqual(third_result["node_id"], result["node_id"])
        self.assertEqual(third_result["op_id"], result["op_id"])
        self.assertEqual(third_result["reason"], "already_promoted")
        self.assertEqual(third_result["edges_written"], 0)
        self.assertEqual(third_result["edge_ids"], [])
        self.assertEqual(third_result["source_node_ids"], sorted([first, second]))
        self.assertNotIn(third, third_result["source_node_ids"])
        self.assertIsNone(self.engine.edges.get_related_between(third, result["node_id"]))
        self.assertEqual(len(self.engine.edges.list()), edges_after)
        self.assertEqual(self.engine.ledger.latest_seq(), events_after)
        self.assertEqual(len(self.engine.relation_ops.list(action="promote")), 1)
        op = self.engine.relation_ops.get(result["op_id"])
        self.assertEqual(op.source_node_ids, tuple(sorted([first, second])))
        self.assertEqual(
            len([e for e in self.engine.ledger.read_events(
                self.engine.edges.get_related_between(first, result["node_id"]).id,
                view="all",
            ) if e.kind == "related_delta"]),
            1,
        )

    def test_threshold_override_three_requires_three_references(self) -> None:
        self.fx.set_params({"concept.promote_min_refs": 3})
        scene = bind_scene(self.engine, "C:/work/mf1-concept-threshold")
        first, second = self._two_facts(scene, "概念乙", "阈值")
        before_nodes = self.engine.nodes.count()
        before_ops = len(self.engine.relation_ops.list(action="promote"))
        before_edges = len(self.engine.edges.list())
        below = self.service.promote("概念乙", scene, actor=self.actor)
        self.assertFalse(below["promoted"])
        self.assertEqual(below["reason"], "below_threshold")
        self.assertEqual(below["min_refs"], 3)
        self.assertEqual(below["edge_type"], "related")
        self.assertEqual(below["ref_count"], 2)
        self.assertEqual(below["source_node_ids"], sorted([first, second]))
        self.assertIsNone(below["node_id"])
        self.assertIsNone(below["op_id"])
        self.assertEqual(below["edges_written"], 0)
        self.assertEqual(below["edge_ids"], [])
        self.assertEqual(below["p_links"]["links_created"], 0)
        self.assertEqual(self.engine.nodes.count(), before_nodes)
        self.assertEqual(len(self.engine.relation_ops.list(action="promote")), before_ops)
        self.assertEqual(len(self.engine.edges.list()), before_edges)
        self.assertFalse(
            any(
                node.title == "概念乙" and node.scene_id == scene
                for node in self.engine.nodes.list()
            )
        )

        third = self._save_fact(
            scene, "阈值事实丙", "第三条事实也引用概念乙以满足阈值。"
        )
        promoted = self.service.promote("概念乙", scene, actor=self.actor)
        self.assertTrue(promoted["promoted"])
        self.assertEqual(promoted["ref_count"], 3)
        self.assertEqual(promoted["edges_written"], 3)
        self.assertEqual(promoted["source_node_ids"], sorted([first, second, third]))
        self.assertEqual(len(self.engine.relation_ops.list(action="promote")), before_ops + 1)
        self.assertEqual(len(self.engine.edges.list()), before_edges + 3)
        for src in (first, second, third):
            self.assertAlmostEqual(self._p(src, promoted["node_id"]), 0.05, places=9)

    def test_disable_switch_blocks_promotion(self) -> None:
        self.fx.set_params({"concept.promote_enabled": False})
        self._two_facts(self.scene, "概念丙", "开关")
        before_nodes = self.engine.nodes.count()
        before_ops = len(self.engine.relation_ops.list(action="promote"))
        before_edges = len(self.engine.edges.list())
        disabled = self.service.promote("概念丙", self.scene, actor=self.actor)
        self.assertFalse(disabled["promoted"])
        self.assertEqual(disabled["reason"], "concept_promote_disabled")
        self.assertEqual(disabled["edges_written"], 0)
        self.assertEqual(disabled["edge_type"], "related")
        self.assertEqual(self.engine.nodes.count(), before_nodes)
        self.assertEqual(len(self.engine.relation_ops.list(action="promote")), before_ops)
        self.assertEqual(len(self.engine.edges.list()), before_edges)
        # Hot re-enable.
        self.fx.set_params({"concept.promote_enabled": True})
        enabled = self.service.promote("概念丙", self.scene, actor=self.actor)
        self.assertTrue(enabled["promoted"])
        self.assertEqual(enabled["edges_written"], 2)
        self.assertEqual(len(self.engine.edges.list()), before_edges + 2)
        self.assertEqual(len(self.engine.relation_ops.list(action="promote")), before_ops + 1)

    def test_existing_ordinary_same_name_node_is_reused_and_body_kept(self) -> None:
        existing = self._save_fact(
            self.scene, "概念丁", "关于概念丁的已有正文内容，不会被覆盖或改写。"
        )
        before = self.engine.nodes.get(existing)
        first, second = self._two_facts(self.scene, "概念丁", "复用")
        before_nodes = self.engine.nodes.count()
        result = self.service.promote("概念丁", self.scene, actor=self.actor)
        self.assertTrue(result["promoted"])
        self.assertEqual(result["node_id"], existing)
        self.assertFalse(result["node_created"])
        self.assertTrue(result["node_reused"])
        self.assertEqual(result["source_node_ids"], sorted([first, second]))
        self.assertEqual(self.engine.nodes.count(), before_nodes)
        node = self.engine.nodes.get(existing)
        self.assertEqual(node.title, "概念丁")
        self.assertEqual(node.body, "关于概念丁的已有正文内容，不会被覆盖或改写。")
        self.assertEqual(node.source_kind, "agent")
        # v5.1.2 KU-PRD-C-6030: reusing a substantive card as the concept node
        # only binds term_keys; it must not rewrite the card (no source_refs,
        # revision or updated_at churn).
        self.assertEqual(tuple(node.source_refs), tuple(before.source_refs))
        self.assertEqual(node.revision, before.revision)
        self.assertEqual(node.updated_at, before.updated_at)
        self.assertEqual(
            self.engine.relation_ops.get(result["op_id"]).target_node_ids, (existing,)
        )
        self.assertEqual(self.engine.term_keys.node_id_for(self.scene, "概念丁"), existing)
        edges = self._related_edges()
        self.assertEqual(len(edges), 2)
        self.assertEqual(set(result["edge_ids"]), {e.id for e in edges})
        for src in (first, second):
            self.assertIsNotNone(self.engine.edges.get_related_between(src, existing))
            self.assertAlmostEqual(self._p(src, existing), 0.05, places=9)
        # the concept node never links to itself
        self.assertIsNone(self.engine.edges.get_related_between(existing, existing))

    def test_cross_scene_same_name_keeps_distinct_nodes_and_edges(self) -> None:
        scene2 = bind_scene(self.engine, "C:/work/mf1-concept-2")
        s1_a, s1_b = self._two_facts(self.scene, "概念戊", "场景一")
        s2_a, s2_b = self._two_facts(scene2, "概念戊", "场景二")
        first = self.service.promote("概念戊", self.scene, actor=self.actor)
        second = self.service.promote("概念戊", scene2, actor=self.actor)
        self.assertTrue(first["promoted"])
        self.assertTrue(second["promoted"])
        self.assertNotEqual(first["node_id"], second["node_id"])
        self.assertNotEqual(first["op_id"], second["op_id"])
        self.assertEqual(first["edges_written"], 2)
        self.assertEqual(second["edges_written"], 2)
        self.assertEqual(self.engine.nodes.get(first["node_id"]).scene_id, self.scene)
        self.assertEqual(self.engine.nodes.get(second["node_id"]).scene_id, scene2)
        self.assertEqual(
            self.engine.term_keys.node_id_for(self.scene, "概念戊"), first["node_id"]
        )
        self.assertEqual(
            self.engine.term_keys.node_id_for(scene2, "概念戊"), second["node_id"]
        )
        self.assertEqual(len(self.engine.relation_ops.list(action="promote")), 2)
        edges = self._related_edges()
        self.assertEqual(len(edges), 4)
        for src in (s1_a, s1_b):
            edge = self.engine.edges.get_related_between(src, first["node_id"])
            self.assertIsNotNone(edge)
            self.assertIsNone(self.engine.edges.get_related_between(src, second["node_id"]))
        for src in (s2_a, s2_b):
            edge = self.engine.edges.get_related_between(src, second["node_id"])
            self.assertIsNotNone(edge)
            self.assertIsNone(self.engine.edges.get_related_between(src, first["node_id"]))

    def test_explicit_references_are_supported_and_validated(self) -> None:
        scene2 = bind_scene(self.engine, "C:/work/mf1-concept-explicit")
        first = self._save_fact(scene2, "显式事实甲", "这条正文没有出现目标名词。")
        second = self._save_fact(scene2, "显式事实乙", "另一条正文同样没有出现目标名词。")
        without_explicit = self.service.promote("概念己", scene2, actor=self.actor)
        self.assertFalse(without_explicit["promoted"])
        self.assertEqual(without_explicit["reason"], "below_threshold")
        promoted = self.service.promote(
            "概念己",
            scene2,
            referenced_node_ids=[first, second, first],
            actor=self.actor,
        )
        self.assertTrue(promoted["promoted"])
        self.assertEqual(promoted["edges_written"], 2)
        self.assertEqual(promoted["source_node_ids"], sorted([first, second]))
        self.assertEqual(promoted["ignored_reference_ids"], [])
        op = self.engine.relation_ops.get(promoted["op_id"])
        self.assertEqual(op.metadata.get("discovery"), "explicit")
        for src in (first, second):
            self.assertIsNotNone(self.engine.edges.get_related_between(src, promoted["node_id"]))
            self.assertAlmostEqual(self._p(src, promoted["node_id"]), 0.05, places=9)

        # References from another scene are rejected (hard validation kept).
        foreign = self._save_fact(self.scene, "外场景事实", "不属于目标场景的具体事实。")
        with self.assertRaises(PolicyError) as ctx:
            self.service.promote(
                "概念庚", scene2, referenced_node_ids=[foreign], actor=self.actor
            )
        self.assertEqual(ctx.exception.code, "E_WRITE_REQUEST_INVALID")
        # Inactive/missing references are rejected.
        with self.assertRaises(PolicyError) as missing:
            self.service.promote(
                "概念庚", scene2, referenced_node_ids=["node:missing"], actor=self.actor
            )
        self.assertEqual(missing.exception.code, "E_WRITE_REQUEST_INVALID")
        # Malformed reference arguments are rejected.
        for bad in ("node-id-not-array", [123], [""], [" "]):
            with self.assertRaises(PolicyError) as bad_ctx:
                self.service.promote(
                    "概念庚", scene2, referenced_node_ids=bad, actor=self.actor
                )
            self.assertEqual(bad_ctx.exception.code, "E_WRITE_REQUEST_INVALID")
        # Nothing above created a concept node, operation or edge for 概念庚.
        self.assertEqual(
            [op for op in self.engine.relation_ops.list(action="promote")
             if op.metadata.get("name") == "概念庚"],
            [],
        )

    def test_empty_word_shells_do_not_count_as_references(self) -> None:
        terms = TermExtractionService(self.engine, self.fx.store, write_service=self.fx.service)
        # Empty-body retrieval_event shell whose title mentions the concept name:
        # excluded by the shared body-non-empty predicate.
        shell = terms.get_or_create_term(
            "概念辛空壳词",
            scene_id=self.scene,
            source_refs=[EVENT],
            evidence=[EVENT],
            actor=self.actor,
        )
        self.assertIn("node_id", shell)
        self.assertEqual(self.engine.nodes.get(shell["node_id"]).body, "")
        first = self._save_fact(self.scene, "概念辛事实甲", "第一条引用概念辛的具体事实。")
        below = self.service.promote("概念辛", self.scene, actor=self.actor)
        self.assertFalse(below["promoted"])
        self.assertEqual(below["reason"], "below_threshold")
        self.assertEqual(below["source_node_ids"], [first])
        self.assertNotIn(shell["node_id"], below["source_node_ids"])
        self.assertEqual(below["edges_written"], 0)
        self.assertEqual(self._related_edges(), [])
        second = self._save_fact(self.scene, "概念辛事实乙", "第二条引用概念辛的具体事实。")
        promoted = self.service.promote("概念辛", self.scene, actor=self.actor)
        self.assertTrue(promoted["promoted"])
        self.assertEqual(promoted["source_node_ids"], sorted([first, second]))
        self.assertNotIn(shell["node_id"], promoted["source_node_ids"])
        self.assertIsNotNone(promoted["node_id"])
        self.assertEqual(promoted["edges_written"], 2)
        self.assertIsNone(
            self.engine.edges.get_related_between(shell["node_id"], promoted["node_id"])
        )

    def test_promote_edge_type_none_closes_edges_and_invalid_values_are_rejected(self) -> None:
        self.fx.set_params({"concept.promote_edge_type": "none"})
        first, second = self._two_facts(self.scene, "概念壬", "关闭位")
        result = self.service.promote("概念壬", self.scene, actor=self.actor)
        self.assertTrue(result["promoted"])
        self.assertEqual(result["edge_type"], "none")
        self.assertEqual(result["edges_written"], 0)
        self.assertEqual(result["edge_ids"], [])
        self.assertEqual(result["p_links"]["links_created"], 0)
        self.assertEqual(result["p_links"]["source"], "concept_promotion")
        node_id = result["node_id"]
        self.assertIsNotNone(node_id)
        self.assertEqual(self.engine.nodes.get(node_id).title, "概念壬")
        self.assertEqual(self._related_edges(), [])
        self.assertEqual(self.engine.ledger.latest_seq(), 0)
        ops = self.engine.relation_ops.list(action="promote")
        self.assertEqual(len(ops), 1)
        op = ops[0]
        self.assertEqual(op.metadata.get("edge_type"), "none")
        self.assertIn("concept.promote_edge_type=none", op.basis or "")
        self.assertEqual(op.after_snapshot["concept"]["edge_type"], "none")
        self.assertEqual(op.after_snapshot["concept_pairs"], [])
        self.assertEqual(op.metadata.get("edge_pair_count"), 0)
        self.assertEqual(op.after_snapshot["edges"], [])

        # Registry/ParameterStore rejects other edge types.
        for bad in ("structural", "term", "bogus", "related2"):
            with self.assertRaises(Exception) as param_ctx:
                self.fx.set_params({"concept.promote_edge_type": bad})
            self.assertEqual(getattr(param_ctx.exception, "code", None), "PARAM_INVALID_VALUE")
            self.assertEqual(self.fx.store.get("concept.promote_edge_type"), "none")

        # Direct service rejects invalid values even if a bare source bypasses
        # registry validation; details.allowed lists both legal values.
        for bad in ("structural", "bogus", "", None, "related2"):
            class _Source:
                def get(self, key: str):
                    if key == "concept.promote_edge_type":
                        return bad
                    raise KeyError(key)

            service = ConceptPromotionService(self.engine, _Source())
            with self.assertRaises(PolicyError) as ctx:
                service.promote("概念壬", self.scene, actor=self.actor)
            self.assertEqual(ctx.exception.code, "E_PARAM_INVALID_VALUE")
            self.assertEqual(
                ctx.exception.details.get("allowed"), ["related", "none"]
            )
            self.assertEqual(
                ctx.exception.details.get("parameter"), "concept.promote_edge_type"
            )
        self.assertEqual(len(self.engine.edges.list()), 0)
        self.assertEqual(len(self.engine.relation_ops.list(action="promote")), 1)

    def test_no_bias_or_legacy_term_tokens_in_production(self) -> None:
        root = Path(__file__).resolve().parents[2]
        needles = ("promote_bias", "term_nodes", "term-card", "term_edge")
        files = []
        for directory in (
            "m1_memory_core",
            "m2_memory_policy",
            "m3_data_governance",
            "m4_channels_hosts",
            "m5_platform",
            "common",
            "composition",
        ):
            files.extend((root / directory).rglob("*.py"))
        files.append(root / "m2_memory_policy" / "parameters" / "registry.json")
        for path in files:
            if "__pycache__" in path.parts:
                continue
            text = path.read_text(encoding="utf-8")
            for needle in needles:
                self.assertNotIn(needle, text, f"{path}: forbidden token {needle}")


if __name__ == "__main__":
    unittest.main()
