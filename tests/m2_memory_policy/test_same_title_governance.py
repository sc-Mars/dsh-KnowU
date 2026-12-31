"""v5.1 same-title three-way closure (KU-PRD-C-5745/5746/5747) + exact duplicate channels."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from m1_memory_core.storage import Actor
from m2_memory_policy.duplicates import DuplicateReviewService
from m2_memory_policy.write import PolicyError
from m4_channels_hosts.engine.governance_tools import GovernanceTools
from m4_channels_hosts.engine.memory_tools import MemoryTools

from .write_test_support import EVT, PTR, BankFixture, base_request, bind_scene, make_actor


class SameTitleGovernanceTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="knowu-same-title-")
        self.addCleanup(self._tmp.cleanup)
        self.fx = BankFixture(Path(self._tmp.name))
        self.addCleanup(self.fx.close)
        self.engine = self.fx.engine
        self.service = self.fx.service
        self.relation_ops = self.fx.relation_ops
        self.actor = make_actor()
        self.scene_id = bind_scene(self.engine)
        self.review = DuplicateReviewService(
            self.engine,
            self.fx.store,
            relation_ops=self.relation_ops,
            data_root=self.fx.root,
            output_dir=self.fx.root / "batches",
        )
        self.tools = GovernanceTools(
            self.engine,
            self.fx.store,
            self.actor,
            duplicate_review=self.review,
            relation_ops=self.relation_ops,
            data_root=self.fx.root,
        )

    def request(self, **overrides):
        data = {"scene_id": self.scene_id}
        data.update(overrides)
        return base_request(**data)

    def save(self, title, body, **overrides):
        return self.service.save(
            self.request(title=title, body=body, **overrides), actor=self.actor
        )

    def test_exact_duplicate_all_channels_and_three_way_never_auto(self):
        first = self.save("精确主题", "第一种精确去重断言正文内容。")
        self.assertEqual(first["decision"], "allowed")
        node_id = first["node_id"]
        nodes_before = self.engine.nodes.count()
        edges_before = len(self.engine.edges.list())

        # 1) service.save exact duplicate (agent / user_direct / external_import sources)
        for source_kind in ("agent", "user", "external_import"):
            with self.subTest(source_kind=source_kind):
                blocked = self.save(
                    "精确主题",
                    "第一种精确去重断言正文内容。",
                    source_kind=source_kind,
                )
                self.assertEqual(blocked["decision"], "blocked")
                self.assertEqual(blocked["error"]["details"]["reason_code"], "exact_duplicate")
                self.assertEqual(blocked["error"]["details"]["existing_node_id"], node_id)
                self.assertFalse(blocked["requires_choice"])
                self.assertEqual(self.engine.nodes.count(), nodes_before)
                self.assertEqual(len(self.engine.edges.list()), edges_before)

        # 2) save_memory tool handler: exact duplicate still raises blocked gate error
        memory_tools = MemoryTools(
            self.engine, self.service, self.actor, self.fx.root, self.fx.store
        )
        with self.assertRaises(PolicyError) as ctx:
            memory_tools.save_memory(
                {
                    "scene_id": self.scene_id,
                    "title": "精确主题",
                    "content": "第一种精确去重断言正文内容。",
                    "source": "user_direct",
                    "source_refs": [PTR],
                    "evidence": [{"kind": "citation", "source_ref": PTR}],
                }
            )
        self.assertEqual(ctx.exception.code, "E_CARD_GATE_BLOCKED")
        self.assertEqual(ctx.exception.details["reason_code"], "exact_duplicate")
        self.assertEqual(self.engine.nodes.count(), nodes_before)
        self.assertEqual(len(self.engine.edges.list()), edges_before)

        # legacy/imported exact duplicate already stored (bypassing the writer gate)
        from m1_memory_core.storage import NodeCreate

        dup_ctx = self.engine.issue_context(
            operation_id=self.engine.id_factory.new("op"), actor=self.actor
        )
        legacy_dup_id = self.engine.nodes.insert(
            NodeCreate(
                title="精确主题",
                body="第一种精确去重断言正文内容。",
                source_kind="external_import",
                source_refs=[PTR],
                evidence=[{"kind": "citation", "source_ref": PTR}],
                scene_id=self.scene_id,
            ),
            dup_ctx,
        ).id
        nodes_before = self.engine.nodes.count()
        edges_before = len(self.engine.edges.list())

        # 3) read-only duplicate check reports exact matches, recommends update_existing
        report = self.tools.memory_duplicate_check(
            {
                "title": "精确主题",
                "content": "第一种精确去重断言正文内容。",
                "scene_id": self.scene_id,
            }
        )
        self.assertTrue(report["read_only"])
        self.assertEqual(report["match"], "exact")
        self.assertEqual(report["recommended_action"], "update_existing")
        self.assertFalse(report["requires_choice"])
        self.assertEqual(
            sorted(candidate["card_id"] for candidate in report["candidates"]),
            sorted([node_id, legacy_dup_id]),
        )
        self.assertTrue(all(candidate["reason"] == "exact_duplicate" for candidate in report["candidates"]))
        self.assertEqual(self.engine.nodes.count(), nodes_before)

        # 4) maintenance scan / draft never writes or auto-merges exact duplicates
        scan = self.tools.maintenance_preview({"op": "duplicates", "params": {}})
        self.assertTrue(scan["read_only"])
        self.assertEqual(scan["group_count"], 1)
        self.assertEqual(sorted(scan["groups"][0]["node_ids"]), sorted([node_id, legacy_dup_id]))
        self.assertEqual(scan["groups"][0]["suggested_action"], "merge")
        self.assertEqual(scan["groups"][0]["reviewer_kind"], "rule")
        draft_only = self.tools.maintenance_preview({"op": "duplicate_review", "params": {}})
        self.assertEqual(draft_only["status"], "draft")
        self.assertIsNone(draft_only["confirm_token"])
        self.assertTrue(draft_only["requires_judgment"])
        self.assertEqual(self.engine.nodes.count(), nodes_before)
        self.assertEqual(len(self.engine.edges.list()), edges_before)
        self.assertEqual(self.engine.relation_ops.list(), ())
        # exact duplicate still cannot be auto-merged without explicit judgment/token
        with self.assertRaises(Exception):
            self.tools.maintenance_apply(
                {
                    "op": "duplicate_review",
                    "params": {},
                    "confirm": True,
                    "confirm_token": "preview:missing.token",
                    "confirmed_by": "user:alice",
                }
            )

        # 5) retrieval term path reuses same scene same word, never three-way choice
        term = self.service.retrieval_word_upsert(
            {
                "title": "词条复用",
                "scene_id": self.scene_id,
                "source_kind": "retrieval_event",
                "source_refs": [EVT],
                "evidence": [EVT],
            },
            actor=self.actor,
        )
        self.assertEqual(term["decision"], "allowed")
        self.assertFalse(term["requires_choice"])
        term_id = term["node_id"]
        after_term = self.engine.nodes.count()
        reuse = self.service.retrieval_word_upsert(
            {
                "title": "词条复用",
                "scene_id": self.scene_id,
                "source_kind": "retrieval_event",
                "source_refs": [EVT],
                "evidence": [EVT],
            },
            actor=self.actor,
        )
        self.assertEqual(reuse["decision"], "allowed")
        self.assertEqual(reuse["node_id"], term_id)
        self.assertTrue(reuse["reused"])
        self.assertFalse(reuse["created"])
        self.assertFalse(reuse["requires_choice"])
        self.assertEqual(self.engine.nodes.count(), after_term)

        # 6) feedback path still records and never auto-supersedes
        feedback = self.service.apply_feedback(
            {"query_id": "q-1", "used": [node_id, term_id], "effect": "helped", "idempotency_key": "k-1"},
            actor=self.actor,
        )
        self.assertTrue(feedback.get("ok", True))
        self.assertEqual(self.engine.edges.list(edge_type="supersede", status="active"), ())

    def test_keep_supersede_merge_through_save_memory_tool_handler(self):
        memory_tools = MemoryTools(
            self.engine, self.service, self.actor, self.fx.root, self.fx.store
        )

        def tool_save(title, content, source_refs=None, evidence=None, **extra):
            args = {
                "scene_id": self.scene_id,
                "title": title,
                "content": content,
                "source": "user_direct",
                "source_refs": source_refs if source_refs is not None else [PTR],
                "evidence": evidence
                if evidence is not None
                else [{"kind": "citation", "source_ref": PTR}],
            }
            args.update(extra)
            return memory_tools.save_memory(args)

        first = tool_save("工具保留主题", "工具保留第一种独立断言内容。")
        old_id = first["card_id"]
        blocked = self.service.save(
            self.request(title="工具保留主题", body="工具保留第二种独立断言内容。"), actor=self.actor
        )
        self.assertEqual(blocked["decision"], "blocked")
        self.assertEqual(blocked["error"]["details"]["reason_code"], "same_title_decision_required")
        self.assertTrue(blocked["allowed_actions"] == ["merge", "supersede", "keep"])
        self.assertEqual(set(blocked["duplicate_summary"]["action_meanings"]), {"merge", "supersede", "keep"})

        kept = tool_save(
            "工具保留主题",
            "工具保留第二种独立断言内容。",
            duplicate_decision={"action": "keep", "candidate_card_id": old_id, "reason": "两者并存"},
        )
        self.assertEqual(kept["chosen_action"], "keep")
        self.assertEqual(kept["keep_title"], "工具保留主题（区分1）")
        self.assertEqual(kept["title"], "工具保留主题（区分1）")
        self.assertEqual(kept["status"], "active")
        self.assertEqual(self.engine.nodes.get(old_id).title, "工具保留主题")
        self.assertEqual(self.engine.nodes.get(old_id).revision, 1)
        self.assertEqual(
            self.engine.edges.list(edge_type="supersede", src_id=old_id, status="active"), ()
        )
        keep_op = self.engine.relation_ops.get(kept["relation_op_id"])
        self.assertEqual(keep_op.action, "keep")
        self.assertEqual(keep_op.basis, "两者并存")

        old2 = tool_save("工具合并主题", "工具合并旧结论断言正文内容。")["card_id"]
        preview = tool_save(
            "工具合并主题",
            "工具合并新结论断言正文内容。",
            source_refs=[EVT],
            evidence=[EVT],
            duplicate_decision={
                "action": "merge",
                "candidate_card_id": old2,
                "reason": "工具合并确认",
            },
        )
        self.assertEqual(preview["status"], "preview")
        self.assertEqual(preview["chosen_action"], "merge")
        self.assertIsNone(preview["card_id"])
        self.assertTrue(preview["confirm_token"])
        self.assertEqual(self.engine.nodes.get(old2).status, "active")
        applied = tool_save(
            "工具合并主题",
            "工具合并新结论断言正文内容。",
            source_refs=[EVT],
            evidence=[EVT],
            duplicate_decision={
                "action": "merge",
                "candidate_card_id": old2,
                "reason": "工具合并确认",
                "confirm": True,
                "confirm_token": preview["confirm_token"],
                "confirmed_by": "user:alice",
            },
        )
        self.assertEqual(applied["status"], "applied")
        self.assertEqual(applied["chosen_action"], "merge")
        result_id = applied["result_node_id"]
        self.assertEqual(applied["archived_node_ids"], [old2])
        self.assertEqual(len(applied["supersede_edges"]), 1)
        self.assertEqual(self.engine.nodes.get(old2).status, "archived")
        result_node = self.engine.nodes.get(result_id)
        self.assertEqual(result_node.status, "active")
        self.assertEqual(result_node.source_kind, "user_confirmed")
        # old source_refs/evidence must not be copied into the merge result
        self.assertNotIn(PTR, list(result_node.source_refs))
        self.assertNotIn(PTR, list(result_node.evidence))
        self.assertIn(EVT, list(result_node.source_refs))
        self.assertEqual(result_node.reference_text, None)
        self.assertEqual(list(result_node.reference_pointers), [])

    def test_receipt_includes_count_suggestions_and_idempotent_merge_token(self):
        a_id = self.save("候选数主题", "候选数第一种独立断言内容。")["node_id"]
        b_id = self.save("候选数主题", "候选数第二种独立断言内容。", duplicate_decision={"action": "keep", "candidate_card_id": a_id, "reason": "并存"})["node_id"]
        # a_id stays 候选数主题; b_id has distinguished title. Seed a second same-title card directly.
        from m1_memory_core.storage import NodeCreate

        ctx = self.engine.issue_context(operation_id=self.engine.id_factory.new("op"), actor=self.actor)
        c_id = self.engine.nodes.insert(
            NodeCreate(
                title="候选数主题",
                body="候选数第三种独立断言内容。",
                source_kind="agent",
                source_refs=[EVT],
                evidence=[EVT],
                scene_id=self.scene_id,
            ),
            ctx,
        ).id
        blocked = self.save("候选数主题", "候选数第四种独立断言内容。")
        self.assertEqual(blocked["decision"], "blocked")
        self.assertEqual(blocked["same_title_count"], 2)
        self.assertEqual(blocked["duplicate_summary"]["same_title_count"], 2)
        self.assertEqual(len(blocked["duplicate_candidates"]), 2)
        self.assertEqual(set(blocked["allowed_actions"]), {"merge", "supersede", "keep"})
        for meaning in blocked["duplicate_summary"]["action_meanings"].values():
            self.assertTrue(meaning)
        self.assertTrue(blocked["needs_review"])
        preview = self.save(
            "候选数主题",
            "候选数第四种独立断言内容。",
            duplicate_decision={"action": "merge", "candidate_card_id": a_id, "reason": "合并两张旧卡"},
        )
        token = preview["confirm_token"]
        applied = self.save(
            "候选数主题",
            "候选数第四种独立断言内容。",
            duplicate_decision={
                "action": "merge",
                "candidate_card_id": a_id,
                "reason": "合并两张旧卡",
                "confirm": True,
                "confirm_token": token,
                "confirmed_by": "user:alice",
            },
        )
        self.assertEqual(applied["status"], "applied")
        self.assertEqual(sorted(applied["source_node_ids"]), sorted([a_id, c_id]))
        self.assertEqual(sorted(applied["archived_node_ids"]), sorted([a_id, c_id]))
        self.assertEqual(len(applied["supersede_edges"]), 2)

    def test_update_memory_rejects_all_duplicate_decisions_with_zero_change(self):
        """B-1 regression: update_memory never joins the save-only three-way choice."""
        memory_tools = MemoryTools(
            self.engine, self.service, self.actor, self.fx.root, self.fx.store
        )

        def tool_save(title, content):
            return memory_tools.save_memory(
                {
                    "scene_id": self.scene_id,
                    "title": title,
                    "content": content,
                    "source": "user_direct",
                    "source_refs": [PTR],
                    "evidence": [{"kind": "citation", "source_ref": PTR}],
                }
            )

        a = tool_save("标题A", "标题A的第一条独立断言正文内容。")
        b = tool_save("标题B", "标题B的第二条独立断言正文内容。")
        a_id = a["card_id"]
        b_id = b["card_id"]
        decisions_path = Path(self.engine.logs_dir) / "duplicate-decisions.jsonl"

        def snapshot():
            nodes = tuple(
                (node.id, node.title, node.body, node.status, node.revision)
                for node in sorted(self.engine.nodes.list(), key=lambda item: item.id)
            )
            return {
                "nodes": nodes,
                "edges": len(self.engine.edges.list()),
                "edge_events": len(self.engine.ledger.read_events()),
                "relation_ops": len(self.engine.relation_ops.list()),
                "store_log": len(list(self.engine.store_log.read_all())),
                "decisions": (
                    decisions_path.read_text(encoding="utf-8")
                    if decisions_path.exists()
                    else None
                ),
            }

        before = snapshot()
        cases = (
            (
                "merge",
                {
                    "action": "merge",
                    "candidate_card_id": a_id,
                    "reason": "原地改题误合并",
                    "confirm": True,
                    "confirm_token": "fake-token",
                    "confirmed_by": "user:alice",
                },
            ),
            (
                "keep",
                {
                    "action": "keep",
                    "candidate_card_id": a_id,
                    "reason": "keep 假回执",
                    "keep_title": "标题A（区分1）",
                },
            ),
            (
                "supersede",
                {
                    "action": "supersede",
                    "candidate_card_id": a_id,
                    "reason": "update 不得建替代边",
                    "evidence": [EVT],
                },
            ),
        )
        for action, decision in cases:
            with self.subTest(action=action):
                with self.assertRaises(PolicyError) as ctx:
                    memory_tools.update_memory(
                        {
                            "card_id": b_id,
                            "title": "标题A",
                            "content": "标题B的第二条独立断言正文内容（改写）。",
                            "duplicate_decision": decision,
                        }
                    )
                exc = ctx.exception
                self.assertEqual(exc.code, "E_WRITE_REQUEST_INVALID")
                self.assertEqual(exc.details["field"], "duplicate_decision")
                self.assertEqual(exc.details["action"], action)
                self.assertEqual(exc.details["suggested_tool"], "save_memory")
                self.assertEqual(exc.details["reason"], "update_is_in_place_revision_only")
                # zero state change: no in-place title/body edit, no node/edge/op/audit
                self.assertEqual(snapshot(), before)

        # the failed merge never in-placed renamed B to A / never merged / never kept
        same_title_active = [
            node.id
            for node in self.engine.nodes.list()
            if node.title == "标题A" and node.status == "active"
        ]
        self.assertEqual(same_title_active, [a_id])
        node_b = self.engine.nodes.get(b_id)
        self.assertEqual(node_b.title, "标题B")
        self.assertEqual(node_b.body, "标题B的第二条独立断言正文内容。")
        self.assertEqual(node_b.revision, 1)
        self.assertEqual(self.engine.nodes.count(), len(before["nodes"]))
        self.assertEqual(
            sorted(node.id for node in self.engine.nodes.list()),
            sorted(row[0] for row in before["nodes"]),
        )
        self.assertEqual(self.engine.edges.list(), ())
        self.assertEqual(self.engine.edges.list(edge_type="supersede", status="active"), ())
        self.assertEqual(self.engine.relation_ops.list(), ())
        self.assertIsNone(before["decisions"])
        self.assertFalse(decisions_path.exists())

        # without duplicate_decision a plain in-place update still works normally
        updated = memory_tools.update_memory(
            {
                "card_id": b_id,
                "title": "标题B改",
                "content": "标题B更新后的独立断言正文内容。",
            }
        )
        self.assertEqual(updated["card_id"], b_id)
        self.assertEqual(updated["revision"], 2)
        self.assertEqual(updated["decision"], "allowed")
        self.assertFalse(updated["requires_choice"])
        self.assertEqual(updated["allowed_actions"], [])
        self.assertIsNone(updated["chosen_action"])
        self.assertNotIn("keep_title", updated)
        after = self.engine.nodes.get(b_id)
        self.assertEqual(after.title, "标题B改")
        self.assertEqual(after.body, "标题B更新后的独立断言正文内容。")
        self.assertEqual(len(self.engine.edges.list()), before["edges"])
        self.assertEqual(len(self.engine.relation_ops.list()), 0)


if __name__ == "__main__":
    unittest.main()
