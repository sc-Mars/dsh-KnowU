import json
import re
import tempfile
import unittest
from pathlib import Path

from m2_memory_policy.parameters import ParameterStore
from m4_channels_hosts.mcp import (
    DangerousToolGate,
    ToolCatalog,
    ToolError,
    default_ledger_path,
)
from m4_channels_hosts.mcp.stable_core import STABLE_CORE_SECTIONS, render_stable_core
from tests.m4_channels_hosts.support import (
    FakeEngineFacade,
    build_dispatcher,
    test_caller,
    write_parameters,
)


class _JsonRpcClient:
    def __init__(self, dispatcher, caller=None):
        from m4_channels_hosts.mcp import McpServer
        from m4_channels_hosts.mcp import CallerContext

        self.server = McpServer(dispatcher)
        self.session_id = "test-session"
        self.caller_base = caller if caller is not None else test_caller(session=self.session_id)
        self._CallerContext = CallerContext
        self._next_id = 0

    def request(self, method, params=None, caller="__default__"):
        self._next_id += 1
        message = {"jsonrpc": "2.0", "id": self._next_id, "method": method, "params": params or {}}
        if caller == "__default__":
            base = self.caller_base
            effective = self._CallerContext(
                agent_id=base.agent_id,
                session_id=self.session_id,
                workspace_roots=base.workspace_roots,
                current_workspace=base.current_workspace,
            )
        else:
            effective = caller
        response = self.server.handle(message, session_id=self.session_id, caller=effective)
        return response

    def call_tool(self, name, arguments, caller="__default__"):
        response = self.request("tools/call", {"name": name, "arguments": arguments}, caller=caller)
        result = response["result"]
        payload = json.loads(result["content"][0]["text"])
        return result["isError"], payload


class McpCatalogTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="knowu-mcp-catalog-")
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)

    def test_tools_list_covers_all_legacy_names_and_descriptions(self):
        dispatcher, _fake, params, _ledger = build_dispatcher(self.root)
        client = _JsonRpcClient(dispatcher)
        init = client.request("initialize", {"protocolVersion": "2025-06-18"})
        self.assertEqual(init["result"]["instructions"], render_stable_core())
        self.assertEqual(dispatcher.instructions(), render_stable_core())
        listed = client.request("tools/list")
        tools = listed["result"]["tools"]
        by_name = {tool["name"]: tool for tool in tools}
        self.assertEqual(set(by_name), {spec["name"] for spec in dispatcher.catalog.list_tools()})
        self.assertNotIn("add_relation", by_name)
        self.assertEqual(len(tools), 33)
        full_params = ParameterStore(write_parameters(self.root / "unwired", {"mcp.tools.unwired.enabled": True}))
        full_catalog = ToolCatalog.load(full_params)
        full_names = {spec["name"] for spec in full_catalog.list_tools()}
        self.assertEqual(full_names, set(dispatcher.catalog.names()))
        self.assertEqual(len(full_names), 45)
        promote = by_name["promote_concept"]
        self.assertEqual(dispatcher.catalog.get("promote_concept").tier, "controlled-write")
        self.assertEqual(dispatcher.catalog.get("promote_concept").registration, "always")
        self.assertEqual(promote["inputSchema"]["required"], ["name"])
        self.assertFalse(promote["inputSchema"]["additionalProperties"])
        self.assertEqual(
            set(promote["inputSchema"]["properties"]),
            {"name", "referenced_node_ids"},
        )
        for forbidden in ("scene_id", "caller", "host", "host_kind", "host_instance"):
            self.assertNotIn(forbidden, promote["inputSchema"]["properties"])
        self.assertEqual(promote["inputSchema"]["properties"]["name"]["minLength"], 1)
        self.assertEqual(
            promote["inputSchema"]["properties"]["referenced_node_ids"]["items"]["minLength"],
            1,
        )
        self.assertEqual(full_names - set(by_name), {
            "add_relation", "clear_memory", "delete_scene", "export_memory",
            "import_memory", "promote_memory", "reject_memory", "rename_scene",
            "set_scene_archived", "rename_project", "delete_project", "set_project_archived",
        })
        for tool in tools:
            self.assertIn("何时该用", tool["description"])
            self.assertIn("何时不该用", tool["description"])
            self.assertIn("inputSchema", tool)
            self.assertIn("outputSchema", tool)
        triggers = dict(STABLE_CORE_SECTIONS)["triggers"]
        feedback = dict(STABLE_CORE_SECTIONS)["feedback"]
        self.assertIn(triggers, by_name["query_memory"]["description"])
        self.assertIn(feedback, by_name["memory_feedback"]["description"])
        # 41 legacy names from the read-only inventory are all present (no count assertion)
        appendix = json.loads(
            (Path(__file__).resolve().parents[2] / "spec/runtime-interface.appendix.json").read_text(encoding="utf-8")
        )
        baseline = appendix["mcp"]["baseline"]
        legacy = (
            list(baseline["canonical"])
            + [item["name"] for item in baseline["aliases"]]
            + list(baseline["maintenance"])
            + [baseline["feedback"]["name"]]
        )
        self.assertEqual(set(legacy) - full_names, set())
        for spec in dispatcher.catalog.list_tools():
            meta = dispatcher.catalog.get(spec["name"])
            self.assertIn(meta.tier, ("read-only", "controlled-write", "dangerous"))
            self.assertTrue(meta.when_to_use and meta.when_not_to_use)
            if meta.tier == "dangerous":
                self.assertIn("默认拒绝", spec["description"])
        # conditional registration follows the external kill switch
        base = ParameterStore(write_parameters(self.root, {}))
        self.assertIn("memory_feedback", {item["name"] for item in ToolCatalog.load(base).list_tools()})
        disabled = ParameterStore(write_parameters(self.root, {"mcp.tools.memory_feedback.enabled": False}))
        disabled_tools = ToolCatalog.load(disabled).list_tools()
        self.assertNotIn("memory_feedback", {item["name"] for item in disabled_tools})
        self.assertEqual(
            {item["name"] for item in disabled_tools},
            {spec["name"] for spec in dispatcher.catalog.list_tools()} - {"memory_feedback"},
        )

    def test_unknown_methods_and_notifications(self):
        dispatcher, _fake, _params, _ledger = build_dispatcher(self.root)
        client = _JsonRpcClient(dispatcher)
        self.assertIsNone(client.server.handle({"jsonrpc": "2.0", "method": "notifications/initialized"}, session_id="s"))
        missing = client.server.handle(
            {"jsonrpc": "2.0", "id": 9, "method": "tools/call", "params": {"name": "nope", "arguments": {}}},
            session_id="s",
        )
        is_error, payload = self._extract(missing)
        self.assertTrue(is_error)
        self.assertEqual(payload["error"]["code"], "invalid_argument")
        unknown = client.request("resources/list")
        self.assertIn("error", unknown)
        self.assertEqual(unknown["error"]["code"], -32601)

    @staticmethod
    def _extract(response):
        result = response["result"]
        return result["isError"], json.loads(result["content"][0]["text"])


class McpQueryTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="knowu-mcp-query-")
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.dispatcher, self.fake, self.params, self.ledger_path = build_dispatcher(self.root)
        self.client = _JsonRpcClient(self.dispatcher)

    def test_no_hit_is_structured_with_unique_query_id(self):
        is_error, first = self.client.call_tool("query_memory", {"scene_id": "main", "query": "zzz-nomatch"})
        self.assertFalse(is_error)
        self.assertEqual(first["matches"], [])
        self.assertTrue(first["empty"])
        self.assertEqual(first["pending_related"], 0)
        self.assertRegex(first["query_id"], re.compile(r"^qid_[0-9a-f]{32}$"))
        self.assertEqual(first["message"], "未找到匹配记忆")
        self.assertEqual(first["message_code"], "no_matching_memory")
        is_error, second = self.client.call_tool("query_memory", {"scene_id": "main", "query": "zzz-nomatch"})
        self.assertFalse(is_error)
        self.assertNotEqual(first["query_id"], second["query_id"])
        for item in (first, second):
            self.assertNotIn("nomatch", item["query_id"])

    def test_hit_keeps_existing_fields_and_omits_no_hit_fields(self):
        is_error, payload = self.client.call_tool(
            "query_memory", {"scene_id": "main", "query": "正文", "top_k": 2, "recall_id_hint": "x"}
        )
        self.assertFalse(is_error)
        self.assertFalse(payload["empty"])
        self.assertTrue(payload["matches"])
        self.assertRegex(payload["query_id"], re.compile(r"^qid_[0-9a-f]{32}$"))
        self.assertNotIn("message", payload)
        self.assertNotIn("message_code", payload)
        self.assertEqual(payload["recall_id"], "rcpt_demo_1")  # existing field preserved
        for match in payload["matches"]:
            self.assertIn("card_id", match)
            self.assertIn("node_id", match)
            self.assertEqual(match["card_id"], match["node_id"])
            self.assertIn("content", match)
            self.assertIn("hit_channels", match)
        # default query is simple-tier preview; include_content=true asks the facade for full body
        self.assertNotEqual(payload["matches"][0]["content"], "正文一")
        is_error, full = self.client.call_tool(
            "query_memory", {"scene_id": "main", "query": "正文", "include_content": True}
        )
        self.assertFalse(is_error)
        self.assertEqual(full["matches"][0]["content"], "正文一")

    def test_old_client_without_scene_or_new_fields_still_works(self):
        # old clients never send the additive fields (include_content / feedback / idempotency_key)
        is_error, payload = self.client.call_tool("query_memory", {"query": "正文", "scene_id": "main"})
        self.assertFalse(is_error)
        self.assertFalse(payload["empty"])
        self.assertIn("query_id", payload)

    def test_engine_failure_is_error_envelope_not_fake_empty(self):
        self.fake.fail_query_with = ToolError("index_unavailable", "索引不可用")
        is_error, payload = self.client.call_tool("query_memory", {"scene_id": "main", "query": "正文"})
        self.assertTrue(is_error)
        self.assertEqual(payload["error"]["code"], "index_unavailable")
        self.assertNotIn("matches", payload)
        self.fake.fail_query_with = RuntimeError("boom")
        is_error, payload = self.client.call_tool("query_memory", {"scene_id": "main", "query": "正文"})
        self.assertTrue(is_error)
        self.assertEqual(payload["error"]["code"], "internal_error")
        self.assertNotIn("boom", json.dumps(payload, ensure_ascii=False))

    def test_read_memory_registers_pending_feedback(self):
        _err, hit = self.client.call_tool("query_memory", {"scene_id": "main", "query": "正文"})
        query_id = hit["query_id"]
        is_error, detail = self.client.call_tool(
            "read_memory", {"card_id": "node:1", "query_id": query_id, "scene_id": "main"}
        )
        self.assertFalse(is_error)
        self.assertEqual(detail["retrieval_tier"], "full")
        self.assertIn("user_original_dialogue_background", detail)
        self.assertEqual(detail["pending_feedback"]["count"], 1)
        self.assertEqual(detail["pending_feedback"]["shown_ids"], ["node:1"])
        self.assertEqual(detail["pending_feedback"]["feedback_hint"]["tool"], "memory_feedback")
        is_error, detail2 = self.client.call_tool(
            "read_memory", {"card_id": "node:2", "query_id": query_id, "scene_id": "main"}
        )
        self.assertFalse(is_error)
        self.assertEqual(detail2["pending_feedback"]["count"], 2)
        # reading the same node again does not double count
        _err, detail3 = self.client.call_tool(
            "read_memory", {"card_id": "node:1", "query_id": query_id, "scene_id": "main"}
        )
        self.assertEqual(detail3["pending_feedback"]["count"], 2)
        # plain read without query_id does not register anything and has no pending_feedback
        is_error, plain = self.client.call_tool("read_memory", {"card_id": "node:1"})
        self.assertFalse(is_error)
        self.assertNotIn("pending_feedback", plain)
        self.assertEqual(plain["content"], "正文一")
        # forged / expired query_id is rejected before returning content
        is_error, bad = self.client.call_tool(
            "read_memory", {"node_id": "node:1", "query_id": "qid_" + "0" * 32, "scene_id": "main"}
        )
        self.assertTrue(is_error)
        self.assertEqual(bad["error"]["code"], "query_id_not_found")
        # feedback consumes pending count
        is_error, fb = self.client.call_tool(
            "memory_feedback", {"scene_id": "main", "query_id": query_id, "used": ["node:1"], "effect": "helped", "evidence": "用了"}
        )
        self.assertFalse(is_error)
        self.assertTrue(fb["ok"])
        _err, after = self.client.call_tool(
            "read_memory", {"card_id": "node:2", "query_id": query_id, "scene_id": "main"}
        )
        self.assertEqual(after["pending_feedback"]["count"], 1)


class McpGovernanceTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="knowu-mcp-gov-")
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.dispatcher, self.fake, self.params, _ledger = build_dispatcher(self.root)
        self.client = _JsonRpcClient(self.dispatcher)

    def test_read_only_and_controlled_write_allowed_by_default(self):
        is_error, scenes = self.client.call_tool("list_scenes", {})
        self.assertFalse(is_error)
        self.assertIn("projects", scenes)
        is_error, status = self.client.call_tool("memory_status", {})
        self.assertFalse(is_error)
        self.assertEqual(status["storage_state"], "ok")
        is_error, saved = self.client.call_tool(
            "save_memory", {"content": "新记忆正文", "title": "新标题", "scene_id": "main", "source_ref": "ref:1"}
        )
        self.assertFalse(is_error)
        self.assertTrue(saved["card_id"])
        # validation still applies to controlled writes
        is_error, invalid = self.client.call_tool("save_memory", {"scene_id": "main"})
        self.assertTrue(is_error)
        self.assertEqual(invalid["error"]["code"], "invalid_argument")

    def test_aliases_resolve_to_canonical_tools(self):
        is_error, alias_payload = self.client.call_tool("list_projects", {})
        self.assertFalse(is_error)
        is_error, canonical_payload = self.client.call_tool("list_scenes", {})
        self.assertFalse(is_error)
        self.assertEqual(alias_payload, canonical_payload)
        invoked = [call[1] for call in self.fake.calls if call[0] == "invoke"]
        self.assertIn("list_scenes", invoked)
        self.assertNotIn("list_projects", invoked)
        for alias, canonical in (
            ("create_project", "create_scene"),
            ("rename_project", "rename_scene"),
            ("delete_project", "delete_scene"),
            ("set_project_archived", "set_scene_archived"),
            ("delete_memory", "archive_memory"),
            ("restore_card", "restore_memory"),
        ):
            self.assertEqual(self.dispatcher.catalog.get(alias).alias_of, canonical)
        # v5.0.0 renamed aliases stay callable and carry an explicit deprecation notice.
        is_error, renamed_alias = self.client.call_tool("delete_memory", {"card_id": "node:missing"})
        self.assertFalse(is_error, renamed_alias)
        self.assertEqual(renamed_alias["deprecation"]["deprecated"], True)
        self.assertEqual(renamed_alias["deprecation"]["tool"], "delete_memory")
        self.assertEqual(renamed_alias["deprecation"]["replaced_by"], "archive_memory")
        is_error, canonical_archive = self.client.call_tool("archive_memory", {"card_id": "node:missing"})
        self.assertFalse(is_error, canonical_archive)
        self.assertNotIn("deprecation", canonical_archive)

    def test_write_gate_duplicate_decision_fields_and_engine_error_mapping(self):
        is_error, saved = self.client.call_tool(
            "save_memory",
            {
                "content": "新正文",
                "title": "新标题",
                "scene_id": "main",
                "duplicate_decision": {"action": "keep", "candidate_card_id": "node:1", "reason": "独立事实"},
            },
        )
        self.assertFalse(is_error)
        self.assertTrue(saved["card_id"])
        invoke_call = [call for call in self.fake.calls if call[0] == "invoke" and call[1] == "save_memory"][-1]
        self.assertEqual(invoke_call[2]["duplicate_decision"]["action"], "keep")
        self.assertEqual(invoke_call[2]["duplicate_decision"]["candidate_card_id"], "node:1")
        # old clients that never send duplicate_decision still pass schema validation
        is_error, legacy_saved = self.client.call_tool("save_memory", {"content": "旧客户端正文", "scene_id": "main"})
        self.assertFalse(is_error)

        class PolicyError(Exception):
            def __init__(self, code, message, details):
                super().__init__(message)
                self.code = code
                self.message = message
                self.details = details

        self.fake.fail_invoke_with = PolicyError(
            "E_CARD_GATE_BLOCKED",
            "写入被门禁拦截",
            {"reason_code": "same_title_decision_required", "duplicate_candidates": [{"card_id": "node:1"}]},
        )
        is_error, blocked = self.client.call_tool("save_memory", {"content": "同题正文", "scene_id": "main"})
        self.assertTrue(is_error)
        self.assertEqual(blocked["error"]["code"], "invalid_argument")
        self.assertEqual(blocked["error"]["details"]["engine_code"], "E_CARD_GATE_BLOCKED")
        self.assertEqual(blocked["error"]["details"]["reason_code"], "same_title_decision_required")
        self.fake.fail_invoke_with = PolicyError("E_GATE_UNAVAILABLE", "门禁不可用", {"failed_stages": ["write_gate"]})
        is_error, unavailable = self.client.call_tool("save_memory", {"content": "x", "scene_id": "main"})
        self.assertTrue(is_error)
        self.assertEqual(unavailable["error"]["code"], "internal_error")
        self.assertEqual(unavailable["error"]["details"]["engine_code"], "E_GATE_UNAVAILABLE")
        self.fake.fail_invoke_with = PolicyError("E_CHANNEL_EVIDENCE_REQUIRED", "缺证据", {})
        is_error, no_evidence = self.client.call_tool("save_memory", {"content": "x", "scene_id": "main"})
        self.assertTrue(is_error)
        self.assertEqual(no_evidence["error"]["code"], "invalid_argument")
        self.assertEqual(no_evidence["error"]["details"]["engine_code"], "E_CHANNEL_EVIDENCE_REQUIRED")

    def test_dangerous_tools_default_deny_with_zero_state_change(self):
        before = self.fake.snapshot()
        dangerous_names = [
            name
            for name in self.dispatcher.catalog.names()
            if self.dispatcher.catalog.get(name).tier == "dangerous"
            and name not in ("archive_memory", "delete_memory", "restore_card")
        ]
        self.assertTrue(dangerous_names)
        # archive_memory stays dangerous; its preview/confirm flow is enforced by the
        # ArchiveService-backed facade (see tests/m4/test_archive_wiring.py).
        self.assertEqual(self.dispatcher.catalog.get("archive_memory").tier, "dangerous")
        self.assertEqual(self.dispatcher.catalog.get("delete_memory").tier, "dangerous")
        self.assertEqual(self.dispatcher.catalog.get("delete_memory").alias_of, "archive_memory")
        self.assertTrue(self.dispatcher.catalog.get("delete_memory").deprecated)
        self.assertIn("已弃用", self.dispatcher.catalog.get("delete_memory").summary)
        self.assertIn("archive_memory", self.dispatcher.catalog.get("delete_memory").summary)
        for name in dangerous_names:
            with self.subTest(tool=name):
                is_error, payload = self.client.call_tool(name, {})
                self.assertTrue(is_error)
                self.assertEqual(payload["error"]["code"], "confirmation_required")
                is_error, payload = self.client.call_tool(name, {"confirm": True, "token": "forged"})
                self.assertTrue(is_error)
                self.assertEqual(payload["error"]["code"], "forbidden")
                self.assertNotIn("Traceback", json.dumps(payload, ensure_ascii=False))
        self.assertEqual([c for c in self.fake.calls if c[0] in ("invoke", "record_feedback", "read")], [])
        self.assertEqual(self.fake.snapshot(), before)

    def test_authorized_maintenance_session_can_call_dangerous_tool(self):
        gate = DangerousToolGate(["maint-session"])
        dispatcher, fake, _params, _ledger = build_dispatcher(self.root / "authorized", gate=gate)
        client = _JsonRpcClient(dispatcher)
        client.session_id = "ordinary"
        is_error, denied = client.call_tool("clear_memory", {})
        self.assertTrue(is_error)
        self.assertEqual(denied["error"]["code"], "confirmation_required")
        client.session_id = "maint-session"
        is_error, ok = client.call_tool("clear_memory", {})
        self.assertFalse(is_error)
        self.assertTrue(ok["ok"])
        self.assertEqual(ok["tool"], "clear_memory")  # delegated to the engine facade
        # unauthorized alias of a dangerous tool is also denied
        client.session_id = "ordinary"
        is_error, denied_alias = client.call_tool("delete_project", {"scene_id": "main"})
        self.assertTrue(is_error)
        self.assertEqual(denied_alias["error"]["code"], "confirmation_required")


class McpFeedbackTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="knowu-mcp-feedback-")
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.overrides = {
            "feedback.rate_limit.max_requests": 5,
            "feedback.rate_limit.window_seconds": 3600,
            "feedback.idempotency_window_seconds": 3600,
            "feedback.max_ids_per_request": 20,
        }
        self.dispatcher, self.fake, self.params, self.ledger_path = build_dispatcher(self.root, overrides=self.overrides)
        self.client = _JsonRpcClient(self.dispatcher)
        self.client.session_id = "session-a"

    def _query(self, session="session-a"):
        self.client.session_id = session
        is_error, payload = self.client.call_tool("query_memory", {"scene_id": "main", "query": "正文"})
        self.assertFalse(is_error)
        return payload["query_id"], [m["card_id"] for m in payload["matches"]]

    def test_schema_and_prechecks(self):
        query_id, ids = self._query()
        cases = [
            ({"scene_id": "other", "query_id": query_id, "used": [ids[0]]}, "E_SCENE_MISMATCH"),
            ({"used": [ids[0]]}, "invalid_argument"),
            ({"query_id": query_id}, "feedback_ids_required"),
            ({"query_id": query_id, "used": []}, "feedback_ids_required"),
            (
                {"query_id": query_id, "used": [ids[0]] * 21},
                "feedback_ids_too_many",
            ),
            (
                {"query_id": query_id, "used": [ids[0]], "effect": "bogus"},
                "invalid_argument",
            ),
            (
                {"query_id": query_id, "used": [ids[0]], "idempotency_key": "short"},
                "invalid_argument",
            ),
            (
                {"query_id": query_id, "used": "node:1"},
                "invalid_argument",
            ),
            (
                # v5.1: tier 与 effect 至少提供一个
                {"scene_id": "main", "query_id": query_id, "used": [ids[0]]},
                "invalid_argument",
            ),
            (
                {"scene_id": "main", "query_id": query_id, "used": [ids[0]], "tier": "T8"},
                "invalid_argument",
            ),
            (
                {"scene_id": "main", "query_id": query_id, "used": [ids[0]], "tier": "T1", "tier_direction": "+"},
                "invalid_argument",
            ),
        ]
        for arguments, expected in cases:
            with self.subTest(arguments=arguments):
                is_error, payload = self.client.call_tool("memory_feedback", arguments)
                self.assertTrue(is_error)
                self.assertEqual(payload["error"]["code"], expected)
        self.assertEqual(self.fake.feedback_events, [])

    def test_attribution_skips_unknown_ids_and_records_ledger(self):
        query_id, ids = self._query()
        before = self.fake.snapshot()
        is_error, payload = self.client.call_tool(
            "memory_feedback",
            {
                "scene_id": "main",
                "query_id": query_id,
                "used": [ids[0], "forged-node"],
                "unused": [ids[1]],
                "effect": "helped",
                "evidence": "本轮采纳第一条",
            },
        )
        self.assertFalse(is_error)
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["recorded"]["used"], 1)
        self.assertEqual(payload["recorded"]["unused"], 1)
        self.assertEqual(payload["nodes_touched"], 2)
        self.assertEqual(payload["skipped"], [{"card_id": "forged-node", "reason": "not_recently_exposed"}])
        self.assertFalse(payload["idempotent_replay"])
        self.assertEqual(self.fake.feedback_events[0]["used"], [ids[0]])
        self.assertEqual(self.fake.feedback_events[0]["unused"], [ids[1]])
        lines = self.ledger_path.read_text(encoding="utf-8").strip().splitlines()
        self.assertEqual(len(lines), 1)
        entry = json.loads(lines[0])
        self.assertEqual(entry["scene_id"], "main")
        self.assertEqual(entry["query_id"], query_id)
        self.assertEqual(entry["used"], [ids[0]])
        self.assertEqual(entry["skipped"][0]["reason"], "not_recently_exposed")
        # feedback never rewrites nodes / scene binding
        self.assertEqual(self.fake.snapshot(), before)

    def test_receipt_and_scene_mismatch_and_fully_unattributed(self):
        query_id, ids = self._query()
        is_error, mismatch = self.client.call_tool(
            "memory_feedback", {"scene_id": "other", "query_id": query_id, "used": [ids[0]], "effect": "helped"}
        )
        self.assertTrue(is_error)
        self.assertEqual(mismatch["error"]["code"], "E_SCENE_MISMATCH")
        is_error, forged = self.client.call_tool(
            "memory_feedback", {"scene_id": "main", "query_id": "qid_" + "f" * 32, "used": [ids[0]], "effect": "helped"}
        )
        self.assertTrue(is_error)
        self.assertEqual(forged["error"]["code"], "feedback_unattributed")
        is_error, not_exposed = self.client.call_tool(
            "memory_feedback", {"scene_id": "main", "query_id": query_id, "used": ["node:999"], "effect": "helped"}
        )
        self.assertTrue(is_error)
        self.assertEqual(not_exposed["error"]["code"], "feedback_unattributed")
        self.assertEqual(not_exposed["error"]["details"]["skipped"][0]["card_id"], "node:999")
        # client-provided session_id cannot widen attribution: receipt belongs to session-a
        from tests.m4_channels_hosts.support import test_caller

        self.client.session_id = "session-b"
        is_error, other_session = self.client.call_tool(
            "memory_feedback",
            {"query_id": query_id, "used": [ids[0]], "effect": "helped", "session_id": "session-a"},
            caller=test_caller(session="session-b"),
        )
        self.assertTrue(is_error)
        self.assertEqual(other_session["error"]["code"], "feedback_unattributed")
        self.assertEqual(self.fake.feedback_events, [])

    def test_legacy_rcpt_receipt_still_works(self):
        query_id, ids = self._query()
        # use the facade-supplied recall_id as old rcpt
        is_error, payload = self.client.call_tool(
            "memory_feedback",
            {"scene_id": "main", "rcpt": "rcpt_demo_1", "used": [ids[0]], "effect": "helped", "evidence": "旧客户端只传 rcpt"},
        )
        self.assertFalse(is_error)
        self.assertTrue(payload["ok"])
        self.assertEqual(self.fake.feedback_events[0]["query_id"], query_id)
        # externally registered L1/injection exposure can also be used through rcpt
        self.dispatcher._exposures.register(  # test-only access to register an injection exposure
            query_id="qid_external", scene_id="main", session_id="session-a", node_ids=[ids[1]], receipt="rcpt_injection"
        )
        is_error, injected = self.client.call_tool(
            "memory_feedback", {"scene_id": "main", "rcpt": "rcpt_injection", "used": [ids[1]], "effect": "helped", "evidence": "注入"}
        )
        self.assertFalse(is_error)
        self.assertTrue(injected["ok"])

    def test_rate_limit_and_idempotent_replay(self):
        overrides = {
            "feedback.rate_limit.max_requests": 2,
            "feedback.rate_limit.window_seconds": 3600,
            "feedback.idempotency_window_seconds": 3600,
        }
        dispatcher, fake, _params, ledger_path = build_dispatcher(self.root / "rl", overrides=overrides)
        client = _JsonRpcClient(dispatcher)
        client.session_id = "s1"
        is_error, hit = client.call_tool("query_memory", {"scene_id": "main", "query": "正文"})
        query_id = hit["query_id"]
        ids = [m["card_id"] for m in hit["matches"]]
        args = {"scene_id": "main", "query_id": query_id, "used": [ids[0]], "effect": "helped", "evidence": "e1", "idempotency_key": "key-aaaaaa"}
        is_error, first = client.call_tool("memory_feedback", args)
        self.assertFalse(is_error)
        self.assertFalse(first["idempotent_replay"])
        is_error, replay = client.call_tool("memory_feedback", args)
        self.assertFalse(is_error)
        self.assertTrue(replay["idempotent_replay"])
        self.assertEqual(replay["recorded"], first["recorded"])
        self.assertEqual(len(fake.feedback_events), 1)
        self.assertEqual(len(ledger_path.read_text(encoding="utf-8").strip().splitlines()), 1)
        # derived idempotency (no explicit key): identical payload within window replays
        derived_args = {"scene_id": "main", "query_id": query_id, "used": [ids[1]], "effect": "helped", "evidence": "e2"}
        is_error, derived = client.call_tool("memory_feedback", derived_args)
        self.assertFalse(is_error)
        self.assertFalse(derived["idempotent_replay"])
        is_error, derived_replay = client.call_tool("memory_feedback", derived_args)
        self.assertFalse(is_error)
        self.assertTrue(derived_replay["idempotent_replay"])
        self.assertEqual(len(fake.feedback_events), 2)
        # quota (2 accepted requests) is now exhausted: a third distinct request is rate limited, zero state change
        is_error, limited = client.call_tool(
            "memory_feedback",
            {"scene_id": "main", "query_id": query_id, "used": [ids[0]], "effect": "helped", "evidence": "e3", "idempotency_key": "key-bbbbbb"},
        )
        self.assertTrue(is_error)
        self.assertEqual(limited["error"]["code"], "feedback_rate_limited")
        self.assertGreaterEqual(limited["error"]["details"]["retry_after_s"], 1)
        self.assertEqual(len(fake.feedback_events), 2)
        self.assertEqual(len(ledger_path.read_text(encoding="utf-8").strip().splitlines()), 2)
        # replays keep working after quota exhaustion (no new state change)
        is_error, replay2 = client.call_tool("memory_feedback", args)
        self.assertFalse(is_error)
        self.assertTrue(replay2["idempotent_replay"])

    def test_engine_feedback_failure_is_reported_not_ok(self):
        query_id, ids = self._query()
        self.fake.fail_feedback_with = RuntimeError("engine down")
        is_error, payload = self.client.call_tool(
            "memory_feedback", {"scene_id": "main", "query_id": query_id, "used": [ids[0]], "effect": "helped", "evidence": "e"}
        )
        self.assertTrue(is_error)
        self.assertEqual(payload["error"]["code"], "feedback_failed")
        self.fake.fail_feedback_with = ToolError("feedback_rejected", "引擎拒绝")
        is_error, payload = self.client.call_tool(
            "memory_feedback", {"scene_id": "main", "query_id": query_id, "used": [ids[0]], "effect": "helped", "evidence": "e"}
        )
        self.assertTrue(is_error)
        self.assertEqual(payload["error"]["code"], "feedback_rejected")
        self.assertEqual(self.fake.feedback_events, [])

    def test_piggyback_feedback_shares_pipeline_and_never_blocks_query(self):
        query_id, ids = self._query()
        is_error, payload = self.client.call_tool(
            "query_memory",
            {
                "scene_id": "main",
                "query": "正文",
                "feedback": {"query_id": query_id, "used": [ids[0]], "effect": "helped", "evidence": "捎带"},
            },
        )
        self.assertFalse(is_error)
        self.assertTrue(payload["matches"])
        self.assertTrue(payload["feedback_receipt"]["applied"])
        self.assertIsNone(payload["feedback_receipt"]["error_code"])
        self.assertEqual(len(self.fake.feedback_events), 1)
        # bad piggyback receipt: query still succeeds, receipt carries the error code
        is_error, payload2 = self.client.call_tool(
            "query_memory",
            {
                "scene_id": "main",
                "query": "正文",
                "feedback": {"query_id": "qid_" + "a" * 32, "used": [ids[0]], "effect": "helped", "evidence": "坏回执"},
            },
        )
        self.assertFalse(is_error)
        self.assertTrue(payload2["matches"])
        self.assertFalse(payload2["feedback_receipt"]["applied"])
        self.assertEqual(payload2["feedback_receipt"]["error_code"], "feedback_unattributed")
        self.assertEqual(len(self.fake.feedback_events), 1)

    def test_feedback_max_ids_follows_external_parameter(self):
        overrides = {"feedback.max_ids_per_request": 2, "feedback.rate_limit.max_requests": 50}
        dispatcher, fake, _params, _ledger = build_dispatcher(self.root / "maxids", overrides=overrides)
        client = _JsonRpcClient(dispatcher)
        is_error, hit = client.call_tool("query_memory", {"scene_id": "main", "query": "正文"})
        self.assertFalse(is_error)
        schema = next(t for t in dispatcher.list_tools() if t["name"] == "memory_feedback")["inputSchema"]
        self.assertEqual(schema["properties"]["used"]["maxItems"], 2)
        query_schema = next(t for t in dispatcher.list_tools() if t["name"] == "query_memory")["inputSchema"]
        self.assertEqual(query_schema["properties"]["feedback"]["properties"]["used"]["maxItems"], 2)
        is_error, too_many = client.call_tool(
            "memory_feedback",
            {"scene_id": "main", "query_id": hit["query_id"], "used": ["a", "b", "c"]},
        )
        self.assertTrue(is_error)
        self.assertEqual(too_many["error"]["code"], "feedback_ids_too_many")


if __name__ == "__main__":
    unittest.main()
