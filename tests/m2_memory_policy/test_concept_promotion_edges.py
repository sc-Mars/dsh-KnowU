"""v5.1.2 M-F1 concept promotion edges, snapshot, threshold and self-healing tests.

Covers T1-1..T1-10, T1-12 (fault injection a-f) and T1-13 on isolated temporary
banks: default ``related`` P links through the single controlled entry, ledger
evidence, shared eligibility, hot threshold bounds, ``none`` / old-record
explicit re-promote, non-absorption of new references and node -> op -> P repair.
"""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from unittest import mock

from m1_memory_core.storage import Actor, ArchiveAudit, NodeRecord

from m2_memory_policy.concepts import ConceptPromotionService
from m2_memory_policy.feedback import apply_p_links
from m2_memory_policy.write import PolicyError

from .write_test_support import BankFixture, base_request, bind_scene, make_actor


class ConceptPromotionEdgesTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="knowu-mf1-edges-")
        self.addCleanup(self._tmp.cleanup)
        self.fx = BankFixture(Path(self._tmp.name))
        self.addCleanup(self.fx.close)
        self.engine = self.fx.engine
        self.actor = make_actor()
        self.scene = bind_scene(self.engine, "C:/work/mf1-edges")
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

    def _facts(self, scene: str, name: str, count: int, prefix: str = "边") -> list[str]:
        ids: list[str] = []
        for index in range(count):
            ids.append(
                self._save_fact(
                    scene,
                    f"{prefix}事实{index:02d}",
                    f"这是{prefix}的第{index}条具体事实，内容提到{name}并保留完整正文。",
                )
            )
        return ids

    def _promote(self, name: str, scene: str | None = None, **kwargs):
        return self.service.promote(name, scene or self.scene, actor=self.actor, **kwargs)

    def _related(self) -> list:
        return list(self.engine.edges.list(edge_type="related"))

    def _snapshot(self, edge_id: str):
        return self.engine.edges.get_snapshot(edge_id, self.engine.edge_params)

    def _events(self, edge_id: str, *, kind: str = "related_delta") -> list:
        return [
            event
            for event in self.engine.ledger.read_events(edge_id, view="all")
            if event.kind == kind
        ]

    def _p_events(self, edge_id: str) -> list:
        return [
            event
            for event in self._events(edge_id)
            if event.actor_kind == "P"
        ]

    def _p_event_count(self, a: str, b: str) -> int:
        edge = self.engine.edges.get_related_between(a, b)
        self.assertIsNotNone(edge)
        return len(self._p_events(edge.id))

    def _op_count(self) -> int:
        return len(self.engine.relation_ops.list(action="promote"))

    def _archive_node(self, node_id: str) -> None:
        operation_id = self.engine.id_factory.new("op")
        ctx = self.engine.issue_context(
            operation_id=operation_id, actor=Actor("migration", "migration:mf1-test")
        )
        self.engine.nodes.archive(
            node_id,
            ctx,
            ArchiveAudit(batch_id="mf1-archive", operation_id=operation_id, reason_code="fixture"),
        )

    def _supersede(self, old_id: str, new_id: str) -> None:
        ctx = self.engine.issue_context(
            operation_id=self.engine.id_factory.new("op"), actor=self.actor
        )
        self.engine.edges.create_supersede(
            old_id,
            new_id,
            [{"kind": "observation", "note": "mf1 supersede fixture"}],
            self.actor,
            ctx,
        )

    def _seed_ua(self, edge_id: str) -> None:
        for channel in ("U", "A"):
            ctx = self.engine.issue_context(
                operation_id=self.engine.id_factory.new("op"), actor=self.actor
            )
            self.engine.edges.append_related_delta(
                edge_id,
                channel,
                "+",
                0.05,
                [{"kind": "observation", "note": f"mf1 seed {channel}"}],
                self.actor,
                self.engine.edge_params,
                ctx,
            )

    # ------------------------------------------------------------------ T1-1
    def test_default_related_writes_one_p_edge_per_distinct_source_and_op_is_single(self) -> None:
        first, second = self._facts(self.scene, "边概念甲", 2)
        result = self._promote("边概念甲")
        self.assertTrue(result["promoted"])
        self.assertEqual(result["reason"], "promoted")
        self.assertFalse(result["idempotent"])
        self.assertEqual(result["edge_type"], "related")
        self.assertEqual(result["edges_written"], 2)
        self.assertEqual(result["ref_count"], 2)
        self.assertEqual(result["source_node_ids"], sorted([first, second]))
        node_id = result["node_id"]
        self.assertEqual(result["p_links"]["source"], "concept_promotion")
        self.assertEqual(result["p_links"]["links_created"], 2)
        self.assertEqual(result["p_links"]["links_strengthened"], 0)
        self.assertEqual(result["p_links"]["noops"], 0)
        self.assertEqual(result["p_links"]["query_id"], f"concept_promote:{result['op_id']}")
        self.assertEqual(result["p_links"]["query_round_id"], f"{result['op_id']}:promote")
        self.assertEqual(len(result["p_links"]["actions"]), 2)

        edges = self._related()
        self.assertEqual(len(edges), 2)
        self.assertEqual({e.id for e in edges}, set(result["edge_ids"]))
        for src in (first, second):
            edge = self.engine.edges.get_related_between(src, node_id)
            self.assertIsNotNone(edge)
            self.assertEqual(edge.type, "related")
            self.assertIn(edge.id, result["edge_ids"])
            snapshot = self._snapshot(edge.id)
            self.assertAlmostEqual(snapshot.p, 0.05, places=9)
            self.assertEqual(snapshot.u, 0.0)
            self.assertEqual(snapshot.a, 0.0)
            events = self._events(edge.id)
            self.assertEqual(len(events), 1)
            event = events[0]
            self.assertEqual(event.actor_kind, "P")
            self.assertEqual(event.direction, "+")
            self.assertAlmostEqual(event.magnitude, 0.05, places=9)
            self.assertEqual(
                event.evidence[0],
                {"kind": "event", "event_id": f"concept_promote:{result['op_id']}"},
            )
            observation = next(
                item for item in event.evidence if item.get("kind") == "observation"
            )
            self.assertEqual(observation["source"], "concept_promotion")
            self.assertEqual(
                observation["query_id"], f"concept_promote:{result['op_id']}"
            )
            self.assertEqual(observation["query_round_id"], f"{result['op_id']}:promote")
            self.assertIn("source=concept_promotion", observation["note"])
            # no U/A ledger events are fabricated by promotion
            self.assertEqual(
                [e for e in self._events(edge.id) if e.actor_kind in ("U", "A")], []
            )

        # op record: fixed snapshot, actual edge type, fixed pending pairs.
        ops = self.engine.relation_ops.list(action="promote")
        self.assertEqual(len(ops), 1)
        op = ops[0]
        self.assertEqual(op.metadata.get("edge_type"), "related")
        self.assertEqual(op.metadata.get("p_source"), "concept_promotion")
        self.assertEqual(op.metadata.get("edge_pair_count"), 2)
        self.assertIn("concept.promote_edge_type=related", op.basis or "")
        self.assertEqual(op.source_node_ids, tuple(sorted([first, second])))
        self.assertEqual(op.after_snapshot["concept"]["edge_type"], "related")
        self.assertEqual(
            op.after_snapshot["concept_pairs"],
            [[rid, node_id] for rid in sorted([first, second])],
        )
        # no other edge types exist (no structural/supersede/term/hub edges)
        self.assertEqual(self.engine.edges.list(edge_type="structural"), ())
        self.assertEqual(self.engine.edges.list(edge_type="supersede"), ())

    # ------------------------------------------------------------------ T1-2
    def test_single_card_many_mentions_counts_once_and_below_threshold(self) -> None:
        aid = self._save_fact(
            self.scene,
            "单卡概念甲使用实录",
            "单卡概念甲在正文里反复出现：单卡概念甲，单卡概念甲，单卡概念甲，仍然只是一张卡。",
        )
        before_nodes = self.engine.nodes.count()
        before_edges = len(self.engine.edges.list())
        below = self._promote("单卡概念甲")
        self.assertFalse(below["promoted"])
        self.assertEqual(below["reason"], "below_threshold")
        self.assertEqual(below["ref_count"], 1)
        self.assertEqual(below["source_node_ids"], [aid])
        self.assertEqual(below["edges_written"], 0)
        self.assertEqual(self.engine.nodes.count(), before_nodes)
        self.assertEqual(len(self.engine.edges.list()), before_edges)
        self.assertEqual(self._op_count(), 0)
        self.assertEqual(self.engine.ledger.latest_seq(), 0)
        bid = self._save_fact(
            self.scene, "单卡概念甲事实乙", "第二条不同卡也引用单卡概念甲。"
        )
        promoted = self._promote("单卡概念甲")
        self.assertTrue(promoted["promoted"])
        self.assertEqual(promoted["ref_count"], 2)
        self.assertEqual(promoted["source_node_ids"], sorted([aid, bid]))
        self.assertEqual(promoted["edges_written"], 2)
        self.assertEqual(len(self._related()), 2)

        # explicit duplicate ids count once; one eligible card is still below threshold
        eid = self._save_fact(
            self.scene, "单卡概念乙事实甲", "显式引用单卡概念乙的第一张具体卡。"
        )
        below_explicit = self._promote(
            "单卡概念乙", referenced_node_ids=[eid, eid, eid]
        )
        self.assertFalse(below_explicit["promoted"])
        self.assertEqual(below_explicit["reason"], "below_threshold")
        self.assertEqual(below_explicit["ref_count"], 1)
        self.assertEqual(below_explicit["source_node_ids"], [eid])
        self.assertEqual(self._op_count(), 1)
        fid = self._save_fact(
            self.scene, "单卡概念乙事实乙", "显式引用单卡概念乙的第二张具体卡。"
        )
        promoted_explicit = self._promote(
            "单卡概念乙", referenced_node_ids=[eid, eid, fid, fid]
        )
        self.assertTrue(promoted_explicit["promoted"])
        self.assertEqual(promoted_explicit["ref_count"], 2)
        self.assertEqual(promoted_explicit["source_node_ids"], sorted([eid, fid]))
        self.assertEqual(promoted_explicit["edges_written"], 2)
        self.assertEqual(self._op_count(), 2)

    # ------------------------------------------------------------------ T1-3
    def test_non_shell_and_valid_reference_predicate_shared_by_auto_and_explicit(self) -> None:
        from m2_memory_policy.terms import TermExtractionService

        name = "边概念癸"
        terms = TermExtractionService(self.engine, self.fx.store, write_service=self.fx.service)
        # empty retrieval_event shell whose title mentions the concept name
        shell = terms.get_or_create_term(
            f"{name}空壳词",
            scene_id=self.scene,
            source_refs=[{"kind": "event", "event_id": "q-mf1-shell"}],
            evidence=[{"kind": "event", "event_id": "q-mf1-shell"}],
            actor=self.actor,
        )["node_id"]
        good1 = self._save_fact(self.scene, "合格事实甲", f"第一条具体事实引用{name}作线索。")
        superseded = self._save_fact(self.scene, "将被替代事实", f"这张卡提到{name}但随后被替代。")
        good2 = self._save_fact(self.scene, "合格事实乙", f"第二条具体事实也引用{name}作线索。")
        # same-title substantive node: never counts as a reference, reused as concept target
        same_title = self._save_fact(self.scene, name, "同名既有普通节点的正文，包含概念名本身。")
        anchor = self.engine.scenes.get(self.scene).scene_anchor_id
        self._supersede(superseded, good1)
        foreign_scene = bind_scene(self.engine, "C:/work/mf1-edges-foreign")
        foreign = self._save_fact(foreign_scene, "外场景事实", f"外场景事实也提到{name}但不属于本场景。")

        auto = self._promote(name)
        self.assertTrue(auto["promoted"])
        self.assertEqual(auto["node_id"], same_title)
        self.assertEqual(auto["source_node_ids"], sorted([good1, good2]))
        self.assertEqual(auto["ref_count"], 2)
        self.assertEqual(auto["edges_written"], 2)
        self.assertEqual(
            len(self.engine.edges.list(edge_type="related", node_id=same_title, status="active")), 2
        )
        for src in (good1, good2):
            self.assertIsNotNone(self.engine.edges.get_related_between(src, same_title))
        for excluded in (shell, superseded, foreign):
            self.assertIsNone(self.engine.edges.get_related_between(excluded, same_title))
            self.assertNotIn(excluded, auto["source_node_ids"])

        # explicit path filters the same ineligible same-scene ids and surfaces them
        name2 = "边概念子"
        same2 = self._save_fact(self.scene, name2, "同名既有普通节点的正文，包含概念名本身。")
        shell2 = terms.get_or_create_term(
            f"{name2}空壳词",
            scene_id=self.scene,
            source_refs=[{"kind": "event", "event_id": "q-mf1-shell2"}],
            evidence=[{"kind": "event", "event_id": "q-mf1-shell2"}],
            actor=self.actor,
        )["node_id"]
        old = self._save_fact(self.scene, "将被替代事实乙", f"这张卡提到{name2}但随后被替代。")
        only_good = self._save_fact(self.scene, "显式合格单体", f"唯一合格卡引用{name2}。")
        self._supersede(old, only_good)
        below = self._promote(
            name2,
            referenced_node_ids=[only_good, same2, shell2, old, anchor, only_good],
        )
        self.assertFalse(below["promoted"])
        self.assertEqual(below["reason"], "below_threshold")
        self.assertEqual(below["ref_count"], 1)
        self.assertEqual(below["source_node_ids"], [only_good])
        self.assertEqual(
            below["ignored_reference_ids"], [same2, shell2, old, anchor]
        )
        self.assertEqual(below["edges_written"], 0)
        second_good = self._save_fact(self.scene, "显式合格第二张", f"第二张合格卡引用{name2}。")
        explicit = self._promote(
            name2, referenced_node_ids=[second_good, only_good, same2, shell2, old, anchor]
        )
        self.assertTrue(explicit["promoted"])
        self.assertEqual(explicit["node_id"], same2)
        self.assertEqual(explicit["source_node_ids"], sorted([only_good, second_good]))
        self.assertEqual(explicit["ignored_reference_ids"], [same2, shell2, old, anchor])
        self.assertEqual(explicit["edges_written"], 2)
        for src in (only_good, second_good):
            self.assertIsNotNone(self.engine.edges.get_related_between(src, same2))
        for excluded in (shell2, old, anchor):
            self.assertIsNone(self.engine.edges.get_related_between(excluded, same2))

        # hard validation errors are kept for explicit references
        with self.assertRaises(PolicyError) as foreign_ctx:
            self._promote("边概念丑", referenced_node_ids=[foreign])
        self.assertEqual(foreign_ctx.exception.code, "E_WRITE_REQUEST_INVALID")
        with self.assertRaises(PolicyError) as missing_ctx:
            self._promote("边概念丑", referenced_node_ids=["node:missing"])
        self.assertEqual(missing_ctx.exception.code, "E_WRITE_REQUEST_INVALID")

        # empty-body non-retrieval_event nodes never qualify (shared predicate)
        base = self.engine.nodes.get(good1)
        empty_normal = NodeRecord(
            id="node:mf1-empty-normal",
            scene_id=base.scene_id,
            title=f"{name}空正文普通节点",
            body="",
            source_kind="agent",
            source_refs=(),
            evidence=(),
            reference_text=None,
            reference_pointers=(),
            original_index_refs=(),
            type=None,
            status="active",
            created_at=base.created_at,
            updated_at=base.updated_at,
            revision=1,
        )
        self.assertFalse(
            self.service._reference_eligible(
                empty_normal,
                scene_id=self.scene,
                normalized_name=self.service._terms.normalize_title(name),
                superseded_ids=self.service._superseded_ids(),
            )
        )
        self.assertFalse(
            self.service._reference_eligible(
                NodeRecord(**{**empty_normal.__dict__, "body": None}),
                scene_id=self.scene,
                normalized_name=self.service._terms.normalize_title(name),
                superseded_ids=self.service._superseded_ids(),
            )
        )
        # concept node itself is never eligible
        concept_node = self.engine.nodes.get(same_title)
        self.assertFalse(
            self.service._reference_eligible(
                concept_node,
                scene_id=self.scene,
                normalized_name=self.service._terms.normalize_title(name),
                superseded_ids=self.service._superseded_ids(),
                concept_node_id=concept_node.id,
            )
        )

    # ------------------------------------------------------------------ T1-5
    def test_existing_related_edge_is_reused_and_p_capped_once(self) -> None:
        name = "边概念寅"
        concept = self._save_fact(self.scene, name, "同名已有普通节点正文，保持不被改写。")
        concept_before = self.engine.nodes.get(concept)
        good1, good2 = self._facts(self.scene, name, 2, prefix="复用边")
        # another source already created a related edge for (good1, concept)
        apply_p_links(
            self.fx.service,
            "q-mf1-seed",
            [(good1, concept)],
            source="co_retrieval",
            actor=self.actor,
        )
        seeded = self.engine.edges.get_related_between(good1, concept)
        self.assertIsNotNone(seeded)
        self._seed_ua(seeded.id)
        before_snapshot = self._snapshot(seeded.id)
        self.assertAlmostEqual(before_snapshot.p, 0.05, places=9)
        self.assertAlmostEqual(before_snapshot.u, 0.05, places=9)
        self.assertAlmostEqual(before_snapshot.a, 0.05, places=9)
        seed_p_events = len(self._p_events(seeded.id))
        seed_u_events = len([e for e in self._events(seeded.id) if e.actor_kind == "U"])
        seed_a_events = len([e for e in self._events(seeded.id) if e.actor_kind == "A"])

        result = self._promote(name)
        self.assertTrue(result["promoted"])
        self.assertEqual(result["node_id"], concept)
        self.assertEqual(result["edge_type"], "related")
        self.assertEqual(result["edges_written"], 2)
        self.assertEqual(result["p_links"]["links_strengthened"], 1)
        self.assertEqual(result["p_links"]["links_created"], 1)
        edges = self._related()
        self.assertEqual(len(edges), 2)  # no second edge for the existing pair
        self.assertEqual(self.engine.edges.get_related_between(good1, concept).id, seeded.id)
        after_snapshot = self._snapshot(seeded.id)
        self.assertAlmostEqual(after_snapshot.p, 0.10, places=9)
        self.assertAlmostEqual(after_snapshot.u, before_snapshot.u, places=9)
        self.assertAlmostEqual(after_snapshot.a, before_snapshot.a, places=9)
        self.assertEqual(len(self._p_events(seeded.id)), seed_p_events + 1)
        self.assertEqual(
            len([e for e in self._events(seeded.id) if e.actor_kind == "U"]), seed_u_events
        )
        self.assertEqual(
            len([e for e in self._events(seeded.id) if e.actor_kind == "A"]), seed_a_events
        )
        events = self._p_events(seeded.id)
        self.assertEqual(
            events[-1].evidence[0],
            {"kind": "event", "event_id": f"concept_promote:{result['op_id']}"},
        )
        other = self.engine.edges.get_related_between(good2, concept)
        self.assertIsNotNone(other)
        self.assertNotEqual(other.id, seeded.id)
        self.assertAlmostEqual(self._snapshot(other.id).p, 0.05, places=9)
        # reuse keeps the substantive concept card untouched
        concept_after = self.engine.nodes.get(concept)
        self.assertEqual(concept_after.body, concept_before.body)
        self.assertEqual(concept_after.source_refs, concept_before.source_refs)
        self.assertEqual(concept_after.revision, concept_before.revision)

        # P already at the 0.3 cap: noop for that pair, the other pair still gets P
        cap_name = "边概念卯"
        cap_concept = self._save_fact(self.scene, cap_name, "封顶场景同名普通节点正文。")
        cap_a, cap_b = self._facts(self.scene, cap_name, 2, prefix="封顶边")
        for index in range(6):
            apply_p_links(
                self.fx.service,
                f"q-mf1-cap-{index}",
                [(cap_a, cap_concept)],
                source="co_retrieval",
                actor=self.actor,
            )
        cap_edge = self.engine.edges.get_related_between(cap_a, cap_concept)
        self.assertIsNotNone(cap_edge)
        self.assertAlmostEqual(self._snapshot(cap_edge.id).p, 0.3, places=9)
        cap_p_events = len(self._p_events(cap_edge.id))
        capped = self._promote(cap_name)
        self.assertTrue(capped["promoted"])
        self.assertEqual(capped["edges_written"], 1)
        self.assertEqual(capped["p_links"]["noops"], 1)
        self.assertEqual(capped["p_links"]["links_created"], 1)
        self.assertNotIn(cap_edge.id, capped["edge_ids"])
        self.assertAlmostEqual(self._snapshot(cap_edge.id).p, 0.3, places=9)
        self.assertEqual(len(self._p_events(cap_edge.id)), cap_p_events)
        self.assertEqual(len(self._related()), 4)  # 2 (seeded pair + other) + 2 cap pairs
        cap_other = self.engine.edges.get_related_between(cap_b, cap_concept)
        self.assertIsNotNone(cap_other)
        self.assertAlmostEqual(self._snapshot(cap_other.id).p, 0.05, places=9)

    # ------------------------------------------------------------------ T1-7
    def test_threshold_bounds_hot_reload_and_max_20(self) -> None:
        # hot 2 -> 3: two references do not trigger, third does; back to 2 newest works
        self.fx.set_params({"concept.promote_min_refs": 3})
        two = self._facts(self.scene, "热改阈值乙", 2, prefix="热改乙")
        below = self._promote("热改阈值乙")
        self.assertFalse(below["promoted"])
        self.assertEqual(below["reason"], "below_threshold")
        self.assertEqual(below["ref_count"], 2)
        self.assertEqual(below["min_refs"], 3)
        self.assertEqual(below["edge_type"], "related")
        self.assertEqual(below["edges_written"], 0)
        self.assertEqual(self._op_count(), 0)
        self.assertEqual(self._related(), [])
        self.assertFalse(
            any(n.title == "热改阈值乙" and n.scene_id == self.scene for n in self.engine.nodes.list())
        )
        third = self._save_fact(self.scene, "热改乙事实02", "第三条具体事实也引用热改阈值乙。")
        promoted = self._promote("热改阈值乙")
        self.assertTrue(promoted["promoted"])
        self.assertEqual(promoted["ref_count"], 3)
        self.assertEqual(promoted["min_refs"], 3)
        self.assertEqual(promoted["source_node_ids"], sorted(two + [third]))
        self.assertEqual(promoted["edges_written"], 3)
        self.assertEqual(len(self._related()), 3)
        self.fx.set_params({"concept.promote_min_refs": 2})
        self._save_fact(self.scene, "热改丙事实00", "热改阈值回落后第一条事实引用热改阈值丙。")
        self._save_fact(self.scene, "热改丙事实01", "热改阈值回落后第二条事实引用热改阈值丙。")
        after_reload = self._promote("热改阈值丙")
        self.assertTrue(after_reload["promoted"])
        self.assertEqual(after_reload["min_refs"], 2)
        self.assertEqual(after_reload["edges_written"], 2)
        self.assertEqual(len(self._related()), 5)

        # 20 is the upper bound; 19 references stay below threshold and write nothing
        self.fx.set_params({"concept.promote_min_refs": 20})
        cards = self._facts(self.scene, "阈值二十概念", 19, prefix="二十")
        nodes_before = self.engine.nodes.count()
        ops_before = self._op_count()
        edges_before = len(self._related())
        seq_before = self.engine.ledger.latest_seq()
        below20 = self._promote("阈值二十概念")
        self.assertFalse(below20["promoted"])
        self.assertEqual(below20["reason"], "below_threshold")
        self.assertEqual(below20["ref_count"], 19)
        self.assertEqual(below20["min_refs"], 20)
        self.assertEqual(below20["edges_written"], 0)
        self.assertEqual(self.engine.nodes.count(), nodes_before)
        self.assertEqual(self._op_count(), ops_before)
        self.assertEqual(len(self._related()), edges_before)
        # below_threshold wrote nothing to the edge ledger
        self.assertEqual(self.engine.ledger.latest_seq(), seq_before)
        twentieth = self._save_fact(
            self.scene, "二十事实19", "第二十条具体事实也引用阈值二十概念并达到上限边界。"
        )
        promoted20 = self._promote("阈值二十概念")
        self.assertTrue(promoted20["promoted"])
        self.assertEqual(promoted20["ref_count"], 20)
        self.assertEqual(promoted20["min_refs"], 20)
        self.assertEqual(promoted20["source_node_ids"], sorted(cards + [twentieth]))
        self.assertEqual(promoted20["edges_written"], 20)
        self.assertEqual(len(self._related()), edges_before + 20)
        for src in cards + [twentieth]:
            edge = self.engine.edges.get_related_between(src, promoted20["node_id"])
            self.assertIsNotNone(edge)
            self.assertAlmostEqual(self._snapshot(edge.id).p, 0.05, places=9)
            self.assertEqual(len(self._p_events(edge.id)), 1)

        # out-of-range values are rejected by registry and by the service itself
        self.fx.set_params({"concept.promote_min_refs": 2})
        for bad in (1, 21, 0, -1):
            with self.assertRaises(Exception) as param_ctx:
                self.fx.set_params({"concept.promote_min_refs": bad})
            self.assertEqual(getattr(param_ctx.exception, "code", None), "PARAM_INVALID_VALUE")
        self.fx.set_params({"concept.promote_min_refs": 2})
        for bad in (1, 21):
            class _Source:
                def __init__(self, value: int, store) -> None:
                    self._value = value
                    self._store = store

                def get(self, key: str):
                    if key == "concept.promote_min_refs":
                        return self._value
                    return self._store.get(key)

            service = ConceptPromotionService(
                self.engine, _Source(bad, self.fx.store), write_service=self.fx.service
            )
            with self.assertRaises(PolicyError) as ctx:
                service.promote("热改阈值乙", self.scene, actor=self.actor)
            self.assertEqual(ctx.exception.code, "E_PARAM_INVALID_VALUE")
            self.assertEqual(ctx.exception.details.get("parameter"), "concept.promote_min_refs")
            self.assertEqual(ctx.exception.details.get("allowed_min"), 2)
            self.assertEqual(ctx.exception.details.get("allowed_max"), 20)

    # ------------------------------------------------------------------ T1-6 / T1-8
    def test_old_none_promotion_record_backfills_edges_once_when_related(self) -> None:
        self.fx.set_params({"concept.promote_edge_type": "none"})
        name = "旧无记录甲"
        first, second = self._facts(self.scene, name, 2, prefix="旧无")
        none_result = self._promote(name)
        self.assertTrue(none_result["promoted"])
        self.assertEqual(none_result["edge_type"], "none")
        self.assertEqual(none_result["edges_written"], 0)
        self.assertEqual(none_result["edge_ids"], [])
        self.assertEqual(none_result["p_links"]["links_created"], 0)
        self.assertEqual(self._related(), [])
        self.assertEqual(self._op_count(), 1)
        node_id = none_result["node_id"]
        op_id = none_result["op_id"]
        op0 = self.engine.relation_ops.get(op_id)
        self.assertEqual(op0.metadata.get("edge_type"), "none")
        self.assertIn("concept.promote_edge_type=none", op0.basis or "")
        self.assertEqual(op0.after_snapshot["concept"]["edge_type"], "none")
        self.assertEqual(op0.after_snapshot["concept_pairs"], [])
        self.assertEqual(op0.source_node_ids, tuple(sorted([first, second])))
        self.assertEqual(self.engine.ledger.latest_seq(), 0)

        # switch to related: constructing services / doing nothing never backfills
        self.fx.set_params({"concept.promote_edge_type": "related"})
        restarted = ConceptPromotionService(self.engine, self.fx.store, write_service=self.fx.service)
        self.assertIsNotNone(restarted)
        self.assertEqual(self._related(), [])
        self.assertEqual(self.engine.ledger.latest_seq(), 0)
        self.assertEqual(self._op_count(), 1)

        # explicit re-promote repairs exactly the recorded snapshot once
        repaired = self._promote(name)
        self.assertTrue(repaired["promoted"])
        self.assertTrue(repaired["idempotent"])
        self.assertEqual(repaired["reason"], "already_promoted")
        self.assertEqual(repaired["node_id"], node_id)
        self.assertEqual(repaired["op_id"], op_id)
        self.assertEqual(repaired["edge_type"], "related")
        self.assertEqual(repaired["edges_written"], 2)
        self.assertEqual(repaired["source_node_ids"], sorted([first, second]))
        edges = self._related()
        self.assertEqual(len(edges), 2)
        self.assertEqual({e.id for e in edges}, set(repaired["edge_ids"]))
        for src in (first, second):
            edge = self.engine.edges.get_related_between(src, node_id)
            self.assertIsNotNone(edge)
            self.assertAlmostEqual(self._snapshot(edge.id).p, 0.05, places=9)
            events = self._events(edge.id)
            self.assertEqual(len(events), 1)
            self.assertEqual(events[0].actor_kind, "P")
            self.assertEqual(
                events[0].evidence[0],
                {"kind": "event", "event_id": f"concept_promote:{op_id}"},
            )
            obs = next(item for item in events[0].evidence if item.get("kind") == "observation")
            self.assertEqual(obs["source"], "concept_promotion")
            self.assertEqual(obs["query_id"], f"concept_promote:{op_id}")
            self.assertEqual(obs["query_round_id"], f"{op_id}:promote")
        # the old op record is append-only history and stays untouched
        op1 = self.engine.relation_ops.get(op_id)
        self.assertEqual(self._op_count(), 1)
        self.assertEqual(op1.metadata.get("edge_type"), "none")
        self.assertEqual(op1.basis, op0.basis)
        self.assertEqual(op1.after_snapshot, op0.after_snapshot)
        self.assertEqual(op1.source_node_ids, op0.source_node_ids)
        second_call = self._promote(name)
        self.assertTrue(second_call["idempotent"])
        self.assertEqual(second_call["edges_written"], 0)
        self.assertEqual(second_call["edge_ids"], [])
        self.assertEqual(second_call["p_links"]["deduped"], 2)
        self.assertEqual(len(self._related()), 2)
        for src in (first, second):
            edge = self.engine.edges.get_related_between(src, node_id)
            self.assertEqual(len(self._events(edge.id)), 1)
            self.assertAlmostEqual(self._snapshot(edge.id).p, 0.05, places=9)
            self.assertEqual(len(self._p_events(edge.id)), 1)

        # back to none: explicit call writes no edges; back to related: deduped no-op
        self.fx.set_params({"concept.promote_edge_type": "none"})
        none_again = self._promote(name)
        self.assertTrue(none_again["idempotent"])
        self.assertEqual(none_again["reason"], "already_promoted")
        self.assertEqual(none_again["edge_type"], "none")
        self.assertEqual(none_again["edges_written"], 0)
        self.assertEqual(len(self._related()), 2)
        self.fx.set_params({"concept.promote_edge_type": "related"})
        related_again = self._promote(name)
        self.assertEqual(related_again["edges_written"], 0)
        self.assertEqual(len(self._related()), 2)
        self.assertEqual(len(self._p_events(self.engine.edges.get_related_between(first, node_id).id)), 1)

        # disabled=false with an existing op returns the existing result, no repair
        self.fx.set_params({"concept.promote_edge_type": "none"})
        name2 = "旧无记录乙"
        b1, b2 = self._facts(self.scene, name2, 2, prefix="旧无乙")
        old_none = self._promote(name2)
        self.assertEqual(old_none["edges_written"], 0)
        self.assertEqual(old_none["edge_type"], "none")
        self.assertEqual(len(self._related()), 2)
        self.fx.set_params(
            {"concept.promote_edge_type": "related", "concept.promote_enabled": False}
        )
        disabled = self._promote(name2)
        self.assertTrue(disabled["idempotent"])
        self.assertEqual(disabled["reason"], "already_promoted")
        self.assertEqual(disabled["edge_type"], "related")
        self.assertEqual(disabled["edges_written"], 0)
        self.assertIsNone(self.engine.edges.get_related_between(b1, old_none["node_id"]))
        self.assertIsNone(self.engine.edges.get_related_between(b2, old_none["node_id"]))
        self.fx.set_params({"concept.promote_edge_type": "related", "concept.promote_enabled": True})
        enabled = self._promote(name2)
        self.assertEqual(enabled["edges_written"], 2)
        self.assertEqual(len(self._related()), 4)
        self.assertEqual(len(self._p_events(self.engine.edges.get_related_between(b1, old_none["node_id"]).id)), 1)
        self.assertEqual(len(self._p_events(self.engine.edges.get_related_between(b2, old_none["node_id"]).id)), 1)

    # ------------------------------------------------------------------ T1-9
    def test_promotion_keeps_u_a_and_writes_only_related_edges(self) -> None:
        name = "边概念辰"
        concept = self._save_fact(self.scene, name, "同名普通节点正文。")
        good1, good2 = self._facts(self.scene, name, 2, prefix="保真")
        apply_p_links(
            self.fx.service,
            "q-mf1-ua-seed",
            [(good1, concept)],
            source="co_retrieval",
            actor=self.actor,
        )
        edge = self.engine.edges.get_related_between(good1, concept)
        self._seed_ua(edge.id)
        before = self._snapshot(edge.id)
        before_u_events = [e for e in self._events(edge.id) if e.actor_kind == "U"]
        before_a_events = [e for e in self._events(edge.id) if e.actor_kind == "A"]
        result = self._promote(name)
        self.assertTrue(result["promoted"])
        after = self._snapshot(edge.id)
        self.assertAlmostEqual(after.u, before.u, places=9)
        self.assertAlmostEqual(after.a, before.a, places=9)
        self.assertAlmostEqual(before.u, 0.05, places=9)
        self.assertAlmostEqual(before.a, 0.05, places=9)
        self.assertAlmostEqual(after.p, 0.10, places=9)
        self.assertEqual(
            len([e for e in self._events(edge.id) if e.actor_kind == "U"]), len(before_u_events)
        )
        self.assertEqual(
            len([e for e in self._events(edge.id) if e.actor_kind == "A"]), len(before_a_events)
        )
        events = self._events(edge.id)
        self.assertEqual(
            {e.actor_kind for e in events if e.actor_kind in ("U", "A", "P")}, {"U", "A", "P"}
        )
        self.assertEqual(len([e for e in events if e.actor_kind == "P"]), 2)
        new_edge = self.engine.edges.get_related_between(good2, concept)
        self.assertIsNotNone(new_edge)
        self.assertEqual(self._snapshot(new_edge.id).u, 0.0)
        self.assertEqual(self._snapshot(new_edge.id).a, 0.0)
        self.assertAlmostEqual(self._snapshot(new_edge.id).p, 0.05, places=9)
        self.assertTrue(all(e.type == "related" for e in self.engine.edges.list()))
        self.assertEqual(self.engine.edges.list(edge_type="structural"), ())
        self.assertEqual(self.engine.edges.list(edge_type="supersede"), ())
        self.assertEqual(self.engine.edges.list(edge_type="term"), ())
        op = self.engine.relation_ops.get(result["op_id"])
        serialized = repr((op.basis, op.metadata, op.after_snapshot, op.evidence))
        self.assertNotIn("promote_bias", serialized)
        self.assertNotIn("term_edge", serialized)
        self.assertNotIn("hub", serialized.lower())

    # ------------------------------------------------------------------ save does not trigger
    def test_save_never_triggers_promotion_and_explicit_entry_is_required(self) -> None:
        name = "不自动概念"
        first, second = self._facts(self.scene, name, 2, prefix="不自动")
        self.assertEqual(self._related(), [])
        self.assertEqual(self._op_count(), 0)
        self.assertEqual(self.engine.ledger.latest_seq(), 0)
        self.assertFalse(
            any(n.title == name and n.scene_id == self.scene for n in self.engine.nodes.list())
        )
        promoted = self._promote(name)
        self.assertTrue(promoted["promoted"])
        self.assertEqual(promoted["edges_written"], 2)
        edges_before = len(self._related())
        seq_before = self.engine.ledger.latest_seq()
        third = self._save_fact(self.scene, "不自动事实02", f"第三张卡也引用{name}，保存不应触发升格。")
        self.assertEqual(len(self._related()), edges_before)
        self.assertEqual(self.engine.ledger.latest_seq(), seq_before)
        self.assertEqual(self._op_count(), 1)
        again = self._promote(name)
        self.assertTrue(again["idempotent"])
        self.assertEqual(again["edges_written"], 0)
        self.assertEqual(again["source_node_ids"], sorted([first, second]))
        self.assertNotIn(third, again["source_node_ids"])
        self.assertIsNone(self.engine.edges.get_related_between(third, promoted["node_id"]))

    # ------------------------------------------------------------------ T1-12 (a)
    def test_fault_after_node_before_op_retry_heals_with_single_node_and_op(self) -> None:
        name = "故障概念甲"
        first, second = self._facts(self.scene, name, 2, prefix="故障甲")
        nodes_before = self.engine.nodes.count()
        with mock.patch.object(
            self.engine.relation_ops,
            "append",
            side_effect=RuntimeError("injected: after node before op"),
        ):
            with self.assertRaises(RuntimeError):
                self._promote(name)
        concepts = [
            node for node in self.engine.nodes.list(status="active", scene_id=self.scene)
            if node.title == name
        ]
        self.assertEqual(len(concepts), 1)
        concept_id = concepts[0].id
        self.assertEqual(self.engine.nodes.count(), nodes_before + 1)
        self.assertEqual(self._op_count(), 0)
        self.assertEqual(self._related(), [])
        self.assertEqual(self.engine.ledger.latest_seq(), 0)

        retry = self._promote(name)
        self.assertTrue(retry["promoted"])
        self.assertFalse(retry["idempotent"])
        self.assertEqual(retry["reason"], "promoted")
        self.assertEqual(retry["node_id"], concept_id)
        self.assertFalse(retry["node_created"])
        self.assertTrue(retry["node_reused"])
        self.assertEqual(self.engine.nodes.count(), nodes_before + 1)
        self.assertEqual(self._op_count(), 1)
        self.assertEqual(retry["edges_written"], 2)
        op = self.engine.relation_ops.get(retry["op_id"])
        self.assertEqual(op.source_node_ids, tuple(sorted([first, second])))
        edges = self._related()
        self.assertEqual(len(edges), 2)
        self.assertEqual({e.id for e in edges}, set(retry["edge_ids"]))
        for src in (first, second):
            edge = self.engine.edges.get_related_between(src, concept_id)
            self.assertIsNotNone(edge)
            self.assertEqual(len(self._p_events(edge.id)), 1)
            self.assertAlmostEqual(self._snapshot(edge.id).p, 0.05, places=9)
        # a further call stays idempotent
        third = self._promote(name)
        self.assertTrue(third["idempotent"])
        self.assertEqual(third["edges_written"], 0)
        self.assertEqual(self._op_count(), 1)

    # ------------------------------------------------------------------ T1-12 (b)
    def test_fault_after_op_before_p_retry_repairs_from_recorded_snapshot(self) -> None:
        name = "故障概念乙"
        first, second = self._facts(self.scene, name, 2, prefix="故障乙")
        with mock.patch.object(
            self.fx.service,
            "apply_retrieval_p_links",
            side_effect=RuntimeError("injected: after op before P"),
        ):
            with self.assertRaises(RuntimeError):
                self._promote(name)
        ops = self.engine.relation_ops.list(action="promote")
        self.assertEqual(len(ops), 1)
        op = ops[0]
        self.assertEqual(op.source_node_ids, tuple(sorted([first, second])))
        self.assertEqual(len(op.after_snapshot.get("concept_pairs", [])), 2)
        self.assertEqual(self._related(), [])
        self.assertEqual(self.engine.ledger.latest_seq(), 0)

        retry = self._promote(name)
        self.assertTrue(retry["promoted"])
        self.assertTrue(retry["idempotent"])
        self.assertEqual(retry["reason"], "already_promoted")
        self.assertEqual(retry["op_id"], op.op_id)
        self.assertEqual(retry["node_id"], op.target_node_ids[0])
        self.assertEqual(retry["source_node_ids"], sorted([first, second]))
        self.assertEqual(retry["edges_written"], 2)
        self.assertEqual(self._op_count(), 1)
        edges = self._related()
        self.assertEqual(len(edges), 2)
        self.assertEqual({e.id for e in edges}, set(retry["edge_ids"]))
        for src in (first, second):
            edge = self.engine.edges.get_related_between(src, op.target_node_ids[0])
            self.assertIsNotNone(edge)
            self.assertEqual(len(self._p_events(edge.id)), 1)
            self.assertAlmostEqual(self._snapshot(edge.id).p, 0.05, places=9)
        again = self._promote(name)
        self.assertTrue(again["idempotent"])
        self.assertEqual(again["edges_written"], 0)
        self.assertEqual(self._op_count(), 1)
        self.assertEqual(len(self._related()), 2)

    # ------------------------------------------------------------------ T1-12 (c)(d) + T1-13
    def test_fault_after_k_pairs_and_snapshot_repair_ignores_new_or_superseded_sources(self) -> None:
        name = "故障概念丙"
        first, second, third = self._facts(self.scene, name, 3, prefix="故障丙")
        real = self.fx.service.apply_retrieval_p_links
        state = {"failed": False}

        def flaky(query_id, node_pairs, **kwargs):
            if not state["failed"] and len(node_pairs) > 1:
                state["failed"] = True
                real(query_id, list(node_pairs)[:1], **kwargs)
                raise RuntimeError("injected: after first P pair")
            return real(query_id, node_pairs, **kwargs)

        with mock.patch.object(
            self.fx.service, "apply_retrieval_p_links", side_effect=flaky
        ):
            with self.assertRaises(RuntimeError):
                self._promote(name)
        ops = self.engine.relation_ops.list(action="promote")
        self.assertEqual(len(ops), 1)
        op = ops[0]
        concept = op.target_node_ids[0]
        self.assertEqual(op.source_node_ids, tuple(sorted([first, second, third])))
        self.assertEqual(len(op.after_snapshot.get("concept_pairs", [])), 3)
        self.assertEqual(len(self._related()), 1)
        events_total = sum(len(self._p_events(e.id)) for e in self._related())
        self.assertEqual(events_total, 1)

        # new referencing card + one recorded source superseded before the retry
        newer = self._save_fact(self.scene, "故障丙事实03", f"新增事实也引用{name}但不在快照里。")
        self._supersede(second, newer)
        retry = self._promote(name, referenced_node_ids=[first, second, third, newer])
        self.assertTrue(retry["promoted"])
        self.assertTrue(retry["idempotent"])
        self.assertEqual(retry["reason"], "already_promoted")
        self.assertEqual(retry["op_id"], op.op_id)
        self.assertEqual(retry["source_node_ids"], sorted([first, second, third]))
        self.assertEqual(retry["ignored_reference_ids"], [])
        self.assertEqual(retry["edges_written"], 2)  # 3 recorded pairs - 1 already written
        self.assertEqual(self._op_count(), 1)
        edges = self._related()
        self.assertEqual(len(edges), 3)
        for src in (first, second, third):
            edge = self.engine.edges.get_related_between(src, concept)
            self.assertIsNotNone(edge)
            self.assertEqual(len(self._p_events(edge.id)), 1)
            self.assertAlmostEqual(self._snapshot(edge.id).p, 0.05, places=9)
            self.assertEqual(
                self._p_events(edge.id)[0].evidence[0],
                {"kind": "event", "event_id": f"concept_promote:{op.op_id}"},
            )
        self.assertIsNone(self.engine.edges.get_related_between(newer, concept))
        self.assertEqual(sum(len(self._p_events(e.id)) for e in self._related()), 3)
        op_after = self.engine.relation_ops.get(op.op_id)
        self.assertEqual(op_after.source_node_ids, tuple(sorted([first, second, third])))
        self.assertEqual(self._op_count(), 1)

        again = self._promote(name)
        self.assertTrue(again["idempotent"])
        self.assertEqual(again["edges_written"], 0)
        self.assertEqual(again["edge_ids"], [])
        self.assertEqual(again["p_links"]["deduped"], 3)
        self.assertEqual(len(self._related()), 3)
        self.assertEqual(sum(len(self._p_events(e.id)) for e in self._related()), 3)

    # ------------------------------------------------------------------ T1-12 (e)
    def test_p_write_failure_same_process_retry_is_not_poisoned_by_round_cache(self) -> None:
        name = "故障概念丁"
        first, second = self._facts(self.scene, name, 2, prefix="故障丁")
        real = self.engine.edges.apply_retrieval_p_link
        state = {"failed": False}

        def flaky(*args, **kwargs):
            if not state["failed"]:
                state["failed"] = True
                raise RuntimeError("injected: P append failure")
            return real(*args, **kwargs)

        with mock.patch.object(
            self.engine.edges, "apply_retrieval_p_link", side_effect=flaky
        ):
            with self.assertRaises(RuntimeError):
                self._promote(name)
        self.assertEqual(self._op_count(), 1)
        self.assertEqual(self._related(), [])
        self.assertEqual(self.engine.ledger.latest_seq(), 0)

        # immediate retry in the same process/service instance must not be
        # mistaken for a recorded round: both pairs receive exactly one P delta.
        retry = self._promote(name)
        self.assertTrue(retry["idempotent"])
        self.assertEqual(retry["edges_written"], 2)
        self.assertEqual(self._op_count(), 1)
        edges = self._related()
        self.assertEqual(len(edges), 2)
        for src in (first, second):
            edge = self.engine.edges.get_related_between(src, retry["node_id"])
            self.assertIsNotNone(edge)
            self.assertAlmostEqual(self._snapshot(edge.id).p, 0.05, places=9)
            self.assertEqual(len(self._p_events(edge.id)), 1)
        self.assertEqual(len(retry["edge_ids"]), 2)

    # ------------------------------------------------------------------ T1-12 (f)
    def test_archived_concept_node_surfaces_inactive_and_writes_no_new_p(self) -> None:
        name = "故障概念戊"
        first, second = self._facts(self.scene, name, 2, prefix="故障戊")
        promoted = self._promote(name)
        concept = promoted["node_id"]
        self.assertEqual(promoted["edges_written"], 2)
        before_edges = self._related()
        self.assertEqual(len(before_edges), 2)
        before_seq = self.engine.ledger.latest_seq()
        before_p = {
            e.id: (self._snapshot(e.id).p, len(self._p_events(e.id))) for e in before_edges
        }
        self._archive_node(concept)
        again = self._promote(name)
        self.assertTrue(again["promoted"])
        self.assertTrue(again["idempotent"])
        self.assertEqual(again["reason"], "concept_node_inactive")
        self.assertEqual(again["links_reason"], "concept_node_inactive")
        self.assertEqual(again["p_links"]["reason"], "concept_node_inactive")
        self.assertEqual(again["edges_written"], 0)
        self.assertEqual(again["edge_ids"], [])
        self.assertEqual(self.engine.ledger.latest_seq(), before_seq)
        self.assertEqual({e.id for e in self._related()}, set(before_p))
        for src, edge_id in ((first, before_edges[0].id), (second, before_edges[1].id)):
            edge = self.engine.edges.get_related_between(src, concept)
            self.assertIsNotNone(edge)
            p_value, event_count = before_p[edge.id]
            self.assertAlmostEqual(self._snapshot(edge.id).p, p_value, places=9)
            self.assertEqual(len(self._p_events(edge.id)), event_count)
        self.assertEqual(self._op_count(), 1)

        # old none record whose concept node went inactive: re-promote writes nothing
        self.fx.set_params({"concept.promote_edge_type": "none"})
        name2 = "故障概念己"
        a, b = self._facts(self.scene, name2, 2, prefix="故障己")
        old_none = self._promote(name2)
        concept2 = old_none["node_id"]
        self.assertEqual(old_none["edges_written"], 0)
        self._archive_node(concept2)
        self.fx.set_params({"concept.promote_edge_type": "related"})
        seq_before = self.engine.ledger.latest_seq()
        repaired = self._promote(name2)
        self.assertTrue(repaired["idempotent"])
        self.assertEqual(repaired["reason"], "concept_node_inactive")
        self.assertEqual(repaired["edges_written"], 0)
        self.assertEqual(self.engine.ledger.latest_seq(), seq_before)
        self.assertIsNone(self.engine.edges.get_related_between(a, concept2))
        self.assertIsNone(self.engine.edges.get_related_between(b, concept2))
        self.assertEqual(self._op_count(), 2)

    # ------------------------------------------------------------------ T1-13 focused
    def test_explicit_repromote_only_fills_missing_pairs_of_recorded_snapshot(self) -> None:
        name = "故障概念庚"
        first, second, third = self._facts(self.scene, name, 3, prefix="故障庚")
        real = self.fx.service.apply_retrieval_p_links
        state = {"failed": False}

        def flaky(query_id, node_pairs, **kwargs):
            if not state["failed"]:
                state["failed"] = True
                real(query_id, list(node_pairs)[:1], **kwargs)
                raise RuntimeError("injected: partial P before retry")
            return real(query_id, node_pairs, **kwargs)

        with mock.patch.object(
            self.fx.service, "apply_retrieval_p_links", side_effect=flaky
        ):
            with self.assertRaises(RuntimeError):
                self._promote(name)
        ops = self.engine.relation_ops.list(action="promote")
        self.assertEqual(len(ops), 1)
        op = ops[0]
        concept = op.target_node_ids[0]
        self.assertEqual(len(self._related()), 1)
        self.assertEqual(sum(len(self._p_events(e.id)) for e in self._related()), 1)

        newer = self._save_fact(self.scene, "故障庚事实03", f"第四张卡也提到{name}但不在快照里。")
        repaired = self._promote(name, referenced_node_ids=[newer])
        self.assertTrue(repaired["idempotent"])
        self.assertEqual(repaired["reason"], "already_promoted")
        self.assertEqual(repaired["op_id"], op.op_id)
        self.assertEqual(repaired["source_node_ids"], sorted([first, second, third]))
        self.assertEqual(repaired["edges_written"], 2)
        self.assertEqual(len(repaired["edge_ids"]), 2)
        self.assertEqual(self._op_count(), 1)
        edges = self._related()
        self.assertEqual(len(edges), 3)
        for src in (first, second, third):
            edge = self.engine.edges.get_related_between(src, concept)
            self.assertIsNotNone(edge)
            self.assertEqual(len(self._p_events(edge.id)), 1)
            self.assertAlmostEqual(self._snapshot(edge.id).p, 0.05, places=9)
        self.assertIsNone(self.engine.edges.get_related_between(newer, concept))
        self.assertEqual(sum(len(self._p_events(e.id)) for e in self._related()), 3)
        final = self._promote(name)
        self.assertTrue(final["idempotent"])
        self.assertEqual(final["edges_written"], 0)
        self.assertEqual(final["p_links"]["deduped"], 3)
        self.assertEqual(len(self._related()), 3)
        self.assertEqual(self.engine.relation_ops.get(op.op_id).source_node_ids, tuple(sorted([first, second, third])))


if __name__ == "__main__":
    unittest.main()
