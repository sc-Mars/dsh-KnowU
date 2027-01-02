"""v5.1.2 E2b (T-1863) term_shell unified predicate + first same-title
substantive save with atomic shell retirement / term_keys rebinding
(KU-PRD-C-6030)."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

import m1_memory_core.storage.engine as engine_module
from m1_memory_core.retrieval import RetrievalService
from m1_memory_core.storage import NodeCreate, StorageError
from m1_memory_core.storage.operations import NodeCreateOp, SupersedeCreateOp, TermUpsertOp
from m2_memory_policy.duplicates import DuplicateReviewService
from m2_memory_policy.retrieval import load_retrieval_settings
from m2_memory_policy.terms import TermExtractionService, TermWritebackPort
from m2_memory_policy.terms.shell import is_substantive_node, is_term_shell
from m4_channels_hosts.engine.governance_tools import GovernanceTools
from m4_channels_hosts.engine.memory_tools import MemoryTools

from .write_test_support import EVT, BankFixture, base_request, bind_scene, make_actor

_BASE_OVERRIDES = {"model.embedding.dim": 2, "search.semantic.enabled": False}


class _HandlerFault:
    """Temporarily replace one engine operation handler to inject failures."""

    def __init__(self, op_type, wrapper):
        self._op_type = op_type
        self._wrapper = wrapper
        self._original = None

    def __enter__(self):
        self._original = engine_module._HANDLERS[self._op_type]
        engine_module._HANDLERS[self._op_type] = self._wrapper(self._original)
        return self

    def __exit__(self, *exc_info):
        engine_module._HANDLERS[self._op_type] = self._original
        return False


class TermShellSaveTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="knowu-e2b-termshell-")
        self.addCleanup(self._tmp.cleanup)
        self.fx = BankFixture(Path(self._tmp.name), dict(_BASE_OVERRIDES))
        self.addCleanup(self.fx.close)
        self.engine = self.fx.engine
        self.service = self.fx.service
        self.actor = make_actor()
        self.scene = bind_scene(self.engine, "C:/work/e2b-termshell")
        self.terms = TermExtractionService(self.engine, self.fx.store)
        self.tools = MemoryTools(
            self.engine, self.service, self.actor, self.fx.root, self.fx.store
        )
        self.review = DuplicateReviewService(
            self.engine,
            self.fx.store,
            relation_ops=self.fx.relation_ops,
            data_root=self.fx.root,
            output_dir=self.fx.root / "batches",
        )
        self.governance = GovernanceTools(
            self.engine,
            self.fx.store,
            self.actor,
            duplicate_review=self.review,
            relation_ops=self.fx.relation_ops,
            data_root=self.fx.root,
        )
        self.retrieval = RetrievalService(
            self.engine,
            load_retrieval_settings(self.fx.store),
            terms_port=TermWritebackPort(self.service, self.actor),
        )

    # ------------------------------------------------------------------ helpers
    def _save(self, title: str, body: str, **overrides):
        return self.service.save(
            base_request(scene_id=self.scene, title=title, body=body, **overrides),
            actor=self.actor,
        )

    def _make_shell(self, title: str, event_id: str = "q-shell-event") -> str:
        event = {"kind": "event", "event_id": event_id}
        receipt = self.terms.get_or_create_term(
            title,
            scene_id=self.scene,
            source_refs=[event],
            evidence=[event],
            actor=self.actor,
        )
        self.assertEqual(receipt["decision"], "allowed", receipt)
        node = self.engine.nodes.get(receipt["node_id"])
        self.assertTrue(is_term_shell(node))
        return receipt["node_id"]

    def _insert_shell(self, title: str) -> str:
        ctx = self.engine.issue_context(
            operation_id=self.engine.id_factory.new("op"), actor=self.actor
        )
        return self.engine.nodes.insert(
            NodeCreate(
                title=title,
                body="",
                source_kind="retrieval_event",
                source_refs=[EVT],
                evidence=[EVT],
                scene_id=self.scene,
                type=None,
            ),
            ctx,
        ).id

    def _active_supersede_edges(self):
        return list(self.engine.edges.list(edge_type="supersede", status="active"))

    def _term_key_for(self, title: str) -> str | None:
        return self.engine.term_keys.node_id_for(
            self.scene, self.terms.normalize_title(title)
        )

    def _counts(self) -> tuple[int, int, int]:
        return (
            self.engine.nodes.count(),
            len(self.engine.edges.list()),
            self.engine.term_keys.count(),
        )

    def _assert_no_state_change(self, before, shell_ids, title: str) -> None:
        self.assertEqual(self._counts(), before)
        self.assertEqual(self._active_supersede_edges(), [])
        for shell_id in shell_ids:
            node = self.engine.nodes.get(shell_id)
            self.assertIsNotNone(node)
            self.assertEqual(node.status, "active")
            self.assertTrue(is_term_shell(node))
        self.assertEqual(self._term_key_for(title), shell_ids[0])

    # ------------------------------------------------------------------ tests
    def test_predicate_unified_definition(self) -> None:
        base = {
            "id": "node:x",
            "status": "active",
            "source_kind": "retrieval_event",
            "body": "",
            "title": "壳",
            "scene_id": "s1",
        }
        self.assertTrue(is_term_shell(base))
        self.assertTrue(is_term_shell({**base, "body": "  \n\t "}))
        self.assertFalse(is_term_shell({**base, "body": "实质正文"}))
        self.assertFalse(is_term_shell({**base, "source_kind": "agent"}))
        self.assertFalse(is_term_shell({**base, "status": "superseded"}))
        self.assertFalse(is_term_shell({**base, "status": "archived"}))
        self.assertFalse(is_term_shell({**base, "id": "anchor:v1:scene:abc"}))
        self.assertFalse(is_term_shell(None))
        self.assertTrue(is_substantive_node({**base, "source_kind": "agent"}))
        self.assertTrue(is_substantive_node({**base, "body": "有正文"}))
        self.assertFalse(is_substantive_node({**base}))
        self.assertFalse(is_substantive_node(None))

        shell_id = self._make_shell("谓词词壳")
        self.assertTrue(is_term_shell(self.engine.nodes.get(shell_id)))

    def test_m1_storage_mirror_matches_canonical_predicate(self) -> None:
        """The m1 storage layer cannot import m2 (foundation redline), so its
        local mirror must stay definition-identical to shell.is_term_shell."""

        from types import SimpleNamespace

        from m1_memory_core.storage.write_terms import _is_retrieval_shell

        cases = [
            ("active", "retrieval_event", "", "node:1"),
            ("active", "retrieval_event", "  \n\t", "node:2"),
            ("active", "retrieval_event", "正文", "node:3"),
            ("active", "agent", "", "node:4"),
            ("superseded", "retrieval_event", "", "node:5"),
            ("archived", "retrieval_event", "", "node:6"),
            ("active", "retrieval_event", "", "anchor:v1:scene:x"),
            ("active", "USER", "", "node:7"),
            ("active", " retrieval_event ", " ", "node:8"),
        ]
        for status, source_kind, body, node_id in cases:
            node = SimpleNamespace(
                id=node_id, status=status, source_kind=source_kind, body=body
            )
            with self.subTest(
                status=status, source_kind=source_kind, body=body, node_id=node_id
            ):
                self.assertEqual(_is_retrieval_shell(node), is_term_shell(node))

        shell_id = self._make_shell("镜像一致性词")
        self.assertTrue(_is_retrieval_shell(self.engine.nodes.get(shell_id)))
        card_id = self._save("镜像一致卡", "镜像一致卡的实质正文内容。")["node_id"]
        self.assertFalse(_is_retrieval_shell(self.engine.nodes.get(card_id)))

    def test_first_same_title_substantive_save_succeeds_with_single_shell(self) -> None:
        title = "V512KW01"
        body = "V512KW01 是一条实质性结论正文内容。"
        shell_id = self._make_shell(title)

        before = self.governance.memory_duplicate_check(
            {"title": title, "content": body, "scene_id": self.scene}
        )
        self.assertEqual(before["same_title_count"], 0)
        self.assertEqual(before["candidates"], [])
        self.assertFalse(before["requires_choice"])
        self.assertEqual(before["match"], "none")

        receipt = self._save(title, body)
        self.assertEqual(receipt["decision"], "allowed")
        self.assertTrue(receipt["ok"])
        new_id = receipt["node_id"]
        self.assertTrue(new_id)
        self.assertFalse(receipt["requires_choice"])
        self.assertEqual(receipt["same_title_count"], 0)
        self.assertEqual(receipt["allowed_actions"], [])
        self.assertIsNone(receipt["chosen_action"])

        new_node = self.engine.nodes.get(new_id)
        self.assertEqual(new_node.body, body)
        self.assertEqual(new_node.status, "active")

        # Shell is kept (not deleted), still raw-active, derived superseded by
        # exactly one edge pointing to the landing substantive card.
        shell_node = self.engine.nodes.get(shell_id)
        self.assertIsNotNone(shell_node)
        self.assertEqual(shell_node.status, "active")
        edges = [e for e in self._active_supersede_edges() if e.src_id == shell_id]
        self.assertEqual([(e.src_id, e.dst_id) for e in edges], [(shell_id, new_id)])
        self.assertEqual(
            [
                n.id
                for n in self.engine.nodes.list(
                    effective_status="active", scene_id=self.scene, exclude_anchors=True
                )
            ],
            [new_id],
        )
        self.assertEqual(
            [
                n.id
                for n in self.engine.nodes.list(
                    effective_status="superseded", scene_id=self.scene
                )
            ],
            [shell_id],
        )
        self.assertEqual(self._term_key_for(title), new_id)
        self.assertTrue(receipt["term_shell_retirement"]["term_keys_rebound"])
        self.assertEqual(
            receipt["term_shell_retirement"]["shell_ids"], [shell_id]
        )

        # duplicate check after save: only the substantive card is a candidate.
        after = self.governance.memory_duplicate_check(
            {
                "title": title,
                "content": "另一条完全无关的普通句子内容，与前面的断言毫无相似之处。",
                "scene_id": self.scene,
            }
        )
        self.assertTrue(after["requires_choice"])
        self.assertEqual(after["same_title_count"], 1)
        self.assertEqual([c["card_id"] for c in after["candidates"]], [new_id])
        self.assertEqual(after["candidates"][0]["reason"], "same_title_body_differs")

        # Retrieval returns the new substantive card with its body; the retired
        # shell no longer matches.
        result = self.retrieval.query(self.scene, title)
        match_ids = [m["node_id"] for m in result["matches"]]
        self.assertIn(new_id, match_ids)
        self.assertNotIn(shell_id, match_ids)
        match = next(m for m in result["matches"] if m["node_id"] == new_id)
        self.assertTrue(match["has_body"])
        self.assertEqual(match["simple_tier"]["source_field"], "body")
        self.assertIn(body, match["simple_tier"]["preview"])

    def test_multiple_shells_all_retired_and_substantive_cards_still_three_way(self) -> None:
        title = "多壳同题词"
        shell_a = self._make_shell(title, "q-multi-a")
        shell_b = self._insert_shell(title)
        self.assertNotEqual(shell_a, shell_b)

        receipt = self._save(title, "多壳同题词 的首次实质结论正文。")
        self.assertEqual(receipt["decision"], "allowed")
        self.assertFalse(receipt["requires_choice"])
        new_id = receipt["node_id"]
        self.assertEqual(
            set(receipt["term_shell_retirement"]["shell_ids"]), {shell_a, shell_b}
        )
        pairs = {(e.src_id, e.dst_id) for e in self._active_supersede_edges()}
        self.assertEqual(pairs, {(shell_a, new_id), (shell_b, new_id)})
        self.assertEqual(self._term_key_for(title), new_id)

        # Retrying the retirement primitives is idempotent: no extra edges/rebind.
        nodes_before = self.engine.nodes.count()
        edges_before = len(self.engine.edges.list())
        for old_id in (shell_a, shell_b):
            ctx = self.engine.issue_context(
                operation_id=self.engine.id_factory.new("op"), actor=self.actor
            )
            self.engine.submit(
                SupersedeCreateOp(old_id, new_id, [EVT], self.actor.id), ctx
            )
        ctx = self.engine.issue_context(
            operation_id=self.engine.id_factory.new("op"), actor=self.actor
        )
        self.engine.submit(
            TermUpsertOp(
                scene_id=self.scene,
                normalized_title=self.terms.normalize_title(title),
                node=NodeCreate(
                    title=title,
                    body="",
                    source_kind="retrieval_event",
                    source_refs=[EVT],
                    evidence=[EVT],
                    scene_id=self.scene,
                    type=None,
                ),
                preferred_node_id=new_id,
            ),
            ctx,
        )
        self.assertEqual(self.engine.nodes.count(), nodes_before)
        self.assertEqual(len(self.engine.edges.list()), edges_before)
        self.assertEqual(self._term_key_for(title), new_id)

        # Substantive cards still require the explicit three-way choice; the
        # candidate list contains no shell.
        blocked = self._save(title, "多壳同题词 的第二条不同实质断言正文。")
        self.assertEqual(blocked["decision"], "blocked")
        self.assertTrue(blocked["requires_choice"])
        self.assertEqual(
            blocked["error"]["details"]["reason_code"], "same_title_decision_required"
        )
        self.assertEqual(blocked["same_title_count"], 1)
        self.assertEqual(
            [c["card_id"] for c in blocked["duplicate_candidates"]], [new_id]
        )
        self.assertEqual(
            blocked["error"]["details"]["duplicate_summary"]["same_title_count"], 1
        )
        self.assertNotIn(shell_a, [c["card_id"] for c in blocked["duplicate_candidates"]])
        self.assertNotIn(shell_b, [c["card_id"] for c in blocked["duplicate_candidates"]])

        # Explicit supersede of the substantive card is unchanged and rebinds
        # term_keys to the newest landing card; shells are never auto-retired
        # toward a different card.
        explicit = self._save(
            title,
            "多壳同题词 的第三条不同实质断言正文。",
            duplicate_decision={
                "action": "supersede",
                "candidate_card_id": new_id,
                "evidence": [EVT],
            },
        )
        self.assertEqual(explicit["decision"], "allowed")
        self.assertEqual(explicit["chosen_action"], "supersede")
        newer = explicit["node_id"]
        self.assertNotEqual(newer, new_id)
        pairs = {(e.src_id, e.dst_id) for e in self._active_supersede_edges()}
        self.assertIn((new_id, newer), pairs)
        self.assertNotIn((shell_a, newer), pairs)
        self.assertNotIn((shell_b, newer), pairs)
        self.assertEqual(self._term_key_for(title), newer)

    def test_failure_after_card_insert_rolls_back_all(self) -> None:
        title = "回滚词甲"
        shell_ids = [self._make_shell(title, "q-rb-a"), self._insert_shell(title)]
        before = self._counts()

        def wrapper(original):
            def failing(env, op):
                original(env, op)  # card row inserted inside the open transaction
                raise StorageError("E_TEST_INJECTED", "fail after node create")

            return failing

        with _HandlerFault(NodeCreateOp, wrapper):
            with self.assertRaises(StorageError):
                self._save(title, "回滚词甲 的实质正文用于注入失败回滚。")
        self._assert_no_state_change(before, shell_ids, title)

    def test_failure_after_partial_supersede_edges_rolls_back_all(self) -> None:
        title = "回滚词乙"
        shell_ids = [
            self._make_shell(title, "q-rb-b1"),
            self._insert_shell(title),
            self._insert_shell(title),
        ]
        before = self._counts()
        state = {"calls": 0}

        def wrapper(original):
            def failing(env, op):
                state["calls"] += 1
                value = original(env, op)
                if state["calls"] == 2:
                    raise StorageError("E_TEST_INJECTED", "fail after partial supersede edges")
                return value

            return failing

        with _HandlerFault(SupersedeCreateOp, wrapper):
            with self.assertRaises(StorageError):
                self._save(title, "回滚词乙 的实质正文用于注入失败回滚。")
        self._assert_no_state_change(before, shell_ids, title)
        self.assertGreaterEqual(state["calls"], 2)

    def test_failure_in_term_keys_rebind_rolls_back_all(self) -> None:
        title = "回滚词丙"
        shell_ids = [self._make_shell(title, "q-rb-c")]
        before = self._counts()

        def wrapper(original):
            def failing(env, op):
                original(env, op)  # term_keys update applied, then the tx fails
                raise StorageError("E_TEST_INJECTED", "fail after term_keys rebind")

            return failing

        with _HandlerFault(TermUpsertOp, wrapper):
            with self.assertRaises(StorageError):
                self._save(title, "回滚词丙 的实质正文用于注入失败回滚。")
        self._assert_no_state_change(before, shell_ids, title)

    def test_t10_reuse_of_substantive_card_is_bind_only_and_p_edge_still_written(self) -> None:
        title = "架构约定乙"
        body = "架构约定乙：知识卡正文保持不被抽词回写改写。"
        card_id = self._save(title, body)["node_id"]
        other = self._save(
            "架构约定乙补充卡",
            "这条补充正文也包含 架构约定乙 以便一起被检索命中。",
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

        result = self.retrieval.query(self.scene, title)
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
        self.assertEqual(self._term_key_for(title), card_id)

        # P edge to another result still writes when the reused substantive
        # card is the term node and is not itself in the result set (existing
        # "no result-result interlink" rule is unchanged).
        port = TermWritebackPort(self.service, self.actor)
        p_receipt = port.request_writeback(
            {
                "query_id": "q-t10-p-1",
                "scene_id": self.scene,
                "query": title,
                "result_node_ids": [other],
                "round_kind": "first",
            }
        )
        self.assertFalse(p_receipt["skipped"])
        self.assertEqual(p_receipt["terms"][0]["node_id"], card_id)
        self.assertTrue(p_receipt["terms"][0]["reused"])
        self.assertGreaterEqual(p_receipt["pairs"], 1)
        self.assertGreaterEqual(p_receipt["links_created"], 1)
        edge = self.engine.edges.get_related_between(card_id, other)
        self.assertIsNotNone(edge)
        self.assertEqual(edge.type, "related")
        snapshot = self.engine.edges.get_snapshot(edge.id, self.engine.edge_params)
        self.assertAlmostEqual(snapshot.p, 0.05, places=9)

        # Direct T10 entry receipt: substantive reuse adds zero source_refs and
        # leaves every knowledge field (including revision/updated_at) alone.
        event = {"kind": "event", "event_id": "q-t10-direct-reuse"}
        receipt = self.terms.get_or_create_term(
            title,
            scene_id=self.scene,
            source_refs=[event],
            evidence=[event],
            actor=self.actor,
        )
        self.assertEqual(receipt["decision"], "allowed")
        self.assertEqual(receipt["node_id"], card_id)
        self.assertTrue(receipt["reused"])
        self.assertFalse(receipt["created"])
        self.assertEqual(receipt["source_refs_added"], 0)
        self.assertEqual(receipt["term"]["via"], "preferred")
        after2 = self.engine.nodes.get(card_id)
        self.assertEqual(
            (
                after2.revision,
                after2.updated_at,
                list(after2.source_refs),
                after2.body,
                after2.title,
                after2.type,
                after2.source_kind,
                after2.reference_text,
                list(after2.reference_pointers),
                after2.status,
            ),
            before_snapshot,
        )
        self.assertEqual(self._term_key_for(title), card_id)

    def test_mcp_list_status_and_scenes_hide_shells_with_stable_counts(self) -> None:
        title = "隐藏壳词"
        shell_id = self._make_shell(title, "q-hide")
        self.assertEqual(
            self.tools.memory_status({"scene_id": self.scene})["card_count"], 0
        )
        self.assertEqual(self.tools.list_memory({"scene_id": self.scene})["total"], 0)
        project = next(
            p
            for p in self.tools.list_scenes({})["projects"]
            if p["scene_id"] == self.scene
        )
        self.assertEqual(project["card_count"], 0)

        new_id = self._save(title, "隐藏壳词 的实质卡片正文内容。")["node_id"]
        status = self.tools.memory_status({"scene_id": self.scene})
        self.assertEqual(status["card_count"], 1)
        self.assertEqual(status["superseded_count"], 0)
        listed = self.tools.list_memory({"scene_id": self.scene})
        self.assertEqual(listed["total"], 1)
        self.assertEqual([item["card_id"] for item in listed["items"]], [new_id])
        project = next(
            p
            for p in self.tools.list_scenes({})["projects"]
            if p["scene_id"] == self.scene
        )
        self.assertEqual(project["card_count"], 1)

        # By-id read of the retired shell is unchanged (not deleted, still there).
        shell = self.engine.nodes.get(shell_id)
        self.assertIsNotNone(shell)
        self.assertEqual(shell.title, title)

    def test_keep_and_merge_behavior_still_available_for_substantive_cards(self) -> None:
        # keep: new distinguishable title; original title's shells stay untouched
        title = "并存同题词"
        shell_id = self._make_shell(title, "q-keep-shell")
        first = self._save(title, "并存同题词 的第一条实质断言正文。")
        old_id = first["node_id"]
        kept = self._save(
            title,
            "并存同题词 的第二条实质断言正文。",
            duplicate_decision={
                "action": "keep",
                "candidate_card_id": old_id,
                "reason": "两者并存",
            },
        )
        self.assertEqual(kept["decision"], "allowed")
        self.assertEqual(kept["chosen_action"], "keep")
        self.assertNotEqual(kept["keep_title"], title)
        self.assertNotEqual(kept["node_id"], old_id)
        self.assertEqual(self.engine.nodes.get(kept["node_id"]).title, kept["keep_title"])
        # original-title shells stay retired to the first card; no new edges for keep
        pairs = {(e.src_id, e.dst_id) for e in self._active_supersede_edges()}
        self.assertEqual(pairs, {(shell_id, old_id)})
        # merge preview path still reachable for substantive duplicates
        preview = self._save(
            title,
            "并存同题词 的第三条合并断言正文。",
            duplicate_decision={
                "action": "merge",
                "candidate_card_id": old_id,
                "reason": "合并预演",
            },
        )
        self.assertEqual(preview["decision"], "allowed")
        self.assertEqual(preview["chosen_action"], "merge")
        self.assertEqual(preview.get("status"), "preview")

    def test_confirmed_merge_retires_coexisting_shell_to_result_card(self) -> None:
        from m1_memory_core.storage import NodeCreate as _NodeCreate

        title = "并壳合并题"
        first_id = self._save(title, "并壳合并题 的第一条实质旧断言正文。")["node_id"]
        ctx = self.engine.issue_context(
            operation_id=self.engine.id_factory.new("op"), actor=self.actor
        )
        second_id = self.engine.nodes.insert(
            _NodeCreate(
                title=title,
                body="并壳合并题 的第二条实质旧断言正文。",
                source_kind="agent",
                source_refs=[EVT],
                evidence=[EVT],
                scene_id=self.scene,
                type=None,
            ),
            ctx,
        ).id
        # active term_shell coexisting with substantive cards, bound via term_keys
        shell_id = self._insert_shell(title)
        ctx = self.engine.issue_context(
            operation_id=self.engine.id_factory.new("op"), actor=self.actor
        )
        self.engine.submit(
            TermUpsertOp(
                scene_id=self.scene,
                normalized_title=self.terms.normalize_title(title),
                node=_NodeCreate(
                    title=title,
                    body="",
                    source_kind="retrieval_event",
                    source_refs=[EVT],
                    evidence=[EVT],
                    scene_id=self.scene,
                    type=None,
                ),
                preferred_node_id=shell_id,
            ),
            ctx,
        )
        self.assertEqual(self._term_key_for(title), shell_id)

        preview = self._save(
            title,
            "并壳合并题 的合并新结论正文内容。",
            duplicate_decision={
                "action": "merge",
                "candidate_card_id": first_id,
                "reason": "合并两张实质旧卡",
            },
        )
        self.assertEqual(preview["status"], "preview")
        self.assertEqual(preview["chosen_action"], "merge")
        self.assertNotIn("term_shell_retirement", preview)
        # preview is read-only: no shell retirement / term_keys change
        self.assertFalse(
            any(e.src_id == shell_id for e in self._active_supersede_edges())
        )
        self.assertEqual(self._term_key_for(title), shell_id)

        applied = self._save(
            title,
            "并壳合并题 的合并新结论正文内容。",
            duplicate_decision={
                "action": "merge",
                "candidate_card_id": first_id,
                "reason": "合并两张实质旧卡",
                "confirm": True,
                "confirm_token": preview["confirm_token"],
                "confirmed_by": "user:alice",
            },
        )
        self.assertEqual(applied["status"], "applied")
        result_id = applied["result_node_id"]
        retired = applied["term_shell_retirement"]
        self.assertEqual(retired["shell_ids"], [shell_id])
        pairs = {(e.src_id, e.dst_id) for e in self._active_supersede_edges()}
        self.assertIn((shell_id, result_id), pairs)
        self.assertEqual(self._term_key_for(title), result_id)
        self.assertEqual(
            self.engine.nodes.get(result_id).body,
            "并壳合并题 的合并新结论正文内容。",
        )
        # substantive sources are archived by the explicit merge flow itself
        self.assertEqual(self.engine.nodes.get(first_id).status, "archived")
        self.assertEqual(self.engine.nodes.get(second_id).status, "archived")


if __name__ == "__main__":
    unittest.main()
