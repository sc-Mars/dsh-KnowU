"""Service integration tests against isolated temporary M1 memory banks."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from m1_memory_core.storage import RelatedDeltaSpec
from m2_memory_policy.write import (
    CHANNEL_EVIDENCE_REQUIRED_CODE,
    GATE_UNAVAILABLE_CODE,
    EDGE_VALIDATION_CODE,
    GateEvaluationError,
    PolicyError,
    WritePolicyService,
    compose_related_weight,
    evaluate_write,
)

from .write_test_support import EVT, PTR, BankFixture, base_request, bind_scene, make_actor


class WritePolicyServiceTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="knowu-write-service-")
        self.addCleanup(self._tmp.cleanup)
        self.fx = BankFixture(Path(self._tmp.name))
        self.addCleanup(self.fx.close)
        self.engine = self.fx.engine
        self.service = self.fx.service
        self.actor = make_actor()
        self.scene_id = bind_scene(self.engine)

    # ------------------------------------------------------------------ helpers
    def request(self, **overrides):
        data = {"scene_id": self.scene_id}
        data.update(overrides)
        return base_request(**data)

    def save_ok(self, title: str, body: str | None = None, **overrides) -> str:
        receipt = self.service.save(
            self.request(title=title, body=body or f"这是{title}的独立正文内容。", **overrides),
            actor=self.actor,
        )
        self.assertIn(receipt["decision"], ("allowed", "allowed_with_warnings"), receipt)
        self.assertIsNotNone(receipt["node_id"])
        return receipt["node_id"]

    def related(self, a_id: str, b_id: str, channel: str = "U", magnitude: float = 0.25, event_id: str = "seed"):
        ctx = self.engine.issue_context(
            operation_id=self.engine.id_factory.new("op"), actor=self.actor
        )
        deltas = []
        if magnitude:
            deltas.append(
                RelatedDeltaSpec(channel, "+", magnitude, [{"kind": "event", "event_id": event_id}])
            )
        return self.engine.edges.get_or_create_related(a_id, b_id, self.actor, ctx, initial_deltas=deltas)

    def channel_value(self, edge_id: str, channel: str) -> float:
        snap = self.engine.edges.get_snapshot(edge_id, self.engine.edge_params)
        self.assertIsNotNone(snap)
        return {"U": snap.u, "A": snap.a, "P": snap.p}[channel]

    # ------------------------------------------------------------------ persistence
    def test_save_persists_through_engine_and_returns_node_id(self):
        receipt = self.service.save(self.request(), actor=self.actor, operation_id="op:save-1")
        self.assertEqual(receipt["decision"], "allowed")
        self.assertTrue(receipt["ok"])
        self.assertEqual(receipt["stage_reached"], "persisted")
        node_id = receipt["node_id"]
        self.assertTrue(node_id)
        node = self.engine.nodes.get(node_id)
        self.assertIsNotNone(node)
        self.assertEqual(node.title, "标题甲")
        self.assertEqual(node.scene_id, self.scene_id)
        self.assertEqual(node.revision, 1)
        self.assertEqual(node.status, "active")
        self.assertEqual(node.source_kind, "agent")
        self.assertEqual(list(node.source_refs), [PTR])
        self.assertEqual(self.service.gate_health()["business_blocked_total"], 0)

    def test_evaluate_request_is_dry_run(self):
        before = self.engine.nodes.count()
        receipt = self.service.evaluate_request(self.request())
        self.assertEqual(receipt["decision"], "allowed")
        self.assertEqual(self.engine.nodes.count(), before)
        self.assertEqual(self.service.audit_log.events(), [])

    def test_exact_duplicate_block_existing_id_then_update_succeeds(self):
        a_id = self.save_ok("标题甲", body="这是一个可独立检索的结论内容。")
        count_before = self.engine.nodes.count()
        receipt = self.service.save(
            self.request(title="标题甲", body="这是一个可独立检索的结论内容。"),
            actor=self.actor,
            operation_id="op:exact-2",
        )
        self.assertEqual(receipt["decision"], "blocked")
        self.assertFalse(receipt["ok"])
        self.assertEqual(receipt["stage_reached"], "pre_write_gate")
        self.assertEqual(receipt["node_id"], None)
        details = receipt["error"]["details"]
        self.assertEqual(receipt["error"]["code"], "E_CARD_GATE_BLOCKED")
        self.assertEqual(details["reason_code"], "exact_duplicate")
        self.assertEqual(details["existing_node_id"], a_id)
        self.assertEqual(details["stage"], "pre_write_gate")
        self.assertEqual(details["rule_id"], "pre_write.exact_duplicate")
        self.assertEqual(details["suggestion"]["action"], "update_existing")
        self.assertEqual(details["duplicate_candidates"][0]["card_id"], a_id)
        self.assertEqual(self.engine.nodes.count(), count_before)
        unchanged = self.engine.nodes.get(a_id)
        self.assertEqual(unchanged.revision, 1)
        self.assertEqual(unchanged.body, "这是一个可独立检索的结论内容。")
        health = self.service.gate_health()
        self.assertEqual(health["business_blocked_total"], 1)
        self.assertEqual(health["fail_open_allowed_total"], 0)
        events = self.service.audit_log.events()
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]["kind"], "gate_blocked")
        self.assertEqual(events[0]["operation_id"], "op:exact-2")
        self.assertEqual(events[0]["error_code"], "E_CARD_GATE_BLOCKED")
        self.assertIsNone(events[0]["gate_error"])
        self.assertEqual(events[0]["rule_ids"], ["pre_write.exact_duplicate"])

        # update path excludes self and succeeds with expected_revision
        updated = self.service.update(
            a_id,
            {"body": "更新后的独立断言内容。"},
            expected_revision=1,
            actor=self.actor,
            operation_id="op:update-1",
        )
        self.assertEqual(updated["decision"], "allowed")
        self.assertEqual(updated["node_id"], a_id)
        node = self.engine.nodes.get(a_id)
        self.assertEqual(node.revision, 2)
        self.assertEqual(node.body, "更新后的独立断言内容。")
        self.assertEqual(node.title, "标题甲")
        self.assertEqual(self.service.gate_health()["business_blocked_total"], 1)

    def test_exact_warn_level_hot_reload_allows_and_existing_unchanged(self):
        a_id = self.save_ok("标题甲", body="这是一个可独立检索的结论内容。")
        self.fx.set_params({"gate.pre_write.exact_duplicate.level": "warn"})
        receipt = self.service.save(self.request(), actor=self.actor)
        self.assertEqual(receipt["decision"], "allowed_with_warnings")
        self.assertNotEqual(receipt["node_id"], a_id)
        self.assertTrue(any(item["reason_code"] == "exact_duplicate" and item["severity"] == "warn" for item in receipt["findings"]))
        self.assertEqual(self.engine.nodes.get(a_id).revision, 1)
        self.assertEqual(self.engine.nodes.count(), 3)  # scene anchor + A + new node

    def test_warn_to_block_config_change_applies_on_next_save(self):
        body = "四个字的标题"
        first = self.service.save(
            self.request(title="四个字的标题", body=body), actor=self.actor
        )
        self.assertIn(first["decision"], ("allowed", "allowed_with_warnings"))
        self.fx.set_params({"gate.quality.body_equals_title.level": "block"})
        before = self.engine.nodes.count()
        second = self.service.save(
            self.request(title="另一个五字标题", body="另一个五字标题"), actor=self.actor
        )
        self.assertEqual(second["decision"], "blocked")
        self.assertEqual(second["error"]["details"]["reason_code"], "body_equals_title")
        self.assertEqual(self.engine.nodes.count(), before)

    def test_warning_save_preserves_original_text_without_truncation(self):
        receipt = self.service.save(
            self.request(title="笔记", body="这是一个保留了原始字句的独立断言内容。"),
            actor=self.actor,
        )
        self.assertEqual(receipt["decision"], "allowed_with_warnings")
        node = self.engine.nodes.get(receipt["node_id"])
        self.assertEqual(node.title, "笔记")
        self.assertEqual(node.body, "这是一个保留了原始字句的独立断言内容。")
        self.assertTrue(any(item["reason_code"] == "title_generic" for item in receipt["findings"]))

    def test_parameter_source_failure_returns_structured_unavailable_zero_write(self):
        class BrokenSource:
            def get(self, key):
                raise RuntimeError("parameter source down")

        service = WritePolicyService(self.engine, BrokenSource())
        before = self.engine.nodes.count()
        receipt = service.save(self.request(), actor=self.actor)
        self.assertEqual(receipt["decision"], "blocked")
        self.assertEqual(receipt["error"]["code"], "E_GATE_UNAVAILABLE")
        self.assertEqual(receipt["error"]["details"]["reason_code"], "gate_unavailable")
        self.assertEqual(receipt["audit"]["gate_error"]["code"], "GATE_PARAMETERS_UNAVAILABLE")
        self.assertEqual(self.engine.nodes.count(), before)

    def test_same_title_keep_supersede_merge_engine_state(self):
        a_id = self.save_ok("标题甲", body="第一种独立断言内容。")
        before = self.engine.nodes.count()
        b_body = "第二种完全不同的断言内容。"
        blocked = self.service.save(
            self.request(title="标题甲", body=b_body), actor=self.actor
        )
        self.assertEqual(blocked["decision"], "blocked")
        self.assertEqual(blocked["error"]["details"]["reason_code"], "same_title_decision_required")
        self.assertTrue(blocked["requires_choice"])
        self.assertEqual(blocked["allowed_actions"], ["merge", "supersede", "keep"])
        self.assertTrue(blocked["needs_review"])
        self.assertEqual(blocked["same_title_count"], 1)
        self.assertEqual(blocked["duplicate_summary"]["same_title_count"], 1)
        self.assertEqual(set(blocked["duplicate_summary"]["action_meanings"]), {"merge", "supersede", "keep"})
        self.assertEqual(self.engine.nodes.count(), before)
        self.assertEqual(self.engine.nodes.get(a_id).revision, 1)
        self.assertEqual(self.engine.edges.list(edge_type="supersede"), ())

        merge_preview = self.service.save(
            self.request(
                title="标题甲",
                body=b_body,
                duplicate_decision={
                    "action": "merge",
                    "candidate_card_id": a_id,
                    "reason": "同标题合并确认",
                },
            ),
            actor=self.actor,
        )
        self.assertEqual(merge_preview["decision"], "allowed")
        self.assertEqual(merge_preview["status"], "preview")
        self.assertEqual(merge_preview["chosen_action"], "merge")
        self.assertIsNone(merge_preview["node_id"])
        self.assertTrue(merge_preview["confirm_token"])
        self.assertEqual(self.engine.nodes.count(), before)
        self.assertEqual(self.engine.edges.list(edge_type="supersede"), ())

        missing_token = self.service.save(
            self.request(
                title="标题甲",
                body=b_body,
                duplicate_decision={
                    "action": "merge",
                    "candidate_card_id": a_id,
                    "reason": "同标题合并确认",
                    "confirm": True,
                    "confirmed_by": "user:alice",
                },
            ),
            actor=self.actor,
        )
        self.assertEqual(missing_token["decision"], "blocked")
        self.assertEqual(missing_token["error"]["details"]["reason_code"], "confirmation_required")
        self.assertEqual(self.engine.nodes.count(), before)

        legacy = self.service.save(
            self.request(
                title="标题甲",
                body=b_body,
                duplicate_decision={
                    "action": "merge",
                    "candidate_card_id": a_id,
                    "keep_card_id": a_id,
                },
            ),
            actor=self.actor,
        )
        self.assertEqual(legacy["decision"], "blocked")
        self.assertEqual(legacy["error"]["details"]["reason_code"], "duplicate_decision_invalid")
        self.assertIn("keep_card_id", legacy["error"]["details"]["legacy_fields"])
        self.assertEqual(self.engine.nodes.count(), before)

        merge = self.service.save(
            self.request(
                title="标题甲",
                body=b_body,
                duplicate_decision={
                    "action": "merge",
                    "candidate_card_id": a_id,
                    "reason": "同标题合并确认",
                    "confirm": True,
                    "confirm_token": merge_preview["confirm_token"],
                    "confirmed_by": "user:alice",
                },
            ),
            actor=self.actor,
        )
        self.assertEqual(merge["decision"], "allowed", merge)
        self.assertEqual(merge["status"], "applied")
        self.assertEqual(merge["chosen_action"], "merge")
        result_id = merge["result_node_id"]
        self.assertEqual(merge["archived_node_ids"], [a_id])
        self.assertEqual(len(merge["supersede_edges"]), 1)
        self.assertEqual(merge["supersede_edges"][0]["from"], a_id)
        self.assertEqual(merge["supersede_edges"][0]["to"], result_id)
        self.assertEqual(self.engine.nodes.count(), before + 1)
        old_node = self.engine.nodes.get(a_id)
        new_node = self.engine.nodes.get(result_id)
        self.assertEqual(old_node.status, "archived")
        self.assertEqual(new_node.status, "active")
        self.assertEqual(new_node.source_kind, "user_confirmed")
        self.assertEqual(new_node.title, "标题甲")
        self.assertEqual(
            list(new_node.source_refs),
            [{"kind": "event", "event_id": f"relation_op:{merge['operation_id']}"}, PTR],
        )
        self.assertNotIn(PTR, list(new_node.evidence))
        self.assertEqual(new_node.reference_text, None)
        merge_record = self.engine.relation_ops.get(merge["operation_id"])
        self.assertIsNotNone(merge_record)
        self.assertEqual(merge_record.action, "merge")
        self.assertEqual(merge_record.source_node_ids, (a_id,))
        merge_rollback_preview = self.fx.relation_ops.preview_rollback(merge["operation_id"])
        merged_rollback = self.fx.relation_ops.apply_rollback(
            merge["operation_id"],
            confirm_token=merge_rollback_preview["confirm_token"],
            confirm=True,
            confirmed_by="user:alice",
        )
        self.assertEqual(merged_rollback["status"], "applied")
        self.assertEqual(self.engine.nodes.get(a_id).status, "active")
        self.assertEqual(self.engine.nodes.get(result_id).status, "archived")
        self.assertEqual(self.engine.edges.effective_state(merge["supersede_edges"][0]["edge_id"]), "revoked")

        a2_id = self.save_ok("标题乙", body="第一种独立断言内容。")
        before = self.engine.nodes.count()
        invalid = self.service.save(
            self.request(
                title="标题乙",
                body=b_body,
                duplicate_decision={"action": "keep", "candidate_card_id": "node:missing"},
            ),
            actor=self.actor,
        )
        self.assertEqual(invalid["decision"], "blocked")
        self.assertEqual(invalid["error"]["details"]["reason_code"], "duplicate_decision_invalid")
        self.assertEqual(self.engine.nodes.count(), before)

        kept = self.service.save(
            self.request(
                title="标题乙",
                body=b_body,
                duplicate_decision={"action": "keep", "candidate_card_id": a2_id, "reason": "并存"},
            ),
            actor=self.actor,
        )
        self.assertEqual(kept["decision"], "allowed")
        self.assertEqual(kept["chosen_action"], "keep")
        self.assertEqual(kept["keep_title"], "标题乙（区分1）")
        keep_id = kept["node_id"]
        self.assertNotEqual(keep_id, a2_id)
        self.assertEqual(self.engine.nodes.get(keep_id).title, "标题乙（区分1）")
        self.assertEqual(self.engine.nodes.get(a2_id).title, "标题乙")
        self.assertEqual(self.engine.nodes.count(), before + 1)
        self.assertEqual(self.engine.edges.list(edge_type="supersede", status="active"), ())
        self.assertEqual(self.engine.nodes.get(a2_id).revision, 1)
        self.assertEqual(self.engine.nodes.get(a2_id).status, "active")
        self.assertEqual(self.engine.nodes.effective_status(keep_id), "active")
        keep_ops = [op for op in self.engine.relation_ops.list(action="keep")]
        self.assertEqual(len(keep_ops), 1)
        self.assertEqual(keep_ops[0].op_id, kept["relation_op_id"])
        self.assertEqual(keep_ops[0].basis, "并存")
        self.assertEqual(list(keep_ops[0].source_node_ids), [a2_id])
        self.assertEqual(list(keep_ops[0].target_node_ids), [keep_id])

        bad_keep = self.service.save(
            self.request(
                title="标题乙",
                body="第三种独立断言内容。",
                duplicate_decision={
                    "action": "keep",
                    "candidate_card_id": a2_id,
                    "keep_title": "标题乙",
                },
            ),
            actor=self.actor,
        )
        self.assertEqual(bad_keep["decision"], "blocked")
        self.assertEqual(bad_keep["error"]["details"]["reason_code"], "duplicate_decision_invalid")
        self.assertEqual(bad_keep["error"]["details"]["field"], "keep_title")
        self.assertEqual(self.engine.nodes.count(), before + 1)

        c_body = "第三种独立断言内容。"
        superseded = self.service.save(
            self.request(
                title="标题乙",
                body=c_body,
                duplicate_decision={
                    "action": "supersede",
                    "candidate_card_id": a2_id,
                    "reason": "旧结论过时",
                    "evidence": [EVT],
                },
            ),
            actor=self.actor,
        )
        self.assertEqual(superseded["decision"], "allowed")
        self.assertEqual(superseded["chosen_action"], "supersede")
        new_id = superseded["node_id"]
        edges = self.engine.edges.list(edge_type="supersede", status="active")
        self.assertEqual(len([edge for edge in edges if edge.src_id == a2_id]), 1)
        edges = [edge for edge in edges if edge.src_id == a2_id]
        self.assertEqual(edges[0].src_id, a2_id)
        self.assertEqual(edges[0].dst_id, new_id)
        self.assertEqual(self.engine.nodes.get(a2_id).status, "active")
        self.assertEqual(self.engine.nodes.get(a2_id).revision, 1)
        self.assertEqual(self.engine.nodes.effective_status(a2_id), "superseded")
        self.assertEqual(self.engine.nodes.effective_status(new_id), "active")
        self.assertEqual(superseded["supersede_edges"][0]["edge_id"], edges[0].id)
        supersede_op = self.engine.relation_ops.get(superseded["relation_op_id"])
        self.assertEqual(supersede_op.action, "supersede")
        self.assertEqual(list(supersede_op.source_node_ids), [a2_id])
        self.assertEqual(list(supersede_op.target_node_ids), [new_id])
        self.assertEqual(supersede_op.after_snapshot["edges"][0]["edge_id"], edges[0].id)
        self.assertIn("title", supersede_op.before_snapshot["nodes"][a2_id])
        supersede_rollback_preview = self.fx.relation_ops.preview_rollback(superseded["relation_op_id"])
        supersede_rollback = self.fx.relation_ops.apply_rollback(
            superseded["relation_op_id"],
            confirm_token=supersede_rollback_preview["confirm_token"],
            confirm=True,
            confirmed_by="user:alice",
        )
        self.assertEqual(supersede_rollback["status"], "applied")
        self.assertEqual(self.engine.nodes.effective_status(a2_id), "active")
        self.assertEqual(self.engine.nodes.get(new_id).status, "archived")
        self.assertEqual(self.engine.edges.effective_state(edges[0].id), "revoked")
        decision_log = self.engine.logs_dir / "duplicate-decisions.jsonl"
        records = [json.loads(line) for line in decision_log.read_text(encoding="utf-8").splitlines() if line.strip()]
        self.assertEqual([item["action"] for item in records], ["keep", "supersede"])
        self.assertEqual(records[0]["candidate_card_id"], a2_id)
        self.assertEqual(records[0]["reason"], "并存")
        self.assertEqual(records[1]["reason"], "旧结论过时")
        self.assertEqual(records[1]["actor_id"], self.actor.id)
        # exact duplicate still blocks after the governance flows
        exact = self.service.save(
            self.request(
                title="标题乙",
                body="第一种独立断言内容。",
                duplicate_decision={"action": "keep", "candidate_card_id": a2_id},
            ),
            actor=self.actor,
        )
        self.assertEqual(exact["decision"], "blocked")
        self.assertEqual(exact["error"]["details"]["reason_code"], "exact_duplicate")

    def test_source_missing_empty_shell_and_low_quality_zero_write(self):
        before = self.engine.nodes.count()
        missing = self.service.save(self.request(source_refs=[]), actor=self.actor)
        self.assertEqual(missing["decision"], "blocked")
        self.assertEqual(missing["stage_reached"], "source_required")
        self.assertEqual(missing["error"]["details"]["reason_code"], "source_missing")
        empty = self.service.save(self.request(title="空壳标题", body=""), actor=self.actor)
        self.assertEqual(empty["decision"], "blocked")
        self.assertEqual(empty["stage_reached"], "quality_gate")
        self.assertEqual(empty["error"]["details"]["reason_code"], "empty_shell_without_source")
        invalid_evidence = self.service.save(
            self.request(evidence=[{"kind": "citation", "source_ref": {"kind": "pointer", "host": "dsh", "session": "s", "turn": "1", "offset": {"start": 1, "end": 1}, "sha256": "a" * 64}}]),
            actor=self.actor,
        )
        self.assertEqual(invalid_evidence["decision"], "blocked")
        self.assertEqual(invalid_evidence["error"]["details"]["reason_code"], "evidence_invalid")
        self.assertEqual(self.engine.nodes.count(), before)

    def test_retrieval_word_upsert_reuses_existing_and_creates_shell(self):
        existing_id = self.save_ok("标题甲", body="这是一个可独立检索的结论内容。")
        before = self.engine.nodes.count()
        before_node = self.engine.nodes.get(existing_id)
        reuse = self.service.retrieval_word_upsert(
            {
                "title": "标题甲",
                "scene_id": self.scene_id,
                "source_kind": "retrieval_event",
                "source_refs": [EVT],
                "evidence": [EVT],
            },
            actor=self.actor,
        )
        self.assertEqual(reuse["decision"], "allowed")
        self.assertEqual(reuse["node_id"], existing_id)
        self.assertEqual(self.engine.nodes.count(), before)
        node = self.engine.nodes.get(existing_id)
        self.assertEqual(node.title, "标题甲")
        self.assertEqual(node.body, "这是一个可独立检索的结论内容。")
        self.assertEqual(node.source_kind, "agent")
        # v5.1.2 KU-PRD-C-6030: reusing a substantive card as a term only binds
        # term_keys; it never rewrites the card's source_refs/revision.
        self.assertNotIn(EVT, list(node.source_refs))
        self.assertEqual(list(node.source_refs), list(before_node.source_refs))
        self.assertEqual(node.revision, before_node.revision)
        self.assertEqual(reuse["source_refs_added"], 0)
        self.assertEqual(
            self.engine.term_keys.node_id_for(self.scene_id, "标题甲"), existing_id
        )
        self.assertEqual(self.engine.edges.list(edge_type="supersede"), ())

        created = self.service.retrieval_word_upsert(
            {
                "title": "空壳词",
                "scene_id": self.scene_id,
                "source_kind": "retrieval_event",
                "source_refs": [EVT],
                "evidence": [EVT],
            },
            actor=self.actor,
        )
        self.assertEqual(created["decision"], "allowed")
        word_id = created["node_id"]
        word = self.engine.nodes.get(word_id)
        self.assertEqual(word.body, "")
        self.assertEqual(word.source_kind, "retrieval_event")
        self.assertEqual(list(word.source_refs), [EVT])
        self.assertEqual(word.title, "空壳词")
        again_event = {"kind": "event", "event_id": "retr-2"}
        again = self.service.retrieval_word_upsert(
            {
                "title": "空壳词",
                "scene_id": self.scene_id,
                "source_kind": "retrieval_event",
                "source_refs": [again_event],
                "evidence": [again_event],
            },
            actor=self.actor,
        )
        self.assertEqual(again["node_id"], word_id)
        word_after = self.engine.nodes.get(word_id)
        self.assertEqual(word_after.body, "")
        self.assertEqual(word_after.title, "空壳词")
        self.assertEqual(len(word_after.source_refs), 2)
        self.assertIn(again_event, list(word_after.source_refs))

    def test_anchor_save_skips_dedupe_and_anchor_not_candidate(self):
        normal = self.service.save(
            self.request(title="场景锚点", body="普通节点正文内容。", scene_id=None),
            actor=self.actor,
        )
        # same title/body as normal node, but anchor subject skips pre-write gate
        anchor_id = "anchor:v1:scene:" + "d" * 32
        anchor = self.service.save(
            self.request(
                id=anchor_id,
                title="场景锚点",
                body="普通节点正文内容。",
                scene_id=None,
                type=None,
            ),
            actor=self.actor,
        )
        self.assertEqual(anchor["decision"], "allowed")
        self.assertEqual(anchor["duplicate_candidates"], [])
        self.assertIsNone(anchor["chosen_action"])
        self.assertTrue(self.engine.nodes.exists(anchor_id))
        # anchor never enters candidate pools for later normal writes
        other = self.service.save(
            self.request(title="场景锚点", body="另一条普通正文内容。", scene_id=None),
            actor=self.actor,
        )
        self.assertEqual(other["decision"], "blocked")  # normal node from `normal` is still a same-title candidate
        candidate_ids = {item["card_id"] for item in other["duplicate_candidates"]}
        self.assertEqual(candidate_ids, {normal["node_id"]})
        self.assertNotIn(anchor_id, candidate_ids)

    def test_update_and_type_do_not_change_gate_semantics(self):
        a_id = self.save_ok("标题甲")
        updated = self.service.update(
            a_id,
            {"title": "标题甲", "body": "这是一个可独立检索的结论内容。", "type": "偏好"},
            expected_revision=1,
            actor=self.actor,
        )
        self.assertEqual(updated["decision"], "allowed")
        self.assertEqual(self.engine.nodes.get(a_id).type, "偏好")
        self.assertEqual(self.engine.nodes.get(a_id).revision, 2)
        # update rejects unsupported fields without touching storage
        with self.assertRaises(PolicyError) as ctx:
            self.service.update(a_id, {"reference_text": "x"}, expected_revision=2, actor=self.actor)
        self.assertEqual(ctx.exception.code, "E_WRITE_REQUEST_INVALID")
        self.assertEqual(self.engine.nodes.get(a_id).revision, 2)
        with self.assertRaises(PolicyError) as ctx:
            self.service.update("node:missing", {"body": "不会写入的正文。"}, expected_revision=1, actor=self.actor)
        self.assertEqual(ctx.exception.code, "E_NODE_NOT_FOUND")

    # ------------------------------------------------------------------ fail-open / audit
    def test_fail_open_single_warning_audit_health_and_fail_closed(self):
        def broken(request, existing, params):
            raise GateEvaluationError(
                "dedupe backend unavailable",
                failed_stages=("write_gate", "pre_write_gate"),
                code="DEDUPE_UNAVAILABLE",
            )

        service = WritePolicyService(self.engine, self.fx.store, evaluator=broken)
        before = self.engine.nodes.count()
        receipt = service.save(self.request(), actor=self.actor, operation_id="op:fo-1")
        self.assertEqual(receipt["decision"], "fail_open_allowed")
        self.assertTrue(receipt["ok"])
        self.assertEqual(receipt["stage_reached"], "persisted")
        self.assertEqual(self.engine.nodes.count(), before + 1)
        self.assertIsNotNone(receipt["node_id"])
        self.assertIsNotNone(self.engine.nodes.get(receipt["node_id"]))
        self.assertEqual(len(receipt["warnings"]), 1)
        warning = receipt["warnings"][0]
        self.assertEqual(warning["code"], "gate_fail_open")
        self.assertTrue(warning["warning_id"])
        self.assertEqual(warning["failed_stages"], ["write_gate", "pre_write_gate"])
        self.assertEqual(warning["gate_error_code"], "DEDUPE_UNAVAILABLE")
        self.assertTrue(warning["message"])
        self.assertTrue(warning["at"])
        self.assertEqual(receipt["findings"], [])
        self.assertEqual(receipt["duplicate_candidates"], [])
        self.assertEqual(receipt["audit"]["decision"], "fail_open_allowed")
        self.assertEqual(receipt["audit"]["warning_count"], 1)
        self.assertEqual(receipt["audit"]["rule_ids"], [])
        self.assertEqual(receipt["audit"]["gate_error"]["failed_stages"], ["write_gate", "pre_write_gate"])
        health = service.gate_health()
        self.assertEqual(health["fail_open_allowed_total"], 1)
        self.assertEqual(health["business_blocked_total"], 0)
        self.assertEqual(health["last_failed_stages"], ["write_gate", "pre_write_gate"])
        self.assertTrue(health["last_fail_open_at"])
        events = service.audit_log.events()
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]["kind"], "gate_fail_open_allowed")
        self.assertEqual(events[0]["warning_id"], warning["warning_id"])
        self.assertIsNone(events[0]["error_code"])
        self.assertEqual(events[0]["gate_error"]["code"], "DEDUPE_UNAVAILABLE")
        self.assertEqual(events[0]["gate_error"]["failed_stages"], ["write_gate", "pre_write_gate"])
        self.assertEqual(events[0]["operation_id"], "op:fo-1")

        # business block increments only its own counter and keeps audit kinds distinct
        blocked = self.service.save(self.request(source_refs=[]), actor=self.actor)
        self.assertEqual(blocked["decision"], "blocked")
        health = service.gate_health()
        self.assertEqual(health["business_blocked_total"], 1)
        self.assertEqual(health["fail_open_allowed_total"], 1)
        kinds = [item["kind"] for item in service.audit_log.events()]
        self.assertEqual(kinds, ["gate_fail_open_allowed", "gate_blocked"])

        # fail-closed: zero state change, E_GATE_UNAVAILABLE, health untouched
        self.fx.set_params({"gate.fail_open.enabled": False})
        before_closed = self.engine.nodes.count()
        closed = service.save(self.request(title="另一个标题", body="另一条独立正文内容。"), actor=self.actor)
        self.assertEqual(closed["decision"], "blocked")
        self.assertEqual(closed["error"]["code"], GATE_UNAVAILABLE_CODE)
        self.assertEqual(closed["error"]["details"]["reason_code"], "gate_unavailable")
        self.assertEqual(closed["node_id"], None)
        self.assertEqual(closed["warnings"], [])
        self.assertEqual(self.engine.nodes.count(), before_closed)
        health = service.gate_health()
        self.assertEqual(health["business_blocked_total"], 1)
        self.assertEqual(health["fail_open_allowed_total"], 1)
        self.assertEqual(len(service.audit_log.events()), 2)
        # health is derived from the JSONL audit log and survives a new service instance
        fresh = WritePolicyService(self.engine, self.fx.store, evaluator=evaluate_write)
        self.assertEqual(fresh.gate_health()["fail_open_allowed_total"], 1)

    def test_generic_gate_fault_is_one_warning_with_default_stage(self):
        def broken(request, existing, params):
            raise RuntimeError("boom")

        service = WritePolicyService(self.engine, self.fx.store, evaluator=broken)
        receipt = service.save(self.request(), actor=self.actor)
        self.assertEqual(receipt["decision"], "fail_open_allowed")
        self.assertEqual(len(receipt["warnings"]), 1)
        self.assertEqual(receipt["warnings"][0]["failed_stages"], ["write_gate"])
        self.assertEqual(receipt["warnings"][0]["gate_error_code"], "GATE_INTERNAL_ERROR")

    # ------------------------------------------------------------------ creation links / feedback / P links
    def test_creation_link_enabled_disabled_and_no_global_switch(self):
        target_id = self.save_ok("目标节点")
        signal_a = {
            "target_node_id": target_id,
            "channel": "A",
            "evidence": [{"kind": "observation", "note": "semantic relation"}, {"kind": "event", "event_id": "evt"}],
        }
        receipt = self.service.save(
            self.request(title="链接节点一", body="创建即连边的独立正文。", edge_signals=[signal_a]),
            actor=self.actor,
        )
        self.assertEqual(receipt["decision"], "allowed")
        node_id = receipt["node_id"]
        edge = self.engine.edges.get_related_between(node_id, target_id)
        self.assertIsNotNone(edge)
        self.assertLessEqual(abs(self.channel_value(edge.id, "A") - 0.2), 1e-9)

        # invalid signal evidence raises before any node is persisted
        before = self.engine.nodes.count()
        with self.assertRaises(PolicyError) as ctx:
            self.service.save(
                self.request(
                    title="坏信号节点",
                    body="坏信号不应写入正文。",
                    edge_signals=[
                        {
                            "target_node_id": target_id,
                            "channel": "U",
                            "evidence": [{"kind": "observation", "note": "not a user receipt"}],
                        }
                    ],
                ),
                actor=self.actor,
            )
        self.assertEqual(ctx.exception.code, CHANNEL_EVIDENCE_REQUIRED_CODE)
        self.assertEqual(ctx.exception.details["channel"], "U")
        self.assertEqual(self.engine.nodes.count(), before)
        with self.assertRaises(PolicyError) as ctx:
            self.service.save(
                self.request(
                    title="缺目标节点",
                    body="缺目标不应写入正文。",
                    edge_signals=[
                        {
                            "target_node_id": "node:missing",
                            "channel": "U",
                            "evidence": [{"kind": "event", "event_id": "e1"}],
                        }
                    ],
                ),
                actor=self.actor,
            )
        self.assertEqual(ctx.exception.code, EDGE_VALIDATION_CODE)
        self.assertEqual(self.engine.nodes.count(), before)

        self.fx.set_params({"edge.create_link.enabled": False})
        skipped = self.service.save(
            self.request(title="链接节点二", body="关闭创建同步的正文。", edge_signals=[signal_a]),
            actor=self.actor,
        )
        self.assertEqual(skipped["decision"], "allowed")
        node2 = skipped["node_id"]
        self.assertIsNone(self.engine.edges.get_related_between(node2, target_id))
        # later feedback path still creates/updates edges (not a global switch)
        feedback = self.service.apply_feedback(
            {
                "feedback_event_id": "fb-link",
                "effect": "referenced",
                "used": [node2, target_id],
                "unused": [],
                "rejected": [],
                "evidence": "显式采纳证据",
                "reason": "显式采纳（A 通道需证据）",
            },
            actor=self.actor,
        )
        # v5.1: feedback never creates pair edges between used nodes (5724); it only
        # adjusts existing related edges (T4 A+0.02 with evidence).
        self.assertEqual(feedback["created_edges"], [])
        self.assertIsNone(self.engine.edges.get_related_between(node2, target_id))
        ctx = self.engine.issue_context(operation_id="op:mkrel", actor=self.actor)
        edge2 = self.engine.edges.get_or_create_related(node2, target_id, self.actor, ctx)
        feedback2 = self.service.apply_feedback(
            {
                "feedback_event_id": "fb-link-2",
                "effect": "referenced",
                "used": [node2],
                "unused": [],
                "rejected": [],
                "reason": "显式采纳",
                "evidence": "显式采纳证据",
            },
            actor=self.actor,
        )
        self.assertEqual(feedback2["created_edges"], [])
        self.assertEqual(feedback2["edges_strengthened"], 1)
        self.assertLessEqual(abs(self.channel_value(edge2.id, "A") - 0.02), 1e-9)

    def test_retrieval_p_links_engine_seven_requests(self):
        a_id = self.save_ok("原文节点A")
        b_id = self.save_ok("关键词节点B")
        results = []
        for index in range(7):
            results.append(
                self.service.apply_retrieval_p_links("q1", [(a_id, b_id)], actor=self.actor, operation_id=f"op:p-{index}")
            )
        self.assertEqual(results[0]["links_created"], 1)
        self.assertEqual(results[0]["actions"][0]["magnitude"], 0.05)
        for result in results[1:6]:
            self.assertEqual(result["links_strengthened"], 1)
            self.assertEqual(result["actions"][0]["magnitude"], 0.05)
        self.assertEqual(results[6]["noops"], 1)
        self.assertEqual(results[6]["actions"], [])
        edge = self.engine.edges.get_related_between(b_id, a_id)
        self.assertIsNotNone(edge)
        self.assertEqual(len(self.engine.edges.list(edge_type="related", node_id=a_id)), 1)
        snapshot = self.engine.edges.get_snapshot(edge.id, self.engine.edge_params)
        self.assertLessEqual(abs(snapshot.p - 0.3), 1e-9)
        self.assertLessEqual(abs(compose_related_weight(snapshot.u, snapshot.a, snapshot.p, self.fx.param_fixture.params()) - 0.216), 1e-9)
        deltas = [event for event in self.engine.ledger.read_events(edge.id) if event.kind == "related_delta"]
        self.assertEqual(len(deltas), 6)
        for event in deltas:
            self.assertEqual(event.actor_kind, "P")
            self.assertEqual(event.direction, "+")
            self.assertEqual(event.evidence[0], {"kind": "event", "event_id": "q1"})
            self.assertTrue(any(item.get("kind") == "observation" and "retrieval_full_tier_p_link" in item.get("note", "") for item in event.evidence))
            observation = next(
                item for item in event.evidence if item.get("kind") == "observation"
            )
            self.assertEqual(observation["source"], "co_retrieval")
            self.assertEqual(observation["query_id"], "q1")
            self.assertNotIn("query_round_id", observation)
            self.assertEqual(
                observation["note"],
                "retrieval_full_tier_p_link; 共检索/同上下文共现",
            )
        with self.assertRaises(PolicyError) as ctx:
            self.service.apply_retrieval_p_links("", [(a_id, b_id)], actor=self.actor)
        self.assertEqual(ctx.exception.code, CHANNEL_EVIDENCE_REQUIRED_CODE)
        self.assertEqual(ctx.exception.details["channel"], "P")
        with self.assertRaises(PolicyError) as ctx:
            self.service.apply_retrieval_p_links("q1", [(a_id, a_id)], actor=self.actor)
        self.assertEqual(ctx.exception.code, EDGE_VALIDATION_CODE)

    def test_feedback_helped_engine_routing_conflict_and_negative_priority(self):
        ids = {name: self.save_ok(f"节点{name}标题") for name in ("A", "B", "C", "D", "X", "Y", "Z", "W")}
        e1 = self.related(ids["A"], ids["X"], "U", 0.25)
        e2 = self.related(ids["B"], ids["Y"], "U", 0.25)
        e3 = self.related(ids["C"], ids["Z"], "U", 0.25)
        e4 = self.related(ids["D"], ids["W"], "U", 0.25)
        e_ab = self.related(ids["A"], ids["B"], "U", 0.25)
        e_ac = self.related(ids["A"], ids["C"], "U", 0.25)
        nodes_before = self.engine.nodes.count()
        result = self.service.apply_feedback(
            {
                "feedback_event_id": "fb-1",
                "effect": "helped",
                "used": [ids["A"], ids["B"]],
                "unused": [ids["D"]],
                "rejected": [ids["C"]],
            },
            actor=self.actor,
        )
        # T2 U+0.06 on used A/B related edges; rejected C gets T1 strong negative U-0.10
        # (existing non-zero channels only); edge A-C is chained: -0.10 then +0.06.
        self.assertEqual(result["tier"], "T2")
        self.assertEqual(result["edges_strengthened"], 4)
        self.assertEqual(result["edges_weakened"], 2)
        self.assertEqual(result["nodes_touched"], 4)
        self.assertEqual(result["created_edges"], [])
        self.assertEqual(self.engine.nodes.count(), nodes_before)
        self.assertLessEqual(abs(self.channel_value(e1.id, "U") - 0.31), 1e-9)
        self.assertLessEqual(abs(self.channel_value(e2.id, "U") - 0.31), 1e-9)
        self.assertLessEqual(abs(self.channel_value(e_ab.id, "U") - 0.31), 1e-9)
        self.assertLessEqual(abs(self.channel_value(e3.id, "U") - 0.15), 1e-9)
        self.assertLessEqual(abs(self.channel_value(e_ac.id, "U") - 0.21), 1e-9)
        self.assertLessEqual(abs(self.channel_value(e4.id, "U") - 0.25), 1e-9)
        # e_ac: rejected C negative first, then used A positive (two related_delta events)
        e_ac_deltas = [
            event for event in self.engine.ledger.read_events(e_ac.id) if event.kind == "related_delta"
        ]
        self.assertEqual(len(e_ac_deltas), 3)
        self.assertEqual([event.direction for event in e_ac_deltas], ["+", "-", "+"])
        self.assertEqual(e_ac_deltas[-1].evidence[0], {"kind": "event", "event_id": "fb-1"})
        self.assertEqual(e_ac_deltas[-1].actor_kind, "U")
        # e4 (unused only) receives no channel delta; it only gets an exposure counter +1
        e4_deltas = [event for event in self.engine.ledger.read_events(e4.id) if event.kind == "related_delta"]
        self.assertEqual(len(e4_deltas), 1)
        exposure = {item["edge_id"]: item["consecutive_unadopted"] for item in self.engine.feedback.exposure_state()}
        self.assertEqual(exposure[e4.id], 1)
        self.assertEqual(exposure[e1.id], 0)
        rows = self.engine.feedback.list()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["tier"], "T2")
        self.assertEqual(rows[0]["effect"], "helped")

    def test_feedback_referenced_wrong_irrelevant_and_pair_creation(self):
        ids = {name: self.save_ok(f"节点{name}标题") for name in ("A", "B", "C", "D", "X", "Y", "Z", "W")}
        e1 = self.related(ids["A"], ids["X"], "U", 0.25)
        e_ac = self.related(ids["A"], ids["C"], "U", 0.25)
        e3 = self.related(ids["C"], ids["Z"], "U", 0.25)
        e4 = self.related(ids["D"], ids["W"], "U", 0.25)

        referenced = self.service.apply_feedback(
            {
                "feedback_event_id": "fb-2",
                "effect": "referenced",
                "used": [ids["A"]],
                "unused": [],
                "rejected": [],
                "reason": "用户采纳了该记忆",
                "evidence": "strong semantic link",
            },
            actor=self.actor,
        )
        self.assertEqual(referenced["tier"], "T4")
        self.assertEqual(referenced["edges_strengthened"], 2)
        self.assertEqual(referenced["edges_weakened"], 0)
        self.assertEqual(referenced["nodes_touched"], 1)
        self.assertLessEqual(abs(self.channel_value(e1.id, "A") - 0.02), 1e-9)
        self.assertLessEqual(abs(self.channel_value(e_ac.id, "A") - 0.02), 1e-9)
        a_deltas = [event for event in self.engine.ledger.read_events(e1.id) if event.kind == "related_delta"]
        last = a_deltas[-1]
        self.assertEqual(last.actor_kind, "A")
        self.assertEqual(last.direction, "+")
        self.assertEqual(last.evidence[0], {"kind": "event", "event_id": "fb-2"})
        self.assertTrue(any(item.get("kind") == "observation" and "用户采纳了该记忆" in item.get("note", "") for item in last.evidence))

        # wrong -> T1: used A and rejected C both get strong negative on all existing
        # non-zero channels (0.10), never negative values; correction explicitly required.
        wrong = self.service.apply_feedback(
            {
                "feedback_event_id": "fb-3",
                "effect": "wrong",
                "used": [ids["A"]],
                "unused": [],
                "rejected": [ids["C"]],
            },
            actor=self.actor,
        )
        self.assertEqual(wrong["tier"], "T1")
        self.assertGreaterEqual(wrong["edges_weakened"], 3)
        self.assertEqual(wrong["edges_strengthened"], 0)
        self.assertTrue(wrong["correction_required"])
        self.assertEqual(sorted(wrong["supersede_candidate_node_ids"]), sorted([ids["A"], ids["C"]]))
        self.assertLessEqual(abs(self.channel_value(e1.id, "U") - 0.15), 1e-9)
        self.assertLessEqual(abs(self.channel_value(e_ac.id, "U") - 0.15), 1e-9)
        self.assertLessEqual(abs(self.channel_value(e3.id, "U") - 0.15), 1e-9)
        self.assertLessEqual(abs(self.channel_value(e1.id, "A") - 0.0), 1e-9)
        # T1 never auto-creates a supersede edge
        self.assertEqual(self.engine.edges.list(edge_type="supersede"), ())

        irrelevant = self.service.apply_feedback(
            {
                "feedback_event_id": "fb-4",
                "effect": "irrelevant",
                "used": [ids["D"]],
                "unused": [],
                "rejected": [],
            },
            actor=self.actor,
        )
        self.assertEqual(irrelevant["actions"], [])
        self.assertEqual(irrelevant["edges_strengthened"], 0)
        self.assertEqual(irrelevant["edges_weakened"], 0)
        self.assertEqual(irrelevant["tier"], "T6")
        self.assertEqual(irrelevant["nodes_touched"], 1)
        self.assertLessEqual(abs(self.channel_value(e4.id, "U") - 0.25), 1e-9)
        exposure = {item["edge_id"]: item["consecutive_unadopted"] for item in self.engine.feedback.exposure_state()}
        # T6 is exposure-only: no channel write; used node's edges reset the counter
        self.assertEqual(exposure[e4.id], 0)

        # co-used pair with no existing edge: v5.1 never creates a pair edge (5724)
        e_id = self.save_ok("节点E标题")
        f_id = self.save_ok("节点F标题")
        created = self.service.apply_feedback(
            {
                "feedback_event_id": "fb-5",
                "effect": "helped",
                "used": [f_id, e_id],
                "unused": [],
                "rejected": [],
            },
            actor=self.actor,
        )
        self.assertEqual(created["created_edges"], [])
        self.assertEqual(created["edges_strengthened"], 0)
        self.assertIsNone(self.engine.edges.get_related_between(e_id, f_id))
        # single positive node with no related edges does not create an edge
        g_id = self.save_ok("节点G标题")
        single = self.service.apply_feedback(
            {
                "feedback_event_id": "fb-6",
                "effect": "helped",
                "used": [g_id],
                "unused": [],
                "rejected": [],
            },
            actor=self.actor,
        )
        self.assertEqual(single["created_edges"], [])
        self.assertEqual(single["actions"], [])
        self.assertEqual(single["nodes_touched"], 1)

    def test_restart_only_title_limit_override_blocks_without_persisting(self):
        # a second isolated bank built with the override applied at construction
        sub = Path(self._tmp.name) / "limit-bank"
        fx = BankFixture(sub, overrides={"node.title.max_chars": 4})
        try:
            scene_id = bind_scene(fx.engine, "C:/work/limit")
            before = fx.engine.nodes.count()
            receipt = fx.service.save(
                base_request(scene_id=scene_id, title="五个字标题好"),
                actor=make_actor(),
            )
            self.assertEqual(receipt["decision"], "blocked")
            self.assertEqual(receipt["error"]["details"]["reason_code"], "title_too_long")
            self.assertEqual(receipt["error"]["details"]["suggestion"]["max_chars"], 4)
            self.assertEqual(fx.engine.nodes.count(), before)
            ok = fx.service.save(
                base_request(scene_id=scene_id, title="四字标题", body="这是四字标题的正文。"),
                actor=make_actor(),
            )
            self.assertEqual(ok["decision"], "allowed")
            self.assertEqual(fx.engine.nodes.get(ok["node_id"]).title, "四字标题")
        finally:
            fx.close()


if __name__ == "__main__":
    unittest.main()
