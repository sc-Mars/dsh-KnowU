"""Engine handler tests for memory_duplicate_check and maintenance_preview/apply/rollback."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from m1_memory_core.storage import NodeCreate
from m2_memory_policy.duplicates import DuplicateReviewService
from m4_channels_hosts.engine.governance_tools import MAINTENANCE_OPS, GovernanceTools
from m4_channels_hosts.mcp import ToolError

from tests.m2_memory_policy.write_test_support import EVT, PTR, BankFixture, base_request, bind_scene, make_actor


class _HistoryStub:
    def __init__(self):
        self.calls = []

    def preview(self, arguments):
        self.calls.append(("preview", dict(arguments)))
        return {"ok": True, "status": "preview", "op": "history_backfill", "confirm_token": "stub.token"}

    def apply(self, arguments):
        self.calls.append(("apply", dict(arguments)))
        return {"ok": True, "status": "applied", "op": "history_backfill", "batch_id": "hb-1"}

    def rollback(self, arguments):
        self.calls.append(("rollback", dict(arguments)))
        return {"ok": True, "status": "rolled_back", "op": "history_backfill", "batch_id": "hb-1"}


class GovernanceToolsTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="knowu-govtools-")
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.fx = BankFixture(self.root / "appdata")
        self.addCleanup(self.fx.close)
        self.engine = self.fx.engine
        self.service = self.fx.service
        self.actor = make_actor()
        self.scene_id = bind_scene(self.engine)
        self.relation_ops = self.fx.relation_ops
        self.review = DuplicateReviewService(
            self.engine,
            self.fx.store,
            relation_ops=self.relation_ops,
            data_root=self.root / "appdata" / "data",
            output_dir=self.root / "batches",
        )
        self.history = _HistoryStub()
        self.tools = GovernanceTools(
            self.engine,
            self.fx.store,
            self.actor,
            duplicate_review=self.review,
            relation_ops=self.relation_ops,
            history_backfill=self.history,
            data_root=self.root / "appdata" / "data",
        )

    def request(self, **overrides):
        data = {"scene_id": self.scene_id}
        data.update(overrides)
        return base_request(**data)

    def save(self, title, body, **overrides):
        return self.service.save(self.request(title=title, body=body, **overrides), actor=self.actor)

    def insert(self, title, body):
        ctx = self.engine.issue_context(
            operation_id=self.engine.id_factory.new("op"), actor=self.actor
        )
        return self.engine.nodes.insert(
            NodeCreate(
                title=title,
                body=body,
                source_kind="agent",
                source_refs=[PTR],
                evidence=[EVT],
                scene_id=self.scene_id,
            ),
            ctx,
        ).id

    def decision(self, card_id, action, title, **extra):
        data = {
            "card_id": card_id,
            "action": action,
            "title": title,
            "basis": f"依据:{action}:{card_id}",
            "reviewer_kind": "human",
            "reviewer": "human:reviewer",
            "confidence": 0.95,
            "reviewed_at": "2027-01-01T00:00:00Z",
        }
        data.update(extra)
        return data

    # ------------------------------------------------------------------ duplicate check
    def test_memory_duplicate_check_read_only_fields_and_validation(self):
        first = self.save("查重主题", "查重主题第一种独立断言内容。")["node_id"]
        second = self.save(
            "查重主题",
            "查重主题第二种独立断言内容。",
            duplicate_decision={"action": "keep", "candidate_card_id": first, "reason": "并存"},
        )["node_id"]
        self.assertEqual(self.engine.nodes.get(second).title, "查重主题（区分1）")
        self.insert("查重主题", "查重主题第三种独立断言内容。")
        before = (self.engine.nodes.count(), len(self.engine.edges.list()))
        report = self.tools.memory_duplicate_check(
            {
                "title": "查重主题",
                "content": "查重主题第四种独立断言内容。",
                "scene_id": self.scene_id,
                "limit": 5,
            }
        )
        self.assertTrue(report["ok"])
        self.assertTrue(report["read_only"])
        self.assertEqual(report["same_title_count"], 2)
        self.assertTrue(report["requires_choice"])
        self.assertEqual(report["actions"], ["merge", "supersede", "keep"])
        self.assertEqual(set(report["action_meanings"]), {"merge", "supersede", "keep"})
        self.assertTrue(report["needs_review"])
        self.assertEqual(report["recommended_actions"], ["merge", "supersede", "keep"])
        self.assertEqual(len(report["candidates"]), report["candidate_count"])
        for candidate in report["candidates"]:
            self.assertEqual(
                set(candidate),
                {"card_id", "title", "similarity", "recommended_action", "reason", "needs_review"},
            )
        self.assertEqual(len(report["suggestions"]), len(report["candidates"]))
        for suggestion in report["suggestions"]:
            self.assertTrue(suggestion["basis"])
            self.assertIn(suggestion["action"], ("merge", "supersede", "keep", "review", "update_existing"))
        self.assertEqual(
            report["thresholds"]["similarity_threshold"],
            self.fx.store.get("dedupe.similarity_threshold"),
        )
        self.assertEqual((self.engine.nodes.count(), len(self.engine.edges.list())), before)

        limited = self.tools.memory_duplicate_check(
            {
                "title": "查重主题",
                "content": "查重主题第四种独立断言内容。",
                "project_id": self.scene_id,
                "limit": 1,
            }
        )
        self.assertEqual(len(limited["candidates"]), 1)
        self.assertEqual((self.engine.nodes.count(), len(self.engine.edges.list())), before)
        exact = self.tools.memory_duplicate_check(
            {
                "title": "查重主题",
                "content": "查重主题第三种独立断言内容。",
                "scene_id": self.scene_id,
            }
        )
        self.assertEqual(exact["match"], "exact")
        self.assertEqual(exact["recommended_action"], "update_existing")
        self.assertTrue(any(candidate["reason"] == "exact_duplicate" for candidate in exact["candidates"]))
        self.assertTrue(exact["requires_choice"])  # other same-title active cards still coexist

        for arguments in (
            {"content": "x"},
            {"title": "查重主题", "content": "x", "similarity": 2},
            {"title": "查重主题", "content": "x", "limit": -1},
            {"title": "查重主题", "content": "x", "scene_id": "a", "project_id": "b"},
            {"title": "查重主题", "content": "x", "unknown": 1},
        ):
            with self.subTest(arguments=arguments):
                with self.assertRaises(ToolError) as ctx:
                    self.tools.memory_duplicate_check(arguments)
                self.assertEqual(ctx.exception.code, "invalid_argument")

    # ------------------------------------------------------------------ rollback via relation ops
    def test_maintenance_rollback_preview_token_apply_and_conflicts(self):
        old = self.save("回滚主题", "回滚主题旧结论独立断言正文。")["node_id"]
        superseded = self.save(
            "回滚主题",
            "回滚主题新结论独立断言正文。",
            duplicate_decision={
                "action": "supersede",
                "candidate_card_id": old,
                "reason": "显式替代",
                "evidence": [EVT],
            },
        )
        op_id = superseded["relation_op_id"]
        preview = self.tools.maintenance_preview({"op": "rollback", "params": {"op_id": op_id}})
        self.assertEqual(preview["status"], "preview")
        self.assertEqual(preview["preview"]["op_id"], op_id)
        self.assertTrue(preview["confirm_token"])
        self.assertTrue(preview["expires_at"])
        self.assertEqual(self.engine.nodes.effective_status(old), "superseded")
        nodes_before = self.engine.nodes.count()

        with self.assertRaises(ToolError) as ctx:
            self.tools.maintenance_apply(
                {"op": "rollback", "params": {"op_id": op_id}, "confirm": False, "confirm_token": preview["confirm_token"], "confirmed_by": "user:alice"}
            )
        self.assertEqual(ctx.exception.code, "confirmation_required")
        with self.assertRaises(ToolError) as ctx:
            self.tools.maintenance_apply(
                {"op": "rollback", "params": {"op_id": op_id}, "confirm": True, "confirm_token": "preview:bad.token", "confirmed_by": "user:alice"}
            )
        self.assertEqual(ctx.exception.code, "confirm_token_invalid")
        with self.assertRaises(ToolError) as ctx:
            self.tools.maintenance_apply(
                {"op": "rollback", "params": {"op_id": op_id}, "confirm": True, "confirmed_by": "user:alice"}
            )
        self.assertEqual(ctx.exception.code, "confirmation_required")
        self.assertEqual(self.engine.nodes.effective_status(old), "superseded")
        self.assertEqual(self.engine.nodes.count(), nodes_before)

        applied = self.tools.maintenance_apply(
            {
                "op": "rollback",
                "params": {"op_id": op_id},
                "confirm": True,
                "confirm_token": preview["confirm_token"],
                "confirmed_by": "user:alice",
            }
        )
        self.assertEqual(applied["status"], "applied")
        self.assertEqual(applied["rollback_of_op_id"], op_id)
        self.assertEqual(self.engine.nodes.effective_status(old), "active")
        self.assertEqual(self.engine.nodes.get(superseded["node_id"]).status, "archived")
        self.assertEqual(self.engine.edges.effective_state(superseded["supersede_edges"][0]["edge_id"]), "revoked")
        self.assertEqual(self.engine.nodes.count(), nodes_before)
        with self.assertRaises(ToolError) as ctx:
            self.tools.maintenance_preview({"op": "rollback", "params": {"op_id": op_id}})
        self.assertEqual(ctx.exception.code, "invalid_argument")
        self.assertEqual(ctx.exception.details["engine_code"], "E_ROLLBACK_CONFLICT")
        with self.assertRaises(ToolError) as ctx:
            self.tools.maintenance_preview({"op": "rollback", "params": {}})
        self.assertEqual(ctx.exception.code, "invalid_argument")

    def test_batch_target_existing_guard_and_rollback_tool(self):
        old = self.insert("批替代", "批替代旧结论独立断言正文。")
        target = self.insert("批替代", "批替代新结论独立断言正文。")
        judgment = {
            "groups": [
                {
                    "group_id": "b",
                    "title": "批替代",
                    "decisions": [self.decision(old, "supersede", "批替代", target_node_id=target)],
                }
            ]
        }
        params = {"judgment": judgment}
        preview = self.tools.maintenance_preview({"op": "duplicate_review", "params": params})
        self.assertEqual(preview["planned"], 1)
        applied = self.tools.maintenance_apply(
            {
                "op": "duplicate_review",
                "params": params,
                "confirm": True,
                "confirm_token": preview["confirm_token"],
                "confirmed_by": "user:alice",
            }
        )
        self.assertEqual(applied["status"], "applied")
        self.assertEqual(applied["superseded"], 1)
        self.assertEqual(applied["edges"], 1)
        op_id = applied["items"][0]["op_id"]
        self.assertEqual(self.engine.nodes.effective_status(old), "superseded")
        with self.assertRaises(ToolError) as ctx:
            self.tools.maintenance_preview({"op": "rollback", "params": {"op_id": op_id}})
        self.assertEqual(ctx.exception.code, "invalid_argument")
        self.assertEqual(ctx.exception.details["reason"], "target_existing_requires_batch_rollback")
        with self.assertRaises(ToolError) as ctx:
            self.tools.maintenance_apply(
                {
                    "op": "rollback",
                    "params": {"op_id": op_id},
                    "confirm": True,
                    "confirm_token": "preview:x.y",
                    "confirmed_by": "user:alice",
                }
            )
        self.assertEqual(ctx.exception.details["reason"], "target_existing_requires_batch_rollback")

        dry = self.tools.maintenance_rollback(
            {"op": "rollback", "manifest_file": applied["manifest_file"]}
        )
        self.assertTrue(dry["dry_run"])
        self.assertEqual(dry["apply_changes"], False)
        self.assertEqual(self.engine.nodes.effective_status(old), "superseded")
        rolled = self.tools.maintenance_rollback(
            {
                "op": "rollback",
                "manifest_file": applied["manifest_file"],
                "apply_changes": True,
                "confirmed_by": "user:alice",
                "reason": "回滚批",
            }
        )
        self.assertEqual(rolled["status"], "applied")
        self.assertEqual(rolled["rolled_back"], 1)
        self.assertEqual(self.engine.nodes.effective_status(old), "active")
        edge = self.engine.edges.list(edge_type="supersede")[0]
        self.assertEqual(self.engine.edges.effective_state(edge.id), "revoked")
        again = self.tools.maintenance_rollback(
            {"op": "rollback", "batch_id": applied["batch_id"], "apply_changes": True}
        )
        self.assertEqual(again["already_rolled_back"], 1)

    # ------------------------------------------------------------------ duplicate_review + misc
    def test_duplicate_review_tool_draft_confirm_errors_and_unknown_op(self):
        self.insert("工具批标题", "工具批第一种独立断言正文。")
        self.insert("工具批标题", "工具批第二种独立断言正文。")
        draft = self.tools.maintenance_preview({"op": "duplicate_review", "params": {}})
        self.assertEqual(draft["status"], "draft")
        self.assertTrue(draft["read_only"])
        self.assertIsNone(draft["confirm_token"])
        self.assertEqual(draft["judgment_draft"]["group_count"], 1)
        judgment = {
            "groups": [
                {
                    "group_id": draft["judgment_draft"]["groups"][0]["group_id"],
                    "title": "工具批标题",
                    "decisions": [
                        self.decision(
                            draft["judgment_draft"]["groups"][0]["node_ids"][0],
                            "keep",
                            "工具批标题",
                        )
                    ],
                }
            ]
        }
        params = {"judgment": judgment}
        preview = self.tools.maintenance_preview({"op": "duplicate_review", "params": params})
        self.assertEqual(preview["status"], "preview")
        self.assertTrue(preview["confirm_token"])
        with self.assertRaises(ToolError) as ctx:
            self.tools.maintenance_apply({"op": "duplicate_review", "params": params, "confirm": True, "confirm_token": preview["confirm_token"]})
        self.assertEqual(ctx.exception.code, "confirmation_required")
        with self.assertRaises(ToolError) as ctx:
            self.tools.maintenance_apply(
                {"op": "duplicate_review", "params": params, "confirm": True, "confirm_token": "preview:x.y", "confirmed_by": "user:alice"}
            )
        self.assertEqual(ctx.exception.code, "confirm_token_invalid")
        applied = self.tools.maintenance_apply(
            {
                "op": "duplicate_review",
                "params": params,
                "confirm": True,
                "confirm_token": preview["confirm_token"],
                "confirmed_by": "user:alice",
            }
        )
        self.assertEqual(applied["status"], "applied")
        self.assertEqual(applied["written"], 1)
        self.assertEqual(applied["planned"], 1)
        self.assertTrue(all(applied["reconciliation"][key] for key in ("planned_matches_manifest", "written_matches_manifest", "edges_matches_manifest", "skipped_matches_manifest")))
        self.assertEqual(applied["kept"], 1)

        with self.assertRaises(ToolError) as ctx:
            self.tools.maintenance_preview({"op": "not-an-op", "params": {}})
        self.assertEqual(ctx.exception.code, "invalid_argument")
        self.assertIn("rollback", MAINTENANCE_OPS)
        self.assertIn("duplicate_review", MAINTENANCE_OPS)
        self.assertEqual(len(MAINTENANCE_OPS), 12)

        bare = GovernanceTools(self.engine, self.fx.store, self.actor)
        with self.assertRaises(ToolError) as ctx:
            bare.maintenance_preview({"op": "duplicate_review", "params": {}})
        self.assertEqual(ctx.exception.code, "internal_error")
        self.assertEqual(ctx.exception.details["capability"], "duplicate_review")
        with self.assertRaises(ToolError) as ctx:
            bare.maintenance_preview({"op": "anchors", "params": {}})
        self.assertEqual(ctx.exception.code, "internal_error")
        self.assertEqual(ctx.exception.details["op"], "anchors")

    def test_history_backfill_delegation(self):
        args = {"params": {"limit": 5}}
        preview = self.tools.maintenance_preview({"op": "history_backfill", **args})
        self.assertEqual(preview["status"], "preview")
        self.assertEqual(preview["confirm_token"], "stub.token")
        self.assertEqual(self.history.calls[-1][0], "preview")
        applied = self.tools.maintenance_apply(
            {
                "op": "history_backfill",
                "params": {"limit": 5},
                "confirm": True,
                "confirm_token": "stub.token",
            }
        )
        self.assertEqual(applied["status"], "applied")
        self.assertEqual(self.history.calls[-1][0], "apply")
        rolled = self.tools.maintenance_rollback(
            {"op": "history_backfill", "batch_id": "hb-1", "apply_changes": True}
        )
        self.assertEqual(rolled["status"], "rolled_back")
        self.assertEqual(self.history.calls[-1][0], "rollback")
        self.assertEqual(self.history.calls[-1][1]["batch_id"], "hb-1")


if __name__ == "__main__":
    unittest.main()
