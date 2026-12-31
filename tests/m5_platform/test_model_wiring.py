"""Composition wiring tests: ModelManager -> ModelManagerEmbeddingPort -> semantic retrieval.

All model inference is fake; no real torch / sentence-transformers is imported.
"""

import json
import shutil
import sys
import tempfile
import threading
import time
import unittest
import uuid
from pathlib import Path

from composition import (
    build_embedding_runtime,
    build_engine_runtime,
    build_model_manager,
    create_app,
)
from m4_channels_hosts.mcp import McpServer
from m4_channels_hosts.runtime import http_json_request
from m5_platform.download import load_model_manifest
from m5_platform.model import BgeM3Runtime
from tests.m4_channels_hosts.support import free_port, test_caller
from tests.m5_platform.support import model_manifest_document, write_model_manifest


class SemanticFakeBackend:
    def __init__(self, dim=1024, *, block_load=False):
        self.dim = dim
        self.fail_encode = False
        self.load_calls = 0
        self.encode_calls = 0
        self.load_started = threading.Event()
        self.release_load = threading.Event()
        if not block_load:
            self.release_load.set()

    def load(self):
        self.load_calls += 1
        if not self.release_load.is_set():
            self.load_started.set()
            self.release_load.wait(timeout=10)

    def encode(self, texts):
        self.encode_calls += 1
        if self.fail_encode:
            raise RuntimeError("fake encode failure")
        rows = []
        for text in texts:
            if "猫科" in text or "feline" in text or "cat" in text:
                rows.append([1.0, 2.0] + [0.0] * (self.dim - 2))
            else:
                rows.append([0.0, 0.0, 1.0] + [0.0] * (self.dim - 3))
        return rows


class _Rpc:
    def __init__(self, dispatcher, session_id="t1768", caller=None):
        self.server = McpServer(dispatcher)
        self.session_id = session_id
        self.caller = caller
        self._next_id = 0

    def call(self, name, arguments):
        self._next_id += 1
        response = self.server.handle(
            {
                "jsonrpc": "2.0",
                "id": self._next_id,
                "method": "tools/call",
                "params": {"name": name, "arguments": arguments},
            },
            session_id=self.session_id,
            caller=self.caller,
        )
        result = response["result"]
        return result["isError"], json.loads(result["content"][0]["text"])


def write_local_model(root):
    files = {
        "config.json": b'{"hidden_size": 1024}',
        "modules.json": b"[]",
        "config_sentence_transformers.json": b"{}",
        "pytorch_model.bin": b"weights-fixture-" + bytes(range(32)),
    }
    model_dir = root / "models" / "BAAI__bge-m3"
    for relative_path, data in files.items():
        target = model_dir / relative_path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)
    manifest_path = root / "model_manifest.json"
    write_model_manifest(manifest_path, model_manifest_document(files))
    return manifest_path, load_model_manifest(manifest_path)


def wait_until(predicate, timeout=5.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.01)
    return bool(predicate())


class ModelWiringTests(unittest.TestCase):
    BODY = "猫科动物是哺乳动物中的一支，喜欢晒太阳。" * 6

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="knowu-model-wiring-")
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        (self.root / "parameters.json").write_text(
            json.dumps({"schema_version": 1, "overrides": {}}),
            encoding="utf-8",
        )
        self.manifest_path, self.manifest = write_local_model(self.root)

    def _app(self, overrides=None):
        base = free_port()
        params = {
            "engine.port.start": base,
            "engine.port.end": base + 4,
            "search.semantic.enabled": True,
        }
        params.update(overrides or {})
        (self.root / "parameters.json").write_text(
            json.dumps({"schema_version": 1, "overrides": params}),
            encoding="utf-8",
        )
        config_path = self.root / "app.json"
        config_path.write_text(
            json.dumps(
                {
                    "schema_version": 1,
                    "data_root": "data",
                    "parameters_file": "parameters.json",
                    "bank_file_name": "main.knowu.db",
                    "bank_dir_pattern": "banks/{bank_id}",
                }
            ),
            encoding="utf-8",
        )
        app = create_app(config_path)
        self.addCleanup(app.stop)
        return app, base

    def _stack(self, backend, *, overrides=None, auto_warmup=True):
        app, base = self._app(overrides)
        runtime = build_embedding_runtime(app.parameters, backend=backend)
        manager = build_model_manager(
            app.parameters,
            manifest_path=self.manifest_path,
            install_root=self.root / "models",
            state_dir=self.root / "state",
            runtime=runtime,
        )
        bundle, facade = build_engine_runtime(
            app,
            model_manager=manager,
            auto_warmup=auto_warmup,
        )
        self.addCleanup(bundle.stop)
        workspace_root = Path(__file__).resolve().parents[2] / ".knowu-test-workspaces"
        workspace_root.mkdir(parents=True, exist_ok=True)
        workspace = workspace_root / f"model-{uuid.uuid4().hex}"
        workspace.mkdir(parents=True, exist_ok=True)
        self.addCleanup(shutil.rmtree, workspace, True)
        scene_id = facade.bind_workspace(str(workspace))
        return {
            "app": app,
            "base": base,
            "runtime": runtime,
            "manager": manager,
            "bundle": bundle,
            "facade": facade,
            "scene_id": scene_id,
            "workspace": workspace,
        }

    def _health(self, stack):
        response = http_json_request(
            host="127.0.0.1",
            port=stack["bundle"].server.port,
            method="GET",
            path="/health",
            timeout_ms=3000,
        )
        self.assertEqual(response.status, 200)
        return response.payload

    def test_build_model_manager_injects_real_runtime_without_importing_sentence_transformers(self):
        app, _base = self._app()
        manager = build_model_manager(
            app.parameters,
            manifest_path=self.manifest_path,
            install_root=self.root / "models",
            state_dir=self.root / "state",
        )
        self.assertIsInstance(manager.runtime, BgeM3Runtime)
        self.assertNotIsInstance(manager.runtime, type(None))
        self.assertEqual(manager.runtime.model_id, "BAAI/bge-m3")
        self.assertEqual(manager.runtime.dim, app.parameters.get_int("model.embedding.dim"))
        self.assertEqual(
            manager.runtime.batch_size,
            app.parameters.get_int("search.semantic.embed_batch_size"),
        )
        self.assertEqual(manager.runtime.dim, 1024)
        self.assertEqual(manager.warmup_timeout_ms, app.parameters.get_int("engine.model.warmup_timeout_ms"))
        self.assertEqual(manager.status().state, "absent")
        self.assertFalse(manager.status().model_ready)
        self.assertNotIn("sentence_transformers", sys.modules)
        self.assertNotIn("torch", sys.modules)

        overridden_app, _ = self._app()
        self.assertEqual(
            build_model_manager(
                overridden_app.parameters,
                manifest_path=self.manifest_path,
                install_root=self.root / "models2",
                state_dir=self.root / "state2",
            ).warmup_timeout_ms,
            overridden_app.parameters.get_int("engine.model.warmup_timeout_ms"),
        )

    def test_ready_model_serves_semantic_query_and_health_ready(self):
        backend = SemanticFakeBackend()
        stack = self._stack(backend)
        bundle = stack["bundle"]
        manager = stack["manager"]
        self.assertEqual(bundle.status.warmup.value, "warming")
        self.assertFalse(bundle.status.model_ready)
        self.assertEqual(bundle.status.engine_state.value, "starting")

        port = bundle.start()
        self.assertGreater(port, 0)
        self.assertTrue(wait_until(lambda: manager.status().state == "ready"))
        self.assertEqual(bundle.status.warmup.value, "ready")
        self.assertTrue(bundle.status.model_ready)
        health = self._health(stack)
        self.assertEqual(health["warmup"], "ready")
        self.assertTrue(health["model_ready"])
        self.assertEqual(health["engine_state"], "running")

        rpc = _Rpc(bundle.dispatcher, "t1768-ready", test_caller(stack["workspace"], session="t1768-ready"))
        is_error, saved = rpc.call(
            "save_memory",
            {
                "scene_id": stack["scene_id"],
                "title": "猫科动物记录",
                "content": self.BODY,
                "source_ref": "ref:t1768-ready",
            },
        )
        self.assertFalse(is_error, saved)
        node_id = saved["card_id"]
        is_error, hit = rpc.call(
            "query_memory",
            {"scene_id": stack["scene_id"], "query": "feline", "top_k": 5},
        )
        self.assertFalse(is_error, hit)
        self.assertFalse(hit["empty"])
        retrieval = hit["retrieval"]
        self.assertFalse(retrieval["degraded"])
        self.assertEqual(retrieval["modes_used"], ["keyword", "semantic"])
        self.assertEqual(retrieval["degraded_from"], [])
        self.assertIsNone(retrieval["degraded_reason_code"])
        matched = {item["node_id"]: item for item in hit["matches"]}
        self.assertIn(node_id, matched)
        self.assertIn("semantic", matched[node_id]["hit_channels"])

    def test_warming_and_failed_model_degrade_keyword_then_recover_semantic(self):
        backend = SemanticFakeBackend()
        stack = self._stack(backend, auto_warmup=False)
        bundle = stack["bundle"]
        manager = stack["manager"]
        bundle.start()
        self.assertEqual(bundle.status.warmup.value, "warming")
        self.assertFalse(bundle.status.model_ready)
        rpc = _Rpc(bundle.dispatcher, "t1768-degrade", test_caller(stack["workspace"], session="t1768-degrade"))
        is_error, saved = rpc.call(
            "save_memory",
            {
                "scene_id": stack["scene_id"],
                "title": "猫科动物记录",
                "content": self.BODY,
                "source_ref": "ref:t1768-degrade",
            },
        )
        self.assertFalse(is_error, saved)
        node_id = saved["card_id"]

        is_error, warming_hit = rpc.call(
            "query_memory",
            {"scene_id": stack["scene_id"], "query": "猫科动物"},
        )
        self.assertFalse(is_error, warming_hit)
        self.assertFalse(warming_hit["empty"])
        warming_retrieval = warming_hit["retrieval"]
        self.assertTrue(warming_retrieval["degraded"])
        self.assertEqual(warming_retrieval["degraded_reason_code"], "embedding_not_ready")
        self.assertEqual(warming_retrieval["modes_used"], ["keyword"])
        self.assertEqual(warming_hit["matches"][0]["hit_channels"], ["keyword"])

        backend.fail_encode = True
        manager.ensure_ready_async()
        self.assertTrue(wait_until(lambda: manager.status().state == "failed"))
        failed = manager.status()
        self.assertEqual(failed.warmup, "failed")
        self.assertEqual(failed.reason_code, "embedding_inference_error")
        self.assertFalse(failed.model_ready)
        self.assertEqual(bundle.status.warmup.value, "failed")
        self.assertFalse(bundle.status.model_ready)
        health = self._health(stack)
        self.assertEqual(health["warmup"], "failed")
        self.assertFalse(health["model_ready"])
        self.assertEqual(health["engine_state"], "running")

        is_error, failed_hit = rpc.call(
            "query_memory",
            {"scene_id": stack["scene_id"], "query": "猫科动物"},
        )
        self.assertFalse(is_error, failed_hit)
        self.assertTrue(failed_hit["retrieval"]["degraded"])
        self.assertEqual(
            failed_hit["retrieval"]["degraded_reason_code"],
            "embedding_inference_error",
        )
        self.assertIn(node_id, [item["node_id"] for item in failed_hit["matches"]])

        is_error, saved_while_failed = rpc.call(
            "save_memory",
            {
                "scene_id": stack["scene_id"],
                "title": "模型失败时写入",
                "content": "模型失败期间仍然可以写入关键词可检索的独立事实。" * 5,
                "source_ref": "ref:t1768-failed-write",
            },
        )
        self.assertFalse(is_error, saved_while_failed)
        is_error, keyword_hit = rpc.call(
            "query_memory",
            {"scene_id": stack["scene_id"], "query": "模型失败期间仍然可以写入"},
        )
        self.assertFalse(is_error, keyword_hit)
        self.assertFalse(keyword_hit["empty"])
        self.assertTrue(keyword_hit["retrieval"]["degraded"])

        backend.fail_encode = False
        recovered = manager.retry()
        self.assertEqual(recovered.state, "ready")
        self.assertTrue(recovered.model_ready)
        self.assertEqual(bundle.status.warmup.value, "ready")
        health = self._health(stack)
        self.assertEqual(health["warmup"], "ready")
        self.assertTrue(health["model_ready"])
        self.assertEqual(health["engine_state"], "running")

        is_error, semantic_hit = rpc.call(
            "query_memory",
            {"scene_id": stack["scene_id"], "query": "feline", "top_k": 5},
        )
        self.assertFalse(is_error, semantic_hit)
        self.assertFalse(semantic_hit["empty"])
        retrieval = semantic_hit["retrieval"]
        self.assertFalse(retrieval["degraded"])
        self.assertEqual(retrieval["modes_used"], ["keyword", "semantic"])
        matched = {item["node_id"]: item for item in semantic_hit["matches"]}
        self.assertIn(node_id, matched)
        self.assertIn("semantic", matched[node_id]["hit_channels"])

    def test_warmup_timeout_from_m2_key_marks_failed_and_recovers(self):
        backend = SemanticFakeBackend(block_load=True)
        stack = self._stack(
            backend,
            overrides={"engine.model.warmup_timeout_ms": 1000},
        )
        bundle = stack["bundle"]
        manager = stack["manager"]
        self.assertEqual(manager.warmup_timeout_ms, 1000)
        bundle.start()
        self.assertTrue(backend.load_started.wait(timeout=3))
        self.assertTrue(wait_until(lambda: manager.status().state == "failed", timeout=5.0))
        timed_out = manager.status()
        self.assertEqual(timed_out.state, "failed")
        self.assertEqual(timed_out.warmup, "failed")
        self.assertEqual(timed_out.reason_code, "warmup_timeout")
        self.assertFalse(timed_out.model_ready)
        self.assertEqual(bundle.status.warmup.value, "failed")
        self.assertFalse(bundle.status.model_ready)
        health = self._health(stack)
        self.assertEqual(health["warmup"], "failed")
        self.assertFalse(health["model_ready"])
        self.assertEqual(health["engine_state"], "running")

        rpc = _Rpc(bundle.dispatcher, "t1768-timeout", test_caller(stack["workspace"], session="t1768-timeout"))
        is_error, saved = rpc.call(
            "save_memory",
            {
                "scene_id": stack["scene_id"],
                "title": "超时后写入记录",
                "content": self.BODY,
                "source_ref": "ref:t1768-timeout",
            },
        )
        self.assertFalse(is_error, saved)
        is_error, degraded_hit = rpc.call(
            "query_memory",
            {"scene_id": stack["scene_id"], "query": "猫科动物"},
        )
        self.assertFalse(is_error, degraded_hit)
        self.assertTrue(degraded_hit["retrieval"]["degraded"])
        self.assertEqual(degraded_hit["retrieval"]["degraded_reason_code"], "embedding_timeout")
        self.assertFalse(degraded_hit["empty"])

        backend.release_load.set()
        self.assertTrue(wait_until(lambda: not manager._run_lock.locked(), timeout=3.0))
        still_failed = manager.status()
        self.assertEqual(still_failed.state, "failed")
        self.assertEqual(still_failed.reason_code, "warmup_timeout")
        self.assertFalse(still_failed.model_ready)

        recovered = manager.retry()
        self.assertEqual(recovered.state, "ready")
        self.assertTrue(recovered.model_ready)
        self.assertEqual(bundle.status.warmup.value, "ready")
        health = self._health(stack)
        self.assertEqual(health["warmup"], "ready")
        self.assertTrue(health["model_ready"])
        self.assertEqual(health["engine_state"], "running")
        is_error, semantic_hit = rpc.call(
            "query_memory",
            {"scene_id": stack["scene_id"], "query": "feline", "top_k": 5},
        )
        self.assertFalse(is_error, semantic_hit)
        self.assertFalse(semantic_hit["empty"])
        self.assertFalse(semantic_hit["retrieval"]["degraded"])
        self.assertEqual(semantic_hit["retrieval"]["modes_used"], ["keyword", "semantic"])


if __name__ == "__main__":
    unittest.main()
