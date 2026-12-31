"""Engine startup marks the first-run notice once; memory_status shows it once."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from composition import build_engine_runtime
from m5_platform.download import NoticeStore
from m5_platform.model import ModelManager, ModelSettings, NullModelRuntime
from tests.m4.test_engine_wiring import EngineWiringTestBase, _Rpc
from tests.m4_channels_hosts.support import test_caller
from tests.m5_platform.support import make_policy, model_manifest_document, write_model_manifest


class ModelStatusNoticeTests(EngineWiringTestBase):
    def test_first_run_notice_is_called_at_startup_and_presented_once(self):
        notice_tmp = tempfile.TemporaryDirectory(prefix="knowu-model-notice-")
        self.addCleanup(notice_tmp.cleanup)
        model_root = Path(notice_tmp.name)
        files = {"config.json": b'{"dim": 1024}', "tokenizer.json": b"[]", "weights.bin": b"fixture"}
        manifest_path = model_root / "model_manifest.json"
        write_model_manifest(manifest_path, model_manifest_document(files))
        state_dir = model_root / "state"
        settings = ModelSettings(
            model_id="BAAI/bge-m3",
            revision="main",
            precision="fp32",
            dim=1024,
            manifest_path=manifest_path,
            install_root=model_root / "models",
            policy=make_policy(["http://127.0.0.1:9"]),
            state_dir=state_dir,
        )
        manager = ModelManager(
            settings,
            runtime=NullModelRuntime(),
            notice_store=NoticeStore(state_dir),
            warmup_timeout_ms=5000,
        )
        bundle, _facade = build_engine_runtime(
            self.app,
            model_manager=manager,
            auto_warmup=False,
        )
        # real engine-startup caller persisted the "shown" flag
        notices = json.loads((state_dir / "notices.json").read_text(encoding="utf-8"))
        self.assertIn("network_exception_v1", notices["shown"])
        rpc = _Rpc(
            bundle.dispatcher,
            session_id="model-notice-test",
            caller=test_caller(self.workspace, session="model-notice-test"),
        )
        is_error, first = rpc.call("memory_status", {"scene_id": self.scene_id})
        self.assertFalse(is_error, first)
        self.assertIn("model", first)
        self.assertIn("auto_download", first["model"])
        self.assertTrue(first["model"]["auto_download"])
        self.assertIn("network_notice", first)
        notice = first["network_notice"]
        self.assertEqual(notice["notice_id"], "network_exception_v1")
        self.assertTrue(notice["first_time"])
        self.assertIn("联网", notice["text"])
        is_error, second = rpc.call("memory_status", {"scene_id": self.scene_id})
        self.assertFalse(is_error, second)
        self.assertIn("model", second)
        self.assertNotIn("network_notice", second)


if __name__ == "__main__":
    unittest.main()
