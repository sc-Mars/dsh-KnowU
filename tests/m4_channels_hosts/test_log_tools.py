"""T-1833: log_search / provenance handler contract tests (no MCP registry edits)."""

from __future__ import annotations

import json
import shutil
import tempfile
import unittest
from pathlib import Path

from m1_memory_core.retrieval import LogSearchService, RetrievalError
from m2_memory_policy.parameters import ParameterStore
from m4_channels_hosts.engine.log_tools import (
    LogSearchTools,
    ProvenanceTools,
    build_original_chain_link_port,
)
from m4_channels_hosts.mcp.errors import ToolError
from tests.m1_memory_core.retrieval_test_support import make_stack
from tests.m1_memory_core.storage_test_support import make_node


class _StubSettings:
    result_top_k = 2
    max_result_top_k = 3


class _StubLogService:
    settings = _StubSettings()

    def __init__(self) -> None:
        self.calls: list[dict] = []

    def query(self, scene_id, query, *, source_layer="all", top_k=None, include_content=False):
        self.calls.append(
            {
                "scene_id": scene_id,
                "query": query,
                "source_layer": source_layer,
                "top_k": top_k,
                "include_content": include_content,
            }
        )
        if query == "engine-invalid":
            raise RetrievalError("invalid_argument", "bad engine argument", {"field": "x"})
        if query == "engine-down":
            raise RetrievalError("retrieval_unavailable", "down")
        return {
            "ok": True,
            "results": [],
            "memory_count": 0,
            "log_count": 0,
            "degraded": False,
            "degraded_reasons": [],
            "empty": True,
            "message_code": "no_matching_log_or_memory",
            "scene_ids": [scene_id],
            "retrieval": {"source_layer_requested": source_layer},
        }


class _StubProvenance:
    def trace(self, node_id):
        if node_id == "missing":
            raise RuntimeError("missing node")
        return {"node_id": node_id, "readback_status": "verified", "read_only": True}

    def read_memory_provenance(self, node_id):
        return {
            "provenance": {"node_id": node_id, "readback_status": "verified"},
            "reference_readback_status": "verified",
        }


def make_parameter_store(testcase, overrides: dict | None = None) -> ParameterStore:
    root = Path(tempfile.mkdtemp(prefix="knowu-t1833-m4-params-"))
    testcase.addCleanup(shutil.rmtree, root, True)
    merged = {"model.embedding.dim": 2}
    merged.update(overrides or {})
    path = root / "overrides.json"
    path.write_text(
        json.dumps({"schema_version": 1, "overrides": merged}), encoding="utf-8"
    )
    store = ParameterStore(path)
    testcase.addCleanup(store.close)
    return store


class LogSearchToolsContractTests(unittest.TestCase):
    def setUp(self) -> None:
        self.service = _StubLogService()
        self.tools = LogSearchTools(self.service)

    def test_argument_validation_is_explicit_and_zero_call(self) -> None:
        cases = (
            {},
            {"scene_id": "sc", "query": ""},
            {"scene_id": "sc", "query": "   "},
            {"scene_id": "sc", "query": 123},
            {"query": "ok"},
            {"scene_id": "  ", "query": "ok"},
            {"scene_id": "sc", "query": "ok", "source_layer": "other"},
            {"scene_id": "sc", "query": "ok", "top_k": True},
            {"scene_id": "sc", "query": "ok", "top_k": 0},
            {"scene_id": "sc", "query": "ok", "top_k": 4},
            {"scene_id": "sc", "query": "ok", "include_content": "yes"},
        )
        for args in cases:
            with self.subTest(args=args):
                with self.assertRaises(ToolError) as ctx:
                    self.tools.log_search(args)
                self.assertEqual(ctx.exception.code, "invalid_argument")
        self.assertEqual(self.service.calls, [])

    def test_valid_arguments_pass_through_and_deprecated_project_id(self) -> None:
        out = self.tools.log_search({"scene_id": "sc", "query": "量子记忆"})
        self.assertTrue(out["ok"])
        self.assertEqual(
            self.service.calls[-1],
            {
                "scene_id": "sc",
                "query": "量子记忆",
                "source_layer": "all",
                "top_k": None,
                "include_content": False,
            },
        )
        out = self.tools.log_search(
            {
                "project_id": "sc-old",
                "query": "量子记忆",
                "source_layer": "log",
                "top_k": 3,
                "include_content": True,
            }
        )
        self.assertTrue(out["ok"])
        self.assertEqual(
            self.service.calls[-1],
            {
                "scene_id": "sc-old",
                "query": "量子记忆",
                "source_layer": "log",
                "top_k": 3,
                "include_content": True,
            },
        )

    def test_engine_errors_map_to_tool_errors(self) -> None:
        with self.assertRaises(ToolError) as ctx:
            self.tools.log_search({"scene_id": "sc", "query": "engine-invalid"})
        self.assertEqual(ctx.exception.code, "invalid_argument")
        self.assertEqual(ctx.exception.details["engine_code"], "invalid_argument")
        with self.assertRaises(ToolError) as ctx:
            self.tools.log_search({"scene_id": "sc", "query": "engine-down"})
        self.assertEqual(ctx.exception.code, "retrieval_unavailable")

    def test_missing_service_is_internal_error_not_silent_success(self) -> None:
        with self.assertRaises(ToolError) as ctx:
            LogSearchTools(None).log_search({"scene_id": "sc", "query": "ok"})
        self.assertEqual(ctx.exception.code, "internal_error")

    def test_drill_handler_delegates_and_validates(self) -> None:
        calls = []

        class _DrillStub(_StubLogService):
            def drill(self, ref_id=None, *, pointer=None, include_content=True, scene_id=None):
                calls.append(
                    {
                        "ref_id": ref_id,
                        "pointer": pointer,
                        "include_content": include_content,
                        "scene_id": scene_id,
                    }
                )
                return {"ok": True, "ref_id": ref_id, "content": "fragment"}

        tools = LogSearchTools(_DrillStub())
        out = tools.drill({"ref_id": "orig:v1:" + "a" * 32, "scene_id": "sc"})
        self.assertTrue(out["ok"])
        self.assertEqual(calls[-1]["ref_id"], "orig:v1:" + "a" * 32)
        self.assertTrue(calls[-1]["include_content"])
        with self.assertRaises(ToolError) as ctx:
            tools.drill({"ref_id": "x", "include_content": "no"})
        self.assertEqual(ctx.exception.code, "invalid_argument")

    def test_real_default_disabled_log_search_is_memory_only_with_degradation(self) -> None:
        stack = make_stack(self)
        store = make_parameter_store(self)  # capture.log_layer defaults to false
        service = LogSearchService(
            stack.engine,
            stack.settings,
            stack.service,
            host_reader=None,
            parameter_source=store,
            clock=stack.clock,
        )
        make_node(
            stack.engine,
            title="量子记忆",
            body="固化记忆正文",
            scene_id=stack.scene_id,
        )
        out = LogSearchTools(service).log_search(
            {"scene_id": stack.scene_id, "query": "量子记忆"}
        )
        self.assertTrue(out["ok"])
        self.assertGreaterEqual(out["memory_count"], 1)
        self.assertEqual(out["log_count"], 0)
        self.assertTrue(out["degraded"])
        self.assertEqual(out["degraded_reasons"], ["log_layer_disabled"])
        self.assertTrue(all(item["source_layer"] == "memory" for item in out["results"]))
        self.assertNotIn("query_id", out)
        self.assertEqual(out["retrieval"]["source_layer_requested"], "all")


class ProvenanceToolsContractTests(unittest.TestCase):
    def test_trace_and_read_memory_additive_helpers(self) -> None:
        tools = ProvenanceTools(_StubProvenance())
        traced = tools.trace({"node_id": "node:1"})
        self.assertEqual(traced["node_id"], "node:1")
        self.assertTrue(traced["read_only"])
        payload = tools.read_memory_additive({"card_id": "node:2"})
        self.assertEqual(payload["provenance"]["node_id"], "node:2")
        self.assertEqual(payload["reference_readback_status"], "verified")
        with self.assertRaises(ToolError) as ctx:
            tools.trace({})
        self.assertEqual(ctx.exception.code, "invalid_argument")
        with self.assertRaises(ToolError) as ctx:
            tools.trace({"node_id": "missing"})
        self.assertEqual(ctx.exception.code, "internal_error")

    def test_missing_provenance_service_is_explicit(self) -> None:
        with self.assertRaises(ToolError) as ctx:
            ProvenanceTools(None).read_memory_additive({"node_id": "n"})
        self.assertEqual(ctx.exception.code, "internal_error")

    def test_original_chain_link_port_builder_returns_request_port(self) -> None:
        stack = make_stack(self)
        port = build_original_chain_link_port(
            stack.engine,
            terms_port=None,
            write_service=None,
            apply_p_links_fn=lambda *a, **k: {},
            actor=None,
        )
        self.assertTrue(callable(getattr(port, "request_p_link", None)))


if __name__ == "__main__":
    unittest.main()
