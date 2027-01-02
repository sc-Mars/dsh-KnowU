"""v5.1.2 M-F1 handler tests for the explicit ``promote_concept`` entry (handler layer).

Facade registration / dispatcher scene injection / tool schema are wired by W1 and
INT-1; these tests exercise the handler module in isolation with an isolated bank.
"""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from m2_memory_policy.concepts import ConceptPromotionService
from m2_memory_policy.write import PolicyError
from m4_channels_hosts.engine.concept_tools import ConceptTools, handler_names, TOOL_NAME
from m4_channels_hosts.mcp import ToolError

from tests.m2_memory_policy.write_test_support import (
    BankFixture,
    base_request,
    bind_scene,
    make_actor,
)


class ConceptToolsTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="knowu-mf1-handler-")
        self.addCleanup(self._tmp.cleanup)
        self.fx = BankFixture(Path(self._tmp.name))
        self.addCleanup(self.fx.close)
        self.engine = self.fx.engine
        self.actor = make_actor()
        self.scene = bind_scene(self.engine, "C:/work/mf1-handler")
        self.service = ConceptPromotionService(
            self.engine, self.fx.store, write_service=self.fx.service
        )
        self.tools = ConceptTools(self.service, self.actor)

    # ------------------------------------------------------------------ helpers
    def _save_fact(self, scene: str, title: str, body: str) -> str:
        receipt = self.fx.service.save(
            base_request(scene_id=scene, title=title, body=body), actor=self.actor
        )
        self.assertEqual(receipt["decision"], "allowed")
        return receipt["node_id"]

    def _two_facts(self, scene: str, name: str, prefix: str = "处理器") -> tuple[str, str]:
        first = self._save_fact(
            scene, f"{prefix}事实甲", f"处理器事实甲的具体正文，引用{name}作为上位概念。"
        )
        second = self._save_fact(
            scene, f"{prefix}事实乙", f"处理器事实乙的具体正文，也引用{name}作为上位概念。"
        )
        return first, second

    def _counts(self) -> dict[str, int]:
        return {
            "nodes": self.engine.nodes.count(),
            "edges": len(self.engine.edges.list()),
            "related": len(self.engine.edges.list(edge_type="related")),
            "ops": len(self.engine.relation_ops.list(action="promote")),
            "scenes": len(self.engine.scenes.list()),
            "ledger": self.engine.ledger.latest_seq(),
        }

    def _assert_zero_writes(self, before: dict[str, int]) -> None:
        self.assertEqual(self._counts(), before)

    # ------------------------------------------------------------------ tests
    def test_handler_names(self) -> None:
        self.assertEqual(handler_names(), ("promote_concept",))
        self.assertEqual(TOOL_NAME, "promote_concept")

    def test_promote_concept_auto_and_explicit_success(self) -> None:
        name = "处理器概念甲"
        first, second = self._two_facts(self.scene, name)
        self.assertEqual(self._counts()["related"], 0)
        self.assertEqual(self._counts()["ops"], 0)
        result = self.tools.promote_concept({"name": name, "scene_id": self.scene})
        self.assertIsInstance(result, dict)
        self.assertTrue(result["promoted"])
        self.assertFalse(result["idempotent"])
        self.assertEqual(result["reason"], "promoted")
        self.assertEqual(result["scene_id"], self.scene)
        self.assertEqual(result["edge_type"], "related")
        self.assertEqual(result["edges_written"], 2)
        self.assertEqual(
            set(result["edge_ids"]),
            {e.id for e in self.engine.edges.list(edge_type="related")},
        )
        self.assertEqual(result["p_links"]["source"], "concept_promotion")
        self.assertEqual(result["p_links"]["links_created"], 2)
        self.assertEqual(result["ignored_reference_ids"], [])
        self.assertEqual(result["source_node_ids"], sorted([first, second]))
        op = self.engine.relation_ops.get(result["op_id"])
        self.assertEqual(op.metadata.get("discovery"), "auto")
        node = self.engine.nodes.get(result["node_id"])
        self.assertEqual(node.title, name)
        self.assertEqual(node.body, "")
        self.assertIsNone(node.type)
        self.assertEqual(node.scene_id, self.scene)
        for src in (first, second):
            edge = self.engine.edges.get_related_between(src, result["node_id"])
            self.assertIsNotNone(edge)
            snapshot = self.engine.edges.get_snapshot(edge.id, self.engine.edge_params)
            self.assertAlmostEqual(snapshot.p, 0.05, places=9)
            self.assertEqual(snapshot.u, 0.0)
            self.assertEqual(snapshot.a, 0.0)

        # repeated call through the handler is idempotent and writes nothing new
        counts = self._counts()
        again = self.tools.promote_concept({"name": name, "scene_id": self.scene})
        self.assertTrue(again["idempotent"])
        self.assertEqual(again["reason"], "already_promoted")
        self.assertEqual(again["edges_written"], 0)
        self.assertEqual(self._counts()["nodes"], counts["nodes"])
        self.assertEqual(self._counts()["edges"], counts["edges"])
        self.assertEqual(self._counts()["ops"], counts["ops"])
        self.assertEqual(self._counts()["ledger"], counts["ledger"])

        # explicit reference list path
        name2 = "处理器概念乙"
        a = self._save_fact(self.scene, "显式甲", "这条正文没有出现目标名词。")
        b = self._save_fact(self.scene, "显式乙", "另一条正文同样没有目标名词。")
        explicit = self.tools.promote_concept(
            {"name": name2, "scene_id": self.scene, "referenced_node_ids": [a, b, a]}
        )
        self.assertTrue(explicit["promoted"])
        self.assertEqual(explicit["source_node_ids"], sorted([a, b]))
        self.assertEqual(explicit["edges_written"], 2)
        self.assertEqual(explicit["ignored_reference_ids"], [])
        op2 = self.engine.relation_ops.get(explicit["op_id"])
        self.assertEqual(op2.metadata.get("discovery"), "explicit")

        # internal context keys injected by the dispatcher are tolerated and ignored
        name3 = "处理器概念丙"
        c, d = self._two_facts(self.scene, name3, prefix="上下文")
        with_context = self.tools.promote_concept(
            {
                "name": name3,
                "scene_id": self.scene,
                "__scene_scope": [self.scene],
                "__session_id": "sess-mf1",
            }
        )
        self.assertTrue(with_context["promoted"])
        self.assertEqual(with_context["source_node_ids"], sorted([c, d]))

    def test_name_required_and_reference_types_validated_with_zero_writes(self) -> None:
        name = "处理器概念丁"
        self._two_facts(self.scene, name)
        before = self._counts()
        bad_names = [
            {},
            {"name": None},
            {"name": ""},
            {"name": "   "},
            {"name": 123},
            {"name": ["x"]},
        ]
        for extra in bad_names:
            with self.assertRaises(ToolError) as ctx:
                self.tools.promote_concept({"scene_id": self.scene, **extra})
            self.assertEqual(ctx.exception.code, "invalid_argument", extra)
            self.assertEqual(ctx.exception.details.get("field"), "name", extra)
            self._assert_zero_writes(before)
        bad_references = [
            "node-not-array",
            b"node-not-array",
            42,
            None,
            {"node": "x"},
            [123],
            [""],
            ["   "],
            [None],
            ["ok", 5],
        ]
        for bad in bad_references:
            with self.assertRaises(ToolError) as ctx:
                self.tools.promote_concept(
                    {"name": name, "scene_id": self.scene, "referenced_node_ids": bad}
                )
            self.assertEqual(ctx.exception.code, "invalid_argument", bad)
            self.assertEqual(
                ctx.exception.details.get("field"), "referenced_node_ids", bad
            )
            self._assert_zero_writes(before)
        # empty explicit array is valid and simply stays below threshold, zero writes
        empty = self.tools.promote_concept(
            {"name": name, "scene_id": self.scene, "referenced_node_ids": []}
        )
        self.assertFalse(empty["promoted"])
        self.assertEqual(empty["reason"], "below_threshold")
        self.assertEqual(empty["edges_written"], 0)
        self._assert_zero_writes(before)

    def test_extra_and_identity_fields_are_rejected(self) -> None:
        name = "处理器概念戊"
        self._two_facts(self.scene, name)
        before = self._counts()
        extras = [
            {"caller": "forged"},
            {"caller_context": {"host_kind": "dsh"}},
            {"host": "dsh"},
            {"host_kind": "dsh"},
            {"host_instance": "forged"},
            {"project_id": self.scene},
            {"basis": "forged"},
            {"edges_written": 99},
            {"foo": "bar"},
        ]
        for extra in extras:
            with self.assertRaises(ToolError) as ctx:
                self.tools.promote_concept(
                    {"name": name, "scene_id": self.scene, **extra}
                )
            self.assertEqual(ctx.exception.code, "invalid_argument", extra)
            self.assertIn(
                list(extra.keys())[0],
                ctx.exception.details.get("fields", []),
                extra,
            )
            self.assertEqual(
                ctx.exception.details.get("allowed"), ["name", "referenced_node_ids"]
            )
            self._assert_zero_writes(before)
        # non-mapping arguments are rejected as well
        for bad_args in (None, [], "name=x", 5):
            with self.assertRaises(ToolError) as ctx:
                self.tools.promote_concept(bad_args)
            self.assertEqual(ctx.exception.code, "invalid_argument")
            self._assert_zero_writes(before)

    def test_missing_or_invalid_scene_is_rejected_without_default_scene(self) -> None:
        name = "处理器概念己"
        self._two_facts(self.scene, name)
        before = self._counts()
        for missing in (
            {},
            {"scene_id": None},
            {"scene_id": ""},
            {"scene_id": "   "},
            {"scene_id": 123},
            {"scene_id": ["scene"]},
            {"__scene_scope": [self.scene]},
        ):
            args = {"name": name}
            args.update(missing)
            with self.assertRaises(ToolError) as ctx:
                self.tools.promote_concept(args)
            self.assertEqual(ctx.exception.code, "invalid_argument", missing)
            self.assertEqual(ctx.exception.details.get("field"), "scene_id", missing)
            self._assert_zero_writes(before)
        # no scene row / concept node / op / edge was created in any default scene
        self.assertFalse(
            any(n.title == name for n in self.engine.nodes.list())
        )

    def test_policy_errors_map_to_tool_errors(self) -> None:
        # real service validation error: missing referenced node -> invalid_argument
        with self.assertRaises(ToolError) as ctx:
            self.tools.promote_concept(
                {
                    "name": "处理器概念庚",
                    "scene_id": self.scene,
                    "referenced_node_ids": ["node:missing"],
                }
            )
        self.assertEqual(ctx.exception.code, "invalid_argument")
        self.assertEqual(
            ctx.exception.details.get("engine_code"), "E_WRITE_REQUEST_INVALID"
        )
        self.assertEqual(ctx.exception.details.get("node_id"), "node:missing")

        # invalid edge-type parameter value -> E_PARAM_INVALID_VALUE -> invalid_argument
        class _BadService:
            def promote(self, name, scene_id, **kwargs):
                raise PolicyError(
                    "E_PARAM_INVALID_VALUE",
                    "concept.promote_edge_type 仅允许 related 或 none",
                    details={
                        "parameter": "concept.promote_edge_type",
                        "value": "structural",
                        "allowed": ["related", "none"],
                    },
                )

        with self.assertRaises(ToolError) as ctx2:
            ConceptTools(_BadService(), self.actor).promote_concept(
                {"name": "任意", "scene_id": self.scene}
            )
        self.assertEqual(ctx2.exception.code, "invalid_argument")
        self.assertEqual(
            ctx2.exception.details.get("engine_code"), "E_PARAM_INVALID_VALUE"
        )
        self.assertEqual(
            ctx2.exception.details.get("allowed"), ["related", "none"]
        )
        self.assertEqual(
            ctx2.exception.details.get("parameter"), "concept.promote_edge_type"
        )

        class _Exploding:
            def promote(self, name, scene_id, **kwargs):
                raise RuntimeError("boom")

        with self.assertRaises(ToolError) as ctx3:
            ConceptTools(_Exploding(), self.actor).promote_concept(
                {"name": "任意", "scene_id": self.scene}
            )
        self.assertEqual(ctx3.exception.code, "internal_error")
        self.assertIn("RuntimeError", ctx3.exception.message)
        self.assertEqual(ctx3.exception.details.get("tool"), "promote_concept")

        class _BadReturn:
            def promote(self, name, scene_id, **kwargs):
                return ["not", "a", "mapping"]

        with self.assertRaises(ToolError) as ctx4:
            ConceptTools(_BadReturn(), self.actor).promote_concept(
                {"name": "任意", "scene_id": self.scene}
            )
        self.assertEqual(ctx4.exception.code, "internal_error")

        # ToolError raised by the service is passed through unchanged
        passthrough = ToolError("forbidden", "nope", details={"x": 1})

        class _ToolErrorService:
            def promote(self, name, scene_id, **kwargs):
                raise passthrough

        with self.assertRaises(ToolError) as ctx5:
            ConceptTools(_ToolErrorService(), self.actor).promote_concept(
                {"name": "任意", "scene_id": self.scene}
            )
        self.assertIs(ctx5.exception, passthrough)

        # missing service -> truthful internal_error, no writes
        before = self._counts()
        with self.assertRaises(ToolError) as ctx6:
            ConceptTools(None, self.actor).promote_concept(
                {"name": "任意", "scene_id": self.scene}
            )
        self.assertEqual(ctx6.exception.code, "internal_error")
        self.assertEqual(ctx6.exception.details.get("capability"), "concept_promotion")
        self.assertEqual(ctx6.exception.details.get("tool"), "promote_concept")
        self._assert_zero_writes(before)

    def test_disabled_switch_and_none_edge_type_through_handler(self) -> None:
        name = "处理器概念辛"
        self._two_facts(self.scene, name)
        self.fx.set_params({"concept.promote_enabled": False})
        before = self._counts()
        disabled = self.tools.promote_concept({"name": name, "scene_id": self.scene})
        self.assertFalse(disabled["promoted"])
        self.assertEqual(disabled["reason"], "concept_promote_disabled")
        self.assertEqual(disabled["edge_type"], "related")
        self.assertEqual(disabled["edges_written"], 0)
        self._assert_zero_writes(before)
        self.fx.set_params(
            {"concept.promote_enabled": True, "concept.promote_edge_type": "none"}
        )
        closed = self.tools.promote_concept({"name": name, "scene_id": self.scene})
        self.assertTrue(closed["promoted"])
        self.assertEqual(closed["edge_type"], "none")
        self.assertEqual(closed["edges_written"], 0)
        self.assertEqual(closed["edge_ids"], [])
        self.assertEqual(self.engine.edges.list(edge_type="related"), ())
        self.assertEqual(self.engine.relation_ops.list(action="promote")[0].metadata.get("edge_type"), "none")
        # handler result is a plain dict (safe to hand to the MCP success envelope)
        self.assertIs(type(closed), dict)
        self.assertNotIn("engine_code", closed)

    def test_handler_does_not_mutate_service_result_or_leak_toolerror(self) -> None:
        name = "处理器概念壬"
        self._two_facts(self.scene, name)
        fake_result = {"promoted": True, "idempotent": False, "reason": "promoted"}
        calls = []

        class _FakeService:
            def promote(self, promote_name, scene_id, **kwargs):
                calls.append((promote_name, scene_id, kwargs))
                return fake_result

        tools = ConceptTools(_FakeService(), self.actor)
        out = tools.promote_concept(
            {"name": name, "scene_id": self.scene, "referenced_node_ids": ["a", "b"]}
        )
        self.assertEqual(out, fake_result)
        self.assertIsNot(out, fake_result)
        self.assertEqual(
            calls,
            [
                (
                    name,
                    self.scene,
                    {"referenced_node_ids": ["a", "b"], "actor": self.actor},
                )
            ],
        )
        # arguments mapping is not mutated by the handler
        args = {"name": name, "scene_id": self.scene}
        snapshot = dict(args)
        tools.promote_concept(args)
        self.assertEqual(args, snapshot)

    def test_tool_error_envelope_shape(self) -> None:
        with self.assertRaises(ToolError) as ctx:
            self.tools.promote_concept({"scene_id": self.scene})
        envelope = ctx.exception.to_mcp_result()
        self.assertTrue(envelope["isError"])
        self.assertEqual(envelope["content"][0]["type"], "text")
        self.assertIn("invalid_argument", envelope["content"][0]["text"])


if __name__ == "__main__":
    unittest.main()
