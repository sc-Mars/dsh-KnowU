import hashlib
import json
import unittest
from pathlib import Path

from m2_memory_policy.parameters import ParameterStore
from m4_channels_hosts.http import InternalTokenStore, build_http_application
from m4_channels_hosts.mcp import ToolCatalog
from m4_channels_hosts.mcp import registry as registry_module
from m4_channels_hosts.mcp.stable_core import (
    STABLE_CORE_RENDER_ORDER,
    STABLE_CORE_RENDER_SHA256,
    STABLE_CORE_SECTIONS,
    render_stable_core,
)
from m4_channels_hosts.runtime import RuntimeStatus
from scripts import freeze_runtime_contracts as freeze
from scripts import generate_mcp_catalog as catalog_generator
from scripts import verify_runtime_surfaces as verify
from tests.m4_channels_hosts.support import build_dispatcher

ROOT = Path(__file__).resolve().parents[2]


class RuntimeSnapshotTests(unittest.TestCase):
    def setUp(self):
        self.ct1 = json.loads((ROOT / "spec/ct01_engine_mcp_tools.json").read_text(encoding="utf-8"))
        self.ct2 = json.loads((ROOT / "spec/ct02_internal_http.json").read_text(encoding="utf-8"))
        self.appendix = json.loads(
            (ROOT / "spec/runtime-interface.appendix.json").read_text(encoding="utf-8")
        )

    def test_snapshots_are_fresh_against_runtime_facts(self):
        fresh_ct1 = json.dumps(freeze.build_ct1_snapshot(), ensure_ascii=False, indent=2) + "\n"
        fresh_ct2 = json.dumps(freeze.build_ct2_snapshot(), ensure_ascii=False, indent=2) + "\n"
        self.assertEqual((ROOT / "spec/ct01_engine_mcp_tools.json").read_text(encoding="utf-8"), fresh_ct1)
        self.assertEqual((ROOT / "spec/ct02_internal_http.json").read_text(encoding="utf-8"), fresh_ct2)

    def test_verify_runtime_surfaces_all_pass(self):
        passed, results = verify.verify()
        self.assertTrue(passed, [item for item in results if not item["ok"]])
        self.assertGreater(len(results), 0)

    def test_ct1_metadata_legacy_coverage_and_additive_fields(self):
        tools = {tool["name"]: tool for tool in self.ct1["tools"]}
        baseline = self.appendix["mcp"]["baseline"]
        legacy = (
            list(baseline["canonical"])
            + [item["name"] for item in baseline["aliases"]]
            + list(baseline["maintenance"])
            + [baseline["feedback"]["name"]]
        )
        self.assertEqual([name for name in legacy if name not in tools], [])
        self.assertEqual(self.ct1["contract_id"], "CT-1")
        self.assertEqual(self.ct1["status"], "FROZEN")
        self.assertEqual(self.ct1["changelog"]["removed"], [])
        for name, tool in tools.items():
            for field in ("name", "description", "input", "output", "tier", "registration", "condition", "alias_of", "deprecated"):
                self.assertIn(field, tool, f"{name} missing {field}")
            self.assertIn("何时该用", tool["description"])
            self.assertIn("何时不该用", tool["description"])
        for alias, canonical in (
            ("list_projects", "list_scenes"),
            ("create_project", "create_scene"),
            ("rename_project", "rename_scene"),
            ("delete_project", "delete_scene"),
            ("set_project_archived", "set_scene_archived"),
            ("delete_memory", "archive_memory"),
            ("restore_card", "restore_memory"),
        ):
            self.assertEqual(tools[alias]["alias_of"], canonical)
            self.assertTrue(tools[alias]["deprecated"])
            self.assertEqual(tools[alias]["tier"], tools[canonical]["tier"])
            self.assertEqual(tools[alias]["input"], tools[canonical]["input"])
            self.assertEqual(tools[alias]["output"], tools[canonical]["output"])
        # query_memory additive output/required fields
        query_tool = tools["query_memory"]
        self.assertIn("query_id", query_tool["output"]["required"])
        for field in ("query_id", "message", "message_code", "retrieval", "pending_feedback", "feedback_receipt"):
            self.assertIn(field, query_tool["output"]["properties"])
        self.assertIn("include_content", query_tool["input"]["properties"])
        self.assertIn("feedback", query_tool["input"]["properties"])
        match_fields = query_tool["output"]["properties"]["matches"]["items"]["properties"]
        self.assertIn("node_id", match_fields)
        self.assertIn("card_id", match_fields)
        self.assertIn("keyword", match_fields["hit_channels"]["items"]["enum"])
        self.assertIn("fts", match_fields["hit_channels"]["items"]["enum"])
        # write-gate additive transport fields (duplicate_decision)
        for name in ("save_memory", "update_memory"):
            self.assertIn("duplicate_decision", tools[name]["input"]["properties"])
            self.assertEqual(
                tools[name]["input"]["properties"]["duplicate_decision"]["required"], ["action", "candidate_card_id"]
            )
            for field in (
                "decision",
                "duplicate_candidates",
                "requires_choice",
                "allowed_actions",
                "chosen_action",
                "existing_node_id",
                "audit",
                "warnings",
                "findings",
            ):
                self.assertIn(field, tools[name]["output"]["properties"])
            self.assertIn("card_id", tools[name]["output"]["properties"])  # legacy field preserved
        # read_memory additive fields + old card_id compatibility
        read_tool = tools["read_memory"]
        self.assertEqual(read_tool["input"]["required"], [])
        self.assertIn("node_id", read_tool["input"]["properties"])
        self.assertIn("query_id", read_tool["input"]["properties"])
        for field in (
            "user_original_dialogue_background",
            "pending_feedback",
            "retrieval_tier",
            "node_id",
            "reference_text",
        ):
            self.assertIn(field, read_tool["output"]["properties"])
        # memory_feedback hardening
        feedback_tool = tools["memory_feedback"]
        self.assertEqual(feedback_tool["registration"], "conditional")
        self.assertEqual(feedback_tool["condition"], "mcp.tools.memory_feedback.enabled")
        self.assertNotIn("scene_id", feedback_tool["input"].get("required", []))
        self.assertTrue(feedback_tool["input"].get("anyOf"))
        self.assertIn("idempotency_key", feedback_tool["input"]["properties"])
        self.assertIn("idempotent_replay", feedback_tool["output"]["properties"])
        for field in ("used", "unused", "rejected"):
            self.assertEqual(feedback_tool["input"]["properties"][field]["maxItems"], 20)
        dangerous = set(self.appendix["mcp"]["risk_tiers"]["dangerous"])
        self.assertEqual({name for name, tool in tools.items() if tool["tier"] == "dangerous"}, dangerous)
        self.assertEqual(
            {(item["from"], item["to"]) for item in self.ct1["changelog"]["renamed"]},
            {("delete_memory", "archive_memory"), ("restore_card", "restore_memory")},
        )
        for item in self.ct1["changelog"]["renamed"]:
            self.assertEqual(item["disposition"], "alias-preserving")
        self.assertEqual(self.ct1["changelog"]["removed"], [])
        archive_tool = tools["archive_memory"]
        restore_tool = tools["restore_memory"]
        self.assertIn("归档", archive_tool["description"])
        self.assertNotIn("删除记忆", archive_tool["description"])
        self.assertIn("preview", archive_tool["description"])
        self.assertIn("confirm_token", archive_tool["description"])
        self.assertIn("用户本人", archive_tool["description"])
        self.assertIn("archived", archive_tool["output"]["properties"])
        self.assertIn("deprecated", archive_tool["output"]["properties"]["deleted"]["description"])
        self.assertIn("恢复", restore_tool["description"])
        self.assertNotIn("restore_card", restore_tool["description"])
        self.assertIn("已弃用", tools["delete_memory"]["description"])
        self.assertIn("archive_memory", tools["delete_memory"]["description"])
        self.assertIn("已弃用", tools["restore_card"]["description"])
        self.assertIn("restore_memory", tools["restore_card"]["description"])
        entries = {entry["name"]: entry for entry in self.ct1["changelog"]["entries"]}
        self.assertEqual(set(entries), set(tools))
        self.assertEqual(entries["memory_feedback"]["disposition"].count("security-tightening"), 1)

    def test_snapshot_matches_real_tools_list_surface(self):
        import tempfile

        with tempfile.TemporaryDirectory(prefix="knowu-snapshot-tools-") as temp_name:
            dispatcher, _fake, params, _ledger = build_dispatcher(Path(temp_name))
            catalog = ToolCatalog.load(params)
            live = {tool["name"]: tool for tool in catalog.list_tools()}
            snapshot_expected = {}
            for tool in self.ct1["tools"]:
                if tool["registration"] == "always":
                    snapshot_expected[tool["name"]] = tool
                elif tool["registration"] == "conditional":
                    if params.get(tool["condition"]):
                        snapshot_expected[tool["name"]] = tool
            self.assertEqual(len(live), 33)
            self.assertEqual(set(live), set(snapshot_expected))
            for name, live_tool in live.items():
                expected = snapshot_expected[name]
                self.assertEqual(live_tool["description"], expected["description"])
                self.assertEqual(live_tool["inputSchema"], expected["input"])
                self.assertEqual(live_tool["outputSchema"], expected["output"])
            # kill switch flips conditional tool offline
            from tests.m4_channels_hosts.support import write_parameters

            off_params = ParameterStore(
                write_parameters(
                    Path(temp_name) / "off",
                    {"mcp.tools.memory_feedback.enabled": False},
                )
            )
            off_names = {tool["name"] for tool in ToolCatalog.load(off_params).list_tools()}
            self.assertNotIn("memory_feedback", off_names)

    def test_same_source_stable_core_matches_ct3(self):
        source = catalog_generator.build_module_source()
        self.assertEqual(source, (ROOT / "m4_channels_hosts/mcp/stable_core.py").read_text(encoding="utf-8"))
        rendered = render_stable_core()
        self.assertEqual(hashlib.sha256(rendered.encode("utf-8")).hexdigest(), STABLE_CORE_RENDER_SHA256)
        ct03 = json.loads((ROOT / "spec/ct03_prompt_block.json").read_text(encoding="utf-8"))
        order = ct03["stable_core"]["render"]["order"]
        texts = {item["id"]: item["text"] for item in ct03["stable_core"]["sections"]}
        store = ParameterStore()
        try:
            expected = render_stable_core(store)
        finally:
            store.close()
        self.assertEqual(rendered, expected)
        self.assertEqual(STABLE_CORE_RENDER_ORDER, tuple(order))
        self.assertEqual(
            [section_id for section_id, _text in STABLE_CORE_SECTIONS],
            [section_id for section_id in order if section_id in texts],
        )
        same_source = self.ct1["governance"]["same_source_stable_core"]
        self.assertEqual(same_source["stable_core_render_sha256"], STABLE_CORE_RENDER_SHA256)
        self.assertEqual(
            same_source["instructions_sha256"], hashlib.sha256(rendered.encode("utf-8")).hexdigest()
        )
        tools = {tool["name"]: tool for tool in self.ct1["tools"]}
        self.assertIn(texts["triggers"], tools["query_memory"]["description"])
        self.assertIn(texts["feedback"], tools["memory_feedback"]["description"])
        self.assertIn(texts["source-privacy"], tools["save_memory"]["description"])

    def test_ct2_boundary_auth_and_legacy_route_disposition(self):
        self.assertEqual(self.ct2["contract_id"], "CT-2")
        self.assertEqual(self.ct2["status"], "FROZEN")
        self.assertEqual(self.ct2["bind_host"], "127.0.0.1")
        self.assertFalse(self.ct2["auth"]["legacy_literal_1_default_allowed"])
        routes = {(route["method"], route["path"]): route for route in self.ct2["routes"]}
        for (method, path), route in routes.items():
            if path.startswith("/internal/"):
                self.assertEqual(route["auth"], "internal")
                self.assertEqual(route["prefix"], "/internal")
                self.assertEqual(route["method"], "POST")
            else:
                self.assertIn(path, ("/health", "/mcp"))
        self.assertIn(("GET", "/health"), routes)
        self.assertIn(("POST", "/mcp"), routes)
        self.assertEqual(routes[("GET", "/health")]["auth"], "public")
        self.assertIn("engine_state", routes[("GET", "/health")]["response"])
        self.assertIn("protocol_version", routes[("GET", "/health")]["response"])
        self.assertIn(("POST", "/internal/status"), routes)
        retained = {path for _method, path in routes if path.startswith("/internal/")}
        old_routes = set(self.appendix["internal_http"]["current_source_routes"])
        not_brought = {entry["path"] for entry in self.ct2["changelog"]["not_brought_forward"]}
        self.assertEqual(retained & not_brought, set())
        self.assertEqual(old_routes - retained, not_brought)
        for entry in self.ct2["changelog"]["not_brought_forward"]:
            self.assertTrue(entry["destination"])
            self.assertEqual(entry["method"], "POST")
        # live route table equality
        import tempfile

        with tempfile.TemporaryDirectory(prefix="knowu-snapshot-routes-") as temp_name:
            dispatcher, _fake, _params, _ledger = build_dispatcher(Path(temp_name))
            app = build_http_application(
                dispatcher=dispatcher,
                status=RuntimeStatus(),
                token_store=InternalTokenStore(Path(temp_name) / "internal_token"),
            )
            live = {(item["method"], item["path"]): item for item in app.route_table()}
            self.assertEqual(set(live), set(routes))
            for key, live_route in live.items():
                self.assertEqual(live_route["auth"], routes[key]["auth"])
                self.assertEqual(live_route["tier"], routes[key]["tier"])


if __name__ == "__main__":
    unittest.main()
