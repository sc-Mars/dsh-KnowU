"""T-1827 engine handler tests for label_pending/label_submit/label_confirm/consolidate.

These exercise the new ``m4_channels_hosts.engine.candidate_tools`` module that
T-1834 wires into the facade/registry/tool_specs (no facade edits here).
"""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from m2_memory_policy.candidates import CandidateService
from m2_memory_policy.consolidation import ConsolidationService
from m4_channels_hosts.engine.candidate_tools import CandidateTools, handler_names
from m4_channels_hosts.mcp import ToolError

from tests.m2_memory_policy.write_test_support import (
    BankFixture,
    PTR,
    bind_scene,
    make_actor,
)

EVIDENCE = [{"kind": "citation", "source_ref": dict(PTR)}]


class CandidateConsolidationToolsTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="knowu-t1827-handlers-")
        self.addCleanup(self._tmp.cleanup)
        self.fx = BankFixture(Path(self._tmp.name))
        self.addCleanup(self.fx.close)
        self.engine = self.fx.engine
        self.actor = make_actor()
        self.scene = bind_scene(self.engine, "C:/work/t1827-handlers")
        self.candidates = CandidateService(self.engine, self.fx.store)
        self.consolidation = ConsolidationService(self.engine, self.fx.store)
        self.tools = CandidateTools(self.candidates, self.consolidation, self.actor)

    def _capture(self, title: str = "处理器候选标题", body: str = "处理器候选正文内容足够长。", scene: str | None = None) -> str:
        receipt = self.candidates.capture(
            title=title,
            body=body,
            scene_id=scene or self.scene,
            source_kind="agent",
            source_refs=[PTR],
            evidence=EVIDENCE,
            actor=self.actor,
            session_id="sess-handler",
        )
        return receipt["candidate_id"]

    def test_handler_names(self) -> None:
        self.assertEqual(
            handler_names(), ("label_pending", "label_submit", "label_confirm", "consolidate")
        )

    def test_label_pending_reads_candidate_queue_only(self) -> None:
        cid = self._capture()
        before_nodes = self.engine.nodes.count()
        result = self.tools.label_pending({"scene_id": self.scene, "limit": 5})
        self.assertEqual(result["pending_label_count"], 1)
        self.assertEqual(result["queue_count"], 1)
        self.assertEqual(result["items"][0]["candidate_id"], cid)
        self.assertEqual(result["items"][0]["status"], "pending")
        self.assertIn("body_excerpt", result["items"][0])
        self.assertEqual(self.engine.nodes.count(), before_nodes)
        with self.assertRaises(ToolError) as ctx:
            self.tools.label_pending({"scene_id": self.scene, "limit": 11})
        self.assertEqual(ctx.exception.code, "invalid_argument")
        self.assertEqual(ctx.exception.details.get("engine_code"), "E_CANDIDATE_INVALID")

    def test_label_submit_and_scene_scope(self) -> None:
        cid = self._capture()
        other_scene = bind_scene(self.engine, "C:/work/t1827-handlers-other")
        other_cid = self._capture(title="别的场景候选", body="别的场景候选正文内容足够长。", scene=other_scene)
        result = self.tools.label_submit(
            {
                "scene_id": self.scene,
                "batch_id": "lb-handler-1",
                "__session_id": "sess-handler-submit",
                "items": [
                    {"candidate_id": cid, "title": "处理后的标题", "type": "偏好"},
                    {"candidate_id": other_cid, "title": "别的场景标题"},
                ],
            }
        )
        self.assertEqual(result["batch_id"], "lb-handler-1")
        self.assertEqual(result["submitted"], 1)
        self.assertEqual(result["failed"], 1)
        ok_item = next(item for item in result["results"] if item["candidate_id"] == cid)
        self.assertTrue(ok_item["ok"])
        self.assertEqual(ok_item["status"], "submitted")
        bad_item = next(item for item in result["results"] if item["candidate_id"] == other_cid)
        self.assertFalse(bad_item["ok"])
        self.assertEqual(bad_item["error"]["code"], "E_SCENE_MISMATCH")
        record = self.engine.candidates.get(cid)
        self.assertEqual(record["title"], "处理后的标题")
        self.assertEqual(record["type"], "偏好")
        self.assertEqual(record["batch_id"], "lb-handler-1")
        submitted_event = self.candidates.events(cid)[-1]
        self.assertEqual(submitted_event["action"], "submitted")
        self.assertEqual(submitted_event["session_id"], "sess-handler-submit")

    def test_label_confirm_confirmation_required_and_decision(self) -> None:
        cid = self._capture()
        self.tools.label_submit({"scene_id": self.scene, "items": [{"candidate_id": cid, "title": "确认标题"}]})
        with self.assertRaises(ToolError) as ctx:
            self.tools.label_confirm({"scene_id": self.scene, "candidate_ids": [cid]})
        self.assertEqual(ctx.exception.code, "confirmation_required")
        self.assertEqual(ctx.exception.details.get("engine_code"), "E_CANDIDATE_CONFIRMATION_REQUIRED")
        self.assertEqual(self.engine.candidates.get(cid)["status"], "submitted")
        with self.assertRaises(ToolError) as ctx2:
            self.tools.label_confirm(
                {"scene_id": self.scene, "candidate_ids": [cid], "user_confirmed": True, "decision": "maybe"}
            )
        self.assertEqual(ctx2.exception.code, "invalid_argument")
        result = self.tools.label_confirm(
            {
                "scene_id": self.scene,
                "candidate_ids": [cid],
                "decision": "confirm",
                "user_confirmed": True,
                "reason": "handler confirm",
                "tier": "default",
                "__session_id": "sess-handler-confirm",
            }
        )
        self.assertEqual(result["confirmed"], 1)
        item = result["results"][0]
        self.assertEqual(item["status"], "confirmed")
        self.assertIsNotNone(item["node_id"])
        node = self.engine.nodes.get(item["node_id"])
        self.assertEqual(node.title, "确认标题")
        event = self.candidates.events(cid)[-1]
        self.assertEqual(event["action"], "confirmed")
        self.assertEqual(event["detail"]["tier"], "default")
        self.assertEqual(event["session_id"], "sess-handler-confirm")

        # reject works without user_confirmed and writes no node
        cid2 = self._capture(title="拒绝标题候选", body="拒绝标题候选正文内容足够长。")
        before_nodes = self.engine.nodes.count()
        rejected = self.tools.label_confirm(
            {"scene_id": self.scene, "candidate_ids": [cid2], "decision": "reject", "reason": "不采纳"}
        )
        self.assertEqual(rejected["rejected"], 1)
        self.assertEqual(rejected["results"][0]["status"], "rejected")
        self.assertEqual(self.engine.nodes.count(), before_nodes)

    def test_label_batch_limit_maps_to_tool_error(self) -> None:
        with self.assertRaises(ToolError) as ctx:
            self.tools.label_submit(
                {
                    "scene_id": self.scene,
                    "items": [{"candidate_id": f"missing-{i}", "title": f"标题{i}"} for i in range(11)],
                }
            )
        self.assertEqual(ctx.exception.code, "invalid_argument")
        self.assertEqual(ctx.exception.details.get("engine_code"), "E_CANDIDATE_LIMIT")

    def test_consolidate_handler_validation_and_success(self) -> None:
        with self.assertRaises(ToolError) as missing:
            self.tools.consolidate({"turns": [{"text": "x"}], "session_id": "s1"})
        self.assertEqual(missing.exception.code, "invalid_argument")
        self.assertEqual(missing.exception.details.get("field"), "scene_id")
        with self.assertRaises(ToolError) as missing_session:
            self.tools.consolidate({"scene_id": self.scene, "turns": [{"text": "x"}]})
        self.assertEqual(missing_session.exception.code, "invalid_argument")
        self.assertEqual(missing_session.exception.details.get("field"), "session_id")

    def test_consolidate_handler_success_and_empty_guard(self) -> None:
        empty = self.tools.consolidate({"scene_id": self.scene, "session_id": "s-empty", "turns": []})
        self.assertFalse(empty["triggered"])
        self.assertIsNone(empty["job_id"])
        self.assertEqual(empty["status"], "skipped")
        self.assertEqual(self.engine.consolidation_jobs.count(), 0)

        before_nodes = self.engine.nodes.count()
        result = self.tools.consolidate(
            {
                "scene_id": self.scene,
                "session_id": "sess-handler-consolidate",
                "session_end": True,
                "turns": [
                    {
                        "turn_id": 1,
                        "text": (
                            "结论：处理器结论一｜处理器结论一的独立正文内容足够长。\n"
                            "结论：处理器结论二｜处理器结论二的独立正文内容足够长。"
                        ),
                    }
                ],
            }
        )
        self.assertTrue(result["triggered"])
        self.assertEqual(result["status"], "done")
        self.assertEqual(result["created"], 2)
        self.assertEqual(result["pending"], 0)
        self.assertFalse(result["deduplicated"])
        self.assertIsNotNone(result["job_id"])
        self.assertEqual(self.engine.nodes.count(), before_nodes + 2)
        job = self.engine.consolidation_jobs.get(result["job_id"])
        self.assertEqual(job["session_id"], "sess-handler-consolidate")
        self.assertEqual(job["status"], "done")

    def test_consolidate_disabled_returns_receipt_and_on_exit(self) -> None:
        self.fx.set_params({"consolidate.enabled": False})
        result = self.tools.consolidate(
            {
                "scene_id": self.scene,
                "session_id": "sess-disabled",
                "turns": [{"text": "结论：禁用任务｜禁用任务的独立结论正文内容。"}],
            }
        )
        self.assertFalse(result["triggered"])
        self.assertEqual(result["status"], "disabled")
        self.assertEqual(result["error_code"], "E_CONSOLIDATION_DISABLED")
        self.assertEqual(self.engine.consolidation_jobs.count(), 0)
        exit_receipt = self.tools.on_exit()
        self.assertFalse(exit_receipt["ran"])
        self.assertEqual(exit_receipt["pending"], 0)

        self.fx.set_params({"consolidate.enabled": True})
        self.tools.consolidate(
            {
                "scene_id": self.scene,
                "session_id": "sess-exit-handler",
                "turns": [{"text": "结论：退出任务｜退出任务的独立结论正文内容足够长。"}],
            }
        )
        exit_ok = self.tools.on_exit()
        self.assertTrue(exit_ok["ran"])
        self.assertEqual(exit_ok["pending"], 0)

    def test_consolidate_enqueue_only_then_on_exit_drains(self) -> None:
        receipt = self.consolidation.enqueue(
            turns=[{"text": "结论：仅入队任务｜仅入队任务的独立结论正文内容足够长。"}],
            session_id="sess-enqueue",
            scene_id=self.scene,
            actor=self.actor,
        )
        self.assertEqual(receipt["status"], "pending")
        self.assertEqual(receipt["pending"], 1)
        exit_receipt = self.tools.on_exit()
        self.assertTrue(exit_receipt["ran"])
        self.assertEqual(exit_receipt["processed"], 1)
        self.assertEqual(exit_receipt["pending"], 0)
        self.assertEqual(self.consolidation.get_job(receipt["job_id"])["status"], "done")


if __name__ == "__main__":
    unittest.main()
