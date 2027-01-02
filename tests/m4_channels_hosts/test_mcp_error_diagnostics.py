"""v5.1.2 E2b (T-1863): MCP entry must not silently rewrite evidence or drop
duplicate_decision; schema-layer vs handler/gate-layer diagnostics are tested
separately (KU-PRD-C-6031)."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from m2_memory_policy.write import PolicyError
from m4_channels_hosts.engine.memory_tools import MemoryTools

from tests.m4_channels_hosts.support import (
    build_dispatcher,
    test_caller,
)
from tests.m2_memory_policy.write_test_support import (
    PTR,
    BankFixture,
    bind_scene,
    make_actor,
)


class _JsonRpcClient:
    """Minimal stdio-equivalent JSON-RPC test client over McpServer.handle."""

    def __init__(self, dispatcher, session_id: str = "e2b-session"):
        from m4_channels_hosts.mcp import CallerContext, McpServer

        self.server = McpServer(dispatcher)
        self.session_id = session_id
        base = test_caller(session=session_id)
        self.caller = CallerContext(
            agent_id=base.agent_id,
            session_id=session_id,
            workspace_roots=base.workspace_roots,
            current_workspace=base.current_workspace,
        )
        self._next_id = 0

    def call_tool(self, name, arguments):
        self._next_id += 1
        message = {
            "jsonrpc": "2.0",
            "id": self._next_id,
            "method": "tools/call",
            "params": {"name": name, "arguments": arguments},
        }
        response = self.server.handle(
            message, session_id=self.session_id, caller=self.caller
        )
        result = response["result"]
        return result["isError"], json.loads(result["content"][0]["text"])


class HandlerLayerDiagnosticsTests(unittest.TestCase):
    """MemoryTools.save_memory over a real isolated engine (handler/gate layer)."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="knowu-e2b-mcp-handler-")
        self.addCleanup(self._tmp.cleanup)
        self.fx = BankFixture(Path(self._tmp.name))
        self.addCleanup(self.fx.close)
        self.engine = self.fx.engine
        self.service = self.fx.service
        self.actor = make_actor()
        self.scene = bind_scene(self.engine, "C:/work/e2b-mcp")
        self.tools = MemoryTools(
            self.engine, self.service, self.actor, self.fx.root, self.fx.store
        )

    def _args(self, **overrides):
        args = {
            "scene_id": self.scene,
            "title": "MCP诊断主题",
            "content": "MCP诊断主题的实质断言正文内容。",
            "source": "user_direct",
            "source_refs": [PTR],
            "evidence": [{"kind": "citation", "source_ref": PTR}],
        }
        args.update(overrides)
        return args

    def _counts(self):
        return (
            self.engine.nodes.count(),
            len(self.engine.edges.list()),
            self.engine.term_keys.count(),
        )

    def _assert_blocked(self, args, *, reason_code: str, sub_reason: str, path: str):
        before = self._counts()
        with self.assertRaises(PolicyError) as ctx:
            self.tools.save_memory(args)
        error = ctx.exception
        self.assertEqual(error.code, "E_CARD_GATE_BLOCKED")
        self.assertEqual(error.details["reason_code"], reason_code)
        self.assertEqual(error.details["sub_reason"], sub_reason)
        self.assertEqual(error.details["issues"][0]["path"], path)
        self.assertEqual(self._counts(), before)
        return error

    # ------------------------------------------------------------------ C4
    def test_explicit_invalid_evidence_not_rewritten_or_filtered(self) -> None:
        error = self._assert_blocked(
            self._args(evidence="not-a-list"),
            reason_code="evidence_invalid",
            sub_reason="not_an_array",
            path="evidence",
        )
        self.assertEqual(error.details["field"], "evidence")
        self.assertIn("不是数组", error.message)
        self.assertIn("issues", error.details)

        error = self._assert_blocked(
            self._args(evidence=[123, "x"]),
            reason_code="evidence_invalid",
            sub_reason="not_an_object",
            path="evidence[0]",
        )
        self.assertEqual(error.details["issues"][0]["index"], 0)
        self.assertNotEqual(error.details["reason_code"], "evidence_missing")
        self.assertIn("evidence[0]", error.message)

    def test_missing_only_when_omitted_or_empty_and_citation_convenience_kept(self) -> None:
        # explicit empty array -> missing
        self._assert_blocked(
            self._args(evidence=[]),
            reason_code="evidence_missing",
            sub_reason="missing_or_empty",
            path="evidence",
        )
        # explicit invalid item -> invalid with path/index (not missing)
        error = self._assert_blocked(
            self._args(evidence=[{"kind": "observation"}]),
            reason_code="evidence_invalid",
            sub_reason="observation.note_missing_or_blank",
            path="evidence[0].note",
        )
        self.assertEqual(error.details["issues"][0]["index"], 0)

        # evidence key completely absent -> legacy convenience builds citation from source_refs
        args = self._args(title="缺省证据便利主题")
        args.pop("evidence")
        saved = self.tools.save_memory(args)
        self.assertTrue(saved["card_id"])
        node = self.engine.nodes.get(saved["card_id"])
        self.assertEqual(
            [dict(item) for item in node.evidence],
            [{"kind": "citation", "source_ref": PTR}],
        )

    def test_explicit_valid_evidence_is_passed_through_unchanged(self) -> None:
        evidence = [{"kind": "observation", "note": "显式合法观察证据。"}]
        saved = self.tools.save_memory(
            self._args(title="显式证据主题", evidence=evidence)
        )
        node = self.engine.nodes.get(saved["card_id"])
        self.assertEqual([dict(item) for item in node.evidence], evidence)

    def test_non_object_duplicate_decision_reaches_gate(self) -> None:
        existing = self.tools.save_memory(self._args())["card_id"]
        for decision in (
            "keep",
            [{"action": "keep", "candidate_card_id": existing}],
        ):
            with self.subTest(decision=decision):
                error = self._assert_blocked(
                    self._args(
                        content="MCP诊断主题的第二条不同实质断言正文内容。",
                        duplicate_decision=decision,
                    ),
                    reason_code="duplicate_decision_invalid",
                    sub_reason="decision_not_object",
                    path="duplicate_decision",
                )
                self.assertEqual(error.details["field"], "duplicate_decision")
                self.assertNotEqual(
                    error.details["reason_code"], "same_title_decision_required"
                )
                self.assertIn("必须是对象", error.message)

        # legit Mapping keep still works
        kept = self.tools.save_memory(
            self._args(
                content="MCP诊断主题的第三条不同实质断言正文内容。",
                duplicate_decision={
                    "action": "keep",
                    "candidate_card_id": existing,
                    "keep_title": "MCP诊断主题（区分1）",
                    "reason": "两者并存",
                },
            )
        )
        self.assertEqual(kept["chosen_action"], "keep")
        self.assertEqual(kept["title"], "MCP诊断主题（区分1）")
        self.assertEqual(self.engine.nodes.get(kept["card_id"]).title, "MCP诊断主题（区分1）")

    def test_gate_layer_duplicate_decision_sub_reasons_and_paths(self) -> None:
        existing = self.tools.save_memory(self._args())["card_id"]
        cases = [
            (
                {
                    "action": "supersede",
                    "candidate_card_id": existing,
                    "evidence": [{"kind": "observation"}],
                },
                "evidence_item_invalid",
                "duplicate_decision.evidence[0].note",
                "evidence",
            ),
            (
                {"action": "keep", "candidate_card_id": "node:does-not-exist"},
                "candidate_missing_or_not_in_receipt",
                "duplicate_decision.candidate_card_id",
                "duplicate_decision.candidate_card_id",
            ),
            (
                {"action": "keep", "candidate_card_id": existing, "keep_title": 123},
                "keep_title_invalid",
                "duplicate_decision.keep_title",
                "keep_title",
            ),
        ]
        for decision, sub_reason, path, field in cases:
            with self.subTest(sub_reason=sub_reason):
                error = self._assert_blocked(
                    self._args(
                        content="MCP诊断主题的第四条不同实质断言正文内容。",
                        duplicate_decision=decision,
                    ),
                    reason_code="duplicate_decision_invalid",
                    sub_reason=sub_reason,
                    path=path,
                )
                self.assertEqual(error.details["field"], field)

    def test_update_memory_does_not_drop_explicit_duplicate_decision(self) -> None:
        card_id = self.tools.save_memory(self._args())["card_id"]
        before = self.engine.nodes.get(card_id)
        with self.assertRaises(PolicyError) as ctx:
            self.tools.update_memory(
                {
                    "card_id": card_id,
                    "content": "原地更新后的正文内容足够长。",
                    "duplicate_decision": "keep",
                }
            )
        error = ctx.exception
        self.assertEqual(error.code, "E_WRITE_REQUEST_INVALID")
        self.assertEqual(error.details["field"], "duplicate_decision")
        self.assertEqual(error.details["reason"], "update_is_in_place_revision_only")
        after = self.engine.nodes.get(card_id)
        self.assertEqual(after.revision, before.revision)
        self.assertEqual(after.body, before.body)


class TransportSchemaLayerTests(unittest.TestCase):
    """Real /mcp transport schema validation vs handler/gate layer diagnostics.

    Strict input schema stays: non-array evidence / non-object
    duplicate_decision are rejected as invalid_argument with a schema path
    BEFORE the handler runs (no gate issues/sub_reason at this layer).  Gate
    level issues/sub_reason/field are asserted through the handler layer above
    and via the engine-error mapping path below.
    """

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="knowu-e2b-mcp-schema-")
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.dispatcher, self.fake, self.params, _ledger = build_dispatcher(self.root)
        self.client = _JsonRpcClient(self.dispatcher)

    def _args(self, **overrides):
        args = {
            "scene_id": "main",
            "title": "模式层对照主题",
            "content": "模式层对照主题的实质正文内容。",
            "source": "user_direct",
            "source_ref": "ref:e2b-1",
        }
        args.update(overrides)
        return args

    def test_tool_schema_still_declares_strict_types(self) -> None:
        tools = {t["name"]: t for t in self.dispatcher.list_tools()}
        save_props = tools["save_memory"]["inputSchema"]["properties"]
        self.assertEqual(save_props["evidence"]["type"], "array")
        self.assertEqual(save_props["evidence"]["items"]["type"], "object")
        self.assertEqual(save_props["duplicate_decision"]["type"], "object")
        update_props = tools["update_memory"]["inputSchema"]["properties"]
        self.assertEqual(update_props["duplicate_decision"]["type"], "object")

    def test_schema_rejects_type_errors_before_handler(self) -> None:
        cases = [
            ({"evidence": "not-a-list"}, "$.evidence"),
            ({"evidence": [123, "x"]}, "$.evidence[0]"),
            ({"duplicate_decision": "keep"}, "$.duplicate_decision"),
            (
                {"duplicate_decision": [{"action": "keep", "candidate_card_id": "node:1"}]},
                "$.duplicate_decision",
            ),
        ]
        for overrides, expected_path in cases:
            with self.subTest(overrides=overrides):
                before_calls = len(self.fake.calls)
                is_error, payload = self.client.call_tool(
                    "save_memory", self._args(**overrides)
                )
                self.assertTrue(is_error)
                error = payload["error"]
                self.assertEqual(error["code"], "invalid_argument")
                self.assertEqual(error["details"]["path"], expected_path)
                # schema layer reports only the path; gate-level issues do not exist here
                self.assertNotIn("issues", error["details"])
                self.assertNotIn("sub_reason", error["details"])
                self.assertNotIn("reason_code", error["details"])
                self.assertEqual(len(self.fake.calls), before_calls)
                self.assertFalse(
                    any(
                        call[0] == "invoke" and call[1] == "save_memory"
                        for call in self.fake.calls
                    )
                )

    def test_engine_gate_error_mapping_carries_issues_and_legacy_fields(self) -> None:
        class _EnginePolicyError(Exception):
            def __init__(self, code, message, details):
                super().__init__(message)
                self.code = code
                self.message = message
                self.details = details

        issues = [
            {
                "code": "uri_contains_whitespace",
                "path": "evidence[1].source_ref.uri",
                "index": 1,
                "message": "evidence[1].source_ref.uri 含空白字符",
            }
        ]
        self.fake.fail_invoke_with = _EnginePolicyError(
            "E_CARD_GATE_BLOCKED",
            "证据不可解析：evidence[1].source_ref.uri 含空白字符",
            {
                "stage": "source_required",
                "reason_code": "evidence_invalid",
                "sub_reason": "uri_contains_whitespace",
                "field": "evidence",
                "issues": issues,
                "findings": [{"rule_id": "source.evidence_required"}],
            },
        )
        is_error, payload = self.client.call_tool(
            "save_memory",
            self._args(
                evidence=[
                    {"kind": "observation", "note": "合法观察证据。"},
                    {"kind": "citation", "source_ref": {"kind": "uri", "uri": "has space"}},
                ]
            ),
        )
        self.assertTrue(is_error)
        error = payload["error"]
        # legacy mapping: E_CARD_GATE_BLOCKED -> invalid_argument
        self.assertEqual(error["code"], "invalid_argument")
        details = error["details"]
        self.assertEqual(details["engine_code"], "E_CARD_GATE_BLOCKED")
        self.assertEqual(details["reason_code"], "evidence_invalid")
        self.assertEqual(details["sub_reason"], "uri_contains_whitespace")
        self.assertEqual(details["field"], "evidence")
        self.assertEqual(details["issues"], issues)
        self.assertEqual(
            details["findings"], [{"rule_id": "source.evidence_required"}]
        )
        # the object-shaped duplicate_decision (schema valid) reaches the handler
        self.fake.fail_invoke_with = None
        is_error, payload = self.client.call_tool(
            "save_memory",
            self._args(
                duplicate_decision={"action": "keep", "candidate_card_id": "node:1"}
            ),
        )
        self.assertFalse(is_error, payload)
        invoke_call = [
            call for call in self.fake.calls if call[0] == "invoke" and call[1] == "save_memory"
        ][-1]
        self.assertEqual(
            invoke_call[2]["duplicate_decision"],
            {"action": "keep", "candidate_card_id": "node:1"},
        )


if __name__ == "__main__":
    unittest.main()
