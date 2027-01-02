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

    def test_real_default_without_host_reader_is_memory_only_with_degradation(self) -> None:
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
        self.assertEqual(out["degraded_reasons"], ["host_reader_unavailable"])
        self.assertTrue(all(item["source_layer"] == "memory" for item in out["results"]))
        self.assertTrue(
            all(item["source_layer_label"] == "记忆层" for item in out["results"])
        )
        self.assertNotIn("query_id", out)
        self.assertEqual(out["retrieval"]["source_layer_requested"], "all")
        self.assertTrue(out["retrieval"]["read_only"])
        self.assertFalse(out["retrieval"]["query_id_issued"])
        log_layer = out["retrieval"]["log_layer"]
        self.assertFalse(log_layer["enabled"])
        self.assertFalse(log_layer["available"])
        self.assertEqual(log_layer["reason"], "host_reader_unavailable")
        self.assertEqual(log_layer["disabled_cause"], "capture_state_missing")
        self.assertEqual(log_layer["source_layer_label"], "原文层")

    def test_additive_fields_pass_through_without_breaking_legacy_envelope(self) -> None:
        class _AdditiveStub(_StubLogService):
            def query(
                self, scene_id, query, *, source_layer="all", top_k=None, include_content=False
            ):
                self.calls.append(
                    {
                        "scene_id": scene_id,
                        "query": query,
                        "source_layer": source_layer,
                        "top_k": top_k,
                        "include_content": include_content,
                    }
                )
                return {
                    "ok": True,
                    "results": [
                        {
                            "source_layer": "memory",
                            "source_layer_label": "记忆层",
                            "score": 0.9,
                            "node_id": "node:1",
                            "title": "标题",
                            "snippet": "摘要",
                        },
                        {
                            "source_layer": "log",
                            "source_layer_label": "原文层",
                            "score": 0.8,
                            "ref_id": "orig:v1:" + "b" * 32,
                            "reference_pointers": [
                                {
                                    "host": "dsh",
                                    "session": "s",
                                    "turn": "1",
                                    "offset": {"start": 0, "end": 2},
                                    "sha256": "c" * 64,
                                }
                            ],
                            "readback_status": "verified",
                            "snippet": "片段",
                        },
                    ],
                    "memory_count": 1,
                    "log_count": 1,
                    "degraded": False,
                    "degraded_reasons": [],
                    "empty": False,
                    "message_code": None,
                    "scene_ids": [scene_id],
                    "retrieval": {
                        "source_layer_requested": source_layer,
                        "read_only": True,
                        "query_id_issued": False,
                        "log_layer": {
                            "enabled": True,
                            "available": True,
                            "host": "dsh",
                            "reason": None,
                            "disabled_cause": None,
                            "source_layer_label": "原文层",
                            "modes_used": ["keyword"],
                            "deduped_log_hits": 0,
                        },
                    },
                }

        out = LogSearchTools(_AdditiveStub()).log_search(
            {"scene_id": "sc", "query": "片段", "source_layer": "log"}
        )
        self.assertTrue(out["ok"])
        # Legacy fields stay intact.
        self.assertEqual(out["memory_count"], 1)
        self.assertEqual(out["log_count"], 1)
        self.assertFalse(out["degraded"])
        self.assertEqual(out["scene_ids"], ["sc"])
        self.assertEqual(out["retrieval"]["source_layer_requested"], "log")
        # Additive labels / log item fields / retrieval.log_layer pass through.
        self.assertEqual(out["results"][0]["source_layer_label"], "记忆层")
        log_item = out["results"][1]
        self.assertEqual(log_item["source_layer_label"], "原文层")
        self.assertEqual(log_item["readback_status"], "verified")
        self.assertEqual(len(log_item["reference_pointers"]), 1)
        self.assertEqual(len(log_item["reference_pointers"][0]["sha256"]), 64)
        log_layer = out["retrieval"]["log_layer"]
        self.assertIn("reason", log_layer)
        self.assertIsNone(log_layer["reason"])
        self.assertIn("disabled_cause", log_layer)
        self.assertIsNone(log_layer["disabled_cause"])
        self.assertEqual(log_layer["source_layer_label"], "原文层")

    def test_additive_layer_labels_fill_partial_legacy_payloads(self) -> None:
        class _OldShapeStub(_StubLogService):
            def query(
                self, scene_id, query, *, source_layer="all", top_k=None, include_content=False
            ):
                return {
                    "ok": True,
                    "results": [
                        {"source_layer": "memory", "node_id": "node:1", "score": 0.5},
                        {"source_layer": "log", "ref_id": "orig:v1:" + "d" * 32, "score": 0.4},
                    ],
                    "memory_count": 1,
                    "log_count": 1,
                    "degraded": True,
                    "degraded_reasons": ["log_layer_disabled"],
                    "empty": False,
                    "scene_ids": [scene_id],
                    "retrieval": {
                        "source_layer_requested": source_layer,
                        "log_layer": {
                            "enabled": False,
                            "reason": "log_layer_disabled",
                            "disabled_cause": "user",
                        },
                    },
                }

        out = LogSearchTools(_OldShapeStub()).log_search(
            {"scene_id": "sc", "query": "旧结构"}
        )
        self.assertEqual(out["results"][0]["source_layer_label"], "记忆层")
        self.assertEqual(out["results"][1]["source_layer_label"], "原文层")
        log_layer = out["retrieval"]["log_layer"]
        # Passthrough never rewrites the existing reason / disabled_cause.
        self.assertEqual(log_layer["reason"], "log_layer_disabled")
        self.assertEqual(log_layer["disabled_cause"], "user")
        self.assertEqual(log_layer["source_layer_label"], "原文层")
        self.assertEqual(out["degraded_reasons"], ["log_layer_disabled"])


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
