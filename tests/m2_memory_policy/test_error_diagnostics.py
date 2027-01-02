"""v5.1.2 E2b (T-1863): write-gate evidence / duplicate_decision field-level
diagnostics (KU-PRD-C-6031) — issues[]/sub_reason/field/message + legacy compat."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from m2_memory_policy.write import (
    apply_duplicate_decision,
    evaluate_write,
    resolve_policy_params,
)

from .write_test_support import (
    EVT,
    PTR,
    BankFixture,
    ParameterFixture,
    base_request,
    bind_scene,
    make_actor,
)

_GENERIC_DECISION_MESSAGE = (
    "duplicate_decision 非法、候选不属于本次回执或包含已移除的旧字段"
)


class EvidenceDiagnosticsTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="knowu-e2b-errors-")
        self.addCleanup(self._tmp.cleanup)
        self.fixture = ParameterFixture(Path(self._tmp.name))
        self.p = self.fixture.params()

    def evaluate(self, request, existing=None):
        return evaluate_write(request, list(existing or []), self.p)

    def _assert_issue(
        self,
        receipt,
        *,
        reason_code: str,
        code: str,
        path: str,
        index: int | None = None,
        field: str = "evidence",
    ):
        self.assertEqual(receipt["decision"], "blocked")
        error = receipt["error"]
        self.assertEqual(error["code"], "E_CARD_GATE_BLOCKED")
        details = error["details"]
        self.assertEqual(details["reason_code"], reason_code)
        self.assertEqual(details["sub_reason"], code)
        self.assertEqual(details["field"], field)
        issues = details["issues"]
        self.assertIsInstance(issues, list)
        self.assertGreaterEqual(len(issues), 1)
        first = issues[0]
        self.assertEqual(first["code"], code)
        self.assertEqual(first["path"], path)
        if index is not None:
            self.assertEqual(first.get("index"), index)
        self.assertIsInstance(details["findings"], list)
        self.assertGreaterEqual(len(details["findings"]), 1)
        for finding in details["findings"]:
            for key in ("rule_id", "stage", "severity", "reason_code", "message", "suggestion"):
                self.assertIn(key, finding)
        return details

    # ------------------------------------------------------------------ C1
    def test_evidence_missing_or_empty(self) -> None:
        omitted = base_request()
        omitted.pop("evidence")
        receipt = self.evaluate(omitted)
        details = self._assert_issue(
            receipt,
            reason_code="evidence_missing",
            code="missing_or_empty",
            path="evidence",
        )
        self.assertEqual(details["issues"][0]["code"], "missing_or_empty")
        self.assertIn("evidence", receipt["error"]["message"])
        self.assertIn("缺失或为空数组", receipt["error"]["message"])

        empty = self.evaluate(base_request(evidence=[]))
        self._assert_issue(
            empty,
            reason_code="evidence_missing",
            code="missing_or_empty",
            path="evidence",
        )

    def test_evidence_not_array_is_invalid_not_missing(self) -> None:
        receipt = self.evaluate(base_request(evidence="observation: 不是数组"))
        details = self._assert_issue(
            receipt,
            reason_code="evidence_invalid",
            code="not_an_array",
            path="evidence",
        )
        self.assertEqual(details["issues"][0]["expected"], "array")
        self.assertIn("不是数组", receipt["error"]["message"])

    def test_evidence_item_not_object(self) -> None:
        receipt = self.evaluate(base_request(evidence=[123, "x"]))
        details = self._assert_issue(
            receipt,
            reason_code="evidence_invalid",
            code="not_an_object",
            path="evidence[0]",
            index=0,
        )
        self.assertEqual(details["issues"][0]["expected"], "object")
        self.assertIn("evidence[0]", receipt["error"]["message"])
        self.assertIn("另有 1 项问题", receipt["error"]["message"])

    def test_evidence_unknown_or_missing_kind(self) -> None:
        for value, needle in (({"kind": "bogus"}, "bogus"), ({}, "缺失")):
            with self.subTest(value=value):
                receipt = self.evaluate(base_request(evidence=[value]))
                details = self._assert_issue(
                    receipt,
                    reason_code="evidence_invalid",
                    code="unknown_kind",
                    path="evidence[0].kind",
                    index=0,
                )
                allowed = details["issues"][0]["allowed"]
                self.assertEqual(
                    allowed, ["observation", "citation", "event", "reference_text"]
                )
                self.assertIn(needle, receipt["error"]["message"])

    def test_observation_note_missing_or_blank(self) -> None:
        for value in ({"kind": "observation"}, {"kind": "observation", "note": "   "}):
            with self.subTest(value=value):
                receipt = self.evaluate(base_request(evidence=[value]))
                self._assert_issue(
                    receipt,
                    reason_code="evidence_invalid",
                    code="observation.note_missing_or_blank",
                    path="evidence[0].note",
                    index=0,
                )
                self.assertIn("evidence[0].note", receipt["error"]["message"])

    def test_citation_field_level_errors(self) -> None:
        cases = [
            (
                {"kind": "citation", "source_ref": {"kind": "uri", "uri": "has space"}},
                "uri_contains_whitespace",
                "evidence[0].source_ref.uri",
            ),
            (
                {"kind": "citation", "source_ref": {"kind": "uri"}},
                "missing_required_field",
                "evidence[0].source_ref.uri",
            ),
            (
                {"kind": "citation", "source_ref": {"kind": "uri", "uri": 123}},
                "invalid_type",
                "evidence[0].source_ref.uri",
            ),
            (
                {
                    "kind": "citation",
                    "source_ref": dict(PTR, offset={"start": 5, "end": 5}),
                },
                "offset_range_invalid",
                "evidence[0].source_ref.offset",
            ),
        ]
        for item, code, path in cases:
            with self.subTest(code=code):
                receipt = self.evaluate(base_request(evidence=[item]))
                self._assert_issue(
                    receipt,
                    reason_code="evidence_invalid",
                    code=code,
                    path=path,
                    index=0,
                )
                self.assertIn(path, receipt["error"]["message"])

    def test_event_and_reference_text_errors(self) -> None:
        for value in ({"kind": "event"}, {"kind": "event", "event_id": "  "}):
            with self.subTest(value=value):
                receipt = self.evaluate(base_request(evidence=[value]))
                self._assert_issue(
                    receipt,
                    reason_code="evidence_invalid",
                    code="event_id_missing_or_blank",
                    path="evidence[0].event_id",
                    index=0,
                )
        unavailable = self.evaluate(base_request(evidence=[{"kind": "reference_text"}]))
        self._assert_issue(
            unavailable,
            reason_code="evidence_invalid",
            code="reference_text_unavailable",
            path="evidence[0]",
            index=0,
        )
        # available reference_text makes the same item valid
        ok = self.evaluate(
            base_request(
                evidence=[{"kind": "reference_text"}],
                reference_text="这是一段可用的参考原文内容。",
            )
        )
        self.assertEqual(ok["decision"], "allowed")

    def test_second_item_bad_points_to_index_one(self) -> None:
        receipt = self.evaluate(
            base_request(
                evidence=[
                    {"kind": "observation", "note": "第一条观察证据合法。"},
                    {
                        "kind": "citation",
                        "source_ref": {"kind": "uri", "uri": "has space"},
                    },
                ]
            )
        )
        details = self._assert_issue(
            receipt,
            reason_code="evidence_invalid",
            code="uri_contains_whitespace",
            path="evidence[1].source_ref.uri",
            index=1,
        )
        self.assertEqual(len(details["issues"]), 1)
        self.assertIn("evidence[1].source_ref.uri", receipt["error"]["message"])

    # ------------------------------------------------------------------ C2
    def test_multi_cause_evidence_invalid_plus_source_missing(self) -> None:
        receipt = self.evaluate(
            base_request(source_refs=[], evidence="observation: 不是数组")
        )
        self.assertEqual(receipt["decision"], "blocked")
        error = receipt["error"]
        details = error["details"]
        self.assertEqual(error["code"], "E_CARD_GATE_BLOCKED")
        # top-level reason_code stays the first blocking cause (legacy compat)
        self.assertEqual(details["reason_code"], "source_missing")
        self.assertEqual(details["sub_reason"], details["issues"][0]["code"])
        findings = details["findings"]
        self.assertGreaterEqual(len(findings), 2)
        reasons = [f["reason_code"] for f in findings]
        self.assertIn("source_missing", reasons)
        self.assertIn("evidence_invalid", reasons)
        rules = [f["rule_id"] for f in findings]
        self.assertIn("source.required", rules)
        self.assertIn("source.evidence_required", rules)
        issues = details["issues"]
        self.assertGreaterEqual(len(issues), 2)
        paths = [item["path"] for item in issues]
        self.assertIn("source_refs", paths)
        self.assertIn("evidence", paths)
        self.assertEqual(issues[0]["path"], "source_refs")
        self.assertEqual(issues[1]["path"], "evidence")
        self.assertEqual(issues[1]["code"], "not_an_array")
        self.assertIn("missing_or_empty", details["sub_reason"])
        self.assertIn("source_refs", error["message"])
        self.assertIn("另有 1 项问题", error["message"])
        self.assertIsInstance(details["field"], str)
        self.assertTrue(details["field"])


class DuplicateDecisionDiagnosticsTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="knowu-e2b-dec-")
        self.addCleanup(self._tmp.cleanup)
        self.fixture = ParameterFixture(Path(self._tmp.name))
        self.p = self.fixture.params()
        self.existing = [
            {
                "id": "node:B",
                "scene_id": "s1",
                "title": "标题甲",
                "body": "另一种完全不同的断言说明内容。",
                "status": "active",
                "source_kind": "agent",
            }
        ]
        self.base = base_request(
            id="node:new",
            title="标题甲",
            body="新的独立断言内容，且与旧正文明显不同。",
        )

    def _evaluate(self, decision):
        request = dict(self.base)
        request["duplicate_decision"] = decision
        return evaluate_write(request, list(self.existing), self.p)

    def _assert_sub_reason(
        self,
        receipt,
        *,
        sub_reason: str,
        path: str,
        expected_field: str | None = None,
    ):
        self.assertEqual(receipt["decision"], "blocked")
        error = receipt["error"]
        self.assertEqual(error["code"], "E_CARD_GATE_BLOCKED")
        details = error["details"]
        self.assertEqual(details["reason_code"], "duplicate_decision_invalid")
        self.assertEqual(details["sub_reason"], sub_reason)
        issues = details["issues"]
        self.assertGreaterEqual(len(issues), 1)
        self.assertEqual(issues[0]["code"], sub_reason)
        self.assertEqual(issues[0]["path"], path)
        if expected_field is not None:
            self.assertEqual(details["field"], expected_field)
        else:
            self.assertIn(details["field"], (path, path.rsplit(".", 1)[-1]))
        self.assertIsInstance(details["findings"], list)
        # legacy findings/rule/reason_code structure stays intact
        block = [f for f in details["findings"] if f.get("severity") == "block"][-1]
        self.assertEqual(block["rule_id"], "pre_write.same_title")
        self.assertEqual(block["reason_code"], "duplicate_decision_invalid")
        self.assertEqual(block["details"]["sub_reason"], sub_reason)
        # message must be sub-reason specific (no generic catch-all sentence)
        self.assertNotEqual(error["message"], _GENERIC_DECISION_MESSAGE)
        self.assertTrue(error["message"].strip())
        return details

    # ------------------------------------------------------------------ C3
    def test_decision_not_object(self) -> None:
        for decision in ("keep", [{"action": "keep", "candidate_card_id": "node:B"}], 7, None):
            if decision is None:
                continue  # None means "no decision" on the gate path
            with self.subTest(decision=decision):
                details = self._assert_sub_reason(
                    self._evaluate(decision),
                    sub_reason="decision_not_object",
                    path="duplicate_decision",
                )
                self.assertEqual(details["field"], "duplicate_decision")
                self.assertEqual(details["reason"], "decision_missing")
                self.assertIn("必须是对象", self._evaluate(decision)["error"]["message"])

    def test_unknown_or_legacy_fields(self) -> None:
        receipt = self._evaluate(
            {
                "action": "keep",
                "candidate_card_id": "node:B",
                "merge_card_ids": ["node:B"],
            }
        )
        details = self._assert_sub_reason(
            receipt,
            sub_reason="unknown_fields",
            path="duplicate_decision.merge_card_ids",
        )
        self.assertEqual(details["legacy_fields"], ["merge_card_ids"])
        self.assertIn("merge_card_ids", details["unknown_fields"])
        self.assertIn("旧占位字段", receipt["error"]["message"])
        self.assertIn("已移除", receipt["error"]["message"])
        other = self._evaluate(
            {"action": "keep", "candidate_card_id": "node:B", "bogus": 1}
        )
        self._assert_sub_reason(
            other,
            sub_reason="unknown_fields",
            path="duplicate_decision.bogus",
        )

    def test_action_missing_or_invalid(self) -> None:
        for decision in (
            {"candidate_card_id": "node:B"},
            {"action": "mergeX", "candidate_card_id": "node:B"},
            {"action": "delete", "candidate_card_id": "node:B"},
        ):
            with self.subTest(decision=decision):
                receipt = self._evaluate(decision)
                details = self._assert_sub_reason(
                    receipt,
                    sub_reason="action_missing_or_invalid",
                    path="duplicate_decision.action",
                )
                self.assertEqual(details["issues"][0]["allowed"], ["merge", "supersede", "keep"])
                self.assertIn("action", receipt["error"]["message"])

    def test_candidate_missing_or_not_in_receipt(self) -> None:
        for decision in ({"action": "keep"}, {"action": "keep", "candidate_card_id": "node:ZZZ"}):
            with self.subTest(decision=decision):
                receipt = self._evaluate(decision)
                details = self._assert_sub_reason(
                    receipt,
                    sub_reason="candidate_missing_or_not_in_receipt",
                    path="duplicate_decision.candidate_card_id",
                )
                self.assertEqual(details["issues"][0]["allowed"], ["node:B"])
                self.assertEqual(details["same_title_ids"], ["node:B"])
                self.assertIn("candidate_card_id", receipt["error"]["message"])

    def test_decision_evidence_not_array_and_item_invalid(self) -> None:
        non_array = self._evaluate(
            {"action": "supersede", "candidate_card_id": "node:B", "evidence": "note"}
        )
        details = self._assert_sub_reason(
            non_array,
            sub_reason="evidence_not_array",
            path="duplicate_decision.evidence",
            expected_field="evidence",
        )
        self.assertEqual(details["field"], "evidence")
        self.assertIn("必须是数组", non_array["error"]["message"])

        bad_item = self._evaluate(
            {
                "action": "supersede",
                "candidate_card_id": "node:B",
                "evidence": [{"kind": "observation"}],
            }
        )
        details = self._assert_sub_reason(
            bad_item,
            sub_reason="evidence_item_invalid",
            path="duplicate_decision.evidence[0].note",
            expected_field="evidence",
        )
        issue = details["issues"][0]
        self.assertEqual(issue["index"], 0)
        self.assertEqual(issue["reason"], "observation.note_missing_or_blank")
        self.assertEqual(details["field"], "evidence")
        self.assertIn("duplicate_decision.evidence[0].note", bad_item["error"]["message"])

        bad_second = self._evaluate(
            {
                "action": "supersede",
                "candidate_card_id": "node:B",
                "evidence": [
                    {"kind": "observation", "note": "合法证据。"},
                    {"kind": "citation", "source_ref": {"kind": "uri", "uri": "has space"}},
                ],
            }
        )
        details = self._assert_sub_reason(
            bad_second,
            sub_reason="evidence_item_invalid",
            path="duplicate_decision.evidence[1].source_ref.uri",
            expected_field="evidence",
        )
        self.assertEqual(details["issues"][0]["index"], 1)

    def test_scalar_field_sub_reasons(self) -> None:
        cases = [
            (
                {"action": "keep", "candidate_card_id": "node:B", "reason": 123},
                "reason_not_string",
                "duplicate_decision.reason",
                "reason",
            ),
            (
                {"action": "keep", "candidate_card_id": "node:B", "keep_title": 123},
                "keep_title_invalid",
                "duplicate_decision.keep_title",
                "keep_title",
            ),
            (
                {"action": "keep", "candidate_card_id": "node:B", "keep_title": "   "},
                "keep_title_invalid",
                "duplicate_decision.keep_title",
                "keep_title",
            ),
            (
                {"action": "merge", "candidate_card_id": "node:B", "confirm": "yes"},
                "confirm_flag_not_boolean",
                "duplicate_decision.confirm",
                "confirm",
            ),
            (
                {"action": "merge", "candidate_card_id": "node:B", "preview": 1},
                "confirm_flag_not_boolean",
                "duplicate_decision.preview",
                "preview",
            ),
            (
                {"action": "merge", "candidate_card_id": "node:B", "confirm_token": "  "},
                "confirm_token_invalid",
                "duplicate_decision.confirm_token",
                "confirm_token",
            ),
            (
                {"action": "merge", "candidate_card_id": "node:B", "confirmed_by": 123},
                "confirmed_by_not_string",
                "duplicate_decision.confirmed_by",
                "confirmed_by",
            ),
        ]
        for decision, sub_reason, path, field in cases:
            with self.subTest(sub_reason=sub_reason, path=path):
                receipt = self._evaluate(decision)
                details = self._assert_sub_reason(receipt, sub_reason=sub_reason, path=path)
                self.assertEqual(details["field"], field)
                self.assertIn(path, receipt["error"]["message"])
                if sub_reason == "keep_title_invalid":
                    self.assertIn("max_chars", details["issues"][0])

    def test_legit_keep_supersede_merge_gate_decisions_unchanged(self) -> None:
        keep = self._evaluate(
            {
                "action": "keep",
                "candidate_card_id": "node:B",
                "keep_title": "标题甲·新版",
                "reason": "两者并存",
            }
        )
        self.assertEqual(keep["decision"], "allowed")
        self.assertEqual(keep["chosen_action"], "keep")
        self.assertEqual(keep["keep_title"], "标题甲·新版")
        supersede = self._evaluate(
            {
                "action": "supersede",
                "candidate_card_id": "node:B",
                "evidence": [EVT],
            }
        )
        self.assertEqual(supersede["decision"], "allowed")
        self.assertEqual(supersede["chosen_action"], "supersede")
        merge = self._evaluate({"action": "merge", "candidate_card_id": "node:B"})
        self.assertEqual(merge["decision"], "allowed")
        self.assertEqual(merge["chosen_action"], "merge")

    def test_apply_duplicate_decision_function_message_and_issues(self) -> None:
        candidates = [
            {"card_id": "node:B", "reason": "same_title_body_differs"},
        ]
        ok = apply_duplicate_decision(
            {"action": "keep", "candidate_card_id": "node:B"}, candidates, self.p
        )
        self.assertTrue(ok["ok"])
        self.assertIsNone(ok["message"])
        self.assertEqual(ok["issues"], [])
        bad = apply_duplicate_decision("not-an-object", candidates, self.p)
        self.assertFalse(bad["ok"])
        self.assertEqual(bad["reason_code"], "duplicate_decision_invalid")
        self.assertEqual(bad["issues"][0]["code"], "decision_not_object")
        self.assertIn("必须是对象", bad["message"])
        self.assertEqual(bad["details"]["sub_reason"], "decision_not_object")


class BlockedZeroWriteTests(unittest.TestCase):
    """C5: blocked requests leave nodes / edges / term_keys / relation ops unchanged."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="knowu-e2b-zero-")
        self.addCleanup(self._tmp.cleanup)
        self.fx = BankFixture(Path(self._tmp.name))
        self.addCleanup(self.fx.close)
        self.engine = self.fx.engine
        self.service = self.fx.service
        self.actor = make_actor()
        self.scene = bind_scene(self.engine, "C:/work/e2b-zero")
        self.saved = self.service.save(
            base_request(
                scene_id=self.scene,
                title="阻断对照主题",
                body="阻断对照主题的第一条实质断言正文。",
            ),
            actor=self.actor,
        )
        self.assertEqual(self.saved["decision"], "allowed")

    def _counts(self):
        return (
            self.engine.nodes.count(),
            len(self.engine.edges.list()),
            self.engine.term_keys.count(),
            len(self.engine.relation_ops.list()),
        )

    def _save(self, **overrides):
        payload = base_request(
            scene_id=self.scene,
            title="阻断对照主题",
            body="阻断对照主题的第二条不同实质断言正文内容。",
            source_kind="agent",
            source_refs=[PTR],
            evidence=[{"kind": "citation", "source_ref": PTR}],
        )
        payload.update(overrides)
        return self.service.save(payload, actor=self.actor)

    def test_blocked_cases_zero_state_change_and_legit_control_succeeds(self) -> None:
        before = self._counts()
        cases = [
            ({"evidence": "observation: 不是数组"}, "evidence_invalid", "not_an_array"),
            ({"evidence": [123, "x"]}, "evidence_invalid", "not_an_object"),
            ({"evidence": []}, "evidence_missing", "missing_or_empty"),
            (
                {"duplicate_decision": "keep"},
                "duplicate_decision_invalid",
                "decision_not_object",
            ),
            (
                {
                    "duplicate_decision": {
                        "action": "supersede",
                        "candidate_card_id": self.saved["node_id"],
                        "evidence": [{"kind": "observation"}],
                    }
                },
                "duplicate_decision_invalid",
                "evidence_item_invalid",
            ),
        ]
        for overrides, reason_code, sub_reason in cases:
            with self.subTest(overrides=overrides):
                blocked = self._save(**overrides)
                self.assertEqual(blocked["decision"], "blocked")
                self.assertEqual(blocked["error"]["code"], "E_CARD_GATE_BLOCKED")
                details = blocked["error"]["details"]
                self.assertEqual(details["reason_code"], reason_code)
                self.assertEqual(details["sub_reason"], sub_reason)
                self.assertIsInstance(details["issues"], list)
                self.assertTrue(details["issues"])
                self.assertIsInstance(details["field"], str)
                self.assertEqual(self._counts(), before)

        # valid control (fresh title, no same-title conflict) persists one node
        allowed = self._save(
            title="合法对照主题",
            body="合法对照主题的独立实质断言正文内容。",
        )
        self.assertEqual(allowed["decision"], "allowed")
        self.assertTrue(allowed["node_id"])
        self.assertEqual(
            self._counts()[:3],
            (before[0] + 1, before[1], before[2]),
        )


if __name__ == "__main__":
    unittest.main()
