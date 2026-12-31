"""Composition-root smoke test: App.open_write_policy wires the M2 write service over M1."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from composition import create_app
from m1_memory_core.storage import Actor
from m2_memory_policy.write import WritePolicyService


class WritePolicyCompositionTests(unittest.TestCase):
    def test_app_open_write_policy_persists_through_isolated_bank(self):
        with tempfile.TemporaryDirectory(prefix="knowu-write-composition-") as temp_name:
            root = Path(temp_name)
            config_path = root / "app.json"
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
            (root / "parameters.json").write_text(
                json.dumps({"schema_version": 1, "overrides": {"gate.write.title_specific.level": "block"}}),
                encoding="utf-8",
            )
            app = create_app(config_path)
            app.start()
            try:
                service = app.open_write_policy("b1")
                self.assertIsInstance(service, WritePolicyService)
                actor = Actor("user", "user:composition")
                blocked = service.save(
                    {
                        "title": "笔记",
                        "body": "这是一条被外置参数配置拦截的正文。",
                        "source_kind": "user",
                        "source_refs": [{"kind": "event", "event_id": "evt-1"}],
                        "evidence": [{"kind": "event", "event_id": "evt-1"}],
                    },
                    actor=actor,
                )
                self.assertEqual(blocked["decision"], "blocked")
                self.assertEqual(blocked["error"]["details"]["reason_code"], "title_generic")
                allowed = service.save(
                    {
                        "title": "组合根写入节点",
                        "body": "这是一条经组合根接线的独立正文。",
                        "source_kind": "user",
                        "source_refs": [{"kind": "event", "event_id": "evt-1"}],
                        "evidence": [{"kind": "event", "event_id": "evt-1"}],
                    },
                    actor=actor,
                )
                self.assertEqual(allowed["decision"], "allowed")
                self.assertIsNotNone(app.open_bank("b1").nodes.get(allowed["node_id"]))
            finally:
                app.stop()


if __name__ == "__main__":
    unittest.main()
