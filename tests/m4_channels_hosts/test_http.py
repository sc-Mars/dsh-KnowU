import json
import socket
import tempfile
import unittest
from pathlib import Path

from m4_channels_hosts.http import (
    HttpApplication,
    HttpError,
    InternalTokenStore,
    Route,
    build_http_application,
    tool_error_response,
)
from m4_channels_hosts.loopback import LoopbackEndpoint
from m4_channels_hosts.mcp import ToolError
from m4_channels_hosts.runtime import (
    EngineState,
    HttpRequest,
    HttpResponse,
    RuntimeChannelError,
    RuntimeServer,
    RuntimeStatus,
    WarmupState,
    http_json_request,
)
from tests.m4_channels_hosts.support import (
    build_dispatcher,
    free_port,
    test_caller,
    write_parameters,
)

_INTERNAL_ROUTES = (
    ("POST", "/internal/status", {}),
    ("POST", "/internal/retrieval/query", {"scene_id": "main", "query": "正文"}),
    ("POST", "/internal/feedback/record", {"scene_id": "main", "used": ["node:1"]}),
    ("POST", "/internal/log-layer/status", {}),
    (
        "POST",
        "/internal/log-layer/sync",
        {
            "schema_version": 1,
            "host": "dsh",
            "generation": 0,
            "session": "s",
            "cwd": "x",
            "turns": [],
        },
    ),
    (
        "POST",
        "/internal/log-layer/purge-session",
        {"schema_version": 1, "host": "dsh", "session": "s"},
    ),
)


class InternalHttpTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="knowu-http-")
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.dispatcher, self.fake, self.params, self.ledger_path = build_dispatcher(self.root)
        self.token_store = InternalTokenStore(self.root / "internal_token")
        self.status = RuntimeStatus()
        self.app = build_http_application(dispatcher=self.dispatcher, status=self.status, token_store=self.token_store)
        self.app.prepare()
        self.token = self.token_store.ensure_token()
        base = free_port()
        self.server = RuntimeServer(
            endpoint=LoopbackEndpoint("127.0.0.1", base, base + 4),
            port_file=self.root / "engine_port",
            handler=self.app.handle,
            status=self.status,
        )
        self.port = self.server.start()
        self.addCleanup(self.server.stop)
        self.addCleanup(self.token_store.ensure_token)  # ensure temp token file is under the temp root

    def _post(self, path, payload, *, token=None, session=None, caller=None, method="POST"):
        headers = {}
        if token is not None:
            headers["x-knowu-internal"] = token
        if session is not None:
            headers["x-knowu-session"] = session
        if caller is not None:
            headers["x-knowu-caller-context"] = caller.encode()
        return http_json_request(
            host="127.0.0.1",
            port=self.port,
            method=method,
            path=path,
            payload=payload if method == "POST" else None,
            headers=headers,
            timeout_ms=4000,
        )

    def test_every_internal_route_rejects_missing_or_invalid_token(self):
        for method, path, payload in _INTERNAL_ROUTES:
            with self.subTest(path=path, case="missing"):
                response = self._post(path, payload)
                self.assertEqual(response.status, 401)
                self.assertFalse(response.payload["ok"])
                self.assertEqual(response.payload["error"]["code"], "internal_auth_missing")
                self.assertNotIn(self.token, response.body.decode("utf-8"))
                self.assertNotIn("Traceback", response.body.decode("utf-8"))
            with self.subTest(path=path, case="invalid"):
                response = self._post(path, payload, token="wrong-" + "x" * 20)
                self.assertEqual(response.status, 401)
                self.assertEqual(response.payload["error"]["code"], "internal_auth_invalid")
                self.assertNotIn(self.token, response.body.decode("utf-8"))
        self.assertEqual(self.token, (self.root / "internal_token").read_text(encoding="utf-8").strip())
        self.assertGreaterEqual(len(self.token), 20)
        self.assertNotEqual(self.token, "1")

    def test_valid_token_reaches_internal_routes(self):
        status = self._post("/internal/status", {}, token=self.token)
        self.assertEqual(status.status, 200)
        self.assertTrue(status.payload["ok"])
        data = status.payload["data"]
        self.assertEqual(data["port"], self.port)
        self.assertEqual(data["protocol_version"], 1)
        self.assertEqual(data["engine_state"], "running")
        self.assertFalse(data["model_ready"])
        self.assertEqual(data["warmup"], "warming")
        self.assertIn("checked_at", data)
        caller = test_caller(session="internal")
        query = self._post(
            "/internal/retrieval/query", {"query": "正文"}, token=self.token, caller=caller
        )
        self.assertEqual(query.status, 200)
        self.assertTrue(query.payload["ok"])
        result = query.payload["data"]
        self.assertFalse(result["empty"])
        self.assertRegex(result["query_id"], r"^qid_[0-9a-f]{32}$")
        self.assertTrue(result["matches"])
        no_hit = self._post(
            "/internal/retrieval/query",
            {"query": "zzz-nomatch"},
            token=self.token,
            caller=caller,
        )
        self.assertEqual(no_hit.status, 200)
        self.assertTrue(no_hit.payload["data"]["empty"])
        self.assertEqual(no_hit.payload["data"]["message"], "未找到匹配记忆")
        self.assertEqual(no_hit.payload["data"]["message_code"], "no_matching_memory")
        # feedback over internal HTTP uses the same pipeline and x-knowu-session binds receipts
        node_id = result["matches"][0]["card_id"]
        fb = self._post(
            "/internal/feedback/record",
            {"query_id": result["query_id"], "used": [node_id], "effect": "helped", "evidence": "内部组件采纳"},
            token=self.token,
            caller=caller,
        )
        self.assertEqual(fb.status, 200)
        self.assertTrue(fb.payload["ok"])
        self.assertTrue(fb.payload["data"]["ok"])
        self.assertEqual(len(self.fake.feedback_events), 1)
        # surface errors use standard status codes + error envelope
        bad = self._post("/internal/retrieval/query", {}, token=self.token)
        self.assertEqual(bad.status, 400)
        self.assertEqual(bad.payload["error"]["code"], "invalid_argument")
        not_found = self._post(
            "/internal/feedback/record", {}, token=self.token, caller=caller
        )
        self.assertEqual(not_found.status, 400)
        self.assertEqual(not_found.payload["error"]["code"], "invalid_argument")
        no_ids = self._post(
            "/internal/feedback/record",
            {"query_id": result["query_id"]},
            token=self.token,
            caller=caller,
        )
        self.assertEqual(no_ids.status, 400)
        self.assertEqual(no_ids.payload["error"]["code"], "feedback_ids_required")

    def test_internal_session_header_binds_feedback_attribution(self):
        alpha = test_caller(session="alpha")
        beta = test_caller(session="beta")
        query = self._post(
            "/internal/retrieval/query", {"query": "正文"}, token=self.token, caller=alpha
        )
        query_id = query.payload["data"]["query_id"]
        node_id = query.payload["data"]["matches"][0]["card_id"]
        wrong_session = self._post(
            "/internal/feedback/record",
            {"query_id": query_id, "used": [node_id], "effect": "helped", "evidence": "e"},
            token=self.token,
            caller=beta,
        )
        self.assertEqual(wrong_session.status, 400)
        self.assertEqual(wrong_session.payload["error"]["code"], "feedback_unattributed")
        right = self._post(
            "/internal/feedback/record",
            {"query_id": query_id, "used": [node_id], "effect": "helped", "evidence": "e"},
            token=self.token,
            caller=alpha,
        )
        self.assertEqual(right.status, 200)
        self.assertEqual(len(self.fake.feedback_events), 1)

    def test_non_loopback_peer_is_forbidden_only_after_valid_token(self):
        base_request = {
            "method": "POST",
            "path": "/internal/status",
            "body": b"{}",
            "client_host": "192.168.1.50",
        }
        missing = self.app.handle(HttpRequest(headers={}, **base_request))
        self.assertEqual(missing.status, 401)
        self.assertEqual(json.loads(missing.body)["error"]["code"], "internal_auth_missing")
        invalid = self.app.handle(HttpRequest(headers={"x-knowu-internal": "nope"}, **base_request))
        self.assertEqual(invalid.status, 401)
        self.assertEqual(json.loads(invalid.body)["error"]["code"], "internal_auth_invalid")
        forbidden = self.app.handle(HttpRequest(headers={"x-knowu-internal": self.token}, **base_request))
        self.assertEqual(forbidden.status, 403)
        self.assertEqual(json.loads(forbidden.body)["error"]["code"], "non_loopback_peer")
        allowed = self.app.handle(
            HttpRequest(headers={"x-knowu-internal": self.token}, client_host="127.0.0.1", method="POST", path="/internal/status", body=b"{}")
        )
        self.assertEqual(allowed.status, 200)

    def test_route_table_boundary_and_method_mismatch(self):
        table = self.app.route_table()
        for route in table:
            if route["path"].startswith("/internal/"):
                self.assertEqual(route["auth"], "internal")
            else:
                self.assertIn(route["path"], ("/health", "/mcp"))
        response = self._post("/mcp", {}, method="GET")
        self.assertEqual(response.status, 405)
        self.assertEqual(response.payload["error"]["code"], "method_not_allowed")
        missing = self._post("/internal/does_not_exist", {}, token=self.token)
        self.assertEqual(missing.status, 404)
        self.assertEqual(missing.payload["error"]["code"], "route_not_found")
        public_missing = self._post("/health", {}, method="POST")
        self.assertEqual(public_missing.status, 405)

    def test_log_layer_routes_are_internal_only_and_structured_before_wiring(self):
        table = {route["path"]: route for route in self.app.route_table()}
        expected = {
            "/internal/log-layer/status": "read-only",
            "/internal/log-layer/sync": "controlled-write",
            "/internal/log-layer/purge-session": "controlled-write",
        }
        for path, tier in expected.items():
            with self.subTest(path=path):
                self.assertEqual(table[path]["method"], "POST")
                self.assertEqual(table[path]["auth"], "internal")
                self.assertEqual(table[path]["tier"], tier)
        # The fake facade here has no W1 log-layer methods: with a valid token the
        # routes must still answer with a structured 503, never a stack/500.
        valid_payloads = {
            "/internal/log-layer/status": {},
            "/internal/log-layer/sync": {
                "schema_version": 1,
                "host": "dsh",
                "generation": 0,
                "session": "s",
                "cwd": "x",
                "turns": [{"turn": "1", "pointers": []}],
            },
            "/internal/log-layer/purge-session": {
                "schema_version": 1,
                "host": "dsh",
                "session": "s",
            },
        }
        for path in expected:
            with self.subTest(path=path, case="unwired"):
                response = self._post(path, valid_payloads[path], token=self.token)
                self.assertEqual(response.status, 503)
                body = response.payload
                self.assertFalse(body["ok"])
                self.assertEqual(body["error"]["code"], "log_layer_unavailable")
                text = response.body.decode("utf-8")
                self.assertNotIn("Traceback", text)
                self.assertNotIn(self.token, text)
                self.assertNotIn(str(self.root), text)


class PublicEndpointTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="knowu-http-public-")
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.dispatcher, self.fake, self.params, _ledger = build_dispatcher(self.root)
        self.token_store = InternalTokenStore(self.root / "internal_token")
        self.status = RuntimeStatus()
        self.app = build_http_application(dispatcher=self.dispatcher, status=self.status, token_store=self.token_store)
        self.app.prepare()
        base = free_port()
        self.server = RuntimeServer(
            endpoint=LoopbackEndpoint("127.0.0.1", base, base + 4),
            port_file=self.root / "engine_port",
            handler=self.app.handle,
            status=self.status,
        )
        self.port = self.server.start()
        self.addCleanup(self.server.stop)

    def _request(self, method, path, payload=None, headers=None):
        return http_json_request(
            host="127.0.0.1",
            port=self.port,
            method=method,
            path=path,
            payload=payload,
            headers=headers or {},
            timeout_ms=4000,
        )

    def test_health_is_public_and_truthful(self):
        health = self._request("GET", "/health")
        self.assertEqual(health.status, 200)
        payload = health.payload
        for field in ("status", "model_ready", "warmup", "embedder", "port", "engine_state", "protocol_version"):
            self.assertIn(field, payload)
        self.assertEqual(payload["status"], "ok")  # liveness only
        self.assertEqual(payload["warmup"], "warming")
        self.assertFalse(payload["model_ready"])
        self.assertEqual(payload["engine_state"], "running")
        self.assertEqual(payload["protocol_version"], 1)
        self.assertEqual(payload["port"], self.port)
        self.assertNotIn(self.token_store.ensure_token(), health.body.decode("utf-8"))
        self.status.set_warmup(WarmupState.READY)
        ready = self._request("GET", "/health").payload
        self.assertTrue(ready["model_ready"])
        self.assertEqual(ready["warmup"], "ready")
        self.assertEqual(ready["engine_state"], "running")
        self.status.set_engine_state(EngineState.RESTARTING)
        restarting = self._request("GET", "/health").payload
        self.assertEqual(restarting["engine_state"], "restarting")
        self.assertEqual(restarting["warmup"], "ready")
        self.status.set_warmup(WarmupState.FAILED)
        failed = self._request("GET", "/health").payload
        self.assertFalse(failed["model_ready"])
        self.assertEqual(failed["warmup"], "failed")

    def test_mcp_endpoint_is_public_and_session_header_is_returned(self):
        init = self._request(
            "POST",
            "/mcp",
            {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-06-18"}},
        )
        self.assertEqual(init.status, 200)
        self.assertIn("result", init.payload)
        self.assertIn("instructions", init.payload["result"])
        session_id = init.headers.get("mcp-session-id")
        self.assertTrue(session_id)
        listed = self._request(
            "POST", "/mcp", {"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}}, headers={"x-knowu-mcp-session": session_id}
        )
        self.assertEqual(listed.status, 200)
        names = {tool["name"] for tool in listed.payload["result"]["tools"]}
        self.assertIn("query_memory", names)
        self.assertIn("memory_feedback", names)
        # notification (no id) -> 202 with empty body
        notification = self._request("POST", "/mcp", {"jsonrpc": "2.0", "method": "notifications/initialized"})
        self.assertEqual(notification.status, 202)
        self.assertEqual(notification.body, b"")
        # anonymous tool call is rejected on the MCP transport (discovery stays public)
        anonymous_call = self._request(
            "POST",
            "/mcp",
            {
                "jsonrpc": "2.0",
                "id": 30,
                "method": "tools/call",
                "params": {"name": "query_memory", "arguments": {"query": "zzz-nomatch"}},
            },
            headers={"x-knowu-mcp-session": session_id, "x-knowu-caller-context": test_caller(session="http-test").encode()},
        )
        self.assertEqual(anonymous_call.status, 401)
        self.assertEqual(anonymous_call.payload["error"]["code"], "internal_auth_missing")
        forged_call = self._request(
            "POST",
            "/mcp",
            {
                "jsonrpc": "2.0",
                "id": 31,
                "method": "tools/call",
                "params": {"name": "settings_list", "arguments": {}},
            },
            headers={"x-knowu-internal": "forged-" + "x" * 24, "x-knowu-caller-context": test_caller(session="http-test").encode()},
        )
        self.assertEqual(forged_call.status, 401)
        self.assertEqual(forged_call.payload["error"]["code"], "internal_auth_invalid")
        # valid adapter token without a trusted caller cannot reach settings_*
        token_only = self._request(
            "POST",
            "/mcp",
            {"jsonrpc": "2.0", "id": 32, "method": "tools/call", "params": {"name": "settings_list", "arguments": {}}},
            headers={"x-knowu-internal": self.token_store.ensure_token()},
        )
        self.assertEqual(token_only.status, 200)
        self.assertTrue(token_only.payload["result"]["isError"])
        self.assertIn("E_SCENE_UNRESOLVED", token_only.payload["result"]["content"][0]["text"])
        # valid adapter token + trusted caller reaches settings_*
        settings = self._request(
            "POST",
            "/mcp",
            {"jsonrpc": "2.0", "id": 33, "method": "tools/call", "params": {"name": "settings_list", "arguments": {}}},
            headers={"x-knowu-internal": self.token_store.ensure_token(), "x-knowu-caller-context": test_caller(session="http-test").encode()},
        )
        self.assertEqual(settings.status, 200)
        self.assertFalse(settings.payload["result"]["isError"])
        # tool call through the authenticated MCP endpoint
        called = self._request(
            "POST",
            "/mcp",
            {
                "jsonrpc": "2.0",
                "id": 3,
                "method": "tools/call",
                "params": {"name": "query_memory", "arguments": {"query": "zzz-nomatch"}},
            },
            headers={
                "x-knowu-mcp-session": session_id,
                "x-knowu-internal": self.token_store.ensure_token(),
                "x-knowu-caller-context": test_caller(session="http-test").encode(),
            },
        )
        self.assertEqual(called.status, 200)
        result = called.payload["result"]
        self.assertFalse(result["isError"])
        body = json.loads(result["content"][0]["text"])
        self.assertEqual(body["message_code"], "no_matching_memory")
        self.assertTrue(body["query_id"])
        bad = self._request("POST", "/mcp", {"jsonrpc": "2.0", "id": 4})
        self.assertEqual(bad.status, 200)
        self.assertIn("error", bad.payload)
        invalid_json = http_json_request(
            host="127.0.0.1", port=self.port, method="POST", path="/mcp", timeout_ms=3000
        )
        self.assertEqual(invalid_json.status, 400)
        self.assertEqual(invalid_json.payload["error"]["code"], "bad_request")

    def test_tool_error_mapping_and_rate_limit_headers(self):
        rate_limited = tool_error_response(
            ToolError("feedback_rate_limited", "too many", details={"retry_after_s": 7})
        )
        self.assertEqual(rate_limited.status, 429)
        self.assertEqual(rate_limited.headers.get("Retry-After"), "7")
        body = json.loads(rate_limited.body)
        self.assertFalse(body["ok"])
        self.assertEqual(body["error"]["code"], "feedback_rate_limited")
        self.assertEqual(body["error"]["details"]["retry_after_s"], 7)
        forbidden = tool_error_response(ToolError("confirmation_required", "confirm first"))
        self.assertEqual(forbidden.status, 403)
        unavailable = tool_error_response(ToolError("service_unavailable", "restarting"))
        self.assertEqual(unavailable.status, 503)

    def test_unexpected_exception_is_structured_500_without_stack(self):
        def boom(request):
            raise RuntimeError("secret-path-/home/user/should-not-leak")

        app = HttpApplication(
            [Route(method="POST", path="/internal/boom", auth="internal", tier="read-only", handler=boom)],
            token_store=self.token_store,
        )
        response = app.handle(
            HttpRequest(
                method="POST",
                path="/internal/boom",
                headers={"x-knowu-internal": self.token_store.ensure_token()},
                body=b"{}",
                client_host="127.0.0.1",
            )
        )
        self.assertEqual(response.status, 500)
        body = json.loads(response.body)
        self.assertEqual(body["error"]["code"], "internal_error")
        text = response.body.decode("utf-8")
        self.assertNotIn("secret-path", text)
        self.assertNotIn("Traceback", text)

    def test_oversize_payload_returns_413_standard_envelope(self):
        raw = (
            f"POST /mcp HTTP/1.1\r\nHost: 127.0.0.1:{self.port}\r\nContent-Type: application/json\r\n"
            "Content-Length: 1048577\r\nConnection: close\r\n\r\n"
        ).encode("ascii")
        with socket.create_connection(("127.0.0.1", self.port), timeout=3) as sock:
            sock.sendall(raw)
            chunks = []
            while True:
                chunk = sock.recv(65536)
                if not chunk:
                    break
                chunks.append(chunk)
        response = b"".join(chunks)
        self.assertIn(b" 413 ", response.split(b"\r\n", 1)[0])
        body = json.loads(response.split(b"\r\n\r\n", 1)[1])
        self.assertEqual(body["error"]["code"], "payload_too_large")


class InternalTokenTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="knowu-http-token-")
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)

    def test_first_run_generation_and_persistence(self):
        first = InternalTokenStore(self.root / "internal_token")
        token = first.ensure_token()
        self.assertGreaterEqual(len(token), 20)
        self.assertNotEqual(token, "1")
        stored = (self.root / "internal_token").read_text(encoding="utf-8")
        self.assertEqual(stored, token + "\n")
        self.assertEqual(first.ensure_token(), token)
        reopened = InternalTokenStore(self.root / "internal_token")
        self.assertEqual(reopened.ensure_token(), token)
        other = InternalTokenStore(self.root / "another_token")
        self.assertNotEqual(other.ensure_token(), token)

    def test_legacy_literal_and_empty_files_are_rejected(self):
        legacy = self.root / "legacy_token"
        legacy.write_text("1\n", encoding="utf-8")
        with self.assertRaises(RuntimeChannelError) as ctx:
            InternalTokenStore(legacy).ensure_token()
        self.assertEqual(ctx.exception.code, "internal_token_invalid")
        self.assertNotIn("1\n", ctx.exception.message)  # message never echoes raw token file content
        empty = self.root / "empty_token"
        empty.write_text("\n", encoding="utf-8")
        with self.assertRaises(RuntimeChannelError) as ctx:
            InternalTokenStore(empty).ensure_token()
        self.assertEqual(ctx.exception.code, "internal_token_invalid")


if __name__ == "__main__":
    unittest.main()
