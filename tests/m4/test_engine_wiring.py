"""End-to-end wiring tests: MCP tools -> composition facade -> retrieval + write policy + injection."""

import json
import shutil
import tempfile
import unittest
import uuid
from pathlib import Path

from composition import (
    CompositionEngineFacade,
    build_injection_service,
    build_runtime,
    create_app,
)
from m1_memory_core.retrieval import build_original_index_ref
from m1_memory_core.storage import sha256_hex
from m4_channels_hosts.mcp import McpServer
from tests.m4_channels_hosts.support import free_port
from tests.m4_channels_hosts.support import test_caller


class _Rpc:
    def __init__(self, dispatcher, session_id="engine-test", caller=None):
        self.server = McpServer(dispatcher)
        self.session_id = session_id
        self.caller = caller
        self._next_id = 0

    def call(self, name, arguments, *, caller="__default__"):
        self._next_id += 1
        response = self.server.handle(
            {
                "jsonrpc": "2.0",
                "id": self._next_id,
                "method": "tools/call",
                "params": {"name": name, "arguments": arguments},
            },
            session_id=self.session_id,
            caller=self.caller if caller == "__default__" else caller,
        )
        result = response["result"]
        return result["isError"], json.loads(result["content"][0]["text"])


class EngineWiringTestBase(unittest.TestCase):
    overrides: dict = {}
    archive_ttl_seconds: float = 300.0

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="knowu-engine-wiring-")
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        base = free_port()
        self.config_path = self.root / "app.json"
        self.config_path.write_text(
            json.dumps(
                {
                    "schema_version": 1,
                    "data_root": "data",
                    "parameters_file": "parameters.json",
                    "bank_file_name": "main.knowu.db",
                    "bank_dir_pattern": "banks/{bank_id}",
                    "archive_confirmation_ttl_seconds": self.archive_ttl_seconds,
                }
            ),
            encoding="utf-8",
        )
        overrides = {
            "engine.port.start": base,
            "engine.port.end": base + 4,
            "search.semantic.enabled": False,
            "inject.source_allow": ["user_direct", "user_confirmed", "agent_inferred"],
        }
        overrides.update(self.overrides)
        (self.root / "parameters.json").write_text(
            json.dumps({"schema_version": 1, "overrides": overrides}, ensure_ascii=False),
            encoding="utf-8",
        )
        self.app = create_app(self.config_path)
        self.addCleanup(self.app.stop)
        self.facade = CompositionEngineFacade(self.app)
        workspace_root = Path(__file__).resolve().parents[2] / ".knowu-test-workspaces"
        workspace_root.mkdir(parents=True, exist_ok=True)
        self.workspace = workspace_root / f"wiring-{uuid.uuid4().hex}"
        self.workspace.mkdir(parents=True, exist_ok=True)
        self.addCleanup(shutil.rmtree, self.workspace, True)
        self.scene_id = self.facade.bind_workspace(str(self.workspace))
        self.bundle = build_runtime(self.app, self.facade)
        self.rpc = _Rpc(
            self.bundle.dispatcher,
            caller=test_caller(self.workspace, session="engine-test"),
        )
        self.body = (
            "集成测试的独立事实正文："
            + "记忆写入之后可以通过关键词检索命中，并且反馈只会影响边而不改写节点正文。"
            * 5
        )

    def _save(self, **overrides):
        arguments = {
            "scene_id": self.scene_id,
            "content": self.body,
            "title": "集成测试节点标题",
            "source_ref": "ref:integration-1",
        }
        arguments.update(overrides)
        return self.rpc.call("save_memory", arguments)

    def _query(self, query="集成测试"):
        return self.rpc.call("query_memory", {"scene_id": self.scene_id, "query": query})


class EngineFacadeCoreLoopTests(EngineWiringTestBase):
    def test_save_query_read_feedback_runs_on_real_retrieval_and_write_policy(self):
        is_error, saved = self._save()
        self.assertFalse(is_error, saved)
        self.assertIn(saved["decision"], ("allowed", "allowed_with_warnings"))
        node_id = saved["card_id"]
        self.assertTrue(node_id)
        self.assertEqual(saved["status"], "active")
        self.assertIn("duplicate_candidates", saved)
        # real M1 storage holds the node with structured source refs/evidence
        node = self.facade.engine.nodes.get(node_id)
        self.assertIsNotNone(node)
        self.assertEqual(node.body, self.body)
        self.assertEqual(node.scene_id, self.scene_id)
        self.assertEqual(node.source_refs[0]["uri"], "ref:integration-1")
        # query_memory -> RetrievalService envelope
        is_error, hit = self._query()
        self.assertFalse(is_error, hit)
        self.assertFalse(hit["empty"])
        self.assertTrue(hit["matches"])
        match = hit["matches"][0]
        self.assertEqual(match["card_id"], node_id)
        self.assertEqual(match["node_id"], node_id)
        self.assertIn("…", match["content"])  # default = simple-tier preview
        self.assertIn("keyword", match["hit_channels"])
        query_id = hit["query_id"]
        self.assertRegex(query_id, r"^qid_[0-9a-f]{32}$")
        # include_content=true returns the full body
        is_error, full_hit = self.rpc.call(
            "query_memory", {"scene_id": self.scene_id, "query": "集成测试", "include_content": True}
        )
        self.assertFalse(is_error, full_hit)
        full_match = next(
            item for item in full_hit["matches"] if item["node_id"] == node_id
        )
        self.assertEqual(full_match["content"], self.body)
        # read_memory drills down via query_id and registers pending feedback
        is_error, detail = self.rpc.call(
            "read_memory", {"scene_id": self.scene_id, "card_id": node_id, "query_id": query_id}
        )
        self.assertFalse(is_error, detail)
        self.assertEqual(detail["retrieval_tier"], "full")
        self.assertEqual(detail["content"], self.body)
        self.assertEqual(detail["node_id"], node_id)
        self.assertEqual(detail["status"], "active")
        self.assertIn("source_refs", detail)
        self.assertIsNone(detail["user_original_dialogue_background"])
        self.assertEqual(detail["pending_feedback"]["count"], 1)
        # memory_feedback -> WritePolicyService.apply_feedback, ledger append, node untouched
        before = self.facade.engine.nodes.get(node_id)
        is_error, feedback = self.rpc.call(
            "memory_feedback",
            {
                "scene_id": self.scene_id,
                "query_id": query_id,
                "used": [node_id],
                "effect": "helped",
                "evidence": "用户明确采纳了该独立事实",
            },
        )
        self.assertFalse(is_error, feedback)
        self.assertTrue(feedback["ok"])
        self.assertGreaterEqual(feedback["nodes_touched"], 1)
        after = self.facade.engine.nodes.get(node_id)
        self.assertEqual(after.body, before.body)
        self.assertEqual(after.scene_id, before.scene_id)
        self.assertEqual(after.revision, before.revision)
        self.assertTrue(self.bundle.ledger_path.is_file())
        lines = self.bundle.ledger_path.read_text(encoding="utf-8").strip().splitlines()
        self.assertEqual(len(lines), 1)
        self.assertEqual(json.loads(lines[0])["used"], [node_id])
        # list_scenes / list_memory / memory_status come from real M1 reads
        is_error, scenes = self.rpc.call("list_scenes", {})
        self.assertFalse(is_error, scenes)
        self.assertIn(self.scene_id, [item["project_id"] for item in scenes["projects"]])
        is_error, listing = self.rpc.call("list_memory", {"scene_id": self.scene_id})
        self.assertFalse(is_error, listing)
        self.assertEqual(listing["total"], 1)
        self.assertEqual(listing["items"][0]["card_id"], node_id)
        is_error, status = self.rpc.call("memory_status", {"scene_id": self.scene_id})
        self.assertFalse(is_error, status)
        self.assertEqual(status["card_count"], 1)
        self.assertEqual(status["storage_state"], "ok")

    def test_update_memory_goes_through_write_policy_and_bumps_revision(self):
        is_error, saved = self._save()
        self.assertFalse(is_error, saved)
        node_id = saved["card_id"]
        before = self.facade.engine.nodes.get(node_id)
        is_error, updated = self.rpc.call(
            "update_memory",
            {"scene_id": self.scene_id, "card_id": node_id, "content": "更新后的独立事实正文，长度足够通过质量门。"},
        )
        self.assertFalse(is_error, updated)
        self.assertIn(updated["decision"], ("allowed", "allowed_with_warnings"))
        after = self.facade.engine.nodes.get(node_id)
        self.assertEqual(after.body, "更新后的独立事实正文，长度足够通过质量门。")
        self.assertGreater(after.revision, before.revision)
        self.assertEqual(updated["card_id"], node_id)
        self.assertEqual(updated["status"], "active")

    def test_gate_block_surfaces_engine_code_and_preserves_old_fields(self):
        # missing source_ref -> source_required block -> invalid_argument + engine_code
        is_error, blocked = self.rpc.call(
            "save_memory",
            {"scene_id": self.scene_id, "content": self.body, "title": "无来源节点标题"},
        )
        self.assertTrue(is_error, blocked)
        self.assertEqual(blocked["error"]["code"], "invalid_argument")
        self.assertEqual(blocked["error"]["details"]["engine_code"], "E_CARD_GATE_BLOCKED")
        self.assertIn("reason_code", blocked["error"]["details"])
        self.assertEqual(
            len(self.facade.engine.nodes.list(status="active", exclude_anchors=True)), 0
        )  # only the scene anchor exists
        # duplicate save without duplicate_decision -> same_title decision required
        is_error, _saved = self._save()
        self.assertFalse(is_error)
        is_error, duplicate = self._save(content=self.body + "另一段不同正文。")
        self.assertTrue(is_error, duplicate)
        self.assertEqual(duplicate["error"]["code"], "invalid_argument")
        self.assertEqual(duplicate["error"]["details"]["reason_code"], "same_title_decision_required")
        self.assertEqual(len(duplicate["error"]["details"]["duplicate_candidates"]), 1)
        # explicit keep resolves the decision and creates an independent node
        candidate_id = duplicate["error"]["details"]["duplicate_candidates"][0]["card_id"]
        is_error, kept = self._save(
            content=self.body + "另一段不同正文。",
            duplicate_decision={"action": "keep", "candidate_card_id": candidate_id, "reason": "独立事实"},
        )
        self.assertFalse(is_error, kept)
        self.assertEqual(kept["chosen_action"], "keep")
        self.assertEqual(
            len(self.facade.engine.nodes.list(status="active", exclude_anchors=True)), 2
        )

    def test_unwired_domain_tools_fail_truthfully(self):
        is_error, payload = self.rpc.call("export_memory", {"scene_id": self.scene_id, "path": "x.json"})
        self.assertTrue(is_error, payload)
        self.assertEqual(payload["error"]["code"], "internal_error")
        self.assertIn("尚未接入", payload["error"]["message"])
        self.assertEqual(payload["error"]["details"]["capability"], "export_memory")
        self.assertNotIn("Traceback", json.dumps(payload, ensure_ascii=False))


class EngineFacadeReferenceFailClosedTests(EngineWiringTestBase):
    def _attach_reference(self, node_id, host_text):
        pointer = {
            "host": "dsh",
            "session": "s1",
            "turn": "t1",
            "offset": {"start": 0, "end": len(host_text)},
            "sha256": sha256_hex(host_text),
        }
        node = self.facade.engine.nodes.get(node_id)
        ctx = self.facade.engine.issue_context(
            operation_id=self.facade.engine.id_factory.new("op"), actor=self.facade.actor
        )
        self.facade.engine.nodes.attach_reference_text(
            node_id,
            host_text,
            [pointer],
            [build_original_index_ref(pointer)],
            node.revision,
            ctx,
        )

    def test_verify_host_true_fails_closed_without_host_reader(self):
        is_error, saved = self._save(title="引用原文节点标题", content="引用节点的独立正文内容足够长。")
        self.assertFalse(is_error, saved)
        node_id = saved["card_id"]
        host_text = "宿主会话中的原文片段内容"
        self._attach_reference(node_id, host_text)
        # v5.1 term extraction only splits punctuation/space-delimited queries
        # (a >8-char unpunctuated CJK sentence yields no query-side B nodes).
        is_error, hit = self._query("宿主会话")
        self.assertFalse(is_error, hit)
        query_id = hit["query_id"]
        is_error, detail = self.rpc.call(
            "read_memory", {"scene_id": self.scene_id, "node_id": node_id, "query_id": query_id}
        )
        self.assertTrue(is_error, detail)
        self.assertEqual(detail["error"]["code"], "reference_host_unavailable")
        # reference text / injected body were not leaked on the failure envelope
        self.assertNotIn(host_text, json.dumps(detail, ensure_ascii=False))


class EngineFacadeLocalReferencePipelinkTests(EngineWiringTestBase):
    overrides = {"reference.readback.verify_host": False}

    def test_local_hash_readback_returns_full_tier_and_triggers_p_links(self):
        is_error, saved = self._save(title="引用原文节点标题", content="引用节点的独立正文内容足够长。")
        self.assertFalse(is_error, saved)
        node_id = saved["card_id"]
        host_text = "宿主会话中的原文片段内容"
        pointer = {
            "host": "dsh",
            "session": "s1",
            "turn": "t1",
            "offset": {"start": 0, "end": len(host_text)},
            "sha256": sha256_hex(host_text),
        }
        node = self.facade.engine.nodes.get(node_id)
        ctx = self.facade.engine.issue_context(
            operation_id=self.facade.engine.id_factory.new("op"), actor=self.facade.actor
        )
        self.facade.engine.nodes.attach_reference_text(
            node_id, host_text, [pointer], [build_original_index_ref(pointer)], node.revision, ctx
        )
        is_error, hit = self._query("宿主会话")
        self.assertFalse(is_error, hit)
        query_id = hit["query_id"]
        is_error, detail = self.rpc.call(
            "read_memory", {"scene_id": self.scene_id, "node_id": node_id, "query_id": query_id}
        )
        self.assertFalse(is_error, detail)
        self.assertEqual(detail["reference_text"], host_text)
        self.assertEqual(detail["reference_pointers"][0]["sha256"], pointer["sha256"])
        # full-tier read triggered retrieval_word_upsert + apply_retrieval_p_links
        related_edges = self.facade.engine.edges.list(edge_type="related", status="active")
        self.assertTrue(related_edges)
        p_values = []
        for edge in related_edges:
            snapshot = self.facade.engine.edges.get_snapshot(edge.id, self.facade.engine.edge_params)
            if snapshot is not None:
                p_values.append(snapshot.p)
        self.assertTrue(any(value > 0.0 for value in p_values))
        titles = {item.title for item in self.facade.engine.nodes.list(status="active", scene_id=self.scene_id)}
        self.assertTrue(len(titles) > 1)  # a keyword term shell node was upserted


class InjectionWiringTests(EngineWiringTestBase):
    def test_injection_service_uses_retrieval_and_storage_ports(self):
        is_error, saved = self._save()
        self.assertFalse(is_error, saved)
        node_id = saved["card_id"]
        bundle = build_injection_service(self.app, self.facade)
        # unknown scene / blank seed stay a quiet no-hit through the adapter
        quiet = bundle.service.inject(session_id="s-quiet", scene_id="no-such-scene", seed="集成测试")
        self.assertTrue(quiet.empty)
        self.assertFalse(bundle.retrieval.retrieve_candidates(scene_id=self.scene_id, query="   "))
        result = bundle.service.inject(session_id="s1", scene_id=self.scene_id, seed="集成测试")
        self.assertFalse(result.empty, result)
        self.assertIsNotNone(result.block)
        entries = result.block.entries
        self.assertTrue(entries)
        resolved = [
            bundle.service.resolve_short_id(result.block.rcpt, entry.id) for entry in entries
        ]
        self.assertIn(node_id, resolved)
        self.assertIn("集成测试节点标题", [entry.title for entry in entries])
        # storage port exposes the scene identity binding and active node ids
        self.assertTrue(bundle.storage.scene_bind_key(self.scene_id))
        self.assertIn(node_id, list(bundle.storage.active_node_ids()))
        # failed auto-inject stays silent (never raises to the host)
        broken = bundle.service.auto_inject(session_id="s2", scene_id="no-such-scene", seed="")
        self.assertTrue(broken is None or broken.empty)


class SceneAnchorProductPathWiringTests(EngineWiringTestBase):
    def test_ensure_scene_goes_through_ensure_scene_anchor_and_binds_scene(self):
        workspace = (
            Path(__file__).resolve().parents[2]
            / ".knowu-test-workspaces"
            / f"anchor-product-{uuid.uuid4().hex}"
        )
        workspace.mkdir(parents=True, exist_ok=True)
        self.addCleanup(shutil.rmtree, workspace, True)
        before = len(self.facade.engine.scenes.list())
        created = self.facade.ensure_scene(str(workspace))
        self.assertTrue(created["scene_id"])
        self.assertEqual(created["workspace_path"], created["canonical_path"])
        self.assertEqual(len(self.facade.engine.scenes.list()), before + 1)
        scene = self.facade.engine.scenes.get(created["scene_id"])
        self.assertIsNotNone(scene)
        self.assertEqual(scene.scene_anchor_id, created["scene_anchor_id"])
        policy = self.facade._anchor_policy
        bindings = [
            item
            for item in policy.list_bindings(kind="scene")
            if item["anchor_id"] == created["scene_anchor_id"]
        ]
        self.assertEqual(len(bindings), 1)
        self.assertEqual(bindings[0]["scope_key"], created["workspace_path"])
        again = self.facade.ensure_scene(str(workspace))
        self.assertEqual(again["scene_id"], created["scene_id"])
        self.assertEqual(len(self.facade.engine.scenes.list()), before + 1)
        self.assertEqual(
            len(
                [
                    item
                    for item in policy.list_bindings(kind="scene")
                    if item["anchor_id"] == created["scene_anchor_id"]
                ]
            ),
            1,
        )


if __name__ == "__main__":
    unittest.main()
