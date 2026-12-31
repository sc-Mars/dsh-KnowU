import hashlib
import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from m5_platform.artifacts import ArtifactSpec, ArtifactVerifier
from m5_platform.download import (
    DOWNLOAD_USER_AGENT,
    MAX_REDIRECT_HOPS,
    DownloadError,
    FileLock,
    NoticeStore,
    download_files,
    fetch_file,
    model_manifest_from_document,
    probe_engine_health,
)
from tests.m5_platform.support import (
    LocalHTTPServer,
    make_policy,
    model_manifest_document,
    sha256_hex,
)


def _lock_name(relative_path: str) -> str:
    return hashlib.sha256(relative_path.encode("utf-8")).hexdigest() + ".knowu.lock"


class DownloadPipelineTests(unittest.TestCase):
    def setUp(self):
        self.server = LocalHTTPServer().start()
        self.addCleanup(self.server.stop)
        self.sources = [self.server.base_url]
        self.policy = make_policy(self.sources)
        self._tmp = tempfile.TemporaryDirectory(prefix="knowu-download-")
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.target_root = self.root / "model"
        self.quarantine_root = self.root / "quarantine"
        self.lock_root = self.root / "locks"

    def _manifest(self, files, **overrides):
        document = model_manifest_document(files, **overrides)
        return model_manifest_from_document(document)

    def _remote_path(self, relative_path):
        return f"/BAAI/bge-m3/resolve/main/{relative_path}"

    def _publish(self, files, server=None):
        target = server or self.server
        for relative_path, data in files.items():
            target.state.add_file(self._remote_path(relative_path), data)

    def test_downloads_all_manifest_files_and_emits_progress(self):
        files = {"config.json": b'{"dim": 1024}', "tokenizer.json": b"[]"}
        self._publish(files)
        manifest = self._manifest(files)
        events = []
        report = download_files(
            manifest,
            self.target_root,
            self.policy,
            quarantine_root=self.quarantine_root,
            lock_root=self.lock_root,
            progress=lambda path, written: events.append((path, written)),
        )
        self.assertEqual(report.verified_files, 2)
        self.assertEqual(report.total_files, 2)
        self.assertEqual(report.skipped_files, 0)
        self.assertEqual(report.downloaded_bytes, sum(len(data) for data in files.values()))
        self.assertEqual(sorted(path for path, _ in events), sorted(files))
        verifier = ArtifactVerifier(self.target_root)
        for relative_path, data in files.items():
            self.assertEqual((self.target_root / relative_path).read_bytes(), data)
            verifier.verify(ArtifactSpec(relative_path, len(data), sha256_hex(data)))
        requests = list(self.server.state.requests)
        self.assertEqual(len(requests), 2)
        for request in requests:
            self.assertEqual(request["method"], "GET")
            self.assertEqual(request["query"], "")
            self.assertEqual(request["path"], self._remote_path(request["path"].split("/resolve/main/")[1]))
            self.assertNotIn("Cookie", request["headers"])
            self.assertNotIn("Authorization", request["headers"])
            self.assertNotIn("Range", request["headers"])
            self.assertEqual(set(request["headers"]), {"host", "accept-encoding", "user-agent"})
            self.assertEqual(request["headers"]["user-agent"], DOWNLOAD_USER_AGENT)

    def test_multisource_fallback_after_bounded_retries(self):
        second = LocalHTTPServer().start()
        self.addCleanup(second.stop)
        files = {"config.json": b"config-bytes"}
        self._publish(files, second)
        manifest = self._manifest(files)
        path = self._remote_path("config.json")
        for _ in range(3):
            self.server.state.add_fault(path, {"status": 500})
        policy = make_policy([self.server.base_url, second.base_url], max_retries=1)
        report = download_files(
            manifest,
            self.target_root,
            policy,
            quarantine_root=self.quarantine_root,
            lock_root=self.lock_root,
        )
        self.assertEqual(report.verified_files, 1)
        self.assertEqual(len(self.server.state.requests_for(path)), 2)
        self.assertEqual(len(second.state.requests_for(path)), 1)
        self.assertEqual((self.target_root / "config.json").read_bytes(), b"config-bytes")
        self.assertEqual(report.outcomes[0].source_url, second.base_url + path)

    def test_resume_uses_range_and_appends_remaining_bytes(self):
        data = bytes(range(100))
        files = {"weights.bin": data}
        self._publish(files)
        manifest = self._manifest(files)
        spec = manifest.files[0]
        part = self.target_root / "weights.bin.part"
        part.parent.mkdir(parents=True, exist_ok=True)
        part.write_bytes(data[:40])
        urls = [self.server.base_url + self._remote_path("weights.bin")]
        outcome = fetch_file(
            urls,
            spec,
            self.target_root,
            self.policy,
            quarantine_root=self.quarantine_root,
            lock_root=self.lock_root,
        )
        self.assertEqual(outcome.resumed_from, 40)
        self.assertEqual(outcome.downloaded_bytes, 60)
        self.assertFalse(outcome.skipped)
        self.assertEqual((self.target_root / "weights.bin").read_bytes(), data)
        self.assertFalse(part.exists())
        requests = self.server.state.requests_for(self._remote_path("weights.bin"))
        self.assertEqual(len(requests), 1)
        self.assertEqual(requests[0]["headers"].get("range"), "bytes=40-")
        self.assertEqual(requests[0]["headers"].get("user-agent"), DOWNLOAD_USER_AGENT)

    def test_resume_disabled_restarts_from_zero(self):
        data = b"0123456789"
        files = {"weights.bin": data}
        self._publish(files)
        manifest = self._manifest(files)
        spec = manifest.files[0]
        part = self.target_root / "weights.bin.part"
        part.parent.mkdir(parents=True, exist_ok=True)
        part.write_bytes(data[:4])
        policy = make_policy(self.sources, resume_enabled=False, max_retries=0)
        outcome = fetch_file(
            [self.server.base_url + self._remote_path("weights.bin")],
            spec,
            self.target_root,
            policy,
            quarantine_root=self.quarantine_root,
            lock_root=self.lock_root,
        )
        self.assertEqual(outcome.resumed_from, 0)
        self.assertEqual(outcome.downloaded_bytes, len(data))
        self.assertEqual((self.target_root / "weights.bin").read_bytes(), data)
        requests = self.server.state.requests_for(self._remote_path("weights.bin"))
        self.assertNotIn("range", requests[0]["headers"])

    def test_hash_mismatch_from_first_source_falls_back_and_bad_file_is_not_kept(self):
        second = LocalHTTPServer().start()
        self.addCleanup(second.stop)
        good = b"good-model-bytes"
        bad = b"eviL-model-bytes"
        self.assertEqual(len(good), len(bad))
        files = {"weights.bin": good}
        self._publish(files, second)
        self._publish({"weights.bin": bad}, self.server)
        manifest = self._manifest(files)
        policy = make_policy([self.server.base_url, second.base_url], max_retries=0)
        report = download_files(
            manifest,
            self.target_root,
            policy,
            quarantine_root=self.quarantine_root,
            lock_root=self.lock_root,
        )
        self.assertEqual(report.verified_files, 1)
        self.assertEqual((self.target_root / "weights.bin").read_bytes(), good)
        quarantined = list(self.quarantine_root.rglob("*"))
        self.assertTrue(any(path.is_file() for path in quarantined))
        self.assertEqual(len(self.server.state.requests_for(self._remote_path("weights.bin"))), 1)
        self.assertEqual(len(second.state.requests_for(self._remote_path("weights.bin"))), 1)

    def test_all_sources_corrupt_fail_without_ready_file(self):
        good = b"good-model-bytes"
        bad = b"eviL-model-bytes"
        files = {"weights.bin": good}
        self._publish({"weights.bin": bad})
        manifest = self._manifest(files)
        policy = make_policy(self.sources, max_retries=0)
        with self.assertRaises(DownloadError) as ctx:
            download_files(
                manifest,
                self.target_root,
                policy,
                quarantine_root=self.quarantine_root,
                lock_root=self.lock_root,
            )
        self.assertEqual(ctx.exception.code, "DOWNLOAD_FAILED")
        self.assertEqual(ctx.exception.details["last_error_code"], "ARTIFACT_SHA256_MISMATCH")
        self.assertFalse((self.target_root / "weights.bin").exists())
        self.assertTrue(any(self.quarantine_root.rglob("*.part")))

    def test_bounded_retry_count_and_backoff(self):
        files = {"config.json": b"cfg"}
        self._publish(files)
        path = self._remote_path("config.json")
        for _ in range(3):
            self.server.state.add_fault(path, {"status": 500})
        manifest = self._manifest(files)
        delays = []
        policy = make_policy(
            self.sources,
            max_retries=2,
            retry_backoff_base_ms=10,
            retry_backoff_max_ms=15,
        )
        with self.assertRaises(DownloadError) as ctx:
            fetch_file(
                [self.server.base_url + path],
                manifest.files[0],
                self.target_root,
                policy,
                quarantine_root=self.quarantine_root,
                lock_root=self.lock_root,
                sleep_fn=delays.append,
            )
        self.assertEqual(ctx.exception.code, "DOWNLOAD_FAILED")
        self.assertEqual(ctx.exception.details["last_error_code"], "DOWNLOAD_HTTP_ERROR")
        self.assertEqual(len(self.server.state.requests_for(path)), 3)
        self.assertEqual(len(delays), 2)
        self.assertTrue(all(delay <= 0.015 for delay in delays))
        self.assertLessEqual(delays[0], delays[1])

    def test_not_found_moves_to_next_source_without_retry(self):
        second = LocalHTTPServer().start()
        self.addCleanup(second.stop)
        files = {"config.json": b"cfg"}
        self._publish(files, second)
        manifest = self._manifest(files)
        policy = make_policy([self.server.base_url, second.base_url], max_retries=2)
        outcome = fetch_file(
            [
                self.server.base_url + self._remote_path("config.json"),
                second.base_url + self._remote_path("config.json"),
            ],
            manifest.files[0],
            self.target_root,
            policy,
            quarantine_root=self.quarantine_root,
            lock_root=self.lock_root,
        )
        self.assertFalse(outcome.skipped)
        self.assertEqual(len(self.server.state.requests_for(self._remote_path("config.json"))), 1)
        self.assertEqual(len(second.state.requests_for(self._remote_path("config.json"))), 1)

    def test_redirect_to_non_whitelisted_host_is_rejected(self):
        files = {"config.json": b"cfg"}
        manifest = self._manifest(files)
        self.server.state.add_fault(
            self._remote_path("config.json"),
            {"redirect": f"http://localhost:{self.server.port}/elsewhere", "status": 302},
        )
        with self.assertRaises(DownloadError) as ctx:
            fetch_file(
                [self.server.base_url + self._remote_path("config.json")],
                manifest.files[0],
                self.target_root,
                self.policy,
                quarantine_root=self.quarantine_root,
                lock_root=self.lock_root,
            )
        self.assertEqual(ctx.exception.code, "DOWNLOAD_FAILED")
        self.assertEqual(ctx.exception.details["last_error_code"], "DOWNLOAD_REDIRECT_REJECTED")
        self.assertFalse((self.target_root / "config.json").exists())
        self.assertEqual(self.server.state.request_count(), 1)

    def test_redirect_within_whitelisted_host_is_followed(self):
        files = {"config.json": b"cfg"}
        manifest = self._manifest(files)
        self.server.state.add_fault(
            self._remote_path("config.json"),
            {"redirect": "/redirected/config.json", "status": 302},
        )
        self.server.state.add_file("/redirected/config.json", b"cfg")
        outcome = fetch_file(
            [self.server.base_url + self._remote_path("config.json")],
            manifest.files[0],
            self.target_root,
            self.policy,
            quarantine_root=self.quarantine_root,
            lock_root=self.lock_root,
        )
        self.assertEqual(outcome.source_url, self.server.base_url + "/redirected/config.json")
        self.assertEqual((self.target_root / "config.json").read_bytes(), b"cfg")
        self.assertEqual(self.server.state.request_count(), 2)

    def test_interrupted_transfer_resumes_on_next_attempt(self):
        data = b"0123456789abcdefghij"
        files = {"weights.bin": data}
        self._publish(files)
        manifest = self._manifest(files)
        self.server.state.add_fault(self._remote_path("weights.bin"), {"truncate": 8})
        policy = make_policy(self.sources, max_retries=1)
        outcome = fetch_file(
            [self.server.base_url + self._remote_path("weights.bin")],
            manifest.files[0],
            self.target_root,
            policy,
            quarantine_root=self.quarantine_root,
            lock_root=self.lock_root,
        )
        self.assertEqual(outcome.resumed_from, 8)
        self.assertEqual(outcome.downloaded_bytes, len(data) - 8)
        self.assertEqual((self.target_root / "weights.bin").read_bytes(), data)
        requests = self.server.state.requests_for(self._remote_path("weights.bin"))
        self.assertEqual(len(requests), 2)
        self.assertEqual(requests[0]["headers"].get("range"), None)
        self.assertEqual(requests[1]["headers"].get("range"), "bytes=8-")

    def test_same_target_lock_prevents_duplicate_downloads(self):
        files = {"weights.bin": b"payload-bytes"}
        self._publish(files)
        self.server.state.delay_s = 0.2
        manifest = self._manifest(files)
        results = []

        def worker():
            results.append(
                fetch_file(
                    [self.server.base_url + self._remote_path("weights.bin")],
                    manifest.files[0],
                    self.target_root,
                    make_policy(self.sources, lock_timeout_ms=5000),
                    quarantine_root=self.quarantine_root,
                    lock_root=self.lock_root,
                )
            )

        threads = [threading.Thread(target=worker) for _ in range(2)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=10)
        self.assertEqual(len(results), 2)
        self.assertEqual(sorted(outcome.skipped for outcome in results), [False, True])
        self.assertEqual(len(self.server.state.requests_for(self._remote_path("weights.bin"))), 1)
        self.assertEqual((self.target_root / "weights.bin").read_bytes(), b"payload-bytes")

    def test_lock_busy_times_out_without_network(self):
        files = {"weights.bin": b"payload-bytes"}
        self._publish(files)
        manifest = self._manifest(files)
        lock_path = self.lock_root / _lock_name("weights.bin")
        holder_error = []
        with FileLock(lock_path, 1000, 5):
            policy = make_policy(self.sources, lock_timeout_ms=20, lock_poll_ms=5)
            with self.assertRaises(DownloadError) as ctx:
                fetch_file(
                    [self.server.base_url + self._remote_path("weights.bin")],
                    manifest.files[0],
                    self.target_root,
                    policy,
                    quarantine_root=self.quarantine_root,
                    lock_root=self.lock_root,
                )
            holder_error.append(ctx.exception.code)
        self.assertEqual(holder_error, ["ARTIFACT_LOCK_BUSY"])
        self.assertEqual(self.server.state.request_count(), 0)

    def test_disk_precheck_blocks_before_any_request(self):
        files = {"config.json": b"cfg"}
        self._publish(files)
        manifest = self._manifest(files)
        policy = make_policy(self.sources, disk_reserve_bytes=100)
        with self.assertRaises(DownloadError) as ctx:
            download_files(
                manifest,
                self.target_root,
                policy,
                quarantine_root=self.quarantine_root,
                lock_root=self.lock_root,
                usage_fn=lambda anchor: SimpleNamespace(free=10),
            )
        self.assertEqual(ctx.exception.code, "DISK_SPACE_INSUFFICIENT")
        self.assertEqual(ctx.exception.details["required_bytes"], 3)
        self.assertEqual(ctx.exception.details["reserve_bytes"], 100)
        self.assertEqual(self.server.state.request_count(), 0)

    def test_existing_verified_files_are_skipped_and_only_corrupt_ones_refetched(self):
        files = {"config.json": b"cfg", "tokenizer.json": b"tok"}
        self._publish(files)
        manifest = self._manifest(files)
        self.target_root.mkdir(parents=True, exist_ok=True)
        (self.target_root / "config.json").write_bytes(b"cfg")
        (self.target_root / "tokenizer.json").write_bytes(b"tok")
        report = download_files(
            manifest,
            self.target_root,
            self.policy,
            quarantine_root=self.quarantine_root,
            lock_root=self.lock_root,
        )
        self.assertEqual(report.skipped_files, 2)
        self.assertEqual(report.downloaded_bytes, 0)
        self.assertEqual(self.server.state.request_count(), 0)

        (self.target_root / "tokenizer.json").write_bytes(b"corrupted")
        report = download_files(
            manifest,
            self.target_root,
            self.policy,
            quarantine_root=self.quarantine_root,
            lock_root=self.lock_root,
        )
        self.assertEqual(report.skipped_files, 1)
        self.assertEqual(report.downloaded_bytes, len(b"tok"))
        self.assertEqual(self.server.state.request_count(), 1)
        self.assertEqual(self.server.state.requests[0]["path"], self._remote_path("tokenizer.json"))
        self.assertEqual((self.target_root / "tokenizer.json").read_bytes(), b"tok")


class HealthProbeTests(unittest.TestCase):
    def setUp(self):
        self.server = LocalHTTPServer().start()
        self.addCleanup(self.server.stop)

    def test_valid_health_probe_and_consistent_model_ready(self):
        self.server.set_health(engine_state="running", warmup="ready", model_ready=True)
        probe = probe_engine_health(self.server.base_url, 1000)
        self.assertTrue(probe.ok)
        self.assertEqual(probe.reason_code, "ok")
        self.assertEqual(probe.engine_state, "running")
        self.assertEqual(probe.warmup, "ready")
        self.assertTrue(probe.model_ready)
        self.assertEqual(probe.port, self.server.port)
        self.assertEqual(probe.protocol_version, 1)

    def test_inconsistent_or_broken_health_is_never_accepted(self):
        self.server.set_health(engine_state="running", warmup="warming", model_ready=True)
        probe = probe_engine_health(self.server.base_url, 1000)
        self.assertFalse(probe.ok)
        self.assertEqual(probe.reason_code, "health_inconsistent_model_ready")

        self.server.set_health(engine_state="bogus", warmup="ready", model_ready=True)
        self.assertEqual(probe_engine_health(self.server.base_url, 1000).reason_code, "health_invalid_payload")

        self.server.set_health(engine_state="running", warmup="warming", model_ready=False, protocol_version=2)
        self.assertEqual(probe_engine_health(self.server.base_url, 1000).reason_code, "protocol_version_mismatch")

        self.server.set_health(engine_state="running", warmup="warming", model_ready=False)
        self.server.state.health.pop("warmup")
        self.assertEqual(probe_engine_health(self.server.base_url, 1000).reason_code, "health_invalid_payload")

        self.server.state.health = None
        self.assertEqual(probe_engine_health(self.server.base_url, 1000).reason_code, "health_http_status")

    def test_non_loopback_and_timeout_and_unreachable_are_structured(self):
        self.assertEqual(probe_engine_health("http://example.com:80", 100).reason_code, "health_base_url_invalid")
        self.assertEqual(probe_engine_health("http://127.0.0.1", 100).reason_code, "health_base_url_invalid")
        self.server.set_health()
        self.server.state.delay_s = 0.3
        self.assertEqual(probe_engine_health(self.server.base_url, 50).reason_code, "health_timeout")
        closed = LocalHTTPServer().start()
        closed.base = closed.base_url
        closed.stop()
        unreachable = probe_engine_health(closed.base, 500)
        self.assertFalse(unreachable.ok)
        self.assertIn(unreachable.reason_code, {"health_unreachable", "health_timeout"})


class NoticeStoreTests(unittest.TestCase):
    def test_network_exception_notice_is_shown_once_and_persisted(self):
        with tempfile.TemporaryDirectory(prefix="knowu-notice-") as temp:
            store = NoticeStore(Path(temp))
            preview = store.network_exception_notice()
            self.assertTrue(preview.first_time)
            self.assertFalse(store.was_shown())
            self.assertIn("联网", preview.text)
            self.assertIn("魔搭 ModelScope", preview.text)
            self.assertIn("不携带任何记忆数据", preview.text)
            self.assertIn("关闭自动下载", preview.text)
            self.assertIn("不会检查软件新版本", preview.text)
            first = store.show_network_exception_notice()
            self.assertTrue(first.first_time)
            self.assertTrue(store.was_shown())
            second = store.show_network_exception_notice()
            self.assertFalse(second.first_time)
            reloaded = NoticeStore(Path(temp))
            self.assertTrue(reloaded.was_shown())
            self.assertFalse(reloaded.network_exception_notice().first_time)


class _ScriptedResponse:
    """Minimal http.client.HTTPResponse stand-in for redirect-chain tests."""

    def __init__(self, status, body=b"", headers=None):
        self.status = status
        self._body = body
        self._offset = 0
        self._headers = {str(key).lower(): str(value) for key, value in (headers or {}).items()}

    def getheader(self, name, default=None):
        return self._headers.get(str(name).lower(), default)

    def read(self, amount=None):
        if amount is None:
            chunk = self._body[self._offset :]
            self._offset = len(self._body)
            return chunk
        chunk = self._body[self._offset : self._offset + amount]
        self._offset += len(chunk)
        return chunk

    def close(self):
        return None


class _ScriptedHTTPSConnection:
    """Stands in for http.client.HTTPSConnection; pops one scripted response per request."""

    sock = None

    def __init__(self, host, script, calls):
        self._host = host
        self._script = script
        self._calls = calls
        self._response = None

    def request(self, method, path, headers=None, **kwargs):
        self._calls.append({"host": self._host, "method": method, "path": path, "headers": dict(headers or {})})
        status, body, response_headers = self._script.pop(0)
        self._response = _ScriptedResponse(status, body, response_headers)

    def getresponse(self):
        return self._response

    def close(self):
        return None


def _connect_factory(script, calls):
    def connect(host, port=None, timeout=None, context=None):
        return _ScriptedHTTPSConnection(host, script, calls)

    return connect


class ModelDownloadRedirectTests(unittest.TestCase):
    """Redirect whitelist / User-Agent / hop-limit coverage for the model downloader."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="knowu-redirect-")
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.target_root = self.root / "model"
        self.data = bytes(range(100))
        manifest = model_manifest_from_document(model_manifest_document({"weights.bin": self.data}))
        self.spec = manifest.files[0]

    def _fetch(self, url, script, *, calls=None, part_bytes=0):
        calls = [] if calls is None else calls
        if part_bytes:
            part = self.target_root / "weights.bin.part"
            part.parent.mkdir(parents=True, exist_ok=True)
            part.write_bytes(self.data[:part_bytes])
        policy = make_policy([url], max_retries=0)
        with mock.patch("http.client.HTTPSConnection", new=_connect_factory(script, calls)):
            outcome = fetch_file(
                [url],
                self.spec,
                self.target_root,
                policy,
                quarantine_root=self.root / "quarantine",
                lock_root=self.root / "locks",
            )
        return outcome, calls

    def test_https_cdn_redirect_chain_is_followed_with_ua_and_range_on_every_hop(self):
        url = "https://hf-mirror.com/BAAI/bge-m3/resolve/main/weights.bin"
        final = "https://cas-bridge.xethub.hf.co/blob/weights.bin?signature=abc"
        script = [
            (302, b"", {"Location": "https://cdn-lfs.huggingface.co/blob/weights.bin?signature=abc"}),
            (302, b"", {"Location": final}),
            (206, self.data[30:], {"Content-Range": "bytes 30-99/100"}),
        ]
        outcome, calls = self._fetch(url, script, part_bytes=30)
        self.assertEqual(outcome.resumed_from, 30)
        self.assertEqual(outcome.downloaded_bytes, 70)
        self.assertEqual(outcome.source_url, final)
        self.assertEqual((self.target_root / "weights.bin").read_bytes(), self.data)
        self.assertEqual(
            [call["host"] for call in calls],
            ["hf-mirror.com", "cdn-lfs.huggingface.co", "cas-bridge.xethub.hf.co"],
        )
        for call in calls:
            self.assertEqual(call["method"], "GET")
            self.assertEqual(call["headers"].get("User-Agent"), DOWNLOAD_USER_AGENT)
            self.assertEqual(call["headers"].get("Range"), "bytes=30-")
            self.assertEqual(call["headers"].get("Accept-Encoding"), "identity")

    def test_modelscope_redirect_to_its_cdn_is_followed_with_ua_and_range(self):
        url = "https://modelscope.cn/models/BAAI/bge-m3/resolve/master/weights.bin"
        final = "https://cdn-lfs-cn-1.modelscope.cn/bucket/weights.bin?signature=xyz"
        script = [
            (302, b"", {"Location": final}),
            (206, self.data[40:], {"Content-Range": "bytes 40-99/100"}),
        ]
        outcome, calls = self._fetch(url, script, part_bytes=40)
        self.assertEqual(outcome.resumed_from, 40)
        self.assertEqual(outcome.downloaded_bytes, 60)
        self.assertEqual(outcome.source_url, final)
        self.assertEqual((self.target_root / "weights.bin").read_bytes(), self.data)
        self.assertEqual([call["host"] for call in calls], ["modelscope.cn", "cdn-lfs-cn-1.modelscope.cn"])
        for call in calls:
            self.assertEqual(call["method"], "GET")
            self.assertEqual(call["headers"].get("User-Agent"), DOWNLOAD_USER_AGENT)
            self.assertEqual(call["headers"].get("Range"), "bytes=40-")

    def test_redirect_to_unapproved_host_is_rejected_without_following(self):
        url = "https://hf-mirror.com/BAAI/bge-m3/resolve/main/weights.bin"
        script = [
            (302, b"", {"Location": "https://evil.example/weights.bin"}),
            (200, self.data, {}),
        ]
        calls = []
        with self.assertRaises(DownloadError) as ctx:
            self._fetch(url, script, calls=calls)
        self.assertEqual(ctx.exception.code, "DOWNLOAD_FAILED")
        self.assertEqual(ctx.exception.details["last_error_code"], "DOWNLOAD_REDIRECT_REJECTED")
        self.assertEqual(len(calls), 1)
        self.assertFalse((self.target_root / "weights.bin").exists())

    def test_redirect_to_plain_http_cdn_is_rejected(self):
        url = "https://hf-mirror.com/BAAI/bge-m3/resolve/main/weights.bin"
        script = [
            (302, b"", {"Location": "http://cdn-lfs.huggingface.co/weights.bin"}),
            (200, self.data, {}),
        ]
        calls = []
        with self.assertRaises(DownloadError) as ctx:
            self._fetch(url, script, calls=calls)
        self.assertEqual(ctx.exception.details["last_error_code"], "DOWNLOAD_REDIRECT_REJECTED")
        self.assertEqual(len(calls), 1)

    def test_redirect_to_another_vendors_cdn_is_rejected(self):
        url = "https://modelscope.cn/models/BAAI/bge-m3/resolve/master/weights.bin"
        script = [
            (302, b"", {"Location": "https://cdn-lfs.huggingface.co/weights.bin"}),
            (200, self.data, {}),
        ]
        calls = []
        with self.assertRaises(DownloadError) as ctx:
            self._fetch(url, script, calls=calls)
        self.assertEqual(ctx.exception.details["last_error_code"], "DOWNLOAD_REDIRECT_REJECTED")
        self.assertEqual(len(calls), 1)

    def test_redirect_chain_at_hop_limit_succeeds(self):
        url = "https://hf-mirror.com/BAAI/bge-m3/resolve/main/weights.bin"
        base = "https://cdn-lfs.huggingface.co/hop"
        script = [(302, b"", {"Location": f"{base}{index}"}) for index in range(MAX_REDIRECT_HOPS)]
        script.append((200, self.data, {}))
        outcome, calls = self._fetch(url, script)
        self.assertEqual(len(calls), MAX_REDIRECT_HOPS + 1)
        self.assertEqual(outcome.source_url, f"{base}{MAX_REDIRECT_HOPS - 1}")
        self.assertEqual((self.target_root / "weights.bin").read_bytes(), self.data)

    def test_redirect_beyond_hop_limit_is_rejected(self):
        url = "https://hf-mirror.com/BAAI/bge-m3/resolve/main/weights.bin"
        base = "https://cdn-lfs.huggingface.co/hop"
        script = [(302, b"", {"Location": f"{base}{index}"}) for index in range(MAX_REDIRECT_HOPS + 1)]
        script.append((200, self.data, {}))
        calls = []
        with self.assertRaises(DownloadError) as ctx:
            self._fetch(url, script, calls=calls)
        self.assertEqual(ctx.exception.code, "DOWNLOAD_FAILED")
        self.assertEqual(ctx.exception.details["last_error_code"], "DOWNLOAD_REDIRECT_LIMIT")
        self.assertEqual(len(calls), MAX_REDIRECT_HOPS + 1)
        self.assertFalse((self.target_root / "weights.bin").exists())


if __name__ == "__main__":
    unittest.main()
