import tempfile
import unittest
from pathlib import Path

from m5_platform.download import DownloadError, FileLock, probe_engine_health
from m5_platform.runtime import EngineSupervisor
from tests.m5_platform.support import LocalHTTPServer


class FakeHandle:
    def __init__(self, exit_code=None):
        self.exit_code = exit_code
        self.terminated = False

    def poll(self):
        return self.exit_code

    def terminate(self):
        self.terminated = True


class EngineSupervisorTests(unittest.TestCase):
    def setUp(self):
        self.server = LocalHTTPServer().start()
        self.addCleanup(self.server.stop)
        self._tmp = tempfile.TemporaryDirectory(prefix="knowu-engine-")
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.port_file = self.root / "engine_port"
        self.start_lock_path = self.root / "engine_start.lock"
        self.spawns = []

    def _write_port(self):
        self.port_file.write_text(str(self.server.port), encoding="utf-8")

    def _resolve(self, port_file):
        path = Path(port_file)
        if not path.is_file():
            raise FileNotFoundError("engine_port missing")
        return f"http://127.0.0.1:{int(path.read_text(encoding='utf-8').strip())}"

    def _supervisor(self, launch=None, **overrides):
        if launch is None:
            def launch():
                self.spawns.append("spawn")
                return FakeHandle()
        values = dict(
            port_file=self.port_file,
            resolve_base_url=self._resolve,
            launch=launch,
            start_lock_path=self.start_lock_path,
            wake_timeout_ms=60,
            discovery_timeout_ms=100,
            retry_interval_ms=5,
            probe_timeout_ms=1000,
            sleep_fn=lambda seconds: None,
        )
        values.update(overrides)
        return EngineSupervisor(**values)

    def test_reuses_existing_healthy_engine_without_spawning_or_rewriting_port_file(self):
        self._write_port()
        before = self.port_file.read_bytes()
        self.server.set_health(engine_state="running", warmup="ready", model_ready=True)
        result = self._supervisor().ensure_engine()
        self.assertTrue(result.available)
        self.assertTrue(result.ready)
        self.assertFalse(result.degraded)
        self.assertTrue(result.reused)
        self.assertFalse(result.spawned)
        self.assertEqual(result.reason_code, "ok")
        self.assertEqual(result.engine_state, "running")
        self.assertEqual(result.warmup, "ready")
        self.assertTrue(result.model_ready)
        self.assertEqual(self.spawns, [])
        self.assertEqual(self.port_file.read_bytes(), before)
        self.assertEqual(self.server.state.request_count(), 1)
        payload = result.to_dict()
        self.assertTrue(payload["reused"])
        self.assertEqual(payload["reason_code"], "ok")

    def test_reused_starting_engine_waits_for_running_and_never_spawns(self):
        self._write_port()
        self.server.set_health(engine_state="starting", warmup="warming", model_ready=False)
        calls = {"count": 0}

        def probe(base_url, timeout_ms):
            calls["count"] += 1
            if calls["count"] >= 3:
                self.server.state.health["engine_state"] = "running"
                self.server.state.health["warmup"] = "ready"
                self.server.state.health["model_ready"] = True
            return probe_engine_health(base_url, timeout_ms)

        result = self._supervisor(probe_health=probe).ensure_engine()
        self.assertTrue(result.available)
        self.assertTrue(result.ready)
        self.assertTrue(result.reused)
        self.assertFalse(result.spawned)
        self.assertEqual(result.reason_code, "ok")
        self.assertGreaterEqual(calls["count"], 3)
        self.assertEqual(self.spawns, [])

    def test_reused_starting_engine_timeout_reports_degraded_not_ok(self):
        self._write_port()
        self.server.set_health(engine_state="starting", warmup="warming", model_ready=False)
        result = self._supervisor(wake_timeout_ms=30).ensure_engine()
        self.assertTrue(result.available)
        self.assertFalse(result.ready)
        self.assertTrue(result.degraded)
        self.assertTrue(result.reused)
        self.assertFalse(result.spawned)
        self.assertEqual(result.reason_code, "engine_reuse_wait_timeout")
        self.assertEqual(result.engine_state, "starting")
        self.assertEqual(result.warmup, "warming")
        self.assertFalse(result.model_ready)
        self.assertEqual(self.spawns, [])

    def test_stopped_engine_is_not_replaced_and_reports_unavailable(self):
        self._write_port()
        self.server.set_health(engine_state="stopped", warmup="failed", model_ready=False)
        result = self._supervisor(discovery_timeout_ms=30).ensure_engine()
        self.assertFalse(result.available)
        self.assertFalse(result.ready)
        self.assertTrue(result.degraded)
        self.assertFalse(result.reused)
        self.assertFalse(result.spawned)
        self.assertEqual(result.reason_code, "engine_reuse_wait_timeout")
        self.assertEqual(result.engine_state, "stopped")
        self.assertEqual(self.spawns, [])

    def test_stopped_engine_that_recovers_is_reused(self):
        self._write_port()
        self.server.set_health(engine_state="unavailable", warmup="failed", model_ready=False)
        calls = {"count": 0}

        def probe(base_url, timeout_ms):
            calls["count"] += 1
            if calls["count"] >= 2:
                self.server.state.health["engine_state"] = "running"
                self.server.state.health["warmup"] = "ready"
                self.server.state.health["model_ready"] = True
            return probe_engine_health(base_url, timeout_ms)

        result = self._supervisor(probe_health=probe).ensure_engine()
        self.assertTrue(result.available)
        self.assertTrue(result.ready)
        self.assertTrue(result.reused)
        self.assertFalse(result.spawned)
        self.assertEqual(self.spawns, [])

    def test_no_compatible_engine_spawns_once_and_waits_for_health(self):
        self.server.state.health = None

        def launch():
            self.spawns.append("spawn")
            self._write_port()
            self.server.set_health(engine_state="running", warmup="ready", model_ready=True)
            return FakeHandle()

        result = self._supervisor(launch=launch).ensure_engine()
        self.assertTrue(result.available)
        self.assertTrue(result.ready)
        self.assertFalse(result.degraded)
        self.assertFalse(result.reused)
        self.assertTrue(result.spawned)
        self.assertEqual(result.reason_code, "ok")
        self.assertEqual(result.engine_state, "running")
        self.assertEqual(len(self.spawns), 1)
        self.assertTrue(self.port_file.is_file())

    def test_protocol_mismatch_or_inconsistent_health_enters_spawn_path(self):
        self._write_port()
        self.server.set_health(engine_state="running", warmup="ready", model_ready=True, protocol_version=2)
        attempts = {"count": 0}

        def failing_launch():
            attempts["count"] += 1
            raise RuntimeError("spawn failed")

        result = self._supervisor(launch=failing_launch).ensure_engine()
        self.assertFalse(result.available)
        self.assertEqual(result.reason_code, "engine_start_failed")
        self.assertEqual(attempts["count"], 1)

        self.server.set_health(engine_state="running", warmup="warming", model_ready=True)
        result = self._supervisor(launch=failing_launch).ensure_engine()
        self.assertFalse(result.available)
        self.assertEqual(result.reason_code, "engine_start_failed")
        self.assertEqual(attempts["count"], 2)

    def test_spawn_exit_before_health_reports_engine_start_failed(self):
        handle = FakeHandle(exit_code=3)

        def launch():
            self.spawns.append("spawn")
            return handle

        result = self._supervisor(launch=launch).ensure_engine()
        self.assertFalse(result.available)
        self.assertFalse(result.ready)
        self.assertTrue(result.degraded)
        self.assertTrue(result.spawned)
        self.assertEqual(result.reason_code, "engine_start_failed")
        self.assertIn("exit_code=3", result.message)
        self.assertEqual(len(self.spawns), 1)

    def test_spawn_timeout_terminates_only_its_own_child(self):
        handle = FakeHandle()

        def launch():
            self.spawns.append("spawn")
            return handle

        result = self._supervisor(launch=launch, wake_timeout_ms=30).ensure_engine()
        self.assertFalse(result.available)
        self.assertEqual(result.reason_code, "engine_start_timeout")
        self.assertTrue(handle.terminated)
        self.assertEqual(len(self.spawns), 1)

    def test_busy_start_lock_waits_bounded_and_never_spawns_a_second_engine(self):
        lock = FileLock(self.start_lock_path, 1000, 5)
        lock.acquire()
        try:
            result = self._supervisor(discovery_timeout_ms=30).ensure_engine()
        finally:
            lock.release()
        self.assertFalse(result.available)
        self.assertEqual(result.reason_code, "engine_reuse_wait_timeout")
        self.assertEqual(self.spawns, [])
        self.assertFalse(self.port_file.exists())

    def test_busy_start_lock_reuses_engine_started_by_another_window(self):
        lock = FileLock(self.start_lock_path, 1000, 5)
        lock.acquire()
        written = {"done": False}

        def sleep_hook(seconds):
            if not written["done"]:
                written["done"] = True
                self._write_port()
                self.server.set_health(engine_state="running", warmup="ready", model_ready=True)

        try:
            result = self._supervisor(sleep_fn=sleep_hook, discovery_timeout_ms=80).ensure_engine()
        finally:
            lock.release()
        self.assertTrue(result.available)
        self.assertTrue(result.ready)
        self.assertTrue(result.reused)
        self.assertFalse(result.spawned)
        self.assertEqual(result.reason_code, "ok")
        self.assertEqual(self.spawns, [])

    def test_invalid_timeout_parameters_are_rejected(self):
        with self.assertRaises(DownloadError) as ctx:
            self._supervisor(wake_timeout_ms=0)
        self.assertEqual(ctx.exception.code, "ENGINE_SUPERVISOR_INVALID")
        with self.assertRaises(DownloadError):
            self._supervisor(retry_interval_ms=-1)


if __name__ == "__main__":
    unittest.main()
