"""KU-PRD-C-6001: scene auto-resolution from trusted caller workspace context."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import tempfile
import unittest
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from m4_channels_hosts.http import InternalTokenStore, build_http_application
from m4_channels_hosts.mcp import CallerContext
from m4_channels_hosts.runtime import HttpRequest, RuntimeStatus
from tests.m4.test_engine_wiring import EngineWiringTestBase
from tests.m4_channels_hosts.support import test_caller

_WORKSPACE_ROOT = Path(__file__).resolve().parents[2] / ".knowu-test-workspaces"


def _new_workspace(prefix: str) -> Path:
    _WORKSPACE_ROOT.mkdir(parents=True, exist_ok=True)
    path = _WORKSPACE_ROOT / f"{prefix}-{uuid.uuid4().hex}"
    path.mkdir(parents=True, exist_ok=True)
    return path


def _error_code(payload: dict) -> str:
    return str((payload.get("error") or {}).get("code"))


class SceneAutoWorkspaceTests(EngineWiringTestBase):
    overrides = {"retrieval.writeback_terms_enabled": False}
    def _caller(self, workspace: Path, *, session: str | None = None, roots=None, current="__auto__"):
        return test_caller(
            workspace,
            session=session or f"scene-test-{uuid.uuid4().hex[:8]}",
            roots=roots,
            current=current,
        )

    def test_single_workspace_auto_creates_scene_and_reads_writes_without_scene_arg(self):
        workspace = _new_workspace("auto-single")
        self.addCleanup(shutil.rmtree, workspace, True)
        session = f"single-{uuid.uuid4().hex[:8]}"
        caller = self._caller(workspace, session=session)
        before_scenes = len(self.facade.engine.scenes.list())

        is_error, saved = self.rpc.call(
            "save_memory",
            {"title": "自动场景写入", "content": self.body, "source_ref": "ref:scene-auto:1"},
            caller=caller,
        )
        self.assertFalse(is_error, saved)
        scene_id = saved["scene_id"]
        self.assertTrue(scene_id)
        self.assertNotEqual(scene_id, self.scene_id)
        self.assertEqual(saved["scene_ids"], [scene_id])
        self.assertFalse(saved["scene_resolution"]["deprecated_override"])
        node = self.facade.engine.nodes.get(saved["card_id"])
        self.assertEqual(node.scene_id, scene_id)
        scenes = self.facade.engine.scenes.list()
        self.assertEqual(len(scenes), before_scenes + 1)
        self.assertEqual(len([scene for scene in scenes if scene.scene_id == scene_id]), 1)

        is_error, hit = self.rpc.call("query_memory", {"query": "自动场景写入"}, caller=caller)
        self.assertFalse(is_error, hit)
        self.assertEqual(hit["scene_id"], scene_id)
        self.assertEqual(hit["scene_ids"], [scene_id])
        self.assertTrue(any(match["card_id"] == saved["card_id"] for match in hit["matches"]))
        self.assertFalse(hit["scene_resolution"]["deprecated_override"])

        is_error, listing = self.rpc.call("list_memory", {}, caller=caller)
        self.assertFalse(is_error, listing)
        self.assertEqual(listing["total"], 1)
        self.assertEqual(listing["items"][0]["card_id"], saved["card_id"])

        is_error, status = self.rpc.call("memory_status", {}, caller=caller)
        self.assertFalse(is_error, status)
        self.assertEqual(status["card_count"], 1)
        self.assertEqual(status["project_count"], 1)

        is_error, feedback = self.rpc.call(
            "memory_feedback",
            {"query_id": hit["query_id"], "used": [saved["card_id"]], "effect": "helped", "evidence": "场景自动识别"},
            caller=caller,
        )
        self.assertFalse(is_error, feedback)
        self.assertTrue(feedback["ok"])

        # trailing slash / dot segment / alternate case on Windows resolve to the same scene row
        variants = [str(workspace) + os.sep, str(workspace) + os.sep + ".", os.path.join(str(workspace), ".", "")]
        if os.name == "nt":
            variants.append(str(workspace).upper())
        for variant in variants:
            variant_caller = CallerContext(
                agent_id="test-agent",
                session_id=session,
                workspace_roots=(variant,),
                current_workspace=variant,
            )
            is_error, again = self.rpc.call(
                "query_memory", {"query": "自动场景写入"}, caller=variant_caller
            )
            self.assertFalse(is_error, again)
            self.assertEqual(again["scene_id"], scene_id, variant)
            self.assertEqual(len([scene for scene in self.facade.engine.scenes.list() if scene.scene_id == scene_id]), 1)

    def test_path_boundaries_subdirectory_and_symlink_or_junction(self):
        workspace = _new_workspace("auto-path")
        self.addCleanup(shutil.rmtree, workspace, True)
        sub = workspace / "sub"
        sub.mkdir()
        caller = self._caller(workspace)
        is_error, saved = self.rpc.call(
            "save_memory",
            {"title": "根目录场景", "content": self.body, "source_ref": "ref:path:root"},
            caller=caller,
        )
        self.assertFalse(is_error, saved)
        root_scene = saved["scene_id"]

        # a subdirectory is a distinct absolute path and must not be merged upward
        is_error, sub_saved = self.rpc.call(
            "save_memory",
            {"title": "子目录场景", "content": self.body, "source_ref": "ref:path:sub"},
            caller=self._caller(sub),
        )
        self.assertFalse(is_error, sub_saved)
        self.assertNotEqual(sub_saved["scene_id"], root_scene)

        # symlink/junction alias resolves to the same canonical scene
        link = _WORKSPACE_ROOT / f"auto-link-{uuid.uuid4().hex}"
        created = False
        try:
            if os.name == "nt":
                completed = subprocess.run(
                    ["cmd", "/c", "mklink", "/J", str(link), str(workspace)],
                    capture_output=True,
                    text=True,
                    timeout=20,
                )
                created = completed.returncode == 0
            else:
                os.symlink(workspace, link, target_is_directory=True)
                created = True
        except OSError:
            created = False
        if created:
            def _remove_link():
                try:
                    os.unlink(link)
                except OSError:
                    try:
                        os.rmdir(link)
                    except OSError:
                        pass

            self.addCleanup(_remove_link)
            is_error, linked = self.rpc.call(
                "query_memory", {"query": "根目录场景"}, caller=self._caller(link)
            )
            self.assertFalse(is_error, linked)
            self.assertEqual(linked["scene_id"], root_scene)
            self.assertTrue(any(match["card_id"] == saved["card_id"] for match in linked["matches"]))

    def test_invalid_context_paths_errors_and_no_default_scene(self):
        workspace = _new_workspace("auto-errors")
        self.addCleanup(shutil.rmtree, workspace, True)
        temp_dir = Path(tempfile.mkdtemp(prefix="knowu-scene-temp-"))
        self.addCleanup(shutil.rmtree, temp_dir, True)
        before = len(self.facade.engine.scenes.list())
        cases = [
            (None, "caller_context_missing"),
            (self._caller(workspace, roots=["relative/path"]), "relative_path"),
            (self._caller(workspace, roots=[str(temp_dir)]), "temp_test_path"),
            (self._caller(workspace, roots=[str(_WORKSPACE_ROOT / "definitely-missing")]), "path_not_directory"),
        ]
        for caller, reason in cases:
            with self.subTest(reason=reason):
                is_error, payload = self.rpc.call(
                    "query_memory", {"query": "自动场景"}, caller=caller
                )
                self.assertTrue(is_error, payload)
                self.assertEqual(_error_code(payload), "E_SCENE_UNRESOLVED")
                self.assertEqual(payload["error"]["details"]["reason"], reason)
        # missing workspace roots altogether
        no_workspace = CallerContext(agent_id="a", session_id="s", workspace_roots=(), current_workspace=None)
        is_error, payload = self.rpc.call("save_memory", {"content": self.body, "title": "x"}, caller=no_workspace)
        self.assertTrue(is_error)
        self.assertEqual(_error_code(payload), "E_SCENE_UNRESOLVED")
        self.assertEqual(payload["error"]["details"]["reason"], "workspace_missing")
        self.assertEqual(len(self.facade.engine.scenes.list()), before, "rejected calls must not create scenes")
        # write with no context also fails rather than falling back to a default scene
        is_error, payload = self.rpc.call(
            "save_memory",
            {"scene_id": self.scene_id, "content": self.body, "title": "无上下文", "source_ref": "ref:no-context"},
            caller=None,
        )
        self.assertTrue(is_error)
        self.assertEqual(_error_code(payload), "E_SCENE_UNRESOLVED")

    def test_multi_workspace_reads_fan_out_and_writes_need_unique_current_workspace(self):
        ws_one = _new_workspace("auto-multi-one")
        ws_two = _new_workspace("auto-multi-two")
        self.addCleanup(shutil.rmtree, ws_one, True)
        self.addCleanup(shutil.rmtree, ws_two, True)
        body = "多工作区共享检索词 zzmultitoken 的独立事实正文。" * 4
        is_error, one = self.rpc.call(
            "save_memory",
            {"title": "多工作区一", "content": body, "source_ref": "ref:multi:1"},
            caller=self._caller(ws_one),
        )
        self.assertFalse(is_error, one)
        is_error, two = self.rpc.call(
            "save_memory",
            {"title": "多工作区二", "content": body, "source_ref": "ref:multi:2"},
            caller=self._caller(ws_two),
        )
        self.assertFalse(is_error, two)
        self.assertNotEqual(one["scene_id"], two["scene_id"])
        scene_one, scene_two = one["scene_id"], two["scene_id"]

        multi_no_current = self._caller(
            ws_one,
            session="multi-read",
            roots=[ws_one, ws_two],
            current=None,
        )
        is_error, hit = self.rpc.call(
            "query_memory", {"query": "zzmultitoken"}, caller=multi_no_current
        )
        self.assertFalse(is_error, hit)
        self.assertEqual(set(hit["scene_ids"]), {scene_one, scene_two})
        self.assertIsNone(hit["scene_resolution"]["current_scene_id"])
        self.assertFalse(hit["scene_resolution"]["writable"])
        matched_ids = {match["card_id"] for match in hit["matches"]}
        self.assertIn(one["card_id"], matched_ids)
        self.assertIn(two["card_id"], matched_ids)

        # a write without a unique current workspace is ambiguous and writes nothing
        count_before = len(self.facade.engine.nodes.list(status="active", exclude_anchors=True))
        is_error, ambiguous = self.rpc.call(
            "save_memory",
            {"title": "歧义写入", "content": body, "source_ref": "ref:multi:amb"},
            caller=multi_no_current,
        )
        self.assertTrue(is_error, ambiguous)
        self.assertEqual(_error_code(ambiguous), "E_SCENE_AMBIGUOUS")
        self.assertEqual(
            len(self.facade.engine.nodes.list(status="active", exclude_anchors=True)), count_before
        )

        # current session workspace selects the write target; reads still expect the loader
        # (Phase 0 pre-lands the registry key only; loader wiring lands with v5.1 T-1831)
        multi_current_two = self._caller(
            ws_two, session="multi-write", roots=[ws_one, ws_two], current=ws_two
        )
        is_error, written = self.rpc.call(
            "save_memory",
            {"title": "当前工作区写入", "content": body, "source_ref": "ref:multi:3"},
            caller=multi_current_two,
        )
        self.assertFalse(is_error, written)
        self.assertEqual(written["scene_id"], scene_two)
        self.assertEqual(self.facade.engine.nodes.get(written["card_id"]).scene_id, scene_two)

        # matching legacy override works, narrows read scope and is marked deprecated
        is_error, narrowed = self.rpc.call(
            "query_memory",
            {"query": "zzmultitoken", "scene_id": scene_one},
            caller=multi_current_two,
        )
        self.assertFalse(is_error, narrowed)
        self.assertEqual(narrowed["scene_ids"], [scene_one])
        self.assertEqual(narrowed["scene_id"], scene_one)
        self.assertTrue(narrowed["scene_resolution"]["deprecated_override"])
        self.assertEqual(narrowed["scene_resolution"]["deprecated_field"], "scene_id")
        self.assertTrue(all(match["card_id"] == one["card_id"] for match in narrowed["matches"]))

        # mismatched override is rejected (read and write), including crossing the write target
        is_error, mismatch = self.rpc.call(
            "query_memory",
            {"query": "zzmultitoken", "scene_id": "scene-not-in-context"},
            caller=multi_current_two,
        )
        self.assertTrue(is_error)
        self.assertEqual(_error_code(mismatch), "E_SCENE_MISMATCH")
        is_error, cross_write = self.rpc.call(
            "save_memory",
            {
                "scene_id": scene_one,
                "title": "跨场景覆盖",
                "content": body,
                "source_ref": "ref:multi:4",
            },
            caller=multi_current_two,
        )
        self.assertTrue(is_error)
        self.assertEqual(_error_code(cross_write), "E_SCENE_MISMATCH")
        is_error, writing_override = self.rpc.call(
            "save_memory",
            {
                "scene_id": scene_two,
                "title": "匹配覆盖写入",
                "content": body,
                "source_ref": "ref:multi:5",
            },
            caller=multi_current_two,
        )
        self.assertFalse(is_error, writing_override)
        self.assertTrue(writing_override["scene_resolution"]["deprecated_override"])
        self.assertEqual(writing_override["scene_id"], scene_two)

    def test_multi_workspace_soft_routing_weights_after_v51_loader_wiring(self):
        # v5.1 T-1831 wires scene.cross_scene_weight_factor=0.8 and the current-session weight 1.5.
        registry = json.loads(
            (Path(__file__).resolve().parents[2] / "m2_memory_policy" / "parameters" / "registry.json").read_text(
                encoding="utf-8"
            )
        )
        weight_key = next(item for item in registry["keys"] if item["key"] == "scene.cross_scene_weight_factor")
        self.assertEqual(weight_key["status"], "initial")
        self.assertTrue(weight_key["v1_active"])
        self.assertEqual(weight_key["default"], 0.8)
        self.assertTrue(weight_key["overridable"])
        self.assertTrue(weight_key["calibratable"])
        self.assertEqual(self.facade.retrieval.settings.cross_scene_weight_factor, 0.8)
        self.assertTrue(self.facade.retrieval.settings.scene_route_enabled)
        self.assertEqual(self.facade.retrieval.settings.scene_route_current_session_weight, 1.5)
        ws_a = _new_workspace("auto-route-a")
        ws_b = _new_workspace("auto-route-b")
        self.addCleanup(shutil.rmtree, ws_a, True)
        self.addCleanup(shutil.rmtree, ws_b, True)
        body = "软路由检索测试词 zzroutetoken 的独立事实正文。" * 4
        saved = []
        for index, (workspace, title) in enumerate(((ws_a, "路由场景一"), (ws_b, "路由场景二")), start=1):
            is_error, receipt = self.rpc.call(
                "save_memory",
                {"title": title, "content": body, "source_ref": f"ref:route:{index}"},
                caller=self._caller(workspace),
            )
            self.assertFalse(is_error, receipt)
            saved.append(receipt)
        expected_ids = {saved[0]["card_id"], saved[1]["card_id"]}
        current_weight = self.app.parameters.get("scene.route.current_session_weight")
        cross_factor = self.app.parameters.get("scene.cross_scene_weight_factor")
        for current_workspace, primary_index in ((None, 0), (ws_b, 1)):
            with self.subTest(current=current_workspace):
                multi = self._caller(
                    ws_a,
                    session=f"route-read-{uuid.uuid4().hex[:8]}",
                    roots=[ws_a, ws_b],
                    current=current_workspace,
                )
                is_error, hit = self.rpc.call(
                    "query_memory", {"query": "zzroutetoken"}, caller=multi
                )
                self.assertFalse(is_error, hit)
                self.assertEqual(set(hit["scene_ids"]), {saved[0]["scene_id"], saved[1]["scene_id"]})
                self.assertEqual(len(hit["matches"]), 2)
                self.assertEqual({match["card_id"] for match in hit["matches"]}, expected_ids)
                scores = {match["card_id"]: match["score"] for match in hit["matches"]}
                primary_id = saved[primary_index]["card_id"]
                other_id = saved[1 - primary_index]["card_id"]
                # Current session scene is boosted by 1.5; the other fused scene is down-weighted by 0.8.
                self.assertAlmostEqual(
                    scores[primary_id] / scores[other_id],
                    current_weight / cross_factor,
                    places=6,
                )
                routing = hit["retrieval"]["scene_routing"]
                self.assertTrue(routing["enabled"])
                self.assertEqual(routing["fanout_scenes"], 2)
                self.assertEqual(set(routing["fused_scene_ids"]), {saved[0]["scene_id"], saved[1]["scene_id"]})
                self.assertAlmostEqual(routing["current_session_weight"], current_weight)
                self.assertAlmostEqual(routing["cross_scene_weight_factor"], cross_factor)
                ordered_scores = [match["score"] for match in hit["matches"]]
                self.assertEqual(ordered_scores, sorted(ordered_scores, reverse=True))
                self.assertEqual({match["title"] for match in hit["matches"]}, {"路由场景一", "路由场景二"})

    def test_concurrent_auto_create_yields_one_scene_row(self):
        workspace = _new_workspace("auto-concurrent")
        self.addCleanup(shutil.rmtree, workspace, True)
        with ThreadPoolExecutor(max_workers=8) as pool:
            scene_ids = list(pool.map(lambda _: self.facade.ensure_scene(str(workspace))["scene_id"], range(16)))
        self.assertEqual(len(set(scene_ids)), 1)
        matches = [
            scene
            for scene in self.facade.engine.scenes.list()
            if scene.scene_id == scene_ids[0]
        ]
        self.assertEqual(len(matches), 1)

    def test_http_mcp_trusts_caller_context_only_with_internal_token(self):
        workspace = _new_workspace("auto-http")
        self.addCleanup(shutil.rmtree, workspace, True)
        token_root = Path(tempfile.mkdtemp(prefix="knowu-scene-http-"))
        self.addCleanup(shutil.rmtree, token_root, True)
        token_store = InternalTokenStore(token_root / "internal_token")
        app = build_http_application(
            dispatcher=self.bundle.dispatcher,
            status=RuntimeStatus(),
            token_store=token_store,
        )
        app.prepare()
        token = token_store.ensure_token()
        caller = self._caller(workspace, session="http-scene")
        message = {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": "query_memory", "arguments": {"query": "zzhttp"}},
        }

        def post(headers):
            return app.handle(
                HttpRequest(
                    method="POST",
                    path="/mcp",
                    headers=headers,
                    body=json.dumps(message, ensure_ascii=False).encode("utf-8"),
                    client_host="127.0.0.1",
                )
            )

        # caller header without the adapter token is anonymous: tools/call is rejected
        untrusted = post({"x-knowu-caller-context": caller.encode()})
        self.assertEqual(untrusted.status, 401)
        payload = json.loads(untrusted.body)
        self.assertEqual(payload["error"]["code"], "internal_auth_missing")

        trusted = post(
            {
                "x-knowu-internal": token,
                "x-knowu-caller-context": caller.encode(),
                "x-knowu-mcp-session": "ignored-session-header",
            }
        )
        self.assertEqual(trusted.status, 200)
        payload = json.loads(trusted.body)
        self.assertFalse(payload["result"]["isError"])
        body = json.loads(payload["result"]["content"][0]["text"])
        self.assertEqual(body["scene_resolution"]["session_id"], "http-scene")
        self.assertEqual(body["scene_resolution"]["agent_id"], caller.agent_id)

if __name__ == "__main__":
    unittest.main()
