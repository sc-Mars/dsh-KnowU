import io
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from m2_memory_policy.parameters import ParameterStore
from m4_channels_hosts.http import InternalTokenStore, build_http_application
from m4_channels_hosts.loopback import LoopbackEndpoint
from m4_channels_hosts.mcp.proxy import run_stdio_proxy
from m4_channels_hosts.runtime import LoopbackHttpClient, RuntimeServer, RuntimeStatus
from tests.m4_channels_hosts.support import build_dispatcher, free_port, occupy_port, test_caller, write_parameters

ROOT = Path(__file__).resolve().parents[2]


class ProxyCliTests(unittest.TestCase):
    def test_missing_port_file_fails_fast_with_actionable_error(self):
        result = subprocess.run(
            [sys.executable, "-X", "utf8", "-m", "m4_channels_hosts.mcp.proxy"],
            cwd=str(ROOT),
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=60,
        )
        self.assertEqual(result.returncode, 2)
        payload = json.loads(result.stderr)
        self.assertEqual(payload["error"]["code"], "port_file_required")
        self.assertIn("--port-file", payload["error"]["message"])
        self.assertNotIn("Traceback", result.stderr)


class ProxyForwardingTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="knowu-proxy-")
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.dispatcher, self.fake, _params, _ledger = build_dispatcher(self.root / "stack")
        self.status = RuntimeStatus()
        self.app = build_http_application(
            dispatcher=self.dispatcher,
            status=self.status,
            token_store=InternalTokenStore(self.root / "internal_token"),
        )
        self.app.prepare()
        self.base = free_port()
        self.endpoint = LoopbackEndpoint("127.0.0.1", self.base, self.base + 4)
        self.port_file = self.root / "engine_port"
        self.params_path = write_parameters(
            self.root / "proxy_params",
            {
                "engine.cache_ttl_ms": 60000,
                "engine.retry_interval_ms": 20,
                "engine.discovery_timeout_ms": 300,
                "engine.request_timeout_ms": 300,
                "engine.connect_timeout_ms": 100,
                "engine.wake_timeout_ms": 300,
            },
        )
        self.params = ParameterStore(self.params_path)
        self.server = RuntimeServer(
            endpoint=self.endpoint,
            port_file=self.port_file,
            handler=self.app.handle,
            status=self.status,
        )
        self.port = self.server.start()
        self.addCleanup(self.server.stop)

    def _lines(self, messages):
        return io.StringIO("\n".join(json.dumps(message, ensure_ascii=False) for message in messages) + "\n")

    def _run(self, client, messages):
        out = io.StringIO()
        headers = {
            "x-knowu-internal": (self.root / "internal_token").read_text(encoding="utf-8").strip(),
            "x-knowu-caller-context": test_caller(session="proxy-test").encode(),
        }
        code = run_stdio_proxy(client, self._lines(messages), out, adapter_headers=headers)
        self.assertEqual(code, 0)
        return [json.loads(line) for line in out.getvalue().strip().splitlines() if line.strip()]

    def test_forwards_initialize_tools_list_and_tool_call(self):
        client = LoopbackHttpClient(self.port_file, self.params)
        responses = self._run(
            client,
            [
                {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-06-18"}},
                {"jsonrpc": "2.0", "method": "notifications/initialized"},
                {"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}},
                {
                    "jsonrpc": "2.0",
                    "id": 3,
                    "method": "tools/call",
                    "params": {"name": "query_memory", "arguments": {"scene_id": "main", "query": "zzz-nomatch"}},
                },
            ],
        )
        self.assertEqual(len(responses), 3)  # notification produced no line
        self.assertEqual(responses[0]["id"], 1)
        self.assertIn("instructions", responses[0]["result"])
        names = {tool["name"] for tool in responses[1]["result"]["tools"]}
        self.assertIn("query_memory", names)
        self.assertIn("memory_feedback", names)
        tool_result = responses[2]["result"]
        self.assertFalse(tool_result["isError"])
        payload = json.loads(tool_result["content"][0]["text"])
        self.assertTrue(payload["empty"])
        self.assertEqual(payload["message_code"], "no_matching_memory")
        self.assertTrue(payload["query_id"])

    def test_proxy_self_heals_when_engine_port_drifts(self):
        client = LoopbackHttpClient(self.port_file, self.params)
        first = self._run(
            client,
            [
                {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}},
                {
                    "jsonrpc": "2.0",
                    "id": 2,
                    "method": "tools/call",
                    "params": {"name": "query_memory", "arguments": {"scene_id": "main", "query": "正文"}},
                },
            ],
        )
        self.assertFalse(first[1]["result"]["isError"])
        self.port_file.unlink()
        self.server.stop()
        blocker = occupy_port(self.port)
        self.addCleanup(blocker.close)
        replacement = RuntimeServer(
            endpoint=self.endpoint,
            port_file=self.port_file,
            handler=self.app.handle,
            status=self.status,
        )
        new_port = replacement.start()
        self.addCleanup(replacement.stop)
        self.assertNotEqual(new_port, self.port)
        second = self._run(
            client,
            [
                {"jsonrpc": "2.0", "id": 10, "method": "initialize", "params": {}},
                {
                    "jsonrpc": "2.0",
                    "id": 11,
                    "method": "tools/call",
                    "params": {"name": "query_memory", "arguments": {"scene_id": "main", "query": "正文"}},
                },
            ],
        )
        self.assertEqual(second[0]["id"], 10)
        self.assertFalse(second[1]["result"]["isError"])
        self.assertEqual(int(self.port_file.read_text(encoding="ascii").strip()), new_port)

    def test_transport_failures_become_mcp_errors(self):
        dead_root = self.root / "dead"
        dead_root.mkdir()
        client = LoopbackHttpClient(dead_root / "engine_port", self.params)
        responses = self._run(
            client,
            [
                {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}},
                {
                    "jsonrpc": "2.0",
                    "id": 2,
                    "method": "tools/call",
                    "params": {"name": "query_memory", "arguments": {"scene_id": "main", "query": "x"}},
                },
            ],
        )
        self.assertIn("error", responses[0])
        self.assertEqual(responses[0]["error"]["data"]["error"]["code"], "connection_unavailable")
        tool_result = responses[1]["result"]
        self.assertTrue(tool_result["isError"])
        envelope = json.loads(tool_result["content"][0]["text"])
        self.assertEqual(envelope["error"]["code"], "connection_unavailable")
        self.assertNotIn("Traceback", json.dumps(envelope, ensure_ascii=False))
        # no silent empty success and no fixed-port fallback
        self.assertFalse((dead_root / "engine_port").exists())


if __name__ == "__main__":
    unittest.main()
