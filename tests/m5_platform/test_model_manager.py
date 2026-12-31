import json
import tempfile
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace

from m5_platform.download import DOWNLOAD_USER_AGENT, NoticeStore
from m5_platform.model import (
    ModelLoadError,
    ModelManager,
    ModelSettings,
    STATE_ABSENT,
    STATE_FAILED,
    STATE_READY,
    STATE_WARMING,
)
from tests.m5_platform.support import (
    LocalHTTPServer,
    make_policy,
    model_manifest_document,
    write_model_manifest,
)


class FakeRuntime:
    def __init__(self):
        self.load_calls = []
        self.probe_calls = 0
        self.fail_load = None
        self.fail_probe = None
        self.observed_status = None
        self.manager = None

    def load(self, model_dir, manifest):
        if self.manager is not None:
            self.observed_status = self.manager.status()
        self.load_calls.append(model_dir)
        if self.fail_load is not None:
            raise self.fail_load
        for spec in manifest.files:
            if not (model_dir / spec.relative_path).is_file():
                raise ModelLoadError("embedding_load_failed", f"缺失模型文件：{spec.relative_path}")

    def probe(self):
        self.probe_calls += 1
        if self.fail_probe is not None:
            raise self.fail_probe


class BlockingLoadRuntime(FakeRuntime):
    def __init__(self):
        super().__init__()
        self.load_started = threading.Event()
        self.release_load = threading.Event()

    def load(self, model_dir, manifest):
        self.load_calls.append(model_dir)
        self.load_started.set()
        self.release_load.wait(timeout=5)


class ModelManagerTests(unittest.TestCase):
    def setUp(self):
        self.server = LocalHTTPServer().start()
        self.addCleanup(self.server.stop)
        self._tmp = tempfile.TemporaryDirectory(prefix="knowu-model-")
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.models_root = self.root / "models"
        self.manifest_path = self.root / "model_manifest.json"
        self.files = {
            "config.json": b'{"dim": 1024}',
            "tokenizer.json": b"[]",
            "weights.bin": bytes(range(64)),
        }
        self._write_manifest(self.files)
        self._publish(self.files)

    def _publish(self, files):
        for relative_path, data in files.items():
            self.server.state.add_file(f"/BAAI/bge-m3/resolve/main/{relative_path}", data)

    def _write_manifest(self, files, **overrides):
        document = model_manifest_document(files, **overrides)
        write_model_manifest(self.manifest_path, document)

    def _settings(self, **overrides):
        values = dict(
            model_id="BAAI/bge-m3",
            revision="main",
            precision="fp32",
            dim=1024,
            manifest_path=self.manifest_path,
            install_root=self.models_root,
            policy=make_policy([self.server.base_url]),
            state_dir=None,
        )
        values.update(overrides)
        return ModelSettings(**values)

    def _manager(self, runtime=None, **kwargs):
        settings = kwargs.pop("settings", None) or self._settings()
        return ModelManager(settings, runtime=runtime, **kwargs)

    def test_state_sequence_is_honest_and_ready_requires_verified_files_and_probe(self):
        runtime = FakeRuntime()
        manager = ModelManager(self._settings(), runtime=runtime)
        runtime.manager = manager
        initial = manager.status()
        self.assertEqual(initial.state, STATE_ABSENT)
        self.assertEqual(initial.warmup, "warming")
        self.assertFalse(initial.model_ready)
        self.assertEqual(initial.total_files, 3)
        self.assertEqual(initial.verified_files, 0)
        self.assertEqual(manager.semantic_availability().reason_code, "embedding_not_ready")
        self.assertFalse(manager.semantic_availability().usable)

        final = manager.ensure_ready()
        self.assertEqual(final.state, STATE_READY)
        self.assertEqual(final.warmup, "ready")
        self.assertTrue(final.model_ready)
        self.assertEqual(final.verified_files, 3)
        self.assertEqual(final.bytes_verified, sum(len(data) for data in self.files.values()))
        self.assertEqual(final.downloaded_bytes, sum(len(data) for data in self.files.values()))
        self.assertIsNone(final.reason_code)
        self.assertIsNotNone(runtime.observed_status)
        self.assertEqual(runtime.observed_status.state, STATE_WARMING)
        self.assertEqual(runtime.observed_status.warmup, "warming")
        self.assertFalse(runtime.observed_status.model_ready)
        self.assertEqual(runtime.observed_status.verified_files, 3)
        self.assertEqual(runtime.probe_calls, 1)
        self.assertEqual(manager.health_fields()["warmup"], "ready")
        self.assertTrue(manager.health_fields()["model_ready"])
        self.assertEqual(manager.health_fields()["verified_files"], 3)
        self.assertEqual(manager.semantic_availability().usable, True)
        self.assertIsNone(manager.semantic_availability().reason_code)
        self.assertEqual(self.server.state.request_count(), 3)
        for request in self.server.state.requests:
            self.assertEqual(request["method"], "GET")
            self.assertEqual(request["query"], "")
            self.assertTrue(request["path"].startswith("/BAAI/bge-m3/resolve/main/"))
            self.assertNotIn("onnx", request["path"])
            self.assertEqual(set(request["headers"]), {"host", "accept-encoding", "user-agent"})
            self.assertEqual(request["headers"]["user-agent"], DOWNLOAD_USER_AGENT)

    def test_download_uses_source_specific_template_and_revision_from_manifest(self):
        document = model_manifest_document(self.files)
        document["source_url_templates"] = {"127.0.0.1": "/models/{model_id}/resolve/{revision}/{path}"}
        document["source_revisions"] = {"127.0.0.1": "master"}
        write_model_manifest(self.manifest_path, document)
        for relative_path, data in self.files.items():
            self.server.state.add_file(f"/models/BAAI/bge-m3/resolve/master/{relative_path}", data)
        runtime = FakeRuntime()
        manager = ModelManager(self._settings(), runtime=runtime)
        final = manager.ensure_ready()
        self.assertEqual(final.state, STATE_READY)
        self.assertEqual(final.verified_files, 3)
        self.assertEqual(self.server.state.request_count(), 3)
        for request in self.server.state.requests:
            self.assertTrue(request["path"].startswith("/models/BAAI/bge-m3/resolve/master/"))
            self.assertEqual(request["headers"].get("user-agent"), DOWNLOAD_USER_AGENT)

    def test_probe_failure_never_reports_ready_and_manual_retry_recovers(self):
        runtime = FakeRuntime()
        runtime.fail_probe = ModelLoadError("embedding_inference_error", "probe failed", retryable=True)
        manager = ModelManager(self._settings(), runtime=runtime)
        failed = manager.ensure_ready()
        self.assertEqual(failed.state, STATE_FAILED)
        self.assertEqual(failed.warmup, "failed")
        self.assertFalse(failed.model_ready)
        self.assertEqual(failed.reason_code, "embedding_inference_error")
        self.assertTrue(failed.retryable)
        self.assertFalse(manager.health_fields()["model_ready"])
        self.assertEqual(management_reason(manager), "embedding_inference_error")
        self.assertEqual(self.server.state.request_count(), 3)

        runtime.fail_probe = None
        recovered = manager.retry()
        self.assertEqual(recovered.state, STATE_READY)
        self.assertEqual(recovered.warmup, "ready")
        self.assertTrue(recovered.model_ready)
        self.assertEqual(manager.semantic_availability().usable, True)
        self.assertEqual(self.server.state.request_count(), 3)
        self.assertEqual(len(runtime.load_calls), 2)
        self.assertEqual(runtime.probe_calls, 2)

    def test_load_failure_and_null_runtime_stay_failed(self):
        runtime = FakeRuntime()
        runtime.fail_load = ModelLoadError("embedding_load_failed", "load failed")
        manager = ModelManager(self._settings(), runtime=runtime)
        failed = manager.ensure_ready()
        self.assertEqual(failed.state, STATE_FAILED)
        self.assertFalse(failed.model_ready)
        self.assertEqual(failed.reason_code, "embedding_load_failed")
        self.assertEqual(manager.semantic_availability().reason_code, "embedding_load_failed")

        null_manager = ModelManager(
            self._settings(install_root=self.root / "models-null"),
        )
        null_failed = null_manager.ensure_ready()
        self.assertEqual(null_failed.state, STATE_FAILED)
        self.assertEqual(null_failed.reason_code, "embedding_load_failed")
        self.assertFalse(null_failed.model_ready)
        self.assertEqual(null_manager.semantic_availability().reason_code, "embedding_load_failed")
        self.assertEqual(null_manager.health_fields()["warmup"], "failed")

    def test_download_failure_sets_failed_without_raising_and_without_loading(self):
        files = dict(self.files)
        files["missing.bin"] = b"never-served"
        self._write_manifest(files)
        runtime = FakeRuntime()
        manager = ModelManager(self._settings(), runtime=runtime)
        failed = manager.ensure_ready()
        self.assertEqual(failed.state, STATE_FAILED)
        self.assertEqual(failed.warmup, "failed")
        self.assertFalse(failed.model_ready)
        self.assertEqual(failed.reason_code, "embedding_download_failed")
        self.assertTrue(failed.retryable)
        self.assertEqual(runtime.load_calls, [])
        self.assertEqual(manager.semantic_availability().reason_code, "embedding_download_failed")
        self.assertFalse(manager.semantic_availability().usable)
        self.assertFalse((manager.model_dir / "missing.bin").exists())
        stored = json.loads((manager.state_dir / "model-status.json").read_text(encoding="utf-8"))
        self.assertEqual(stored["state"], "failed")
        self.assertEqual(stored["warmup"], "failed")
        self.assertFalse(stored["model_ready"])
        self.assertEqual(stored["reason_code"], "embedding_download_failed")

    def test_disk_precheck_short_circuits_before_any_network_request(self):
        runtime = FakeRuntime()
        manager = ModelManager(
            self._settings(),
            runtime=runtime,
            usage_fn=lambda anchor: SimpleNamespace(free=10),
        )
        failed = manager.ensure_ready()
        self.assertEqual(failed.state, STATE_FAILED)
        self.assertEqual(failed.reason_code, "disk_space_insufficient")
        self.assertFalse(failed.model_ready)
        self.assertEqual(manager.semantic_availability().reason_code, "embedding_download_failed")
        self.assertEqual(self.server.state.request_count(), 0)
        self.assertEqual(runtime.load_calls, [])
        self.assertEqual(runtime.probe_calls, 0)

    def test_extra_files_are_quarantined_and_never_requested(self):
        extra_onnx = self.models_root / "BAAI__bge-m3" / "onnx" / "model.onnx"
        extra_readme = self.models_root / "BAAI__bge-m3" / "README.md"
        extra_onnx.parent.mkdir(parents=True, exist_ok=True)
        extra_onnx.write_bytes(b"onnx-extra")
        extra_readme.write_bytes(b"readme-extra")
        runtime = FakeRuntime()
        manager = ModelManager(self._settings(), runtime=runtime)
        ready = manager.ensure_ready()
        self.assertEqual(ready.state, STATE_READY)
        self.assertFalse(extra_onnx.exists())
        self.assertFalse(extra_readme.exists())
        quarantined_names = {path.name for path in (self.models_root / ".knowu-quarantine").rglob("*")}
        self.assertIn("model.onnx", quarantined_names)
        self.assertIn("README.md", quarantined_names)
        requested_paths = [request["path"] for request in self.server.state.requests]
        self.assertFalse(any("onnx" in path for path in requested_paths))
        self.assertFalse(any("README" in path for path in requested_paths))
        self.assertEqual(len(requested_paths), 3)

    def test_auto_download_control_persists_and_manual_trigger_still_works(self):
        runtime = FakeRuntime()
        manager = ModelManager(self._settings(), runtime=runtime)
        manager.set_auto_download(False)
        self.assertFalse(manager.auto_download_enabled)
        preferences = json.loads((manager.state_dir / "preferences.json").read_text(encoding="utf-8"))
        self.assertFalse(preferences["auto_download"])

        runtime2 = FakeRuntime()
        manager2 = ModelManager(self._settings(), runtime=runtime2)
        self.assertFalse(manager2.auto_download_enabled)
        auto_status = manager2.ensure_ready()
        self.assertEqual(auto_status.state, STATE_ABSENT)
        self.assertEqual(auto_status.warmup, "warming")
        self.assertEqual(auto_status.reason_code, "auto_download_disabled")
        self.assertFalse(auto_status.model_ready)
        self.assertEqual(manager2.semantic_availability().reason_code, "embedding_not_ready")
        self.assertEqual(self.server.state.request_count(), 0)
        self.assertEqual(runtime2.load_calls, [])

        manual = manager2.retry()
        self.assertEqual(manual.state, STATE_READY)
        self.assertTrue(manual.model_ready)
        self.assertEqual(self.server.state.request_count(), 3)
        self.assertFalse(manager2.auto_download_enabled)
        self.assertEqual(json.loads((manager2.state_dir / "preferences.json").read_text(encoding="utf-8"))["auto_download"], False)

        manager2.set_auto_download(True)
        self.assertTrue(manager2.auto_download_enabled)
        self.assertTrue(json.loads((manager2.state_dir / "preferences.json").read_text(encoding="utf-8"))["auto_download"])

    def test_status_file_contains_progress_and_health_fields(self):
        runtime = FakeRuntime()
        manager = ModelManager(self._settings(), runtime=runtime)
        manager.ensure_ready()
        stored = json.loads((manager.state_dir / "model-status.json").read_text(encoding="utf-8"))
        self.assertEqual(stored["schema_version"], 1)
        self.assertEqual(stored["state"], "ready")
        self.assertEqual(stored["warmup"], "ready")
        self.assertTrue(stored["model_ready"])
        self.assertEqual(stored["verified_files"], 3)
        self.assertEqual(stored["total_files"], 3)
        self.assertEqual(stored["bytes_verified"], stored["bytes_total"])
        self.assertTrue(stored["auto_download"])
        self.assertIsNone(stored["reason_code"])
        self.assertEqual(stored["state_file"], "model-status.json")
        progress = manager.download_progress()
        self.assertEqual(progress["verified_files"], 3)
        self.assertTrue(progress["model_ready"])

    def test_concurrent_ensure_ready_downloads_and_loads_once(self):
        self.server.state.delay_s = 0.05
        runtime = FakeRuntime()
        manager = ModelManager(self._settings(), runtime=runtime)
        results = []
        errors = []

        def call():
            try:
                results.append(manager.ensure_ready())
            except Exception as exc:  # pragma: no cover - surfaced by assertion
                errors.append(exc)

        threads = [threading.Thread(target=call) for _ in range(2)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=10)
        self.assertEqual(errors, [])
        self.assertEqual(len(results), 2)
        self.assertTrue(all(result.state == STATE_READY for result in results))
        self.assertEqual(self.server.state.request_count(), 3)
        self.assertEqual(len(runtime.load_calls), 1)
        self.assertEqual(runtime.probe_calls, 1)

    def test_slow_download_exceeding_warmup_timeout_does_not_fail_and_auto_becomes_ready(self):
        self.server.state.delay_s = 0.45
        runtime = FakeRuntime()
        manager = ModelManager(self._settings(), runtime=runtime, warmup_timeout_ms=250)
        result = manager.ensure_ready_async().result(timeout=10)
        # The warmup budget elapsed while the download was still running: the
        # status must stay truthful "warming" (not failed) and the worker must
        # continue in the background without requiring a manual retry.
        self.assertEqual(result.state, STATE_WARMING)
        self.assertEqual(result.warmup, "warming")
        self.assertFalse(result.model_ready)
        self.assertIsNone(result.reason_code)
        deadline = time.monotonic() + 10
        while manager.status().state == STATE_WARMING and time.monotonic() < deadline:
            time.sleep(0.02)
        final = manager.status()
        self.assertEqual(final.state, STATE_READY)
        self.assertEqual(final.warmup, "ready")
        self.assertTrue(final.model_ready)
        self.assertIsNone(final.reason_code)
        self.assertEqual(manager.health_fields()["reason_code"], None)
        self.assertEqual(manager.semantic_availability().usable, True)
        self.assertEqual(len(runtime.load_calls), 1)
        self.assertEqual(runtime.probe_calls, 1)
        self.assertEqual(self.server.state.request_count(), 3)

    def test_slow_download_then_stuck_load_still_times_out_and_retry_recovers(self):
        self.server.state.delay_s = 0.4
        runtime = BlockingLoadRuntime()
        manager = ModelManager(self._settings(), runtime=runtime, warmup_timeout_ms=300)
        first = manager.ensure_ready_async().result(timeout=10)
        self.assertEqual(first.state, STATE_WARMING)
        self.assertIsNone(first.reason_code)
        # Downloads/verification completed, load started: the deferred warmup
        # timeout must still catch a genuinely stuck load.
        self.assertTrue(runtime.load_started.wait(timeout=5))
        deadline = time.monotonic() + 5
        while manager.status().state != STATE_FAILED and time.monotonic() < deadline:
            time.sleep(0.02)
        timed_out = manager.status()
        self.assertEqual(timed_out.state, STATE_FAILED)
        self.assertEqual(timed_out.reason_code, "warmup_timeout")
        self.assertFalse(timed_out.model_ready)
        self.assertTrue(timed_out.retryable)
        runtime.release_load.set()
        deadline = time.monotonic() + 3
        while manager._run_lock.locked() and time.monotonic() < deadline:
            time.sleep(0.01)
        self.assertFalse(manager._run_lock.locked())
        still_failed = manager.status()
        self.assertEqual(still_failed.state, STATE_FAILED)
        self.assertEqual(still_failed.reason_code, "warmup_timeout")
        self.assertFalse(still_failed.model_ready)
        recovered = manager.retry()
        self.assertEqual(recovered.state, STATE_READY)
        self.assertEqual(recovered.warmup, "ready")
        self.assertTrue(recovered.model_ready)
        self.assertEqual(len(runtime.load_calls), 2)
        self.assertEqual(runtime.probe_calls, 1)

    def test_first_run_network_exception_notice_is_once_per_state_dir(self):
        manager = ModelManager(self._settings(), runtime=FakeRuntime())
        self.assertTrue(manager.network_exception_notice().first_time)
        first = manager.show_network_exception_notice()
        self.assertTrue(first.first_time)
        self.assertIn("联网", first.text)
        self.assertIn("不携带任何记忆数据", first.text)
        self.assertIn("关闭自动下载", first.text)
        self.assertFalse(manager.network_exception_notice().first_time)
        another = ModelManager(self._settings(), runtime=FakeRuntime())
        self.assertFalse(another.network_exception_notice().first_time)
        shared = NoticeStore(manager.state_dir)
        self.assertTrue(shared.was_shown())

    def test_invalid_manifest_or_config_mismatch_fails_honestly(self):
        mismatch_runtime = FakeRuntime()
        mismatch = ModelManager(self._settings(dim=2048), runtime=mismatch_runtime)
        status = mismatch.status()
        self.assertEqual(status.state, STATE_FAILED)
        self.assertEqual(status.warmup, "failed")
        self.assertFalse(status.model_ready)
        self.assertEqual(status.reason_code, "model_manifest_invalid")
        result = mismatch.ensure_ready()
        self.assertEqual(result.state, STATE_FAILED)
        self.assertFalse(result.model_ready)
        self.assertEqual(mismatch.semantic_availability().reason_code, "embedding_not_ready")
        self.assertEqual(self.server.state.request_count(), 0)

        missing = ModelManager(
            self._settings(manifest_path=self.root / "no-such-manifest.json"),
            runtime=FakeRuntime(),
        )
        self.assertEqual(missing.status().state, STATE_FAILED)
        self.assertEqual(missing.status().reason_code, "model_manifest_invalid")
        self.assertFalse(missing.ensure_ready().model_ready)


def management_reason(manager):
    return manager.semantic_availability().reason_code


if __name__ == "__main__":
    unittest.main()
