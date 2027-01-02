"""T-1828 word nodes: normalization, reuse, concurrency and T10 switches (5719/5766/5767)."""

from __future__ import annotations

import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from m2_memory_policy.terms import TermExtractionService, TermWritebackPort

from .write_test_support import BankFixture, base_request, bind_scene, make_actor


EVENT1 = {"kind": "event", "event_id": "q-term-1"}


class TermUpsertTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="knowu-t1828-terms-")
        self.addCleanup(self._tmp.cleanup)
        self.fx = BankFixture(Path(self._tmp.name))
        self.addCleanup(self.fx.close)
        self.engine = self.fx.engine
        self.actor = make_actor()
        self.scene = bind_scene(self.engine, "C:/work/t1828-terms")
        self.service = TermExtractionService(self.engine, self.fx.store)

    def _get(self, title: str, scene: str | None = None, event: dict | None = None) -> dict:
        event = event or EVENT1
        return self.service.get_or_create_term(
            title,
            scene_id=scene or self.scene,
            source_refs=[event],
            evidence=[event],
            actor=self.actor,
        )

    def test_default_writeback_creates_ordinary_term_node_and_reuses_without_three_choice(self) -> None:
        before = self.engine.nodes.count()
        first = self._get("API")
        self.assertEqual(first["decision"], "allowed")
        self.assertFalse(first["requires_choice"])
        node_id = first["node_id"]
        node = self.engine.nodes.get(node_id)
        self.assertEqual(node.title, "API")
        self.assertEqual(node.body, "")
        self.assertIsNone(node.type)
        self.assertEqual(node.source_kind, "retrieval_event")
        self.assertEqual(list(node.source_refs), [EVENT1])
        self.assertEqual(self.engine.nodes.count(), before + 1)
        self.assertEqual(self.engine.term_keys.node_id_for(self.scene, "api"), node_id)

        event2 = {"kind": "event", "event_id": "q-term-2"}
        again = self._get("api", event=event2)
        self.assertEqual(again["decision"], "allowed")
        self.assertFalse(again["requires_choice"])
        self.assertEqual(again["node_id"], node_id)
        self.assertFalse(again["created"])
        self.assertTrue(again["reused"])
        self.assertEqual(again["source_refs_added"], 1)
        self.assertEqual(self.engine.nodes.count(), before + 1)
        node = self.engine.nodes.get(node_id)
        self.assertEqual(node.title, "API")
        self.assertEqual(node.body, "")
        self.assertEqual(list(node.source_refs), [EVENT1, event2])
        self.assertEqual(self.engine.edges.list(edge_type="supersede"), ())
        self.assertEqual(self.engine.edges.list(edge_type="related"), ())

    def test_existing_ordinary_same_title_reused_without_overwriting_body(self) -> None:
        saved = self.fx.service.save(
            base_request(
                scene_id=self.scene,
                title="标题甲",
                body="这是一个可独立检索的结论内容。",
            ),
            actor=self.actor,
        )
        node_id = saved["node_id"]
        before = self.engine.nodes.count()
        result = self._get("标题甲")
        self.assertEqual(result["decision"], "allowed")
        self.assertFalse(result["requires_choice"])
        self.assertEqual(result["node_id"], node_id)
        self.assertFalse(result["created"])
        self.assertEqual(self.engine.nodes.count(), before)
        node = self.engine.nodes.get(node_id)
        self.assertEqual(node.title, "标题甲")
        self.assertEqual(node.body, "这是一个可独立检索的结论内容。")
        self.assertEqual(node.source_kind, "agent")
        # v5.1.2 KU-PRD-C-6030: substantive reuse only binds/rebinds term_keys;
        # revision/source_refs (knowledge fields) stay untouched.
        self.assertEqual(node.revision, 1)
        self.assertNotIn(EVENT1, list(node.source_refs))
        self.assertEqual(result["source_refs_added"], 0)
        self.assertEqual(self.engine.edges.list(edge_type="supersede"), ())
        self.assertEqual(self.engine.term_keys.node_id_for(self.scene, "标题甲"), node_id)

    def test_cross_scene_same_word_does_not_merge(self) -> None:
        scene2 = bind_scene(self.engine, "C:/work/t1828-terms-2")
        first = self._get("同名词")
        second = self._get("同名词", scene=scene2)
        self.assertNotEqual(first["node_id"], second["node_id"])
        self.assertEqual(self.engine.nodes.get(first["node_id"]).scene_id, self.scene)
        self.assertEqual(self.engine.nodes.get(second["node_id"]).scene_id, scene2)
        self.assertEqual(self.engine.term_keys.count(), 2)
        self.assertEqual(
            self.engine.term_keys.node_id_for(self.scene, "同名词"), first["node_id"]
        )
        self.assertEqual(
            self.engine.term_keys.node_id_for(scene2, "同名词"), second["node_id"]
        )

    def test_empty_shell_legal_with_source_and_rejected_without_source(self) -> None:
        before = self.engine.nodes.count()
        blocked = self.service.get_or_create_term("无源空壳", scene_id=self.scene)
        self.assertEqual(blocked["decision"], "blocked")
        self.assertEqual(blocked["stage_reached"], "quality_gate")
        self.assertEqual(blocked["error"]["details"]["reason_code"], "empty_shell_without_source")
        self.assertEqual(self.engine.nodes.count(), before)
        self.assertEqual(self.engine.term_keys.count(), 0)

        # Empty body with only a non-event source is also rejected.
        uri_blocked = self.service.get_or_create_term(
            "无源空壳",
            scene_id=self.scene,
            source_refs=[{"kind": "uri", "uri": "test://not-a-retrieval"}],
            evidence=[{"kind": "observation", "note": "not a retrieval event"}],
            actor=self.actor,
        )
        self.assertEqual(uri_blocked["decision"], "blocked")
        self.assertEqual(self.engine.nodes.count(), before)

        created = self._get("空壳词")
        self.assertEqual(created["decision"], "allowed")
        node = self.engine.nodes.get(created["node_id"])
        self.assertEqual(node.title, "空壳词")
        self.assertEqual(node.body, "")
        self.assertEqual(node.source_kind, "retrieval_event")
        self.assertIsNone(node.type)
        self.assertEqual(list(node.source_refs), [EVENT1])

    def test_max_terms_truncates_by_weight_and_override(self) -> None:
        hit = self.fx.service.save(
            base_request(scene_id=self.scene, title="命中节点", body="用于 T10 写回的结果正文内容。"),
            actor=self.actor,
        )["node_id"]
        port = TermWritebackPort(self.fx.service, self.actor)
        words = [f"term{i:02d}" for i in range(30)]
        receipt = port.request_writeback(
            {
                "query_id": "q-max-default",
                "scene_id": self.scene,
                "query": " ".join(words),
                "result_node_ids": [hit],
                "round_kind": "first",
            }
        )
        self.assertFalse(receipt["skipped"])
        self.assertEqual(receipt["max_terms_per_query"], 8)
        self.assertEqual(len(receipt["terms"]), 8)
        self.assertEqual([item["term"] for item in receipt["terms"]], words[:8])
        self.assertEqual(receipt["pairs"], 8)
        self.assertEqual(receipt["links_created"], 8)

        # Hot override: max_terms_per_query=3 applies to a fresh scene.
        self.fx.set_params({"term_extract.max_terms_per_query": 3})
        scene2 = bind_scene(self.engine, "C:/work/t1828-terms-max3")
        hit2 = self.fx.service.save(
            base_request(scene_id=scene2, title="命中节点二", body="第二个用于截断测试的结果正文内容。"),
            actor=self.actor,
        )["node_id"]
        receipt2 = port.request_writeback(
            {
                "query_id": "q-max-three",
                "scene_id": scene2,
                "query": " ".join(f"word{i:02d}" for i in range(10)),
                "result_node_ids": [hit2],
                "round_kind": "first",
            }
        )
        self.assertEqual(receipt2["max_terms_per_query"], 3)
        self.assertEqual([item["term"] for item in receipt2["terms"]], ["word00", "word01", "word02"])
        self.assertEqual(len(receipt2["terms"]), 3)

    def test_max_terms_takes_higher_weight_first(self) -> None:
        self.fx.set_params({"term_extract.max_terms_per_query": 2})
        scene2 = bind_scene(self.engine, "C:/work/t1828-terms-weight")
        hit = self.fx.service.save(
            base_request(scene_id=scene2, title="命中节点三", body="加权抽词测试的正文内容。"),
            actor=self.actor,
        )["node_id"]
        port = TermWritebackPort(self.fx.service, self.actor)
        receipt = port.request_writeback(
            {
                "query_id": "q-weight",
                "scene_id": scene2,
                "query": "alpha beta alpha gamma alpha delta",
                "result_node_ids": [hit],
                "round_kind": "first",
            }
        )
        self.assertEqual([item["term"] for item in receipt["terms"]], ["alpha", "beta"])
        self.assertEqual(receipt["terms"][0]["weight"], 3)
        self.assertEqual(receipt["terms"][1]["weight"], 1)

    def test_concurrent_ten_same_new_word_creates_one_node_and_returns_same_id(self) -> None:
        # Fresh scene so the only new node is the contested word.
        scene = bind_scene(self.engine, "C:/work/t1828-terms-concurrent")
        before_nodes = self.engine.nodes.count()
        before_keys = self.engine.term_keys.count()
        barrier = threading.Barrier(10)

        def call(index: int) -> dict:
            event = {"kind": "event", "event_id": f"q-concurrent-{index}"}
            barrier.wait(timeout=10)
            return self.service.get_or_create_term(
                "并发同词",
                scene_id=scene,
                source_refs=[event],
                evidence=[event],
                actor=self.actor,
            )

        with ThreadPoolExecutor(max_workers=10) as pool:
            results = list(pool.map(call, range(10)))
        ids = {item["node_id"] for item in results}
        self.assertEqual(len(ids), 1)
        self.assertEqual(sum(1 for item in results if item["created"]), 1)
        self.assertEqual(sum(1 for item in results if item["reused"]), 9)
        self.assertEqual(self.engine.nodes.count(), before_nodes + 1)
        self.assertEqual(self.engine.term_keys.count(), before_keys + 1)
        node = self.engine.nodes.get(next(iter(ids)))
        self.assertEqual(node.title, "并发同词")
        self.assertEqual(len(node.source_refs), 10)

    def test_normalization_config_changes_reuse_behavior(self) -> None:
        # Default: NFKC + ASCII case fold enabled; traditional map disabled.
        api = self._get("API")
        api_again = self._get("api")
        self.assertEqual(api["node_id"], api_again["node_id"])
        self.assertEqual(api["normalized_title"], "api")
        full = self._get("ＡＩ")
        half = self._get("AI")
        self.assertEqual(full["node_id"], half["node_id"])
        trad = self._get("記憶")
        simp = self._get("记忆")
        self.assertNotEqual(trad["node_id"], simp["node_id"])
        running = self._get("running")
        run = self._get("run")
        self.assertNotEqual(running["node_id"], run["node_id"])

        # Enable the built-in traditional->simplified table (hot).
        self.fx.set_params({"term_extract.normalize.traditional_simplified": True})
        scene_trad = bind_scene(self.engine, "C:/work/t1828-terms-trad")
        first = self._get("記憶", scene=scene_trad)
        second = self._get("记忆", scene=scene_trad)
        self.assertEqual(first["node_id"], second["node_id"])
        self.assertEqual(second["normalized_title"], "记忆")

        # Disable case fold and NFKC in a separate fixture: case/full-width
        # variants must no longer merge.
        root = Path(self._tmp.name) / "no-fold"
        fx_nf = BankFixture(
            root,
            {
                "dedupe.title_normalize.case_fold_latin": False,
                "dedupe.title_normalize.nfkc": False,
            },
        )
        self.addCleanup(fx_nf.close)
        actor = make_actor()
        scene_nf = bind_scene(fx_nf.engine, "C:/work/t1828-terms-nofold")
        svc_nf = TermExtractionService(fx_nf.engine, fx_nf.store)
        a = svc_nf.get_or_create_term(
            "API", scene_id=scene_nf, source_refs=[EVENT1], evidence=[EVENT1], actor=actor
        )
        b = svc_nf.get_or_create_term(
            "api", scene_id=scene_nf, source_refs=[EVENT1], evidence=[EVENT1], actor=actor
        )
        self.assertNotEqual(a["node_id"], b["node_id"])
        self.assertEqual(a["normalized_title"], "API")
        self.assertEqual(b["normalized_title"], "api")
        c = svc_nf.get_or_create_term(
            "ＡＩ", scene_id=scene_nf, source_refs=[EVENT1], evidence=[EVENT1], actor=actor
        )
        d = svc_nf.get_or_create_term(
            "AI", scene_id=scene_nf, source_refs=[EVENT1], evidence=[EVENT1], actor=actor
        )
        self.assertNotEqual(c["node_id"], d["node_id"])

    def test_sentence_text_never_becomes_a_node(self) -> None:
        hit = self.fx.service.save(
            base_request(scene_id=self.scene, title="句子测试结果", body="用于验证整句不落节点的结果正文内容。"),
            actor=self.actor,
        )["node_id"]
        port = TermWritebackPort(self.fx.service, self.actor)
        before = self.engine.nodes.count()
        receipt = port.request_writeback(
            {
                "query_id": "q-sentence",
                "scene_id": self.scene,
                "query": "这是一个完整的查询句子",
                "result_node_ids": [hit],
                "round_kind": "first",
            }
        )
        self.assertTrue(receipt["skipped"])
        self.assertEqual(receipt["reason"], "no_terms")
        self.assertEqual(receipt["terms"], [])
        self.assertEqual(self.engine.nodes.count(), before)
        # A sentence plus a real word extracts only the real word.
        mixed = self.service.extract_terms("请帮我查找关于记忆架构的笔记 记忆")
        self.assertEqual([item["term"] for item in mixed], ["记忆"])
        self.assertFalse(any(n.title == "这是一个完整的查询句子" for n in self.engine.nodes.list()))


if __name__ == "__main__":
    unittest.main()
