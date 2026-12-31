"""User-facing model download controls, first-run notice and auto-download."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from m5_platform.download import NoticeResult, NoticeStore
from m5_platform.model import ModelControls, ModelManager, ModelSettings
from tests.m5_platform.support import (
    LocalHTTPServer,
    make_policy,
    model_manifest_document,
    write_model_manifest,
)


class _FakeManager:
    def __init__(self, text="首次运行联网说明"):
        self.text = text
        self.show_calls = 0
        self.retry_calls = 0
        self.auto_calls = []
        self._auto = True
        self._status = {
            "state": "absent",
            "warmup": "warming",
            "model_ready": False,
            "auto_download": True,
        }

    def show_network_exception_notice(self):
        self.show_calls += 1
        return NoticeResult(first_time=True, notice_id="network_exception_v1", text=self.text)

    def network_exception_notice(self, *, mark_shown=False):
        return NoticeResult(first_time=False, notice_id="network_exception_v1", text=self.text)

    def download_progress(self):
        return {**self._status, "auto_download": self._auto}

    @property
    def auto_download_enabled(self):
        return self._auto

    def retry(self):
        self.retry_calls += 1
        self._status = {**self._status, "state": "ready", "warmup": "ready", "model_ready": True}

    def set_auto_download(self, enabled):
        self._auto = enabled
        self.auto_calls.append(enabled)


class ModelControlsTests(unittest.TestCase):
    def test_startup_calls_notice_once_and_memory_status_consumes_it_once(self):
        manager = _FakeManager()
        controls = ModelControls(manager)
        self.assertEqual(manager.show_calls, 1)
        first = controls.memory_status_fields()
        self.assertEqual(first["model"]["state"], "absent")
        self.assertEqual(first["network_notice"]["notice_id"], "network_exception_v1")
        self.assertTrue(first["network_notice"]["first_time"])
        self.assertIn("联网", first["network_notice"]["text"])
        second = controls.memory_status_fields()
        self.assertIn("model", second)
        self.assertNotIn("network_notice", second)
        status = controls.status()
        self.assertTrue(status["auto_download"])
        self.assertEqual(status["network_notice"]["text"], manager.text)
        self.assertFalse(status["network_notice"]["first_time"])

    def test_progress_retry_toggle_and_validation(self):
        manager = _FakeManager()
        controls = ModelControls(manager)
        self.assertEqual(controls.progress()["auto_download"], True)
        result = controls.retry()
        self.assertEqual(manager.retry_calls, 1)
        self.assertEqual(result["model"]["state"], "ready")
        self.assertTrue(result["model"]["model_ready"])
        off = controls.set_auto_download(False)
        self.assertFalse(off["auto_download"])
        self.assertEqual(manager.auto_calls, [False])
        on = controls.set_auto_download(True)
        self.assertTrue(on["auto_download"])
        self.assertEqual(manager.auto_calls, [False, True])
        with self.assertRaises(ValueError):
            controls.set_auto_download("off")

    def test_notice_store_persists_shown_across_engine_restarts(self):
        with tempfile.TemporaryDirectory(prefix="knowu-notice-") as temp_name:
            state_dir = Path(temp_name)
            first_store = NoticeStore(state_dir)
            first_result = first_store.show_network_exception_notice()
            self.assertTrue(first_result.first_time)
            state = json.loads((state_dir / "notices.json").read_text(encoding="utf-8"))
            self.assertIn("network_exception_v1", state["shown"])
            second_store = NoticeStore(state_dir)
            second_result = second_store.show_network_exception_notice()
            self.assertFalse(second_result.first_time)
            self.assertEqual(second_result.text, first_result.text)


class _FakeRuntime:
    def __init__(self):
        self.load_calls = []
        self.probe_calls = 0

    def load(self, model_dir, manifest):
        self.load_calls.append(model_dir)
        for spec in manifest.files:
            if not (model_dir / spec.relative_path).is_file():
                raise AssertionError(f"missing model file {spec.relative_path}")

    def probe(self):
        self.probe_calls += 1


class ModelControlsManagerIntegrationTests(unittest.TestCase):
    def setUp(self):
        self.server = LocalHTTPServer().start()
        self.addCleanup(self.server.stop)
        self._tmp = tempfile.TemporaryDirectory(prefix="knowu-model-controls-")
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.files = {
            "config.json": b'{"dim": 1024}',
            "tokenizer.json": b"[]",
            "weights.bin": bytes(range(64)),
        }
        self.manifest = self.root / "model_manifest.json"
        write_model_manifest(self.manifest, model_manifest_document(self.files))
        for relative_path, data in self.files.items():
            self.server.state.add_file(f"/BAAI/bge-m3/resolve/main/{relative_path}", data)

    def _manager(self, state_dir, install_root=None):
        settings = ModelSettings(
            model_id="BAAI/bge-m3",
            revision="main",
            precision="fp32",
            dim=1024,
            manifest_path=self.manifest,
            install_root=install_root if install_root is not None else self.root / "models",
            policy=make_policy([self.server.base_url]),
            state_dir=state_dir,
        )
        return ModelManager(settings, runtime=_FakeRuntime(), notice_store=NoticeStore(state_dir))

    def test_disable_auto_download_blocks_future_requests_but_ready_inference_stays_usable(self):
        state_dir = self.root / "state"
        manager = self._manager(state_dir)
        controls = ModelControls(manager)
        first = controls.memory_status_fields()
        self.assertTrue(first["network_notice"]["first_time"])
        self.assertNotIn("network_notice", controls.memory_status_fields())
        ready = manager.ensure_ready()
        self.assertEqual(ready.state, "ready")
        requests_after_ready = self.server.state.request_count()
        self.assertGreater(requests_after_ready, 0)
        controls.set_auto_download(False)
        preferences = json.loads((state_dir / "preferences.json").read_text(encoding="utf-8"))
        self.assertFalse(preferences["auto_download"])
        # already-ready inference is not affected by disabling auto-download
        again = manager.ensure_ready(manual=False)
        self.assertEqual(again.state, "ready")
        self.assertTrue(again.model_ready)
        self.assertTrue(manager.semantic_availability().usable)
        self.assertEqual(self.server.state.request_count(), requests_after_ready)
        # a fresh engine/manager reads the persisted switch and makes zero automatic requests
        manager2 = self._manager(state_dir, install_root=self.root / "models2")
        controls2 = ModelControls(manager2)
        self.assertIsNone(controls2.memory_status_fields().get("network_notice"))
        self.assertFalse(manager2.auto_download_enabled)
        blocked = manager2.ensure_ready(manual=False)
        self.assertEqual(blocked.state, "absent")
        self.assertEqual(blocked.reason_code, "auto_download_disabled")
        self.assertFalse(blocked.model_ready)
        self.assertEqual(self.server.state.request_count(), requests_after_ready)
        # manual retry still works while auto-download remains disabled
        manual = manager2.retry()
        self.assertEqual(manual.state, "ready")
        self.assertFalse(manager2.auto_download_enabled)
        self.assertGreater(self.server.state.request_count(), requests_after_ready)


if __name__ == "__main__":
    unittest.main()
