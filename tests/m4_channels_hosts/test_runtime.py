import json
import socket
import tempfile
import time
import unittest
from pathlib import Path

from m2_memory_policy.parameters import ParameterStore
from m4_channels_hosts.loopback import LoopbackEndpoint
from m4_channels_hosts.runtime import (
    EngineState,
    HttpResponse,
    LoopbackClientError,
    LoopbackHttpClient,
    PortResolver,
    RuntimeChannelError,
    RuntimeServer,
    RuntimeStatus,
    WarmupState,
    http_json_request,
    read_port_file,
    resolve_base_url,
    resolve_engine_port,
    resolve_mcp_url,
    write_port_file_atomic,
)
from tests.m4_channels_hosts.support import free_port, occupy_port, write_parameters


def _echo_handler(request):
    if request.path == "/health":
        return HttpResponse.json(200, {"ok": True, "path": "/health", "server": "test"})
    if request.path == "/slow":
        return HttpResponse.json(503, {"ok": False, "error": {"code": "service_unavailable", "message": "not ready"}})
    return HttpResponse.json(404, {"ok": False, "error": {"code": "route_not_found", "message": "no route"}})


class PortFileTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="knowu-runtime-portfile-")
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)

    def test_atomic_write_roundtrip_and_no_temp_residue(self):
        port_file = self.root / "engine_port"
        for port in (1, 8765, 65535):
            write_port_file_atomic(port_file, port)
            self.assertEqual(port_file.read_text(encoding="ascii"), f"{port}\n")
            self.assertEqual(read_port_file(port_file), port)
        self.assertEqual(sorted(p.name for p in self.root.iterdir()), ["engine_port"])

    def test_missing_and_invalid_are_structured(self):
        port_file = self.root / "missing_port"
        with self.assertRaises(RuntimeChannelError) as ctx:
            read_port_file(port_file)
        self.assertEqual(ctx.exception.code, "port_file_missing")
        for text in ("", "abc", "0", "65536", " 8765", "8765\n\n"):
            port_file.write_text(text, encoding="ascii")
            with self.subTest(text=text):
                with self.assertRaises(RuntimeChannelError) as ctx:
                    read_port_file(port_file)
                self.assertEqual(ctx.exception.code, "port_file_invalid")

    def test_resolver_cache_ttl_and_immediate_invalidation(self):
        port_file = self.root / "engine_port"
        write_port_file_atomic(port_file, 8801)
        now = [100.0]
        resolver = PortResolver(port_file, 1000, clock=lambda: now[0])
        self.assertEqual(resolver.resolve_port(), 8801)
        write_port_file_atomic(port_file, 8802)
        now[0] += 0.5
        self.assertEqual(resolver.resolve_port(), 8801)  # within TTL cache
        resolver.invalidate()
        self.assertEqual(resolver.resolve_port(), 8802)  # invalidation ignores TTL
        now[0] += 1.5
        write_port_file_atomic(port_file, 8803)
        self.assertEqual(resolver.resolve_port(), 8803)  # expired cache re-reads
        self.assertEqual(resolve_base_url(port_file), "http://127.0.0.1:8803")
        self.assertEqual(resolve_mcp_url(port_file), "http://127.0.0.1:8803/mcp")
        self.assertEqual(resolve_engine_port(port_file), 8803)


class RuntimeServerTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="knowu-runtime-server-")
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)

    def test_skips_occupied_port_and_publishes_after_listen(self):
        base = free_port()
        occupied = occupy_port(base)
        self.addCleanup(occupied.close)
        port_file = self.root / "engine_port"
        status = RuntimeStatus()
        server = RuntimeServer(
            endpoint=LoopbackEndpoint("127.0.0.1", base, base + 3),
            port_file=port_file,
            handler=_echo_handler,
            status=status,
        )
        port = server.start()
        self.addCleanup(server.stop)
        self.assertNotEqual(port, base)
        self.assertTrue(base < port <= base + 3)
        self.assertEqual(port_file.read_text(encoding="ascii"), f"{port}\n")
        self.assertEqual(status.port, port)
        response = http_json_request(host="127.0.0.1", port=port, method="GET", path="/health", timeout_ms=3000)
        self.assertEqual(response.status, 200)
        self.assertEqual(response.payload, {"ok": True, "path": "/health", "server": "test"})
        # Engine liveness is independent from model warmup: listening -> running;
        # model readiness is reported truthfully by warmup/model_ready only.
        self.assertFalse(status.health_payload()["model_ready"])
        self.assertEqual(status.health_payload()["engine_state"], "running")
        status.set_warmup(WarmupState.READY)
        self.assertEqual(status.health_payload()["engine_state"], "running")
        self.assertTrue(status.health_payload()["model_ready"])
        status.set_warmup(WarmupState.FAILED)
        self.assertFalse(status.health_payload()["model_ready"])
        self.assertEqual(status.health_payload()["warmup"], "failed")
        self.assertEqual(status.health_payload()["engine_state"], "running")
        status.set_engine_state(EngineState.RESTARTING)
        self.assertEqual(status.health_payload()["engine_state"], "restarting")
        server.stop()
        self.assertFalse(port_file.exists())  # owned port file cleaned up
        self.assertEqual(status.health_payload()["engine_state"], "stopped")

    def test_port_range_exhausted_never_writes_port_file(self):
        base = free_port()
        held = [occupy_port(base), occupy_port(base + 1)]
        for sock in held:
            self.addCleanup(sock.close)
        port_file = self.root / "engine_port"
        server = RuntimeServer(
            endpoint=LoopbackEndpoint("127.0.0.1", base, base + 1),
            port_file=port_file,
            handler=_echo_handler,
            status=RuntimeStatus(),
        )
        with self.assertRaises(RuntimeChannelError) as ctx:
            server.start()
        self.assertEqual(ctx.exception.code, "port_range_exhausted")
        self.assertFalse(port_file.exists())

    def test_listener_binds_loopback_only_and_rejects_wildcard_endpoint(self):
        base = free_port()
        port_file = self.root / "engine_port"
        server = RuntimeServer(
            endpoint=LoopbackEndpoint("127.0.0.1", base, base + 5),
            port_file=port_file,
            handler=_echo_handler,
            status=RuntimeStatus(),
        )
        port = server.start()
        self.addCleanup(server.stop)
        address = server.server_address
        self.assertIsNotNone(address)
        self.assertEqual(address[0], "127.0.0.1")
        self.assertEqual(address[1], port)
        # non-loopback host literals are rejected by LoopbackEndpoint before any bind
        with self.assertRaises(Exception):
            LoopbackEndpoint("0.0.0.0", base, base + 1)


class LoopbackClientDriftTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="knowu-runtime-drift-")
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.params_path = write_parameters(
            self.root,
            {
                "engine.cache_ttl_ms": 60000,
                "engine.retry_interval_ms": 20,
                "engine.discovery_timeout_ms": 3000,
                "engine.wake_timeout_ms": 300,
                "engine.request_timeout_ms": 300,
                "engine.connect_timeout_ms": 200,
            },
        )
        self.params = ParameterStore(self.params_path)

    def test_drift_self_heal_after_restart_on_new_port(self):
        base = free_port()
        port_file = self.root / "engine_port"
        endpoint = LoopbackEndpoint("127.0.0.1", base, base + 3)
        first = RuntimeServer(endpoint=endpoint, port_file=port_file, handler=_echo_handler, status=RuntimeStatus())
        port1 = first.start()
        client = LoopbackHttpClient(port_file, self.params)
        response = client.request_json("GET", "/health")
        self.assertEqual(response.status, 200)
        self.assertEqual(response.payload["server"], "test")
        first.stop()
        blocker = occupy_port(port1)
        self.addCleanup(blocker.close)
        second = RuntimeServer(endpoint=endpoint, port_file=port_file, handler=_echo_handler, status=RuntimeStatus())
        port2 = second.start()
        self.addCleanup(second.stop)
        self.assertNotEqual(port1, port2)
        # same client + same config (cache still holds port1): failure must invalidate cache immediately
        healed = client.request_json("GET", "/health")
        self.assertEqual(healed.status, 200)
        self.assertEqual(healed.payload["server"], "test")
        self.assertEqual(int(port_file.read_text(encoding="ascii").strip()), port2)

    def test_missing_port_file_fails_bounded_with_clear_code(self):
        port_file = self.root / "engine_port"
        client = LoopbackHttpClient(port_file, self.params)
        started = time.monotonic()
        with self.assertRaises(LoopbackClientError) as ctx:
            client.request_json("GET", "/health")
        self.assertEqual(ctx.exception.code, "connection_unavailable")
        self.assertLess(time.monotonic() - started, 5.0)
        self.assertIn("port_file_missing", json.dumps(ctx.exception.details, ensure_ascii=False))

    def test_service_unavailable_waits_bounded_then_wake_timeout(self):
        base = free_port()
        port_file = self.root / "engine_port"
        server = RuntimeServer(
            endpoint=LoopbackEndpoint("127.0.0.1", base, base + 2),
            port_file=port_file,
            handler=lambda request: HttpResponse.json(
                503, {"ok": False, "error": {"code": "service_unavailable", "message": "not ready"}}
            ),
            status=RuntimeStatus(),
        )
        server.start()
        self.addCleanup(server.stop)
        client = LoopbackHttpClient(port_file, self.params)
        started = time.monotonic()
        with self.assertRaises(LoopbackClientError) as ctx:
            client.request_json("GET", "/health")
        self.assertEqual(ctx.exception.code, "wake_timeout")
        self.assertLess(time.monotonic() - started, 5.0)


if __name__ == "__main__":
    unittest.main()
