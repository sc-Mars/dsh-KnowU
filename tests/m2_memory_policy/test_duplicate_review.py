"""v5.1 judgment drafts, controlled duplicate review batches, manifest and rollback (5748)."""

from __future__ import annotations

import hashlib
import json
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path

from m1_memory_core.storage import Actor, ArchiveAudit, NodeCreate, NodePatch
from m2_memory_policy.duplicates import DuplicateReviewError, DuplicateReviewService

from .write_test_support import EVT, PTR, BankFixture, base_request, bind_scene, make_actor


class DuplicateReviewTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="knowu-dupreview-")
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.fx = BankFixture(self.root / "appdata")
        self.addCleanup(self.fx.close)
        self.engine = self.fx.engine
        self.service = self.fx.service
        self.actor = make_actor()
        self.scene_id = bind_scene(self.engine)
        self.relation_ops = self.fx.relation_ops
        self.data_root = self.root / "appdata" / "data"
        self.output_root = self.root / "batches"
        self.review = DuplicateReviewService(
            self.engine,
            self.fx.store,
            relation_ops=self.relation_ops,
            data_root=self.data_root,
            output_dir=self.output_root,
        )

    # ------------------------------------------------------------------ helpers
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

    def archive(self, node_id: str) -> None:
        operation_id = self.engine.id_factory.new("op")
        ctx = self.engine.issue_context(
            operation_id=operation_id, actor=Actor("migration", "migration:test")
        )
        self.engine.nodes.archive(
            node_id,
            ctx,
            ArchiveAudit(batch_id="test-archive", operation_id=operation_id, reason_code="fixture"),
        )

    def rename(self, node_id: str, title: str) -> None:
        node = self.engine.nodes.get(node_id)
        ctx = self.engine.issue_context(
            operation_id=self.engine.id_factory.new("op"), actor=self.actor
        )
        self.engine.nodes.update(node_id, NodePatch(title=title), node.revision, ctx)

    def decision(self, card_id, action, title, **extra):
        data = {
            "card_id": card_id,
            "action": action,
            "title": title,
            "basis": f"判读依据：{action} {card_id}",
            "reviewer_kind": "llm",
            "reviewer": "llm:test",
            "confidence": 0.9,
            "reviewed_at": "2027-01-01T00:00:00Z",
        }
        data.update(extra)
        return data

    def judgment(self, groups):
        return {"groups": groups}

    def counts(self):
        return self.engine.nodes.count(), len(self.engine.edges.list()), len(self.engine.relation_ops.list())

    # ------------------------------------------------------------------ tests
    def test_judgment_draft_fields_are_complete_and_read_only(self):
        self.insert("草稿标题", "草稿正文第一种独立断言内容。")
        self.insert("草稿标题", "草稿正文第二种独立断言内容，明显不同。")
        before = self.counts()
        draft = self.review.judgment_draft()
        self.assertEqual(self.counts(), before)
        self.assertTrue(draft["read_only"])
        self.assertEqual(draft["group_count"], 1)
        group = draft["groups"][0]
        for key in ("group_id", "scene_id", "title", "suggested_action", "basis", "reviewer_kind", "confidence", "reviewed_at", "node_ids", "cards", "decisions"):
            self.assertIn(key, group)
        self.assertIn(group["suggested_action"], ("supersede", "merge", "keep", "review"))
        self.assertTrue(group["basis"])
        self.assertEqual(group["reviewer_kind"], "rule")
        self.assertIsInstance(group["confidence"], float)
        self.assertTrue(group["reviewed_at"])
        self.assertEqual(len(group["cards"]), 2)
        for card in group["cards"]:
            self.assertIn(card["suggested_action"], ("supersede", "merge", "keep", "review"))
            self.assertTrue(card["basis"])
            self.assertIn(card["reviewer_kind"], ("llm", "human", "rule"))
            self.assertGreaterEqual(card["confidence"], 0.0)
            self.assertTrue(card["reviewed_at"])
        for decision in group["decisions"]:
            for key in ("basis", "reviewer_kind", "confidence", "reviewed_at"):
                self.assertIn(key, decision)
        filtered = self.review.judgment_draft(group_ids=[group["group_id"]])
        self.assertEqual(filtered["group_count"], 1)
        empty = self.review.judgment_draft(group_ids=["dupg-missing"])
        self.assertEqual(empty["group_count"], 0)

    def test_review_validation_rejects_missing_basis_kind_confidence(self):
        a = self.insert("校验标题", "校验正文第一种独立断言内容。")
        b = self.insert("校验标题", "校验正文第二种独立断言内容。")
        before = self.counts()
        base = self.decision(b, "review", "校验标题")
        for field in ("basis", "reviewer_kind", "confidence"):
            broken = dict(base)
            broken.pop(field)
            with self.subTest(field=field):
                with self.assertRaises(DuplicateReviewError) as ctx:
                    self.review.preview_review({"judgment": self.judgment([{"group_id": "v", "title": "校验标题", "decisions": [broken]}])})
                self.assertEqual(ctx.exception.code, "E_RELATION_REVIEW_FIELDS_REQUIRED")
                self.assertIn(field, ctx.exception.details["missing"])
        invalid_kind = dict(base, reviewer_kind="robot")
        with self.assertRaises(DuplicateReviewError) as ctx:
            self.review.preview_review({"judgment": self.judgment([{"group_id": "v", "title": "校验标题", "decisions": [invalid_kind]}])})
        self.assertEqual(ctx.exception.code, "E_RELATION_REVIEW_FIELDS_REQUIRED")
        missing_target = self.decision(b, "supersede", "校验标题")
        with self.assertRaises(DuplicateReviewError) as ctx:
            self.review.preview_review({"judgment": self.judgment([{"group_id": "v", "title": "校验标题", "decisions": [missing_target]}])})
        self.assertEqual(ctx.exception.code, "E_JUDGMENT_INVALID")
        self.assertEqual(self.counts(), before)
        self.assertEqual(self.engine.relation_ops.get(a), None)

    def test_preview_skips_archived_renamed_review_missing_target_and_rollback(self):
        good_old = self.insert("校验标题", "校验旧结论第一种独立断言正文。")
        archived_old = self.insert("校验标题", "校验旧结论第二种独立断言正文。")
        renamed_old = self.insert("校验标题", "校验旧结论第三种独立断言正文。")
        target = self.insert("校验标题", "校验最新结论独立断言正文。")
        review_card = self.insert("校验标题", "校验待复核独立断言正文。")
        keep_card = self.insert("校验标题", "校验保留独立断言正文。")
        missing_src = self.insert("校验标题", "校验缺目标独立断言正文。")
        self.archive(archived_old)
        self.rename(renamed_old, "改题后的标题")
        decisions = [
            self.decision(good_old, "supersede", "校验标题", target_node_id=target),
            self.decision(archived_old, "supersede", "校验标题", target_node_id=target),
            self.decision(renamed_old, "supersede", "校验标题", target_node_id=target),
            self.decision(review_card, "review", "校验标题"),
            self.decision(keep_card, "keep", "校验标题"),
            self.decision(missing_src, "supersede", "校验标题", target_node_id="node:missing"),
        ]
        params = {"judgment": self.judgment([{"group_id": "verify", "title": "校验标题", "decisions": decisions}])}
        before = self.counts()
        preview = self.review.preview_review(params)
        self.assertEqual(self.counts(), before)
        self.assertTrue(preview["ok"])
        self.assertEqual(preview["status"], "preview")
        self.assertEqual(preview["planned"], 2)
        self.assertEqual(preview["planned_nodes"], 3)
        self.assertEqual(preview["planned_edges"], 1)
        self.assertEqual(preview["review_count"], 1)
        self.assertTrue(preview["confirm_token"])
        planned_actions = sorted(item["action"] for item in preview["plan"])
        self.assertEqual(planned_actions, ["keep", "supersede"])
        skipped_reasons = {item["reason"] for item in preview["skipped"]}
        self.assertTrue({"node_archived", "title_changed", "review", "target_missing"}.issubset(skipped_reasons))
        self.assertEqual(preview["skipped_count"], len(preview["skipped"]))
        skipped_by_card = {item["card_id"]: item["reason"] for item in preview["skipped"]}
        self.assertEqual(skipped_by_card[archived_old], "node_archived")
        self.assertEqual(skipped_by_card[renamed_old], "title_changed")
        self.assertEqual(skipped_by_card[review_card], "review")
        self.assertEqual(skipped_by_card[missing_src], "target_missing")

        # confirmation is required; wrong token is rejected with zero changes
        with self.assertRaises(DuplicateReviewError) as ctx:
            self.review.apply_review(params, confirm=False, confirm_token=preview["confirm_token"], confirmed_by="user:alice")
        self.assertEqual(ctx.exception.code, "E_RELATION_CONFIRMATION_REQUIRED")
        with self.assertRaises(DuplicateReviewError) as ctx:
            self.review.apply_review(params, confirm=True, confirm_token="preview:missing.bad", confirmed_by="user:alice")
        self.assertEqual(ctx.exception.code, "E_RELATION_CONFIRM_TOKEN_INVALID")
        self.assertEqual(self.counts(), before)

        applied = self.review.apply_review(
            params, confirm=True, confirm_token=preview["confirm_token"], confirmed_by="user:alice"
        )
        self.assertEqual(applied["status"], "applied")
        self.assertEqual(applied["planned"], 2)
        self.assertEqual(applied["written"], 2)
        self.assertEqual(applied["edges"], 1)
        self.assertEqual(applied["skipped_count"], preview["skipped_count"])
        self.assertTrue(all(applied["reconciliation"][key] for key in ("planned_matches_manifest", "written_matches_manifest", "edges_matches_manifest", "skipped_matches_manifest")))
        self.assertEqual(self.engine.nodes.get(good_old).status, "active")
        self.assertEqual(self.engine.nodes.effective_status(good_old), "superseded")
        self.assertEqual(self.engine.nodes.effective_status(target), "active")
        self.assertEqual(self.engine.nodes.effective_status(review_card), "active")
        self.assertEqual(self.engine.nodes.get(keep_card).status, "active")
        self.assertEqual(self.engine.nodes.get(keep_card).revision, 1)
        self.assertEqual(self.engine.nodes.count(), before[0])
        self.assertEqual(len(self.engine.edges.list()), before[1] + 1)
        manifest_path = Path(applied["manifest_file"])
        rollback_path = Path(applied["rollback_file"])
        self.assertTrue(manifest_path.exists())
        self.assertTrue(rollback_path.exists())
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        self.assertEqual(manifest["planned"], applied["planned"])
        self.assertEqual(manifest["written"], applied["written"])
        self.assertEqual(manifest["edges"], applied["edges"])
        self.assertEqual(manifest["skipped_count"], applied["skipped_count"])
        self.assertEqual(manifest["skipped"], applied["skipped"])
        self.assertEqual(manifest["rollback_sha256"], hashlib.sha256(rollback_path.read_bytes()).hexdigest())
        self.assertEqual(manifest["rollback_sha256"], applied["rollback_sha256"])
        self.assertEqual(manifest["review_count"], 1)
        ops = self.engine.relation_ops.list(batch_id=applied["batch_id"])
        by_action = {op.action: op for op in ops}
        self.assertEqual(set(by_action), {"supersede", "keep", "review"})
        self.assertEqual(by_action["supersede"].basis, "判读依据：supersede " + good_old)
        self.assertEqual(by_action["supersede"].reviewer_kind, "llm")
        self.assertEqual(by_action["supersede"].confidence, 0.9)
        self.assertEqual(by_action["supersede"].batch_id, applied["batch_id"])
        self.assertEqual(by_action["supersede"].manifest_ref, applied["manifest_file"])
        self.assertEqual(by_action["review"].basis, "判读依据：review " + review_card)
        self.assertEqual(by_action["review"].reviewer_kind, "llm")
        self.assertIsNotNone(by_action["review"].confidence)
        self.assertEqual(by_action["keep"].basis, "判读依据：keep " + keep_card)

        # rollback file tampering is rejected before any change
        original_rollback = rollback_path.read_bytes()
        try:
            rollback_path.write_bytes(original_rollback + b" ")
            with self.assertRaises(DuplicateReviewError) as ctx:
                self.review.rollback(manifest_file=str(manifest_path), apply_changes=True, confirmed_by="user:alice")
            self.assertEqual(ctx.exception.code, "E_ROLLBACK_FILE_INVALID")
        finally:
            rollback_path.write_bytes(original_rollback)

        dry = self.review.rollback(manifest_file=str(manifest_path), apply_changes=False)
        self.assertTrue(dry["dry_run"])
        self.assertEqual([item["status"] for item in dry["planned"]].count("planned"), 1)
        self.assertEqual(self.engine.nodes.effective_status(good_old), "superseded")
        rolled = self.review.rollback(
            manifest_file=str(manifest_path), apply_changes=True, confirmed_by="user:alice", reason="批次复核回滚"
        )
        self.assertEqual(rolled["status"], "applied")
        self.assertEqual(rolled["rolled_back"], 1)
        self.assertEqual(rolled["failed"], 0)
        self.assertEqual(self.engine.nodes.effective_status(good_old), "active")
        self.assertEqual(self.engine.nodes.get(target).status, "active")
        self.assertEqual(self.engine.nodes.count(), before[0])
        edge = self.engine.edges.list(edge_type="supersede")
        self.assertEqual(len(edge), 1)
        self.assertEqual(self.engine.edges.effective_state(edge[0].id), "revoked")
        again = self.review.rollback(manifest_file=str(manifest_path), apply_changes=True, confirmed_by="user:alice")
        self.assertEqual(again["already_rolled_back"], 1)
        self.assertEqual(again["rolled_back"], 0)
        self.assertEqual(len(self.engine.relation_ops.list(action="rollback", rollback_of_op_id=by_action["supersede"].op_id)), 1)

    def test_apply_skips_target_archived_after_preview(self):
        old = self.insert("迟变标题", "迟变旧结论独立断言正文。")
        target = self.insert("迟变标题", "迟变新结论独立断言正文。")
        params = {
            "judgment": self.judgment(
                [
                    {
                        "group_id": "late",
                        "title": "迟变标题",
                        "decisions": [self.decision(old, "supersede", "迟变标题", target_node_id=target)],
                    }
                ]
            )
        }
        preview = self.review.preview_review(params)
        self.assertEqual(preview["planned"], 1)
        self.archive(target)
        nodes_before = self.engine.nodes.count()
        applied = self.review.apply_review(
            params, confirm=True, confirm_token=preview["confirm_token"], confirmed_by="user:alice"
        )
        self.assertEqual(applied["status"], "applied")
        self.assertEqual(applied["planned"], 1)
        self.assertEqual(applied["written"], 0)
        self.assertEqual(applied["edges"], 0)
        self.assertEqual(applied["skipped_exec"][0]["reason"], "target_archived")
        self.assertTrue(all(applied["reconciliation"][key] for key in ("planned_matches_manifest", "written_matches_manifest", "edges_matches_manifest", "skipped_matches_manifest")))
        self.assertEqual(self.engine.nodes.count(), nodes_before)
        self.assertEqual(self.engine.edges.list(), ())

    def test_legal_zero_judgment_empty_report(self):
        before = self.counts()
        empty_file = self.root / "empty-judgment.json"
        empty_file.write_text(json.dumps({"groups": []}), encoding="utf-8")
        preview = self.review.preview_review({"judgment_file": str(empty_file)})
        self.assertEqual(preview["status"], "preview")
        self.assertEqual(preview["planned"], 0)
        self.assertEqual(preview["skipped_count"], 0)
        self.assertTrue(preview["confirm_token"])
        applied = self.review.apply_review(
            {"judgment_file": str(empty_file)},
            confirm=True,
            confirm_token=preview["confirm_token"],
            confirmed_by="user:alice",
        )
        self.assertEqual(applied["ok"], True)
        self.assertEqual(applied["status"], "applied")
        self.assertEqual(applied["planned"], 0)
        self.assertEqual(applied["written"], 0)
        self.assertEqual(applied["edges"], 0)
        self.assertEqual(applied["skipped"], [])
        self.assertEqual(applied["review_count"], 0)
        self.assertTrue(all(applied["reconciliation"][key] for key in ("planned_matches_manifest", "written_matches_manifest", "edges_matches_manifest", "skipped_matches_manifest")))
        manifest = json.loads(Path(applied["manifest_file"]).read_text(encoding="utf-8"))
        self.assertEqual(manifest["planned"], 0)
        self.assertEqual(manifest["written"], 0)
        self.assertEqual(Path(applied["rollback_file"]).read_text(encoding="utf-8"), "")
        rolled = self.review.rollback(
            manifest_file=applied["manifest_file"], apply_changes=True, confirmed_by="user:alice"
        )
        self.assertEqual(rolled["status"], "applied")
        self.assertEqual(rolled["rows_total"], 0)
        self.assertEqual(self.counts(), before)

    def test_batch_merge_limit_manifest_rollback_and_no_source_copy(self):
        a1 = self.insert("合并批一", "合并批一旧结论第一种独立断言正文。")
        a2 = self.insert("合并批一", "合并批一旧结论第二种独立断言正文。")
        b1 = self.insert("合并批二", "合并批二旧结论第一种独立断言正文。")
        b2 = self.insert("合并批二", "合并批二旧结论第二种独立断言正文。")
        self.fx.set_params({"maintenance.batch_max_nodes": 2})
        result_one = {"title": "合并批一", "content": "合并批一合并后的新正文断言内容。"}
        result_two = {"title": "合并批二", "content": "合并批二合并后的新正文断言内容。"}
        judgment = self.judgment(
            [
                {
                    "group_id": "g1",
                    "title": "合并批一",
                    "decisions": [
                        self.decision(a1, "merge", "合并批一", source_node_ids=[a1, a2], result=result_one)
                    ],
                },
                {
                    "group_id": "g2",
                    "title": "合并批二",
                    "decisions": [
                        self.decision(b1, "merge", "合并批二", source_node_ids=[b1, b2], result=result_two)
                    ],
                },
            ]
        )
        params = {"judgment": judgment}
        preview = self.review.preview_review(params)
        self.assertEqual(preview["planned"], 1)
        self.assertEqual(preview["planned_nodes"], 2)
        self.assertEqual(preview["planned_edges"], 2)
        self.assertEqual([item["reason"] for item in preview["skipped"]], ["batch_limit_exceeded"])
        nodes_before = self.engine.nodes.count()
        applied = self.review.apply_review(
            params, confirm=True, confirm_token=preview["confirm_token"], confirmed_by="user:alice"
        )
        self.assertEqual(applied["status"], "applied")
        self.assertEqual(applied["planned"], 1)
        self.assertEqual(applied["written"], 1)
        self.assertEqual(applied["edges"], 2)
        self.assertEqual(applied["merged"], 1)
        self.assertEqual(applied["skipped_count"], 1)
        self.assertEqual(self.engine.nodes.count(), nodes_before + 1)
        self.assertEqual(self.engine.nodes.get(a1).status, "archived")
        self.assertEqual(self.engine.nodes.get(a2).status, "archived")
        self.assertEqual(self.engine.nodes.get(b1).status, "active")
        self.assertEqual(self.engine.nodes.get(b2).status, "active")
        result_id = applied["items"][0]["result_node_id"]
        result_node = self.engine.nodes.get(result_id)
        self.assertEqual(result_node.status, "active")
        self.assertEqual(result_node.title, "合并批一")
        self.assertEqual(result_node.source_kind, "user_confirmed")
        self.assertNotIn(PTR, list(result_node.source_refs))
        self.assertNotIn(PTR, list(result_node.evidence))
        self.assertNotIn(EVT, list(result_node.source_refs))
        self.assertNotIn(EVT, list(result_node.evidence))
        self.assertIsNone(result_node.reference_text)
        self.assertEqual(list(result_node.reference_pointers), [])
        self.assertEqual(list(result_node.original_index_refs), [])
        merge_op = self.engine.relation_ops.get(applied["items"][0]["op_id"])
        self.assertEqual(merge_op.action, "merge")
        self.assertEqual(merge_op.batch_id, applied["batch_id"])
        self.assertEqual(merge_op.manifest_ref, applied["manifest_file"])
        self.assertEqual(list(merge_op.source_node_ids), [a1, a2])
        self.assertTrue(all(applied["reconciliation"][key] for key in ("planned_matches_manifest", "written_matches_manifest", "edges_matches_manifest", "skipped_matches_manifest")))
        manifest = json.loads(Path(applied["manifest_file"]).read_text(encoding="utf-8"))
        self.assertEqual(manifest["planned"], 1)
        self.assertEqual(manifest["written"], 1)
        self.assertEqual(manifest["edges"], 2)
        self.assertEqual(manifest["skipped_count"], 1)
        self.assertEqual(manifest["items"][0]["status"], "written")
        self.assertEqual(manifest["items"][0]["action"], "merge")
        self.assertEqual(len(manifest["items"][0]["edge_ids"]), 2)
        rollback_path = Path(applied["rollback_file"])
        self.assertEqual(manifest["rollback_sha256"], hashlib.sha256(rollback_path.read_bytes()).hexdigest())
        rows = [json.loads(line) for line in rollback_path.read_text(encoding="utf-8").splitlines() if line.strip()]
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["action"], "merge")
        self.assertEqual(rows[0]["op_id"], applied["items"][0]["op_id"])

        dry = self.review.rollback(rollback_file=str(rollback_path), apply_changes=False)
        self.assertTrue(dry["dry_run"])
        self.assertEqual(dry["planned_count"], 1)
        self.assertEqual(self.engine.nodes.get(a1).status, "archived")
        rolled = self.review.rollback(
            batch_id=applied["batch_id"], apply_changes=True, confirmed_by="user:alice", reason="撤销合并批"
        )
        self.assertEqual(rolled["status"], "applied")
        self.assertEqual(rolled["rolled_back"], 1)
        self.assertEqual(rolled["failed"], 0)
        self.assertEqual(self.engine.nodes.get(a1).status, "active")
        self.assertEqual(self.engine.nodes.get(a2).status, "active")
        self.assertEqual(self.engine.nodes.get(result_id).status, "archived")
        self.assertEqual(self.engine.nodes.count(), nodes_before + 1)
        for edge in self.engine.edges.list(edge_type="supersede"):
            self.assertEqual(self.engine.edges.effective_state(edge.id), "revoked")
        rollback_op = self.engine.relation_ops.get(rolled["results"][0]["rollback_op_id"])
        self.assertEqual(rollback_op.action, "rollback")
        self.assertEqual(rollback_op.batch_id, applied["batch_id"])
        self.assertEqual(rollback_op.manifest_ref, applied["manifest_file"])

    def test_sampling_low_agreement_stops_and_threshold_is_configurable(self):
        cards = []
        for index in range(1, 4):
            title = f"抽样主题{index}"
            left = self.insert(title, f"抽样主题{index}旧结论第一种独立断言正文。")
            right = self.insert(title, f"抽样主题{index}新结论独立断言正文。")
            cards.append((title, left, right))
        groups = []
        for index, (title, left, right) in enumerate(cards, start=1):
            groups.append(
                {
                    "group_id": f"s-g{index}",
                    "title": title,
                    "decisions": [
                        self.decision(left, "keep", title),
                        self.decision(right, "keep", title),
                    ],
                }
            )
        judgment = self.judgment(groups)
        now = "2027-01-01T00:00:00Z"
        human_reviews = [
            {"group_id": "s-g1", "action": "keep", "reviewer": "human:r1", "reviewed_at": now},
            {"group_id": "s-g2", "action": "supersede", "reviewer": "human:r2", "reviewed_at": now},
            {"group_id": "s-g3", "action": "review", "reviewer": "human:r3", "reviewed_at": now},
        ]
        before = self.counts()
        stopped = self.review.preview_review(
            {"judgment": judgment, "human_reviews": human_reviews}
        )
        self.assertEqual(stopped["status"], "stopped")
        self.assertFalse(stopped["ok"])
        self.assertEqual(stopped["reason_code"], "low_review_agreement")
        self.assertTrue(stopped["stop_rejudgment"])
        self.assertIsNone(stopped["confirm_token"])
        sampling = stopped["sampling"]
        self.assertTrue(sampling["performed"])
        self.assertEqual(sampling["sample_groups"], 3)
        self.assertAlmostEqual(sampling["agreement"], 1 / 3, places=5)
        self.assertEqual(sampling["agreement_threshold"], 0.8)
        self.assertFalse(sampling["passed"])
        self.assertEqual(sampling["samples"][0]["human_action"], "keep")
        self.assertEqual(sampling["samples"][0]["reviewer"], "human:r1")
        self.assertEqual(sampling["samples"][0]["reviewed_at"], now)
        sample_audit = self.output_root / "review-samples.jsonl"
        self.assertTrue(sample_audit.exists())
        rows = [json.loads(line) for line in sample_audit.read_text(encoding="utf-8").splitlines() if line.strip()]
        self.assertEqual(rows[-1]["passed"], False)
        self.assertTrue(rows[-1]["samples"][0]["reviewer"])
        self.assertEqual(self.counts(), before)
        self.assertFalse(any(self.output_root.glob("dup-batch-*")))

        # missing reviewer/time in human_reviews is rejected
        with self.assertRaises(DuplicateReviewError) as ctx:
            self.review.preview_review(
                {
                    "judgment": judgment,
                    "human_reviews": [{"group_id": "s-g1", "action": "keep"}],
                }
            )
        self.assertEqual(ctx.exception.code, "E_REVIEW_SAMPLE_INVALID")

        # lowering the threshold lets the same judgment through (configurable)
        self.fx.set_params({"dup_check.review_agreement_threshold": 0.3})
        passed = self.review.preview_review({"judgment": judgment, "human_reviews": human_reviews})
        self.assertEqual(passed["status"], "preview")
        self.assertTrue(passed["ok"])
        self.assertTrue(passed["confirm_token"])
        self.assertTrue(passed["sampling"]["passed"])
        self.assertAlmostEqual(passed["sampling"]["agreement"], 1 / 3, places=5)
        self.assertEqual(passed["sampling"]["agreement_threshold"], 0.3)

        # lowering sample_groups to 2 samples only the first two groups -> 1/2 < 0.8 stops
        self.fx.set_params(
            {"dup_check.review_agreement_threshold": 0.8, "dup_check.review_sample_groups": 2}
        )
        sampled_two = self.review.preview_review(
            {"judgment": judgment, "human_reviews": human_reviews}
        )
        self.assertEqual(sampled_two["status"], "stopped")
        self.assertEqual(sampled_two["sampling"]["sample_groups"], 2)
        self.assertEqual(len(sampled_two["sampling"]["samples"]), 2)
        self.assertAlmostEqual(sampled_two["sampling"]["agreement"], 0.5, places=5)

        # sample_groups=0 disables sampling
        self.fx.set_params({"dup_check.review_sample_groups": 0, "dup_check.review_agreement_threshold": 0.8})
        no_sampling = self.review.preview_review({"judgment": judgment, "human_reviews": human_reviews})
        self.assertEqual(no_sampling["status"], "preview")
        self.assertFalse(no_sampling["sampling"]["performed"])
        self.assertEqual(no_sampling["sampling"]["reason"], "sample_groups_zero_or_no_groups")
        self.assertTrue(no_sampling["sampling"]["passed"])
        # and an all-agree review passes at the default threshold again
        self.fx.set_params({"dup_check.review_sample_groups": 20, "dup_check.review_agreement_threshold": 0.8})
        agree = [
            {"group_id": f"s-g{index}", "action": "keep", "reviewer": "human:r1", "reviewed_at": now}
            for index in (1, 2, 3)
        ]
        agreed = self.review.preview_review({"judgment": judgment, "human_reviews": agree})
        self.assertEqual(agreed["status"], "preview")
        self.assertEqual(agreed["sampling"]["agreement"], 1.0)

    def test_batch_keep_and_review_records_replay_and_token_errors(self):
        first = self.insert("保留复核", "保留复核第一种独立断言正文。")
        second = self.insert("保留复核", "保留复核第二种独立断言正文。")
        judgment = self.judgment(
            [
                {
                    "group_id": "kr",
                    "title": "保留复核",
                    "decisions": [
                        self.decision(first, "keep", "保留复核"),
                        self.decision(second, "review", "保留复核"),
                    ],
                }
            ]
        )
        params = {"judgment": judgment}
        preview = self.review.preview_review(params)
        self.assertEqual(preview["planned"], 1)
        self.assertEqual(preview["review_count"], 1)
        self.assertEqual(preview["skipped_count"], 1)
        self.assertEqual(preview["skipped"][0]["reason"], "review")
        before = self.counts()
        applied = self.review.apply_review(
            params, confirm=True, confirm_token=preview["confirm_token"], confirmed_by="user:alice"
        )
        self.assertEqual(applied["status"], "applied")
        self.assertEqual(applied["written"], 1)
        self.assertEqual(applied["kept"], 1)
        self.assertEqual(applied["edges"], 0)
        self.assertEqual(applied["review_count"], 1)
        self.assertEqual(applied["skipped_count"], 1)
        self.assertEqual(self.engine.nodes.get(first).revision, 1)
        self.assertEqual(self.engine.nodes.get(second).revision, 1)
        self.assertEqual(self.engine.nodes.count(), before[0])
        self.assertEqual(len(self.engine.edges.list()), before[1])
        ops = self.engine.relation_ops.list(batch_id=applied["batch_id"])
        self.assertEqual(sorted(op.action for op in ops), ["keep", "review"])
        self.assertEqual(len(self.engine.relation_ops.list()), before[2] + 2)
        manifest = json.loads(Path(applied["manifest_file"]).read_text(encoding="utf-8"))
        self.assertEqual(manifest["planned"], 1)
        self.assertEqual(manifest["written"], 1)
        self.assertEqual(manifest["edges"], 0)
        self.assertEqual(manifest["review_count"], 1)
        self.assertEqual(len(manifest["reviews"]), 1)

        replay = self.review.apply_review(
            params, confirm=True, confirm_token=preview["confirm_token"], confirmed_by="user:alice"
        )
        self.assertTrue(replay["idempotent_replay"])
        self.assertEqual(replay["batch_id"], applied["batch_id"])
        self.assertEqual(len(self.engine.relation_ops.list()), before[2] + 2)
        with self.assertRaises(DuplicateReviewError) as ctx:
            self.review.apply_review(
                {"judgment": self.judgment([])},
                confirm=True,
                confirm_token=preview["confirm_token"],
                confirmed_by="user:alice",
            )
        self.assertEqual(ctx.exception.code, "E_RELATION_CONFIRM_TOKEN_INVALID")

        # expired token is rejected
        expired_service = DuplicateReviewService(
            self.engine,
            self.fx.store,
            relation_ops=self.relation_ops,
            data_root=self.data_root,
            output_dir=self.root / "batches-expired",
            ttl_seconds=-1.0,
        )
        expired_preview = expired_service.preview_review(
            {"judgment": self.judgment([{"group_id": "empty", "title": "空", "decisions": []}])}
        )
        with self.assertRaises(DuplicateReviewError) as ctx:
            expired_service.apply_review(
                {"judgment": self.judgment([{"group_id": "empty", "title": "空", "decisions": []}])},
                confirm=True,
                confirm_token=expired_preview["confirm_token"],
                confirmed_by="user:alice",
            )
        self.assertEqual(ctx.exception.code, "E_RELATION_CONFIRM_TOKEN_INVALID")


if __name__ == "__main__":
    unittest.main()
