import json
import tempfile
import unittest
from pathlib import Path

from composition import create_app
from composition.runtime import build_runtime
from m4_channels_hosts.runtime import http_json_request
from tests.m4_channels_hosts.support import FakeEngineFacade, free_port, test_caller


class RuntimeWiringTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="knowu-m4-wiring-")
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.base = free_port()
        self.config_path = self.root / "app.json"
        self.config_path.write_text(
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
        (self.root / "parameters.json").write_text(
            json.dumps(
                {
                    "schema_version": 1,
                    "overrides": {
                        "engine.port.start": self.base,
                        "engine.port.end": self.base + 4,
                        "engine.request_timeout_ms": 3000,
                        "selfcheck.step_timeout_ms": 800,
                    },
                }
            ),
            encoding="utf-8",
        )
        self.data_root = (self.root / "data").resolve()

    def test_build_runtime_publishes_port_serves_health_and_mcp_and_stops_cleanly(self):
        app = create_app(self.config_path)
        self.addCleanup(app.stop)
        facade = FakeEngineFacade()
        bundle = build_runtime(app, facade)
        self.assertEqual(bundle.ledger_path, self.data_root / "feedback" / "ledger.jsonl")
        port = bundle.start()
        self.addCleanup(bundle.stop)
        self.assertTrue(self.base <= port <= self.base + 4)
        port_file = self.data_root / "engine_port"
        token_file = self.data_root / "internal_token"
        self.assertEqual(int(port_file.read_text(encoding="ascii").strip()), port)
        self.assertTrue(token_file.is_file())
        token = token_file.read_text(encoding="utf-8").strip()
        self.assertGreaterEqual(len(token), 20)
        health = http_json_request(host="127.0.0.1", port=port, method="GET", path="/health", timeout_ms=3000)
        self.assertEqual(health.status, 200)
        self.assertEqual(health.payload["port"], port)
        self.assertEqual(health.payload["engine_state"], "running")
        self.assertFalse(health.payload["model_ready"])
        status = http_json_request(
            host="127.0.0.1",
            port=port,
            method="POST",
            path="/internal/status",
            payload={},
            headers={"x-knowu-internal": token},
            timeout_ms=3000,
        )
        self.assertEqual(status.status, 200)
        self.assertTrue(status.payload["ok"])
        init = http_json_request(
            host="127.0.0.1",
            port=port,
            method="POST",
            path="/mcp",
            payload={"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-06-18"}},
            timeout_ms=3000,
        )
        self.assertEqual(init.status, 200)
        session = init.headers.get("mcp-session-id")
        call = http_json_request(
            host="127.0.0.1",
            port=port,
            method="POST",
            path="/mcp",
            payload={
                "jsonrpc": "2.0",
                "id": 2,
                "method": "tools/call",
                "params": {"name": "query_memory", "arguments": {"query": "zzz-nomatch"}},
            },
            headers={
                "x-knowu-mcp-session": session,
                "x-knowu-internal": token,
                "x-knowu-caller-context": test_caller(session="runtime-test").encode(),
            },
            timeout_ms=3000,
        )
        result = call.payload["result"]
        self.assertFalse(result["isError"])
        payload = json.loads(result["content"][0]["text"])
        self.assertEqual(payload["message_code"], "no_matching_memory")
        self.assertTrue(payload["query_id"])
        bundle.stop()
        self.assertFalse(port_file.exists())
        self.assertFalse(bundle.server.running)
        self.assertEqual(bundle.status.port, None)


if __name__ == "__main__":
    unittest.main()
