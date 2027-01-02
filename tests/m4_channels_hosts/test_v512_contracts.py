"""v5.1.2 INT-1 contract checks: CT-1/CT-2, runtime parity, appendix and additive fields."""

from __future__ import annotations

import hashlib
import json
import tempfile
import unittest
from pathlib import Path

from m4_channels_hosts.http import InternalTokenStore, build_http_application
from m4_channels_hosts.mcp import McpServer
from m4_channels_hosts.mcp.stable_core import (
    SOURCE_CT03_SHA256,
    STABLE_CORE_RENDER_SHA256,
    render_stable_core,
)
from m4_channels_hosts.runtime import RuntimeStatus
from scripts import freeze_runtime_contracts as freeze
from tests.m4_channels_hosts.support import build_dispatcher

ROOT = Path(__file__).resolve().parents[2]


def _tools_list(dispatcher) -> list[dict]:
    server = McpServer(dispatcher)
    response = server.handle(
        {"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}},
        session_id="int-1-contract",
    )
    return response["result"]["tools"]


class V512ContractTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.ct1 = json.loads((ROOT / "spec/ct01_engine_mcp_tools.json").read_text(encoding="utf-8"))
        cls.ct2 = json.loads((ROOT / "spec/ct02_internal_http.json").read_text(encoding="utf-8"))
        cls.appendix = json.loads(
            (ROOT / "spec/runtime-interface.appendix.json").read_text(encoding="utf-8")
        )
        cls.ct1_tools = {item["name"]: item for item in cls.ct1["tools"]}

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="knowu-v512-contracts-")
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)

    def test_ct1_matches_runtime_tools_list_33_and_45(self):
        self.assertEqual(len(self.ct1["tools"]), 45)
        default_dispatcher, _fake, default_params, _ledger = build_dispatcher(self.root / "default")
        default_runtime = _tools_list(default_dispatcher)
        default_expected = [
            tool
            for tool in self.ct1["tools"]
            if tool["registration"] == "always"
            or (tool["registration"] == "conditional" and bool(default_params.get(tool["condition"])))
        ]
        self.assertEqual([tool["name"] for tool in default_runtime], [tool["name"] for tool in default_expected])
        self.assertEqual(len(default_runtime), 33)
        self.assertIn("promote_concept", {tool["name"] for tool in default_runtime})

        full_dispatcher, _fake2, _full_params, _ledger2 = build_dispatcher(
            self.root / "full", overrides={"mcp.tools.unwired.enabled": True}
        )
        full_runtime = _tools_list(full_dispatcher)
        self.assertEqual([tool["name"] for tool in full_runtime], [tool["name"] for tool in self.ct1["tools"]])
        self.assertEqual(len(full_runtime), 45)
        for runtime_tool, snapshot_tool in zip(full_runtime, self.ct1["tools"]):
            with self.subTest(tool=runtime_tool["name"]):
                self.assertEqual(runtime_tool["description"], snapshot_tool["description"])
                self.assertEqual(runtime_tool["inputSchema"], snapshot_tool["input"])
                self.assertEqual(runtime_tool["outputSchema"], snapshot_tool["output"])

    def test_promote_concept_contract_is_always_write_without_scene_or_identity(self):
        tool = self.ct1_tools["promote_concept"]
        self.assertEqual(tool["registration"], "always")
        self.assertEqual(tool["tier"], "controlled-write")
        self.assertIsNone(tool["condition"])
        self.assertIsNone(tool["alias_of"])
        self.assertFalse(tool["deprecated"])
        self.assertIn("不自动", tool["description"])
        self.assertIn("快照", tool["description"])
        self.assertIn("related", tool["description"])
        schema = tool["input"]
        self.assertIs(schema["additionalProperties"], False)
        self.assertEqual(schema["required"], ["name"])
        self.assertEqual(set(schema["properties"]), {"name", "referenced_node_ids"})
        self.assertEqual(schema["properties"]["name"]["type"], "string")
        self.assertEqual(schema["properties"]["name"]["minLength"], 1)
        ids = schema["properties"]["referenced_node_ids"]
        self.assertEqual(ids["type"], "array")
        self.assertEqual(ids["items"], {"type": "string", "minLength": 1})
        for forbidden in ("scene_id", "project_id", "caller", "host", "host_kind", "host_instance"):
            self.assertNotIn(forbidden, schema["properties"])
        output_fields = tool["output"]["properties"]
        for field in (
            "promoted",
            "idempotent",
            "reason",
            "op_id",
            "node_id",
            "source_node_ids",
            "edge_type",
            "edges_written",
            "edge_ids",
            "p_links",
            "ignored_reference_ids",
            "links_reason",
            "node_created",
            "node_reused",
        ):
            self.assertIn(field, output_fields)
        for field in ("edge_ids", "p_links", "ignored_reference_ids", "links_reason", "node_created", "node_reused"):
            self.assertIn("additive", output_fields[field]["description"])

    def test_v512_additive_log_settings_query_feedback_and_diagnostics_contracts(self):
        # log_search: additive labels/fields and default fail-closed wording.
        log_tool = self.ct1_tools["log_search"]
        log_desc = log_tool["description"]
        self.assertIn("host_reader_unavailable", log_desc)
        self.assertIn("capture_state_missing", log_desc)
        self.assertIn("log_layer_disabled", log_desc)
        self.assertNotIn("capture.log_layer=false（默认）", log_desc)
        log_results = log_tool["output"]["properties"]["results"]["items"]["properties"]
        for field in (
            "source_layer_label",
            "ref_id",
            "reference_pointers",
            "readback_status",
            "reason",
            "snippet",
            "content",
        ):
            self.assertIn(field, log_results)
        log_layer = log_tool["output"]["properties"]["retrieval"]["properties"]["log_layer"]
        self.assertEqual(log_layer["properties"]["source_layer_label"]["enum"], ["原文层"])
        for field in ("reason", "disabled_cause", "source_layer_label"):
            self.assertIn(field, log_layer["properties"])
        self.assertEqual(log_layer["properties"]["reason"]["type"], ["string", "null"])
        self.assertEqual(log_layer["properties"]["disabled_cause"]["type"], ["string", "null"])

        # settings_*: retired key is read-only echo, hidden from list, writes rejected.
        for name in ("settings_set", "settings_confirm", "settings_reset"):
            self.assertIn("SETTINGS_KEY_DEPRECATED", self.ct1_tools[name]["description"])
            self.assertIn("capture.log_layer", self.ct1_tools[name]["description"])
        settings_get = self.ct1_tools["settings_get"]
        self.assertIn("deprecated_message", settings_get["description"])
        for field in ("deprecated", "deprecated_message", "replacement"):
            self.assertIn(field, settings_get["output"]["properties"])
        self.assertIn("deprecated_message", settings_get["output"]["properties"])
        list_desc = self.ct1_tools["settings_list"]["description"]
        self.assertIn("不出现在", list_desc)
        self.assertIn("capture.log_layer", list_desc)
        list_item = self.ct1_tools["settings_list"]["output"]["properties"]["items"]["items"]
        for field in ("deprecated", "deprecated_message", "replacement"):
            self.assertIn(field, list_item["properties"])

        # read_memory remains on its existing observation contract.
        read_memory = self.ct1_tools["read_memory"]
        self.assertIn("pending_feedback", read_memory["output"]["properties"])
        self.assertNotIn("channel_deltas", read_memory["output"]["properties"])
        self.assertNotIn("residual", read_memory["output"]["properties"])

        # query_memory residual and feedback_receipt additive fields are response-inline only.
        query = self.ct1_tools["query_memory"]
        assoc = query["output"]["properties"]["retrieval"]["properties"]["assoc"]
        self.assertEqual(assoc["properties"]["residual"]["type"], ["number", "null"])
        self.assertIn("degraded_level=L0", assoc["properties"]["residual"]["description"])
        self.assertIn("method=B", assoc["properties"]["residual"]["description"])
        self.assertIn("null", assoc["properties"]["residual"]["description"])
        receipt = query["output"]["properties"]["feedback_receipt"]
        self.assertIn("channel_deltas", receipt["properties"])
        self.assertIn("not_effective_reasons", receipt["properties"])
        self._assert_weight_and_reason_schema(receipt)
        feedback = self.ct1_tools["memory_feedback"]
        self._assert_weight_and_reason_schema(feedback["output"])
        self.assertIn("响应内联", feedback["output"]["properties"]["channel_deltas"]["description"])
        self.assertIn("不写", feedback["output"]["properties"]["not_effective_reasons"]["description"])
        self.assertIn("账本", feedback["output"]["properties"]["channel_deltas"]["description"])

        # save_memory/update_memory diagnostics + strict transport-vs-gate boundary.
        save = self.ct1_tools["save_memory"]
        update = self.ct1_tools["update_memory"]
        for tool in (save, update):
            self.assertIn("issues", tool["description"])
            self.assertIn("sub_reason", tool["description"])
            self.assertIn("传输层", tool["description"])
            self.assertIn("details 仅 path", tool["description"])
            self.assertEqual(tool["input"]["properties"]["duplicate_decision"]["type"], "object")
        save_evidence = save["input"]["properties"]["evidence"]
        self.assertEqual(save_evidence["type"], "array")
        self.assertEqual(save_evidence["items"], {"type": "object"})
        self.assertIn("完全缺省", save_evidence["description"])
        self.assertIn("evidence_invalid", save_evidence["description"])
        self.assertIn("not_an_array", save_evidence["description"])
        self.assertIn("兼容", save_evidence["description"])
        save_decision = save["input"]["properties"]["duplicate_decision"]
        for sub_reason in (
            "decision_not_object",
            "unknown_fields",
            "action_missing_or_invalid",
            "candidate_missing_or_not_in_receipt",
            "evidence_not_array",
            "evidence_item_invalid",
            "reason_not_string",
            "keep_title_invalid",
            "confirm_flag_not_boolean",
            "confirm_token_invalid",
            "confirmed_by_not_string",
        ):
            self.assertIn(sub_reason, save_decision["description"])
        self.assertIn("duplicate_decision_only_for_save", update["input"]["properties"]["duplicate_decision"]["description"])

    def _assert_weight_and_reason_schema(self, container):
        deltas = container["properties"]["channel_deltas"]
        delta_fields = deltas["items"]["properties"]
        for field in (
            "weight_before",
            "weight_after",
            "weight_cap",
            "weight_saturated",
            "weight_delta",
        ):
            self.assertIn(field, delta_fields)
        self.assertIn("仅响应内联", delta_fields["weight_before"]["description"])
        self.assertIn("不写", delta_fields["weight_before"]["description"])
        reasons = container["properties"]["not_effective_reasons"]
        for reason in (
            "at_cap",
            "weight_saturated",
            "max_edges_per_update",
            "zero_magnitude",
            "no_incident_edges",
            "no_used_nodes",
            "no_path_credit",
        ):
            self.assertIn(reason, reasons["properties"])

    def test_ct2_route_table_matches_runtime_11_routes_and_log_layer_additions(self):
        dispatcher, _fake, _params, _ledger = build_dispatcher(self.root / "routes")
        app = build_http_application(
            dispatcher=dispatcher,
            status=RuntimeStatus(),
            token_store=InternalTokenStore(self.root / "internal_token"),
        )
        runtime_routes = app.route_table()
        snapshot_routes = self.ct2["routes"]
        self.assertEqual(len(runtime_routes), 11)
        self.assertEqual(len(snapshot_routes), 11)
        self.assertEqual(
            [(item["method"], item["path"]) for item in runtime_routes],
            [(item["method"], item["path"]) for item in snapshot_routes],
        )
        by_key = {(item["method"], item["path"]): item for item in runtime_routes}
        for route in snapshot_routes:
            actual = by_key[(route["method"], route["path"])]
            self.assertEqual(route["auth"], actual["auth"])
            self.assertEqual(route["tier"], actual["tier"])
        expected_log_routes = {
            "/internal/log-layer/status": "read-only",
            "/internal/log-layer/sync": "controlled-write",
            "/internal/log-layer/purge-session": "controlled-write",
        }
        for path, tier in expected_log_routes.items():
            self.assertIn(("POST", path), by_key)
            self.assertEqual(by_key[("POST", path)]["auth"], "internal")
            self.assertEqual(by_key[("POST", path)]["tier"], tier)
        self.assertEqual(len([item for item in runtime_routes if item["path"].startswith("/internal/")]), 9)
        self.assertEqual(len([item for item in runtime_routes if not item["path"].startswith("/internal/")]), 2)

    def test_appendix_counts_route_delta_and_historical_baseline(self):
        surface = self.appendix["v5_1_delta"]["tool_surface"]
        self.assertEqual(surface["default_visible"], 33)
        self.assertEqual(surface["full_catalog"], 45)
        self.assertEqual(surface["new_tools"], ["log_search", "promote_concept"])
        params = self.appendix["v5_1_delta"]["parameters"]
        self.assertEqual(params["registry_version"], "1.2.0")
        self.assertEqual(params["total_keys"], 238)
        self.assertEqual(params["v1_active"], 238)
        self.assertEqual(params["inactive_keys"], [])
        registry = json.loads(
            (ROOT / "m2_memory_policy/parameters/registry.json").read_text(encoding="utf-8")
        )
        self.assertEqual(registry["registry_version"], "1.2.0")
        self.assertEqual(len(registry["keys"]), 238)
        self.assertEqual(sum(1 for item in registry["keys"] if item.get("v1_active")), 238)

        http_delta = self.appendix["v5_1_delta"]["internal_http"]
        self.assertEqual(
            http_delta["routes_added"],
            [
                "/internal/log-layer/status",
                "/internal/log-layer/sync",
                "/internal/log-layer/purge-session",
            ],
        )
        self.assertEqual(http_delta["route_count"], 11)
        self.assertEqual(len(http_delta["route_table"]), 11)
        self.assertEqual(sum(1 for item in http_delta["route_table"] if item["path"].startswith("/internal/")), 9)
        # Historical baselines stay historical: CT-2 v1.1 33 routes / legacy source 43 routes.
        self.assertEqual(self.appendix["authority_snapshot"]["ct2"]["route_count"], 33)
        self.assertEqual(len(self.appendix["internal_http"]["ct2_snapshot_routes"]), 33)
        self.assertEqual(len(self.appendix["internal_http"]["current_source_routes"]), 43)
        self.assertNotIn("route_count", self.appendix["internal_http"])
        # mcp.baseline is the read-only legacy inventory: new tools must not be injected into it.
        baseline = self.appendix["mcp"]["baseline"]
        legacy = (
            list(baseline["canonical"])
            + [item["name"] for item in baseline["aliases"]]
            + list(baseline["maintenance"])
            + [baseline["feedback"]["name"]]
        )
        self.assertEqual(len(legacy), 41)
        self.assertEqual(len(set(legacy)), 41)
        self.assertNotIn("promote_concept", legacy)
        self.assertNotIn("log_search", legacy)

    def test_ct3_stable_core_same_source_and_generated_snapshots_fresh(self):
        stable = self.ct1["governance"]["same_source_stable_core"]
        self.assertEqual(stable["ct03_source_sha256"], SOURCE_CT03_SHA256)
        self.assertEqual(stable["stable_core_render_sha256"], STABLE_CORE_RENDER_SHA256)
        raw_ct03 = (ROOT / "spec/ct03_prompt_block.json").read_bytes().replace(b"\r\n", b"\n")
        self.assertEqual(hashlib.sha256(raw_ct03).hexdigest(), SOURCE_CT03_SHA256)
        rendered = render_stable_core()
        self.assertEqual(hashlib.sha256(rendered.encode("utf-8")).hexdigest(), STABLE_CORE_RENDER_SHA256)
        self.assertEqual(stable["instructions_sha256"], STABLE_CORE_RENDER_SHA256)
        self.assertEqual(
            (ROOT / "spec/ct01_engine_mcp_tools.json").read_text(encoding="utf-8"),
            json.dumps(freeze.build_ct1_snapshot(), ensure_ascii=False, indent=2) + "\n",
        )
        self.assertEqual(
            (ROOT / "spec/ct02_internal_http.json").read_text(encoding="utf-8"),
            json.dumps(freeze.build_ct2_snapshot(), ensure_ascii=False, indent=2) + "\n",
        )


if __name__ == "__main__":
    unittest.main()
