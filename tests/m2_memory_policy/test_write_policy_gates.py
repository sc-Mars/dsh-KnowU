"""Pure write-gate tests: four stages, external levels, candidates and explicit decisions."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from m2_memory_policy.write import (
    GATE_BLOCKED_CODE,
    GATE_UNAVAILABLE_CODE,
    RULE_SPECS,
    STAGE_ORDER,
    apply_duplicate_decision,
    classify_provenance,
    compute_duplicate_candidates,
    evaluate_write,
    normalize_body_exact,
    normalize_title,
    string_similarity,
    title_similarity,
)

from .write_test_support import EVT, PTR, ParameterFixture, base_request


class WriteGatePureTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="knowu-write-gates-")
        self.addCleanup(self._tmp.cleanup)
        self.fixture = ParameterFixture(Path(self._tmp.name))
        self.p = self.fixture.params()

    def evaluate(self, request, existing=None):
        return evaluate_write(request, list(existing or []), self.p)

    # ---------------------------------------------------------------- order/shape
    def test_four_stage_order_and_short_circuit(self):
        # write_gate blocks before quality/source/pre_write
        receipt = self.evaluate({"title": "", "body": "", "source_kind": "", "source_refs": [], "evidence": []})
        self.assertEqual(receipt["decision"], "blocked")
        self.assertEqual(receipt["stage_reached"], "write_gate")
        self.assertEqual(receipt["error"]["details"]["reason_code"], "title_missing")
        # quality_gate blocks empty body before source_required
        receipt = self.evaluate({"title": "正常标题", "body": "", "source_kind": "agent", "source_refs": [], "evidence": []})
        self.assertEqual(receipt["stage_reached"], "quality_gate")
        self.assertEqual(receipt["error"]["details"]["reason_code"], "empty_shell_without_source")
        # source_required blocks missing sources before pre_write_gate (exact duplicate present)
        existing = [{"id": "node:A", "scene_id": "s1", "title": "正常标题", "body": "正文内容足够长。", "status": "active"}]
        receipt = self.evaluate(
            {"title": "正常标题", "body": "正文内容足够长。", "source_kind": "agent", "source_refs": [], "evidence": []},
            existing,
        )
        self.assertEqual(receipt["stage_reached"], "source_required")
        self.assertEqual(receipt["error"]["details"]["reason_code"], "source_missing")
        self.assertEqual(receipt["duplicate_candidates"], [])
        # pre_write_gate exact duplicate
        receipt = self.evaluate(base_request(title="正常标题", body="正文内容足够长。"), existing)
        self.assertEqual(receipt["stage_reached"], "pre_write_gate")
        self.assertEqual(receipt["error"]["details"]["reason_code"], "exact_duplicate")

    def test_valid_write_receipt_shape_and_warning_separation(self):
        receipt = self.evaluate(base_request(id="node:new"))
        self.assertEqual(receipt["decision"], "allowed")
        self.assertTrue(receipt["ok"])
        self.assertEqual(receipt["stage_reached"], "persisted")
        self.assertEqual(receipt["node_id"], "node:new")
        self.assertIsNone(receipt["error"])
        self.assertEqual(receipt["warnings"], [])
        self.assertEqual(
            set(receipt.keys()),
            {
                "decision", "ok", "stage_reached", "findings", "warnings", "duplicate_candidates",
                "requires_choice", "allowed_actions", "chosen_action", "existing_node_id", "node_id",
                "error", "audit", "duplicate_summary", "needs_review", "same_title_count",
            },
        )
        warn = self.evaluate(base_request(title="笔记"))
        self.assertEqual(warn["decision"], "allowed_with_warnings")
        self.assertEqual(warn["warnings"], [])
        self.assertTrue(warn["findings"])
        self.assertTrue(all(item["severity"] == "warn" for item in warn["findings"]))
        self.assertEqual(warn["audit"]["warning_count"], 0)
        self.assertEqual(warn["audit"]["rule_ids"], ["write.title_specific"])

    def test_warnings_before_block_are_preserved(self):
        receipt = self.evaluate(base_request(title="笔记", source_refs=[]))
        self.assertEqual(receipt["decision"], "blocked")
        self.assertEqual(receipt["stage_reached"], "source_required")
        reasons = [item["reason_code"] for item in receipt["findings"]]
        self.assertIn("title_generic", reasons)
        self.assertIn("source_missing", reasons)
        self.assertEqual(receipt["error"]["details"]["reason_code"], "source_missing")

    # ---------------------------------------------------------------- write gate
    def test_title_length_block_uses_param_and_no_truncation(self):
        self.fixture.restart({"node.title.max_chars": 4})
        self.p = self.fixture.params()
        receipt = self.evaluate(base_request(title="五个字标题好"))
        self.assertEqual(receipt["decision"], "blocked")
        details = receipt["error"]["details"]
        self.assertEqual(details["reason_code"], "title_too_long")
        self.assertEqual(details["suggestion"]["action"], "rewrite")
        self.assertEqual(details["suggestion"]["max_chars"], 4)
        self.assertEqual(receipt["node_id"], None)
        self.assertEqual(receipt["findings"][0]["details"]["length"], 6)
        self.fixture.restart({"node.title.max_chars": 6})
        self.p = self.fixture.params()
        self.assertEqual(self.evaluate(base_request(title="五个字标题好"))["decision"], "allowed")

    def test_body_length_param_block_and_empty_body_length_zero(self):
        receipt = self.evaluate(base_request(body="甲" * 501))
        self.assertEqual(receipt["decision"], "blocked")
        self.assertEqual(receipt["error"]["details"]["reason_code"], "body_too_long")
        self.assertEqual(receipt["error"]["details"]["suggestion"]["action"], "split")
        self.fixture.restart({"node.body.max_chars": 10})
        self.p = self.fixture.params()
        receipt = self.evaluate(base_request(body="甲" * 11))
        self.assertEqual(receipt["error"]["details"]["reason_code"], "body_too_long")
        self.assertEqual(receipt["findings"][0]["details"]["length"], 11)

    def test_title_specific_warn_to_block_to_off(self):
        self.assertEqual(self.evaluate(base_request(title="笔记"))["decision"], "allowed_with_warnings")
        self.fixture.set({"gate.write.title_specific.level": "block"})
        self.p = self.fixture.params()
        receipt = self.evaluate(base_request(title="笔记"))
        self.assertEqual(receipt["decision"], "blocked")
        self.assertEqual(receipt["error"]["details"]["reason_code"], "title_generic")
        self.fixture.set({"gate.write.title_specific.level": "off"})
        self.p = self.fixture.params()
        receipt = self.evaluate(base_request(title="笔记"))
        self.assertEqual(receipt["decision"], "allowed")
        self.assertFalse(any(item["rule_id"] == "write.title_specific" for item in receipt["findings"]))
        self.fixture.set({"gate.write.title_specific.level": "warn"})
        self.p = self.fixture.params()
        receipt = self.evaluate(base_request(title="短"))
        self.assertTrue(any(item["reason_code"] == "title_too_short" for item in receipt["findings"]))

    def test_granularity_warn_block_and_single_unit(self):
        body = "第一条独立事实。第二条独立事实。此处第三条。"
        receipt = self.evaluate(base_request(body=body))
        self.assertEqual(receipt["decision"], "allowed_with_warnings")
        finding = [item for item in receipt["findings"] if item["rule_id"] == "write.granularity"][0]
        self.assertEqual(finding["reason_code"], "granularity_multiple_units")
        self.assertEqual(finding["suggestion"]["action"], "split")
        self.fixture.set({"gate.write.granularity.level": "block"})
        self.p = self.fixture.params()
        receipt = self.evaluate(base_request(body=body))
        self.assertEqual(receipt["decision"], "blocked")
        self.assertEqual(receipt["error"]["details"]["reason_code"], "granularity_multiple_units")
        self.fixture.set({})
        self.p = self.fixture.params()
        receipt = self.evaluate(base_request(body="短句内容够长。"))
        self.assertEqual(receipt["decision"], "allowed")
        self.assertEqual(receipt["findings"], [])

    def test_reference_text_equals_body_block(self):
        request = base_request(reference_text=base_request()["body"], evidence=[{"kind": "reference_text"}])
        receipt = self.evaluate(request)
        self.assertEqual(receipt["decision"], "blocked")
        self.assertEqual(receipt["error"]["details"]["reason_code"], "reference_text_equals_body")

    # ---------------------------------------------------------------- quality gate
    def test_empty_shell_block_and_legal_retrieval_word(self):
        receipt = self.evaluate(base_request(title="空壳标题", body=""))
        self.assertEqual(receipt["stage_reached"], "quality_gate")
        self.assertEqual(receipt["error"]["details"]["reason_code"], "empty_shell_without_source")
        receipt = self.evaluate(
            base_request(title="空壳词", body="", source_kind="retrieval_event", source_refs=[EVT], evidence=[EVT])
        )
        self.assertEqual(receipt["decision"], "allowed")
        self.assertEqual(receipt["findings"], [])
        receipt = self.evaluate(
            base_request(title="空壳词", body="", source_kind="retrieval_event", source_refs=[{"kind": "uri", "uri": "doc:1"}], evidence=[EVT])
        )
        self.assertEqual(receipt["decision"], "blocked")
        self.assertEqual(receipt["error"]["details"]["reason_code"], "empty_shell_without_source")

    def test_low_quality_rules_warn_and_configurable_block(self):
        receipt = self.evaluate(base_request(title="四个字的标题", body="四个字的标题"))
        self.assertEqual(receipt["decision"], "allowed_with_warnings")
        reasons = {item["reason_code"] for item in receipt["findings"]}
        self.assertIn("body_equals_title", reasons)
        self.fixture.set({"gate.quality.body_equals_title.level": "block"})
        self.p = self.fixture.params()
        receipt = self.evaluate(base_request(title="四个字的标题", body="四个字的标题"))
        self.assertEqual(receipt["decision"], "blocked")
        self.assertEqual(receipt["error"]["details"]["reason_code"], "body_equals_title")

        self.fixture.set({})
        self.p = self.fixture.params()
        receipt = self.evaluate(base_request(title="另一个标题", body="短"))
        reasons = {item["reason_code"] for item in receipt["findings"]}
        self.assertIn("body_too_short", reasons)
        receipt = self.evaluate(base_request(title="另一个标题", body="待补充"))
        reasons = {item["reason_code"] for item in receipt["findings"]}
        self.assertIn("body_placeholder", reasons)
        # legal retrieval word shell is exempt from low-quality rules even when non-empty
        receipt = self.evaluate(
            base_request(
                path="retrieval_word_upsert",
                title="标题乙",
                body="标题乙",
                source_kind="retrieval_event",
                source_refs=[EVT],
                evidence=[EVT],
            )
        )
        self.assertEqual(receipt["decision"], "allowed")
        self.assertFalse(any(item["rule_id"].startswith("quality.") for item in receipt["findings"]))

    def test_remaining_configurable_levels_drive_findings(self):
        # body_too_short: warn -> block -> off
        receipt = self.evaluate(base_request(title="另一个标题", body="短"))
        self.assertEqual(receipt["decision"], "allowed_with_warnings")
        self.fixture.set({"gate.quality.body_too_short.level": "block"})
        self.p = self.fixture.params()
        receipt = self.evaluate(base_request(title="另一个标题", body="短"))
        self.assertEqual(receipt["decision"], "blocked")
        self.assertEqual(receipt["error"]["details"]["reason_code"], "body_too_short")
        self.fixture.set({"gate.quality.body_too_short.level": "off"})
        self.p = self.fixture.params()
        receipt = self.evaluate(base_request(title="另一个标题", body="短"))
        self.assertFalse(any(item["rule_id"] == "quality.body_too_short" for item in receipt["findings"]))
        # body_placeholder: warn -> block
        self.fixture.set({"gate.quality.body_placeholder.level": "block"})
        self.p = self.fixture.params()
        receipt = self.evaluate(base_request(title="另一个标题", body="待补充"))
        self.assertEqual(receipt["decision"], "blocked")
        self.assertEqual(receipt["error"]["details"]["reason_code"], "body_placeholder")
        # near_title: warn -> block -> off
        self.fixture.set({"gate.pre_write.near_title.level": "block"})
        self.p = self.fixture.params()
        existing_title = "这是一个很长的标题用于测试相似度呀"
        request_title = "这是一个很长的标题用于测试相似度"
        existing = [{"id": "node:C", "scene_id": "s1", "title": existing_title, "body": "另一条不同内容。", "status": "active"}]
        receipt = self.evaluate(base_request(title=request_title), existing)
        self.assertEqual(receipt["decision"], "blocked")
        self.assertEqual(receipt["error"]["details"]["reason_code"], "near_title_similar")
        self.fixture.set({"gate.pre_write.near_title.level": "off"})
        self.p = self.fixture.params()
        receipt = self.evaluate(base_request(title=request_title), existing)
        self.assertEqual(receipt["decision"], "allowed")
        self.assertEqual(receipt["duplicate_candidates"], [])
        # exact duplicate off removes candidate and finding
        self.fixture.set({"gate.pre_write.exact_duplicate.level": "off"})
        self.p = self.fixture.params()
        exact_existing = [{"id": "node:A", "scene_id": "s1", "title": "标题甲", "body": base_request()["body"], "status": "active"}]
        receipt = self.evaluate(base_request(), exact_existing)
        self.assertEqual(receipt["decision"], "allowed")
        self.assertEqual(receipt["duplicate_candidates"], [])

    # ---------------------------------------------------------------- source gate
    def test_source_required_missing_and_invalid_shapes(self):
        receipt = self.evaluate(base_request(source_refs=[]))
        self.assertEqual(receipt["error"]["details"]["reason_code"], "source_missing")
        self.assertEqual(receipt["error"]["details"]["suggestion"]["action"], "add_source")
        bad_offset = {"kind": "pointer", "host": "dsh", "session": "s1", "turn": "1", "offset": {"start": 5, "end": 5}, "sha256": "a" * 64}
        receipt = self.evaluate(base_request(source_refs=[bad_offset]))
        self.assertEqual(receipt["error"]["details"]["reason_code"], "source_invalid")
        self.assertEqual(receipt["error"]["details"]["sub_reason"], "offset_range_invalid")
        self.assertEqual(
            receipt["error"]["details"]["issues"][0]["path"], "source_refs[0].offset"
        )
        bad_sha = {"kind": "pointer", "host": "dsh", "session": "s1", "turn": "1", "offset": {"start": 0, "end": 3}, "sha256": "XYZ"}
        self.assertEqual(self.evaluate(base_request(source_refs=[bad_sha]))["error"]["details"]["reason_code"], "source_invalid")
        self.assertEqual(
            self.evaluate(base_request(source_refs=[{"kind": "uri", "uri": "has space"}]))["error"]["details"]["reason_code"],
            "source_invalid",
        )
        self.assertEqual(
            self.evaluate(base_request(source_refs=[{"kind": "uri", "uri": "https://example.invalid/doc"}]))["decision"],
            "allowed",
        )
        receipt = self.evaluate(base_request(evidence=[]))
        self.assertEqual(receipt["error"]["details"]["reason_code"], "evidence_missing")
        # v5.1.2 KU-PRD-C-6031: field-level diagnostics + explicit non-array
        # evidence reclassified from evidence_missing to evidence_invalid.
        self.assertEqual(receipt["error"]["details"]["sub_reason"], "missing_or_empty")
        self.assertEqual(receipt["error"]["details"]["issues"][0]["path"], "evidence")
        self.assertEqual(receipt["error"]["details"]["field"], "evidence")
        receipt = self.evaluate(base_request(evidence="not-an-array"))
        self.assertEqual(receipt["error"]["details"]["reason_code"], "evidence_invalid")
        self.assertEqual(receipt["error"]["details"]["sub_reason"], "not_an_array")
        self.assertEqual(receipt["error"]["details"]["issues"][0]["path"], "evidence")
        receipt = self.evaluate(base_request(evidence=[{"kind": "observation", "note": "   "}]))
        self.assertEqual(receipt["error"]["details"]["reason_code"], "evidence_invalid")
        self.assertEqual(
            receipt["error"]["details"]["sub_reason"],
            "observation.note_missing_or_blank",
        )
        self.assertEqual(
            receipt["error"]["details"]["issues"][0]["path"], "evidence[0].note"
        )
        self.assertEqual(receipt["error"]["details"]["issues"][0]["index"], 0)
        receipt = self.evaluate(base_request(evidence=[{"kind": "reference_text"}]))
        self.assertEqual(receipt["error"]["details"]["reason_code"], "evidence_invalid")
        self.assertEqual(
            receipt["error"]["details"]["sub_reason"], "reference_text_unavailable"
        )
        self.assertEqual(receipt["error"]["details"]["issues"][0]["path"], "evidence[0]")

    def test_retrieval_event_requires_event_source(self):
        receipt = self.evaluate(
            base_request(
                source_kind="retrieval_event",
                body="词条正文",
                source_refs=[{"kind": "uri", "uri": "doc:1"}],
                evidence=[{"kind": "event", "event_id": "e1"}],
            )
        )
        self.assertEqual(receipt["decision"], "blocked")
        self.assertEqual(receipt["error"]["details"]["reason_code"], "retrieval_source_missing")

    def test_retrieval_word_upsert_path_skips_pre_write_gate(self):
        existing = [{"id": "node:A", "scene_id": "s1", "title": "标题甲", "body": "旧内容完全不同。", "status": "active"}]
        receipt = self.evaluate(
            base_request(path="retrieval_word_upsert", title="标题甲", body="", source_kind="retrieval_event", source_refs=[EVT], evidence=[EVT]),
            existing,
        )
        self.assertEqual(receipt["decision"], "allowed")
        self.assertEqual(receipt["duplicate_candidates"], [])
        self.assertIsNone(receipt["error"])

    # ---------------------------------------------------------------- pre-write gate
    def test_exact_block_candidate_fields_and_warn_config(self):
        existing = [{"id": "node:A", "scene_id": "s1", "title": "标题甲", "body": base_request()["body"], "status": "active"}]
        receipt = self.evaluate(base_request(), existing)
        self.assertEqual(receipt["decision"], "blocked")
        details = receipt["error"]["details"]
        self.assertEqual(details["code"] if "code" in details else receipt["error"]["code"], "E_CARD_GATE_BLOCKED")
        self.assertEqual(details["reason_code"], "exact_duplicate")
        self.assertEqual(details["existing_node_id"], "node:A")
        self.assertEqual(receipt["existing_node_id"], "node:A")
        self.assertEqual(details["suggestion"]["action"], "update_existing")
        self.assertEqual(len(receipt["duplicate_candidates"]), 1)
        candidate = receipt["duplicate_candidates"][0]
        self.assertEqual(
            set(candidate.keys()),
            {"card_id", "title", "similarity", "recommended_action", "reason", "needs_review"},
        )
        self.assertEqual(
            candidate,
            {
                "card_id": "node:A",
                "title": "标题甲",
                "similarity": 1.0,
                "recommended_action": "update_existing",
                "reason": "exact_duplicate",
                "needs_review": False,
            },
        )
        self.fixture.set({"gate.pre_write.exact_duplicate.level": "warn"})
        self.p = self.fixture.params()
        receipt = self.evaluate(base_request(id="node:new"), existing)
        self.assertEqual(receipt["decision"], "allowed_with_warnings")
        self.assertIsNone(receipt["existing_node_id"])
        self.assertTrue(any(item["reason_code"] == "exact_duplicate" for item in receipt["findings"]))

    def test_update_self_is_excluded_from_candidates(self):
        existing = [{"id": "node:A", "scene_id": "s1", "title": "标题甲", "body": base_request()["body"], "status": "active"}]
        receipt = self.evaluate(base_request(path="update", id="node:A"), existing)
        self.assertEqual(receipt["decision"], "allowed")
        self.assertEqual(receipt["duplicate_candidates"], [])

    def test_update_path_never_enters_same_title_three_choice(self):
        existing = [
            {"id": "node:A", "scene_id": "s1", "title": "标题甲", "body": "标题甲的独立断言正文内容。", "status": "active"},
            {"id": "node:B", "scene_id": "s1", "title": "标题乙", "body": "标题乙的独立断言正文内容。", "status": "active"},
        ]
        renamed = base_request(
            path="update",
            id="node:B",
            title="标题甲",
            body="标题乙改后的独立断言正文内容。",
        )
        receipt = self.evaluate(renamed, existing)
        self.assertIn(receipt["decision"], ("allowed", "allowed_with_warnings"))
        self.assertFalse(receipt["requires_choice"])
        self.assertEqual(receipt["allowed_actions"], [])
        self.assertIsNone(receipt["chosen_action"])
        self.assertNotIn("keep_title", receipt)

        for action, extra in (
            ("merge", {"confirm": True, "confirm_token": "fake", "confirmed_by": "user:alice"}),
            ("keep", {"keep_title": "标题甲（区分1）"}),
            ("supersede", {"evidence": [EVT]}),
        ):
            decision = {
                "action": action,
                "candidate_card_id": "node:A",
                "reason": "update 不接受三选一",
            }
            decision.update(extra)
            with self.subTest(action=action):
                blocked = self.evaluate(dict(renamed, duplicate_decision=decision), existing)
                self.assertEqual(blocked["decision"], "blocked")
                self.assertEqual(
                    blocked["error"]["details"]["reason_code"],
                    "duplicate_decision_invalid",
                )
                self.assertEqual(blocked["error"]["details"]["field"], "duplicate_decision")
                self.assertEqual(blocked["error"]["details"]["path"], "update")
                self.assertEqual(blocked["error"]["details"]["action"], action)
                self.assertEqual(blocked["error"]["details"]["suggested_tool"], "save_memory")
                self.assertFalse(blocked["requires_choice"])
                self.assertEqual(blocked["allowed_actions"], [])
                self.assertIsNone(blocked["chosen_action"])
                self.assertNotIn("keep_title", blocked)

        # even when no same-title candidate exists, a non-save path never accepts the field
        self_only = base_request(
            path="update",
            id="node:B",
            title="标题乙",
            body="标题乙改后的独立断言正文内容。",
            duplicate_decision={
                "action": "keep",
                "candidate_card_id": "node:A",
                "keep_title": "标题乙（区分1）",
            },
        )
        blocked = self.evaluate(self_only, existing)
        self.assertEqual(blocked["decision"], "blocked")
        self.assertEqual(
            blocked["error"]["details"]["reason_code"], "duplicate_decision_invalid"
        )

    def test_same_title_block_candidates_and_three_choices(self):
        existing = [{"id": "node:B", "scene_id": "s1", "title": "标题甲", "body": "另一种完全不同的断言说明内容。", "status": "active"}]
        new_body = "新的独立断言内容，且与旧正文明显不同。"
        receipt = self.evaluate(base_request(body=new_body), existing)
        self.assertEqual(receipt["decision"], "blocked")
        details = receipt["error"]["details"]
        self.assertEqual(details["reason_code"], "same_title_decision_required")
        self.assertTrue(receipt["requires_choice"])
        self.assertEqual(receipt["allowed_actions"], ["merge", "supersede", "keep"])
        self.assertEqual(len(receipt["duplicate_candidates"]), 1)
        candidate = receipt["duplicate_candidates"][0]
        self.assertEqual(set(candidate.keys()), {"card_id", "title", "similarity", "recommended_action", "reason", "needs_review"})
        self.assertEqual(candidate["card_id"], "node:B")
        self.assertEqual(candidate["similarity"], 1.0)
        self.assertIn(candidate["recommended_action"], ("merge", "supersede"))
        self.assertTrue(candidate["needs_review"])
        self.assertEqual(candidate["reason"], "same_title_body_differs")
        self.assertEqual(receipt["existing_node_id"], "node:B")

        keep = self.evaluate(base_request(id="node:new", body=new_body, duplicate_decision={"action": "keep", "candidate_card_id": "node:B"}), existing)
        self.assertEqual(keep["decision"], "allowed")
        self.assertEqual(keep["chosen_action"], "keep")
        self.assertFalse(keep["requires_choice"])
        self.assertEqual(keep["node_id"], "node:new")
        self.assertEqual(keep["keep_title"], "标题甲（区分1）")
        self.assertEqual(keep["same_title_count"], 1)
        self.assertTrue(keep["needs_review"])
        self.assertEqual(keep["duplicate_summary"]["same_title_count"], 1)
        self.assertEqual(keep["duplicate_summary"]["actions"], ["merge", "supersede", "keep"])
        explicit_keep = self.evaluate(
            base_request(
                id="node:new",
                body=new_body,
                duplicate_decision={"action": "keep", "candidate_card_id": "node:B", "keep_title": "标题甲·新版"},
            ),
            existing,
        )
        self.assertEqual(explicit_keep["decision"], "allowed")
        self.assertEqual(explicit_keep["keep_title"], "标题甲·新版")
        bad_keep_title = self.evaluate(
            base_request(
                id="node:new",
                body=new_body,
                duplicate_decision={"action": "keep", "candidate_card_id": "node:B", "keep_title": "标题甲"},
            ),
            existing,
        )
        self.assertEqual(bad_keep_title["decision"], "blocked")
        self.assertEqual(bad_keep_title["error"]["details"]["reason_code"], "duplicate_decision_invalid")
        self.assertEqual(bad_keep_title["error"]["details"]["field"], "keep_title")
        collision = existing + [
            {"id": "node:S1", "scene_id": "s1", "title": "标题甲（区分1）", "body": "另一个已经区分过的标题。", "status": "active"}
        ]
        auto2 = self.evaluate(
            base_request(id="node:new", body=new_body, duplicate_decision={"action": "keep", "candidate_card_id": "node:B"}),
            collision,
        )
        self.assertEqual(auto2["decision"], "allowed")
        self.assertEqual(auto2["keep_title"], "标题甲（区分2）")

        supersede = self.evaluate(
            base_request(
                id="node:new",
                body=new_body,
                duplicate_decision={"action": "supersede", "candidate_card_id": "node:B", "evidence": [EVT]},
            ),
            existing,
        )
        self.assertEqual(supersede["decision"], "allowed")
        self.assertEqual(supersede["chosen_action"], "supersede")

        merge = self.evaluate(
            base_request(id="node:new", body=new_body, duplicate_decision={"action": "merge", "candidate_card_id": "node:B"}),
            existing,
        )
        self.assertEqual(merge["decision"], "allowed")
        self.assertEqual(merge["chosen_action"], "merge")
        self.assertEqual(merge["node_id"], "node:new")
        legacy_merge = self.evaluate(
            base_request(
                id="node:new",
                body=new_body,
                duplicate_decision={
                    "action": "merge",
                    "candidate_card_id": "node:B",
                    "keep_card_id": "node:B",
                },
            ),
            existing,
        )
        self.assertEqual(legacy_merge["decision"], "blocked")
        self.assertEqual(legacy_merge["error"]["details"]["reason_code"], "duplicate_decision_invalid")
        self.assertIn("keep_card_id", legacy_merge["error"]["details"]["legacy_fields"])

        self.fixture.set({"gate.pre_write.same_title.level": "warn"})
        self.p = self.fixture.params()
        merge_warn = self.evaluate(
            base_request(id="node:new", body=new_body, duplicate_decision={"action": "merge", "candidate_card_id": "node:B"}),
            existing,
        )
        self.assertIn(merge_warn["decision"], ("allowed", "allowed_with_warnings"))
        self.assertEqual(merge_warn["chosen_action"], "merge")
        warn = self.evaluate(base_request(id="node:new", body=new_body), existing)
        self.assertEqual(warn["decision"], "allowed_with_warnings")
        self.assertFalse(warn["requires_choice"])
        self.assertEqual(len(warn["duplicate_candidates"]), 1)
        self.assertEqual(warn["allowed_actions"], ["merge", "supersede", "keep"])
        self.fixture.set({"gate.pre_write.same_title.level": "off"})
        self.p = self.fixture.params()
        off = self.evaluate(base_request(id="node:new", body=new_body), existing)
        self.assertEqual(off["decision"], "allowed")
        self.assertEqual(off["duplicate_candidates"], [])

    def test_same_title_body_similar_recommends_merge(self):
        body = "这是一个可独立检索的结论内容。"
        existing = [{"id": "node:B", "scene_id": "s1", "title": "标题甲", "body": body + "补充", "status": "active"}]
        receipt = self.evaluate(base_request(body=body), existing)
        self.assertEqual(receipt["decision"], "blocked")
        self.assertEqual(receipt["duplicate_candidates"][0]["recommended_action"], "merge")
        self.assertEqual(receipt["duplicate_candidates"][0]["reason"], "same_title_body_similar")

    def test_invalid_duplicate_decision_blocked_even_at_warn(self):
        existing = [{"id": "node:B", "scene_id": "s1", "title": "标题甲", "body": "另一种完全不同的断言说明内容。", "status": "active"}]
        bad = base_request(body="新的独立断言内容。", duplicate_decision={"action": "keep", "candidate_card_id": "node:ZZZ"})
        receipt = self.evaluate(bad, existing)
        self.assertEqual(receipt["decision"], "blocked")
        self.assertEqual(receipt["error"]["details"]["reason_code"], "duplicate_decision_invalid")
        self.fixture.set({"gate.pre_write.same_title.level": "warn"})
        self.p = self.fixture.params()
        receipt = self.evaluate(bad, existing)
        self.assertEqual(receipt["decision"], "blocked")
        self.assertEqual(receipt["error"]["details"]["reason_code"], "duplicate_decision_invalid")
        bad_evidence = base_request(
            body="新的独立断言内容。",
            duplicate_decision={"action": "supersede", "candidate_card_id": "node:B", "evidence": [{"kind": "event", "event_id": " "}]},
        )
        receipt = self.evaluate(bad_evidence, existing)
        self.assertEqual(receipt["decision"], "blocked")
        self.assertEqual(receipt["error"]["details"]["reason_code"], "duplicate_decision_invalid")
        details = receipt["error"]["details"]
        self.assertEqual(details["sub_reason"], "evidence_item_invalid")
        self.assertEqual(details["issues"][0]["code"], "evidence_item_invalid")
        self.assertEqual(
            details["issues"][0]["path"], "duplicate_decision.evidence[0].event_id"
        )
        self.assertEqual(details["issues"][0]["index"], 0)
        self.assertEqual(details["field"], "evidence")
        bad_action = base_request(
            body="新的独立断言内容。",
            duplicate_decision={"action": "delete", "candidate_card_id": "node:B"},
        )
        bad_action_receipt = self.evaluate(bad_action, existing)
        self.assertEqual(
            bad_action_receipt["error"]["details"]["reason_code"],
            "duplicate_decision_invalid",
        )
        self.assertEqual(
            bad_action_receipt["error"]["details"]["sub_reason"],
            "action_missing_or_invalid",
        )
        self.assertEqual(
            bad_action_receipt["error"]["details"]["issues"][0]["path"],
            "duplicate_decision.action",
        )

    def test_candidate_sorting_limit_and_filtered_pool(self):
        existing = [{"id": "node:E1", "scene_id": "s1", "title": "标题乙", "body": base_request()["body"], "status": "active"}]
        for index in range(10, 0, -1):
            existing.append(
                {
                    "id": f"node:S{index:02d}",
                    "scene_id": "s1",
                    "title": "标题乙",
                    "body": f"另一条不同内容编号{index}。",
                    "status": "active",
                }
            )
        receipt = self.evaluate(base_request(title="标题乙", body=base_request()["body"]), existing)
        candidates = receipt["duplicate_candidates"]
        self.assertEqual(len(candidates), 5)
        self.assertEqual(candidates[0]["card_id"], "node:E1")
        self.assertEqual(candidates[0]["reason"], "exact_duplicate")
        self.assertEqual(candidates[1]["card_id"], "node:S01")
        self.assertEqual([item["card_id"] for item in candidates[1:]], ["node:S01", "node:S02", "node:S03", "node:S04"])
        # anchored / archived / derived superseded are never candidates
        ignored = [
            {"id": "anchor:v1:scene:" + "a" * 32, "scene_id": "s1", "title": "标题乙", "body": base_request()["body"], "status": "active"},
            {"id": "node:AR", "scene_id": "s1", "title": "标题乙", "body": base_request()["body"], "status": "archived"},
            {"id": "node:SU", "scene_id": "s1", "title": "标题乙", "body": base_request()["body"], "status": "active", "derived_status": "superseded"},
        ]
        self.assertEqual(self.evaluate(base_request(title="标题乙"), ignored)["decision"], "allowed")
        self.assertEqual(self.evaluate(base_request(title="标题乙"), ignored)["duplicate_candidates"], [])

    def test_anchor_subject_skips_title_dedupe(self):
        existing = [{"id": "node:A", "scene_id": "s1", "title": "场景锚点", "body": base_request()["body"], "status": "active"}]
        receipt = self.evaluate(
            base_request(id="anchor:v1:scene:" + "b" * 32, title="场景锚点", body="锚点绑定信息"),
            existing,
        )
        self.assertEqual(receipt["decision"], "allowed")
        self.assertEqual(receipt["duplicate_candidates"], [])

    def test_near_title_threshold_and_normalization_switches(self):
        existing_title = "这是一个很长的标题用于测试相似度呀"
        request_title = "这是一个很长的标题用于测试相似度"
        existing = [{"id": "node:C", "scene_id": "s1", "title": existing_title, "body": "另一条不同内容。", "status": "active"}]
        receipt = self.evaluate(base_request(title=request_title), existing)
        self.assertEqual(receipt["decision"], "allowed_with_warnings")
        self.assertEqual(len(receipt["duplicate_candidates"]), 1)
        self.assertEqual(receipt["duplicate_candidates"][0]["recommended_action"], "keep")
        self.assertTrue(receipt["duplicate_candidates"][0]["needs_review"])
        self.assertEqual(receipt["duplicate_candidates"][0]["reason"], "near_title_similar")
        self.fixture.set({"dedupe.similarity_threshold": 0.99})
        self.p = self.fixture.params()
        receipt = self.evaluate(base_request(title=request_title), existing)
        self.assertEqual(receipt["decision"], "allowed")
        self.assertEqual(receipt["duplicate_candidates"], [])
        self.fixture.set({"dedupe.similarity_threshold": 0.5})
        self.p = self.fixture.params()
        low = [{"id": "node:E", "scene_id": "s1", "title": "记忆注人", "body": "另一条不同内容。", "status": "active"}]
        receipt = self.evaluate(base_request(title="记忆注入"), low)
        self.assertEqual(receipt["duplicate_candidates"][0]["reason"], "near_title_similar")
        self.fixture.set({})
        self.p = self.fixture.params()
        self.assertEqual(normalize_title("ＡＢＣ！　", self.p), "abc")
        self.assertEqual(normalize_title(" abc ", self.p), "abc")
        self.assertEqual(normalize_body_exact("a\r\nb\rc "), "a\nb\nc")
        self.assertAlmostEqual(string_similarity("abc", "abc"), 1.0)
        self.assertAlmostEqual(title_similarity("ＡＢＣ！", "abc", self.p), 1.0)
        self.fixture.set({"dedupe.title_normalize.case_fold_latin": False})
        self.p = self.fixture.params()
        self.assertEqual(normalize_title("ABC", self.p), "ABC")
        self.fixture.set({})
        self.p = self.fixture.params()
        # normalized title equality triggers same_title
        existing_norm = [{"id": "node:N", "scene_id": "s1", "title": "ＡＢＣ！ ", "body": "旧内容完全不同。", "status": "active"}]
        receipt = self.evaluate(base_request(title="abc", body="新的独立断言内容，和旧的不一样。"), existing_norm)
        self.assertEqual(receipt["decision"], "blocked")
        self.assertEqual(receipt["error"]["details"]["reason_code"], "same_title_decision_required")

    def test_cross_scene_hint_default_off_and_configurable(self):
        existing = [{"id": "node:X", "scene_id": "s2", "title": "标题甲", "body": "另一场景内容。", "status": "active"}]
        receipt = self.evaluate(base_request(), existing)
        self.assertEqual(receipt["decision"], "allowed")
        self.assertEqual(receipt["duplicate_candidates"], [])
        self.fixture.set({"dedupe.cross_scene_hint": True})
        self.p = self.fixture.params()
        receipt = self.evaluate(base_request(), existing)
        self.assertEqual(receipt["decision"], "allowed_with_warnings")
        self.assertEqual(len(receipt["duplicate_candidates"]), 1)
        self.assertEqual(receipt["duplicate_candidates"][0]["reason"], "cross_scene_same_title")
        self.assertEqual(receipt["duplicate_candidates"][0]["recommended_action"], "keep")

    def test_type_does_not_change_gate_or_candidates(self):
        existing = [{"id": "node:A", "scene_id": "s1", "title": "标题甲", "body": base_request()["body"], "status": "active", "type": "偏好"}]
        receipt_a = self.evaluate(base_request(type=None), existing)
        receipt_b = self.evaluate(base_request(type="随便"), existing)
        self.assertEqual(receipt_a["duplicate_candidates"], receipt_b["duplicate_candidates"])
        self.assertEqual(receipt_a["decision"], receipt_b["decision"])
        self.assertEqual(receipt_a["decision"], "blocked")

    def test_provenance_classification(self):
        self.assertEqual(classify_provenance({"source_kind": "user"}), "user_direct")
        self.assertEqual(classify_provenance({"source_kind": "user_confirmed"}), "user_confirmed")
        self.assertEqual(classify_provenance({"source_kind": "agent"}), "agent_inferred")
        self.assertEqual(classify_provenance({"source_kind": "retrieval_event"}), "agent_inferred")
        self.assertEqual(classify_provenance({"source_kind": "document"}), "external_import")
        self.assertEqual(classify_provenance({"source_kind": "unknown_x"}), "agent_inferred")
        self.assertEqual(
            classify_provenance({"source_kind": "agent", "evidence": [{"kind": "event", "event_id": "user_confirmed:evt-9"}]}),
            "user_confirmed",
        )

    def test_apply_duplicate_decision_function(self):
        candidates = [
            {
                "card_id": "node:B",
                "title": "标题甲",
                "similarity": 1.0,
                "recommended_action": "supersede",
                "reason": "same_title_body_differs",
                "needs_review": True,
            }
        ]
        ok = apply_duplicate_decision({"action": "keep", "candidate_card_id": "node:B"}, candidates, self.p)
        self.assertTrue(ok["ok"])
        self.assertEqual(ok["chosen_action"], "keep")
        bad = apply_duplicate_decision({"action": "keep", "candidate_card_id": "node:Z"}, candidates, self.p)
        self.assertFalse(bad["ok"])
        self.assertEqual(bad["reason_code"], "duplicate_decision_invalid")
        merge = apply_duplicate_decision({"action": "merge", "candidate_card_id": "node:B"}, candidates, self.p)
        self.assertTrue(merge["ok"])
        self.assertEqual(merge["chosen_action"], "merge")
        legacy = apply_duplicate_decision(
            {"action": "merge", "candidate_card_id": "node:B", "merge_card_ids": ["node:B"]},
            candidates,
            self.p,
        )
        self.assertFalse(legacy["ok"])
        self.assertEqual(legacy["reason_code"], "duplicate_decision_invalid")
        self.assertEqual(legacy["details"]["legacy_fields"], ["merge_card_ids"])
        public = compute_duplicate_candidates(
            base_request(body="新的独立断言内容。"),
            [{"id": "node:B", "scene_id": "s1", "title": "标题甲", "body": "另一种完全不同的断言说明内容。", "status": "active"}],
            self.p,
        )
        self.assertEqual(len(public), 1)

    def test_rule_table_reason_codes_stages_and_error_details(self):
        self.assertEqual(STAGE_ORDER, ("write_gate", "quality_gate", "source_required", "pre_write_gate"))
        contract_reasons = {
            "title_missing", "title_too_long", "title_too_short", "title_generic", "body_too_long",
            "reference_text_equals_body", "granularity_multiple_units", "empty_shell_without_source",
            "body_equals_title", "body_too_short", "body_placeholder", "source_missing", "source_invalid",
            "evidence_missing", "evidence_invalid", "retrieval_source_missing", "exact_duplicate",
            "same_title_decision_required", "same_title_decision_invalid", "duplicate_decision_invalid",
            "merge_not_available_in_v1", "gate_unavailable", "near_title_similar", "cross_scene_same_title",
        }
        declared_reasons = set()
        hard_rules = []
        for spec in RULE_SPECS:
            declared_reasons.update(spec["reason_codes"])
            self.assertIn(spec["stage"], STAGE_ORDER)
            if spec["hard_rule"]:
                hard_rules.append(spec["rule_id"])
        self.assertTrue(declared_reasons <= contract_reasons)
        self.assertEqual(
            set(hard_rules),
            {
                "write.title_present", "write.title_length", "write.body_length",
                "write.reference_text_not_body", "quality.empty_shell", "source.required",
                "source.evidence_required", "source.retrieval_event_required",
            },
        )
        receipt = self.evaluate(base_request(source_refs=[]))
        self.assertEqual(receipt["error"]["code"], GATE_BLOCKED_CODE)
        details = receipt["error"]["details"]
        for key in ("stage", "reason_code", "rule_id", "existing_node_id", "suggestion", "findings", "duplicate_candidates"):
            self.assertIn(key, details)
        self.assertEqual(receipt["audit"]["decision"], "blocked")
        self.assertIsNone(receipt["audit"]["gate_error"])
        self.assertEqual(GATE_UNAVAILABLE_CODE, "E_GATE_UNAVAILABLE")


if __name__ == "__main__":
    unittest.main()
