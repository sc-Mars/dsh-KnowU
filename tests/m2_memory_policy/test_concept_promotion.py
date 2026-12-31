"""T-1828 concept promotion: ordinary upper node, threshold, evidence, no edges (5720 M-158)."""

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
        self._tmp = tempfile.TemporaryDirectory(prefix="knowu-t1828-concept-")
        self.addCleanup(self._tmp.cleanup)
        self.fx = BankFixture(Path(self._tmp.name))
        self.addCleanup(self.fx.close)
        self.engine = self.fx.engine
        self.actor = make_actor()
        self.scene = bind_scene(self.engine, "C:/work/t1828-concept")
        self.service = ConceptPromotionService(self.engine, self.fx.store)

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

    def test_two_nodes_same_scene_promote_to_one_ordinary_upper_node_with_op_and_no_edges(self) -> None:
        first, second = self._two_facts(self.scene, "记忆", "无跨会话")
        edges_before = self.engine.edges.list()
        nodes_before = self.engine.nodes.count()
        facts_before = {
            nid: (self.engine.nodes.get(nid).title, self.engine.nodes.get(nid).body)
            for nid in (first, second)
        }
        result = self.service.promote("记忆", self.scene, actor=self.actor)
        self.assertTrue(result["promoted"])
        self.assertFalse(result["idempotent"])
        self.assertEqual(result["reason"], "promoted")
        self.assertEqual(result["edge_type"], "none")
        self.assertEqual(result["edges_written"], 0)
        self.assertEqual(result["source_node_ids"], sorted([first, second]))
        self.assertEqual(result["ref_count"], 2)
        node_id = result["node_id"]
        self.assertTrue(result["target_node_ids"] == [node_id])

        node = self.engine.nodes.get(node_id)
        self.assertEqual(node.title, "记忆")
        self.assertEqual(node.body, "")
        self.assertIsNone(node.type)
        self.assertEqual(node.source_kind, "retrieval_event")
        self.assertEqual(node.scene_id, self.scene)
        source_uris = [
            item.get("uri") for item in node.source_refs if item.get("kind") == "uri"
        ]
        self.assertEqual(source_uris, [f"knowu://node/{rid}" for rid in sorted([first, second])])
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
        # No connecting edge is written (M-158 default: only node/threshold/evidence).
        self.assertEqual(len(self.engine.edges.list()), len(edges_before))
        self.assertEqual(self.engine.edges.list(edge_type="structural"), ())
        self.assertEqual(self.engine.edges.list(edge_type="supersede"), ())

        ops = self.engine.relation_ops.list(action="promote")
        self.assertEqual(len(ops), 1)
        op = ops[0]
        self.assertEqual(op.op_id, result["op_id"])
        self.assertEqual(op.action, "promote")
        self.assertEqual(op.actor_id, self.actor.id)
        self.assertEqual(op.target_node_ids, (node_id,))
        self.assertEqual(op.source_node_ids, tuple(sorted([first, second])))
        self.assertEqual(op.reviewer_kind, "rule")
        self.assertIn("concept.promote_min_refs=2", op.basis or "")
        self.assertIn("name=记忆", op.basis or "")
        self.assertIn("concept.promote_edge_type=none", op.basis or "")
        self.assertEqual(op.evidence[0], {"kind": "event", "event_id": f"concept_promote:{op.op_id}"})
        self.assertEqual(set(op.before_snapshot["nodes"].keys()), set([first, second]))
        self.assertIn(node_id, op.after_snapshot["nodes"])
        self.assertEqual(op.after_snapshot["edges"], [])
        self.assertEqual(op.metadata.get("edge_type"), "none")
        self.assertEqual(op.metadata.get("discovery"), "auto")

    def test_repeat_promote_is_idempotent_same_node_and_single_op(self) -> None:
        first, second = self._two_facts(self.scene, "抽象名", "幂等")
        result = self.service.promote("抽象名", self.scene, actor=self.actor)
        self.assertTrue(result["promoted"])
        nodes_after = self.engine.nodes.count()
        edges_after = len(self.engine.edges.list())
        again = self.service.promote("抽象名", self.scene, actor=self.actor)
        self.assertTrue(again["promoted"])
        self.assertTrue(again["idempotent"])
        self.assertEqual(again["reason"], "already_promoted")
        self.assertEqual(again["node_id"], result["node_id"])
        self.assertEqual(again["op_id"], result["op_id"])
        self.assertEqual(again["edges_written"], 0)
        self.assertEqual(again["source_node_ids"], sorted([first, second]))
        self.assertEqual(self.engine.nodes.count(), nodes_after)
        self.assertEqual(len(self.engine.edges.list()), edges_after)
        self.assertEqual(len(self.engine.relation_ops.list(action="promote")), 1)

        # New references after the first promote do not create a second op.
        third = self._save_fact(
            self.scene, "幂等事实丙", "后来又出现一条引用抽象名的新事实。"
        )
        third_result = self.service.promote("抽象名", self.scene, actor=self.actor)
        self.assertTrue(third_result["idempotent"])
        self.assertEqual(third_result["node_id"], result["node_id"])
        self.assertEqual(third_result["op_id"], result["op_id"])
        self.assertEqual(third_result["source_node_ids"], sorted([first, second]))
        self.assertNotIn(third, third_result["source_node_ids"])
        self.assertEqual(len(self.engine.relation_ops.list(action="promote")), 1)
        self.assertEqual(self.engine.nodes.count(), nodes_after + 1)

    def test_threshold_override_three_requires_three_references(self) -> None:
        self.fx.set_params({"concept.promote_min_refs": 3})
        first, second = self._two_facts(bind_scene(self.engine, "C:/work/t1828-concept-threshold"), "概念乙", "阈值")
        scene = self.engine.nodes.get(first).scene_id
        before_nodes = self.engine.nodes.count()
        before_ops = len(self.engine.relation_ops.list(action="promote"))
        below = self.service.promote("概念乙", scene, actor=self.actor)
        self.assertFalse(below["promoted"])
        self.assertEqual(below["reason"], "below_threshold")
        self.assertEqual(below["min_refs"], 3)
        self.assertEqual(below["ref_count"], 2)
        self.assertIsNone(below["node_id"])
        self.assertIsNone(below["op_id"])
        self.assertEqual(below["edges_written"], 0)
        self.assertEqual(self.engine.nodes.count(), before_nodes)
        self.assertEqual(len(self.engine.relation_ops.list(action="promote")), before_ops)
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
        self.assertEqual(promoted["source_node_ids"], sorted([first, second, third]))
        self.assertEqual(len(self.engine.relation_ops.list(action="promote")), before_ops + 1)
        self.assertEqual(len(self.engine.edges.list()), 0)

    def test_disable_switch_blocks_promotion(self) -> None:
        self.fx.set_params({"concept.promote_enabled": False})
        self._two_facts(self.scene, "概念丙", "开关")
        before_nodes = self.engine.nodes.count()
        before_ops = len(self.engine.relation_ops.list(action="promote"))
        disabled = self.service.promote("概念丙", self.scene, actor=self.actor)
        self.assertFalse(disabled["promoted"])
        self.assertEqual(disabled["reason"], "concept_promote_disabled")
        self.assertEqual(disabled["edges_written"], 0)
        self.assertEqual(self.engine.nodes.count(), before_nodes)
        self.assertEqual(len(self.engine.relation_ops.list(action="promote")), before_ops)
        # Hot re-enable.
        self.fx.set_params({"concept.promote_enabled": True})
        enabled = self.service.promote("概念丙", self.scene, actor=self.actor)
        self.assertTrue(enabled["promoted"])
        self.assertEqual(enabled["edges_written"], 0)

    def test_existing_ordinary_same_name_node_is_reused_and_source_appended(self) -> None:
        existing = self._save_fact(
            self.scene, "概念丁", "关于概念丁的已有正文内容，不会被覆盖或改写。"
        )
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
        self.assertIn(
            {"kind": "event", "event_id": f"concept_promote:{result['op_id']}"},
            list(node.source_refs),
        )
        self.assertEqual(self.engine.relation_ops.get(result["op_id"]).target_node_ids, (existing,))
        self.assertEqual(self.engine.term_keys.node_id_for(self.scene, "概念丁"), existing)
        self.assertEqual(len(self.engine.edges.list()), 0)

    def test_cross_scene_same_name_keeps_distinct_nodes_and_term_keys_scoped(self) -> None:
        scene2 = bind_scene(self.engine, "C:/work/t1828-concept-2")
        self._two_facts(self.scene, "概念戊", "场景一")
        self._two_facts(scene2, "概念戊", "场景二")
        first = self.service.promote("概念戊", self.scene, actor=self.actor)
        second = self.service.promote("概念戊", scene2, actor=self.actor)
        self.assertTrue(first["promoted"])
        self.assertTrue(second["promoted"])
        self.assertNotEqual(first["node_id"], second["node_id"])
        self.assertNotEqual(first["op_id"], second["op_id"])
        self.assertEqual(self.engine.nodes.get(first["node_id"]).scene_id, self.scene)
        self.assertEqual(self.engine.nodes.get(second["node_id"]).scene_id, scene2)
        self.assertEqual(
            self.engine.term_keys.node_id_for(self.scene, "概念戊"), first["node_id"]
        )
        self.assertEqual(
            self.engine.term_keys.node_id_for(scene2, "概念戊"), second["node_id"]
        )
        self.assertEqual(len(self.engine.relation_ops.list(action="promote")), 2)
        self.assertEqual(len(self.engine.edges.list()), 0)

    def test_explicit_references_are_supported_and_validated(self) -> None:
        scene2 = bind_scene(self.engine, "C:/work/t1828-concept-explicit")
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
        self.assertEqual(promoted["source_node_ids"], sorted([first, second]))
        op = self.engine.relation_ops.get(promoted["op_id"])
        self.assertEqual(op.metadata.get("discovery"), "explicit")
        # References from another scene are rejected.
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

    def test_empty_word_shells_do_not_count_as_references(self) -> None:
        terms = TermExtractionService(self.engine, self.fx.store, write_service=self.fx.service)
        shell = terms.get_or_create_term(
            "概念辛",
            scene_id=self.scene,
            source_refs=[EVENT],
            evidence=[EVENT],
            actor=self.actor,
        )
        self.assertIn("node_id", shell)
        first = self._save_fact(self.scene, "概念辛事实甲", "第一条引用概念辛的具体事实。")
        below = self.service.promote("概念辛", self.scene, actor=self.actor)
        self.assertFalse(below["promoted"])
        self.assertEqual(below["reason"], "below_threshold")
        self.assertEqual(below["source_node_ids"], [first])
        self.assertNotIn(shell["node_id"], below["source_node_ids"])
        second = self._save_fact(self.scene, "概念辛事实乙", "第二条引用概念辛的具体事实。")
        promoted = self.service.promote("概念辛", self.scene, actor=self.actor)
        self.assertTrue(promoted["promoted"])
        self.assertEqual(promoted["source_node_ids"], sorted([first, second]))
        self.assertEqual(promoted["node_id"], shell["node_id"])
        self.assertEqual(len(self.engine.edges.list()), 0)

    def test_promote_edge_type_must_stay_none(self) -> None:
        class _Source:
            def get(self, key: str):
                if key == "concept.promote_edge_type":
                    return "related"
                raise KeyError(key)

        service = ConceptPromotionService(self.engine, _Source())
        with self.assertRaises(PolicyError) as ctx:
            service.promote("概念壬", self.scene, actor=self.actor)
        self.assertEqual(ctx.exception.code, "E_PARAM_INVALID_VALUE")
        self.assertEqual(len(self.engine.edges.list()), 0)
        self.assertEqual(len(self.engine.relation_ops.list(action="promote")), 0)
        # Registry/ParameterStore rejects related/structural overrides too.
        with self.assertRaises(Exception) as param_ctx:
            self.fx.set_params({"concept.promote_edge_type": "related"})
        self.assertEqual(getattr(param_ctx.exception, "code", None), "PARAM_INVALID_VALUE")
        self.assertEqual(self.fx.store.get("concept.promote_edge_type"), "none")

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
