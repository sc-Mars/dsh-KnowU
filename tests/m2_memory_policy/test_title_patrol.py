"""v5.1 weekly read-only same-title patrol (KU-PRD-C-5717)."""

from __future__ import annotations

import json
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

from m1_memory_core.storage import NodeCreate
from m2_memory_policy.patrol import PatrolError, TitlePatrolService

from .write_test_support import EVT, PTR, BankFixture, base_request, bind_scene, make_actor


def iso(moment: datetime) -> str:
    return moment.astimezone(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


class TitlePatrolTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="knowu-patrol-")
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.fx = BankFixture(self.root / "appdata")
        self.addCleanup(self.fx.close)
        self.engine = self.fx.engine
        self.service = self.fx.service
        self.actor = make_actor()
        self.scene_id = bind_scene(self.engine)
        self.data_root = self.root / "patrol-root"
        self.patrol = TitlePatrolService(self.engine, self.fx.store, data_root=self.data_root)

    # ------------------------------------------------------------------ helpers
    def request(self, **overrides):
        data = {"scene_id": self.scene_id}
        data.update(overrides)
        return base_request(**data)

    def insert(self, title: str, body: str) -> str:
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

    def save(self, title: str, body: str, **overrides):
        return self.service.save(
            self.request(title=title, body=body, **overrides), actor=self.actor
        )

    def audit_rows(self) -> list[dict]:
        path = self.patrol.audit_path()
        if not path.exists():
            return []
        return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]

    # ------------------------------------------------------------------ tests
    def test_schedule_defaults_due_calculation_and_interval_changes(self):
        now = datetime(2030, 1, 1, 9, 0, 0, tzinfo=timezone.utc)
        schedule = self.patrol.schedule(now=now)
        self.assertTrue(schedule["enabled"])
        self.assertEqual(schedule["interval_days"], 7)
        self.assertEqual(schedule["parameter_interval_days"], 7)
        self.assertEqual(schedule["interval_source"], "parameter")
        self.assertTrue(schedule["due"])
        self.assertEqual(schedule["next_due"], iso(now))
        self.assertFalse(schedule["background_daemon"])
        self.assertEqual(set(schedule["trigger_modes"]), {"due", "manual"})
        self.assertEqual(schedule["report_dir"], str(self.data_root / "patrol"))

        report = self.patrol.run(trigger="manual", now=now, reason="首次手动巡检")
        self.assertTrue(report["read_only"]["equal"])
        self.assertEqual(report["read_only"]["nodes_before"], report["read_only"]["nodes_after"])
        self.assertEqual(report["read_only"]["edges_before"], report["read_only"]["edges_after"])
        self.assertEqual(report["interval_days"], 7)
        self.assertEqual(report["next_due"], iso(now + timedelta(days=7)))
        self.assertTrue(Path(report["report_json"]).exists())
        self.assertTrue(Path(report["report_md"]).exists())
        self.assertTrue(Path(report["draft_file"]).exists())
        self.assertTrue((self.data_root / "patrol" / "latest.json").exists())

        self.assertFalse(self.patrol.schedule(now=now + timedelta(days=6))["due"])
        not_due = self.patrol.run_if_due(now=now + timedelta(days=6))
        self.assertEqual(not_due["status"], "not_due")
        self.assertTrue(not_due["skipped"])
        self.assertTrue(self.patrol.schedule(now=now + timedelta(days=7))["due"])
        due_run = self.patrol.run_if_due(now=now + timedelta(days=7))
        self.assertEqual(due_run["trigger"], "due")
        self.assertEqual(due_run["read_only"]["nodes_before"], due_run["read_only"]["nodes_after"])
        self.assertEqual(due_run["next_due"], iso(now + timedelta(days=14)))

        # interval update requires explicit reason and is audited
        with self.assertRaises(PatrolError) as ctx:
            self.patrol.update_interval(14, reason="  ", now=now + timedelta(days=7))
        self.assertEqual(ctx.exception.code, "E_PATROL_REASON_REQUIRED")
        with self.assertRaises(PatrolError) as ctx:
            self.patrol.update_interval(0, reason="非法周期", now=now + timedelta(days=7))
        self.assertEqual(ctx.exception.code, "E_PATROL_INTERVAL_INVALID")
        updated = self.patrol.update_interval(
            14, reason="窗口改为双周", actor="user:alice", now=now + timedelta(days=7)
        )
        self.assertEqual(updated["interval_days"], 14)
        self.assertEqual(updated["interval_source"], "explicit_config")
        self.assertEqual(updated["next_due"], iso(now + timedelta(days=7) + timedelta(days=14)))
        self.assertEqual(updated["reason"], "窗口改为双周")
        audit = self.audit_rows()
        self.assertTrue(
            any(
                row["kind"] == "patrol_interval_changed"
                and row["to"] == 14
                and row["reason"] == "窗口改为双周"
                and row["explicit_reason"] is True
                and row["actor"] == "user:alice"
                for row in audit
            )
        )
        self.assertTrue(any(row["kind"] == "patrol_run" and row["read_only"] is True for row in audit))
        self.assertEqual(self.engine.nodes.count(), 1)  # only scene anchor; patrol wrote no nodes

        # reset to the ParameterStore-driven interval, then a hot parameter change moves next_due
        reset = self.patrol.reset_interval(
            reason="恢复由参数控制", actor="user:alice", now=now + timedelta(days=7)
        )
        self.assertEqual(reset["interval_days"], 7)
        self.assertEqual(reset["interval_source"], "parameter")
        self.assertEqual(reset["next_due"], iso(now + timedelta(days=14)))
        self.fx.set_params({"dup_check.patrol_interval_days": 3})
        changed = self.patrol.schedule(now=now + timedelta(days=8))
        self.assertEqual(changed["interval_days"], 3)
        self.assertEqual(changed["parameter_interval_days"], 3)
        self.assertEqual(changed["next_due"], iso(now + timedelta(days=10)))
        self.assertFalse(changed["due"])
        self.assertTrue(self.patrol.schedule(now=now + timedelta(days=10))["due"])
        last_change = [row for row in self.audit_rows() if row["kind"] == "patrol_interval_changed"][-1]
        self.assertEqual(last_change["to"], 3)
        self.assertEqual(last_change["from"], 7)
        self.assertEqual(last_change["reason"], "parameter_changed")

    def test_disabled_patrol_skips_without_reports_or_db_writes(self):
        self.insert("禁用主题", "禁用主题第一种独立断言正文。")
        nodes_before = self.engine.nodes.count()
        edges_before = len(self.engine.edges.list())
        self.fx.set_params({"dup_check.patrol_enabled": False})
        schedule = self.patrol.schedule(now=datetime(2030, 1, 1, tzinfo=timezone.utc))
        self.assertFalse(schedule["enabled"])
        self.assertFalse(schedule["due"])
        result = self.patrol.run(trigger="manual", now=datetime(2030, 1, 1, tzinfo=timezone.utc))
        self.assertEqual(result["status"], "disabled")
        self.assertTrue(result["skipped"])
        self.assertEqual(result["reason"], "patrol_disabled")
        self.assertEqual(self.engine.nodes.count(), nodes_before)
        self.assertEqual(len(self.engine.edges.list()), edges_before)
        report_dir = self.data_root / "patrol"
        reports = [
            path
            for path in report_dir.glob("patrol-*.json")
            if path.name != "patrol-state.json"
        ]
        self.assertEqual(reports, [])

    def test_read_only_report_fields_statuses_and_draft_queue(self):
        # pending group (2 active same-title nodes)
        self.insert("待判标题", "待判正文一独立断言内容。")
        self.insert("待判标题", "待判正文二独立断言内容。")
        # superseded group (save-path supersede record)
        old_sup = self.save("替代标题", "替代旧结论独立断言正文。")["node_id"]
        sup = self.save(
            "替代标题",
            "替代新结论独立断言正文。",
            duplicate_decision={"action": "supersede", "candidate_card_id": old_sup, "reason": "旧结论过时", "evidence": [EVT]},
        )
        self.assertEqual(sup["decision"], "allowed")
        # kept group (save-path keep record with distinguishable title)
        old_keep = self.save("保留标题", "保留旧结论独立断言正文。")["node_id"]
        kept = self.save(
            "保留标题",
            "保留新结论独立断言正文。",
            duplicate_decision={"action": "keep", "candidate_card_id": old_keep, "reason": "显式并存"},
        )
        self.assertEqual(kept["keep_title"], "保留标题（区分1）")
        # merged group (save-path merge preview -> apply)
        old_merge = self.save("合并标题", "合并旧结论独立断言正文。")["node_id"]
        preview = self.save(
            "合并标题",
            "合并新结论独立断言正文。",
            duplicate_decision={"action": "merge", "candidate_card_id": old_merge, "reason": "合并确认"},
        )
        merged = self.save(
            "合并标题",
            "合并新结论独立断言正文。",
            duplicate_decision={
                "action": "merge",
                "candidate_card_id": old_merge,
                "reason": "合并确认",
                "confirm": True,
                "confirm_token": preview["confirm_token"],
                "confirmed_by": "user:alice",
            },
        )
        self.assertEqual(merged["status"], "applied")
        nodes_before = self.engine.nodes.count()
        edges_before = len(self.engine.edges.list())
        edge_events_before = len(self.engine.ledger.read_events())
        now = datetime.now(timezone.utc) + timedelta(seconds=1)
        report = self.patrol.run(trigger="manual", now=now, reason="周度巡检")
        self.assertEqual(self.engine.nodes.count(), nodes_before)
        self.assertEqual(len(self.engine.edges.list()), edges_before)
        self.assertEqual(len(self.engine.ledger.read_events()), edge_events_before)
        read_only = report["read_only"]
        self.assertEqual(read_only["nodes_before"], nodes_before)
        self.assertEqual(read_only["nodes_after"], nodes_before)
        self.assertEqual(read_only["edges_before"], edges_before)
        self.assertEqual(read_only["edges_after"], edges_before)
        self.assertEqual(read_only["edge_events_before"], edge_events_before)
        self.assertEqual(read_only["edge_events_after"], edge_events_before)
        self.assertTrue(read_only["equal"])

        stats = report["stats"]
        for key in (
            "new_same_title_groups",
            "weekly_new_groups",
            "pending_review_groups",
            "pending_total",
            "merged_total",
            "weekly_merged",
            "superseded_total",
            "kept_groups_total",
            "rollback_pointer_count",
        ):
            self.assertIn(key, stats)
        self.assertEqual(stats["pending_total"], 1)
        self.assertEqual(stats["merged_total"], 1)
        self.assertEqual(stats["kept_groups_total"], 1)
        self.assertGreaterEqual(stats["superseded_total"], 1)
        self.assertGreaterEqual(stats["weekly_new_groups"], 4)
        self.assertGreaterEqual(stats["weekly_merged"], 1)
        self.assertGreaterEqual(stats["rollback_pointer_count"], 2)
        summary = report["summary"]
        self.assertEqual(summary["weekly_new"], stats["weekly_new_groups"])
        self.assertEqual(summary["pending_total"], stats["pending_total"])
        self.assertEqual(summary["weekly_merged"], stats["weekly_merged"])
        self.assertIsInstance(summary["rollback_pointers"], list)
        self.assertEqual(report["next_due"], iso(now + timedelta(days=7)))

        statuses = {group["status"] for group in report["groups"]}
        self.assertTrue({"pending_review", "merged", "kept", "superseded"}.issubset(statuses))
        for group in report["groups"]:
            for key in ("group_id", "scene_id", "title", "status", "recommended_action", "rollback_pointers", "members"):
                self.assertIn(key, group)
            self.assertTrue(group["status"] in ("pending_review", "merged", "kept", "superseded"))
            self.assertIn("pending_review", group)
        pending = next(group for group in report["groups"] if group["status"] == "pending_review")
        self.assertEqual(pending["title"], "待判标题")
        self.assertIsNotNone(pending["draft"])
        self.assertIn(pending["draft"]["suggested_action"], ("supersede", "merge", "keep", "review"))
        self.assertTrue(pending["draft"]["basis"])
        self.assertIn(pending["draft"]["reviewer_kind"], ("llm", "human", "rule"))
        self.assertGreaterEqual(pending["draft"]["confidence"], 0.0)
        self.assertTrue(pending["draft"]["reviewed_at"])
        merged_group = next(group for group in report["groups"] if group["status"] == "merged")
        self.assertTrue(merged_group["rollback_pointers"])
        self.assertIsNotNone(merged_group["rollback_pointers"][0]["op_id"])
        superseded_group = next(group for group in report["groups"] if group["status"] == "superseded")
        self.assertTrue(superseded_group["rollback_pointers"])
        kept_group = next(group for group in report["groups"] if group["status"] == "kept")
        self.assertIn(kept["node_id"], kept_group["node_ids"])

        report_path = Path(report["report_json"])
        report_md = Path(report["report_md"])
        draft_path = Path(report["draft_file"])
        self.assertTrue(report_path.exists())
        self.assertTrue(report_md.exists())
        self.assertTrue(draft_path.exists())
        self.assertTrue(report_path.is_relative_to(self.data_root))
        self.assertEqual(report["draft_group_count"], 1)
        self.assertEqual(report["pending_group_ids"], [pending["group_id"]])
        stored_report = json.loads(report_path.read_text(encoding="utf-8"))
        self.assertEqual(stored_report["stats"], stats)
        self.assertEqual(stored_report["read_only"]["equal"], True)
        self.assertNotIn("待判正文一独立断言内容。", report_path.read_text(encoding="utf-8"))
        self.assertNotIn("待判正文一独立断言内容。", report_md.read_text(encoding="utf-8"))
        draft = json.loads(draft_path.read_text(encoding="utf-8"))
        self.assertEqual(draft["group_count"], 1)
        draft_group = draft["groups"][0]
        self.assertEqual(draft_group["title"], "待判标题")
        for decision in draft_group["decisions"]:
            for key in ("basis", "reviewer_kind", "confidence", "reviewed_at"):
                self.assertIn(key, decision)
            self.assertTrue(decision["basis"])
            self.assertIn(decision["reviewer_kind"], ("llm", "human", "rule"))
            self.assertIsInstance(decision["confidence"], (int, float))
            self.assertTrue(decision["reviewed_at"])
        # pending groups are NOT auto-merged by the patrol: no new nodes/edges/ops
        self.assertEqual(self.engine.nodes.count(), nodes_before)
        self.assertEqual(len(self.engine.edges.list()), edges_before)
        self.assertEqual(len(self.engine.relation_ops.list(action="merge")), 1)
        # state file advanced
        state = json.loads((self.data_root / "patrol" / "patrol-state.json").read_text(encoding="utf-8"))
        self.assertEqual(state["last_run_at"], iso(now))
        self.assertEqual(state["run_count"], 1)
        self.assertEqual(state["interval_days"], 7)

        # second run: cumulative stats stay, weekly window resets to the new week
        report2 = self.patrol.run(
            trigger="manual", now=now + timedelta(days=8), reason="下一周巡检"
        )
        self.assertEqual(report2["stats"]["pending_total"], 1)
        self.assertEqual(report2["stats"]["merged_total"], 1)
        self.assertEqual(report2["stats"]["weekly_new_groups"], 0)
        self.assertEqual(report2["stats"]["weekly_merged"], 0)
        self.assertNotEqual(report2["report_json"], report["report_json"])
        self.assertEqual(self.engine.nodes.count(), nodes_before)
        self.assertEqual(len(self.engine.edges.list()), edges_before)

    def test_report_dir_template_is_configurable_and_external(self):
        custom = self.data_root / "custom-reports"
        self.fx.set_params({"dup_check.report_dir": "{data_root}/custom-reports"})
        self.assertEqual(self.patrol.report_dir(), custom)
        self.insert("模板标题", "模板主题独立断言正文一。")
        self.insert("模板标题", "模板主题独立断言正文二。")
        report = self.patrol.run(trigger="manual", now=datetime(2030, 2, 1, tzinfo=timezone.utc))
        self.assertTrue(Path(report["report_json"]).is_relative_to(custom))
        self.assertTrue(Path(report["draft_file"]).is_relative_to(custom))
        self.assertTrue((custom / "patrol-state.json").exists())
        self.assertTrue((custom / "patrol-audit.jsonl").exists())

    def test_report_dir_data_root_required_when_template_used(self):
        patrol = TitlePatrolService(self.engine, self.fx.store, data_root=None)
        with self.assertRaises(PatrolError) as ctx:
            patrol.report_dir()
        self.assertEqual(ctx.exception.code, "E_PATROL_DATA_ROOT_REQUIRED")


if __name__ == "__main__":
    unittest.main()
