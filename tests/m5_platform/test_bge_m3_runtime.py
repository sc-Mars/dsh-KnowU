"""Fake-backend unit tests for the real bge-m3 runtime and manager warmup timeout.

No torch / sentence-transformers / numpy / network is required.
"""

import math
import sys
import tempfile
import threading
import time
import types
import unittest
from pathlib import Path

from m5_platform.download import load_model_manifest
from m5_platform.model import (
    BgeM3Runtime,
    ModelLoadError,
    ModelManager,
    ModelSettings,
    SentenceTransformerBackend,
)
from tests.m5_platform.support import (
    make_policy,
    model_manifest_document,
    write_model_manifest,
)

_UNSET = object()


class FakeEncoderBackend:
    def __init__(self, dim=1024):
        self.dim = dim
        self.calls = []
        self.load_calls = 0
        self.load_error = None
        self.encode_error = None
        self.rows_override = _UNSET

    def load(self):
        self.load_calls += 1
        if self.load_error is not None:
            raise self.load_error

    def encode(self, texts):
        self.calls.append(list(texts))
        if self.encode_error is not None:
            raise self.encode_error
        if self.rows_override is not _UNSET:
            return self.rows_override
        rows = []
        for text in texts:
            if "猫科" in text or "feline" in text or "cat" in text:
                rows.append([1.0, 2.0] + [0.0] * (self.dim - 2))
            else:
                rows.append([0.0, 0.0, 1.0] + [0.0] * (self.dim - 3))
        return rows


def write_local_model(root, *, dim=1024, extra=None):
    files = {
        "config.json": b'{"hidden_size": 1024}',
        "modules.json": b"[]",
        "config_sentence_transformers.json": b"{}",
        "pytorch_model.bin": b"weights-fixture-" + bytes(range(32)),
    }
    if extra:
        files.update(extra)
    model_dir = root / "models" / "BAAI__bge-m3"
    for relative_path, data in files.items():
        target = model_dir / relative_path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)
    manifest_path = root / "model_manifest.json"
    write_model_manifest(manifest_path, model_manifest_document(files, dim=dim))
    return model_dir, load_model_manifest(manifest_path)


class BgeM3RuntimeTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="knowu-bge-m3-unit-")
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.model_dir, self.manifest = write_local_model(self.root)
        self.assertEqual(self.manifest.dim, 1024)

    def _runtime(self, backend=None, **overrides):
        values = dict(
            model_id="BAAI/bge-m3",
            dim=1024,
            batch_size=2,
            backend=backend if backend is not None else FakeEncoderBackend(),
        )
        values.update(overrides)
        return BgeM3Runtime(**values)

    def test_load_checks_manifest_dim_model_dir_and_file_sizes(self):
        runtime = self._runtime()
        runtime.load(self.model_dir, self.manifest)
        self.assertTrue(runtime.loaded)
        self.assertEqual(runtime.dim, 1024)
        self.assertEqual(runtime.batch_size, 2)
        self.assertEqual(runtime.model_id, "BAAI/bge-m3")
        self.assertEqual(runtime.model_dir, self.model_dir.resolve())

        bad_dim = self._runtime()
        wrong_dim_manifest = load_model_manifest_for(self.root, dim=768)
        with self.assertRaises(ModelLoadError) as ctx:
            bad_dim.load(self.model_dir, wrong_dim_manifest)
        self.assertEqual(ctx.exception.code, "embedding_load_failed")
        self.assertFalse(ctx.exception.retryable)
        self.assertFalse(bad_dim.loaded)

        missing_dir = self.root / "no-such-dir"
        with self.assertRaises(ModelLoadError):
            self._runtime().load(missing_dir, self.manifest)

        (self.model_dir / "modules.json").unlink()
        with self.assertRaises(ModelLoadError):
            self._runtime().load(self.model_dir, self.manifest)
        (self.model_dir / "modules.json").write_bytes(b"[]")

        (self.model_dir / "pytorch_model.bin").write_bytes(b"tampered")
        with self.assertRaises(ModelLoadError) as size_ctx:
            self._runtime().load(self.model_dir, self.manifest)
        self.assertEqual(size_ctx.exception.code, "embedding_load_failed")

    def test_load_failure_marks_unloaded_and_retry_recovers(self):
        backend = FakeEncoderBackend()
        backend.load_error = ModelLoadError("embedding_load_failed", "boom")
        runtime = self._runtime(backend)
        with self.assertRaises(ModelLoadError) as ctx:
            runtime.load(self.model_dir, self.manifest)
        self.assertEqual(ctx.exception.code, "embedding_load_failed")
        self.assertFalse(runtime.loaded)
        with self.assertRaises(ModelLoadError):
            runtime.embed_query("hello")
        backend.load_error = None
        runtime.load(self.model_dir, self.manifest)
        self.assertTrue(runtime.loaded)
        runtime.probe()
        self.assertEqual(len(runtime.embed_query("hello")), 1024)

    def test_probe_rejects_wrong_shape_non_finite_zero_and_errors(self):
        cases = (
            [],
            [[0.0] * 1023],
            [[float("nan")] + [0.0] * 1023],
            [[float("inf")] + [0.0] * 1023],
            [[0.0] * 1024],
            [[True] + [0.0] * 1023],
        )
        for payload in cases:
            backend = FakeEncoderBackend()
            backend.rows_override = payload
            runtime = self._runtime(backend)
            runtime.load(self.model_dir, self.manifest)
            with self.assertRaises(ModelLoadError, msg=repr(payload[:1])) as ctx:
                runtime.probe()
            self.assertEqual(ctx.exception.code, "embedding_inference_error")

        backend = FakeEncoderBackend()
        backend.encode_error = RuntimeError("inference boom")
        runtime = self._runtime(backend)
        runtime.load(self.model_dir, self.manifest)
        with self.assertRaises(ModelLoadError) as ctx:
            runtime.probe()
        self.assertEqual(ctx.exception.code, "embedding_inference_error")

    def test_embed_documents_and_query_are_l2_normalized_1024_and_batched(self):
        backend = FakeEncoderBackend()
        runtime = self._runtime(backend, batch_size=2)
        runtime.load(self.model_dir, self.manifest)
        texts = ["cat one", "cat two", "other one", "cat three", "other two"]
        vectors = runtime.embed_documents(texts)
        self.assertEqual([len(call) for call in backend.calls], [2, 2, 1])
        self.assertEqual(len(vectors), 5)
        self.assertEqual(backend.calls[0], ["cat one", "cat two"])
        expected_cat = [1.0 / math.sqrt(5.0), 2.0 / math.sqrt(5.0)]
        for index, vector in enumerate(vectors):
            self.assertEqual(len(vector), 1024)
            self.assertAlmostEqual(math.sqrt(sum(v * v for v in vector)), 1.0, places=9)
            if index in (0, 1, 3):
                self.assertAlmostEqual(vector[0], expected_cat[0], places=9)
                self.assertAlmostEqual(vector[1], expected_cat[1], places=9)
            else:
                self.assertAlmostEqual(vector[2], 1.0, places=9)
        query = runtime.embed_query("feline")
        self.assertEqual(len(query), 1024)
        self.assertAlmostEqual(math.sqrt(sum(v * v for v in query)), 1.0, places=9)
        self.assertAlmostEqual(query[0], expected_cat[0], places=9)
        self.assertEqual(runtime.embed_documents([]), [])
        self.assertEqual(len(backend.calls), 4)
        self.assertEqual(runtime.embed_documents(("cat tuple",)), runtime.embed_documents(["cat tuple"]))

        for bad_texts in ("a string", b"bytes", [1, 2], ["ok", None]):
            with self.assertRaises(ModelLoadError):
                runtime.embed_documents(bad_texts)
        for bad_query in ("", "   ", None, 123):
            with self.assertRaises(ModelLoadError):
                runtime.embed_query(bad_query)

    def test_garbage_backend_outputs_are_rejected(self):
        backend = FakeEncoderBackend()
        runtime = self._runtime(backend)
        runtime.load(self.model_dir, self.manifest)
        for payload in (
            None,
            "not-a-matrix",
            [[0.0] * 1024],  # wrong row count for 2 inputs
            [[0.0] * 1023, [0.0] * 1024],
            [[float("nan")] * 1024, [0.0] * 1024],
            [[0.0] * 1024, [0.0] * 1024],
            [["x"] * 1024, [0.0] * 1024],
        ):
            backend.rows_override = payload
            with self.assertRaises(ModelLoadError) as ctx:
                runtime.embed_documents(["a", "b"])
            self.assertEqual(ctx.exception.code, "embedding_inference_error")

    def test_sentence_transformer_backend_is_lazy_local_and_cpu_only(self):
        self.assertNotIn("sentence_transformers", sys.modules)
        recorded = {}

        class FakeSentenceTransformer:
            def __init__(self, source, device=None, local_files_only=False):
                recorded["source"] = source
                recorded["device"] = device
                recorded["local_files_only"] = local_files_only

            def encode(self, texts, convert_to_numpy=False, show_progress_bar=True):
                recorded["encode"] = {
                    "texts": list(texts),
                    "convert_to_numpy": convert_to_numpy,
                    "show_progress_bar": show_progress_bar,
                }
                return [[3.0, 4.0] + [0.0] * 1022 for _ in texts]

        fake_module = types.ModuleType("sentence_transformers")
        fake_module.SentenceTransformer = FakeSentenceTransformer
        sys.modules["sentence_transformers"] = fake_module
        self.addCleanup(lambda: sys.modules.pop("sentence_transformers", None))
        backend = SentenceTransformerBackend(self.model_dir)
        self.assertEqual(recorded, {})
        backend.load()
        result = backend.encode(["probe"])
        self.assertEqual(recorded["source"], str(self.model_dir.resolve()))
        self.assertEqual(recorded["device"], "cpu")
        self.assertTrue(recorded["local_files_only"])
        self.assertEqual(
            recorded["encode"],
            {"texts": ["probe"], "convert_to_numpy": True, "show_progress_bar": False},
        )
        self.assertEqual(len(result[0]), 1024)

        sys.modules["sentence_transformers"] = None
        blocked = SentenceTransformerBackend(self.model_dir)
        with self.assertRaises(ModelLoadError) as ctx:
            blocked.load()
        self.assertEqual(ctx.exception.code, "embedding_load_failed")


def load_model_manifest_for(root, *, dim):
    manifest_path = root / f"manifest-{dim}.json"
    files = {
        "config.json": b'{"hidden_size": 1024}',
        "modules.json": b"[]",
        "config_sentence_transformers.json": b"{}",
        "pytorch_model.bin": b"weights-fixture-" + bytes(range(32)),
    }
    write_model_manifest(manifest_path, model_manifest_document(files, dim=dim))
    return load_model_manifest(manifest_path)


class BlockingRuntime:
    def __init__(self):
        self.started = threading.Event()
        self.release = threading.Event()
        self.load_calls = 0
        self.probe_calls = 0

    def load(self, model_dir, manifest):
        self.load_calls += 1
        self.started.set()
        self.release.wait(timeout=5)

    def probe(self):
        self.probe_calls += 1


class BlockingProbeRuntime(BlockingRuntime):
    def __init__(self):
        super().__init__()
        self.probe_started = threading.Event()
        self.release_probe = threading.Event()
        self.release.set()

    def probe(self):
        self.probe_calls += 1
        self.probe_started.set()
        self.release_probe.wait(timeout=5)


class ModelManagerTimeoutTests(unittest.TestCase):
    def test_warmup_timeout_marks_failed_and_late_completion_cannot_flip_ready(self):
        with tempfile.TemporaryDirectory(prefix="knowu-warmup-timeout-") as temp_name:
            root = Path(temp_name)
            model_dir, manifest = write_local_model(root)
            settings = ModelSettings(
                model_id="BAAI/bge-m3",
                revision="main",
                precision="fp32",
                dim=1024,
                manifest_path=root / "model_manifest.json",
                install_root=root / "models",
                policy=make_policy(["http://127.0.0.1:9"]),
                state_dir=root / "state",
            )
            runtime = BlockingRuntime()
            # Leave enough room for the worker thread to reach the blocked
            # runtime call before the warmup timeout fires on a slow CI runner.
            manager = ModelManager(settings, runtime=runtime, warmup_timeout_ms=2000)
            events = []
            manager.add_status_listener(
                lambda status: events.append((status.state, status.warmup, status.reason_code))
            )
            future = manager.ensure_ready_async()
            self.assertTrue(runtime.started.wait(timeout=5))
            result = future.result(timeout=10)
            self.assertEqual(result.state, "failed")
            self.assertEqual(result.warmup, "failed")
            self.assertEqual(result.reason_code, "warmup_timeout")
            self.assertFalse(result.model_ready)
            self.assertEqual(manager.health_fields()["reason_code"], "warmup_timeout")
            self.assertEqual(manager.semantic_availability().reason_code, "embedding_timeout")

            runtime.release.set()
            deadline = time.monotonic() + 3.0
            while manager._run_lock.locked() and time.monotonic() < deadline:
                time.sleep(0.01)
            self.assertFalse(manager._run_lock.locked())
            still_failed = manager.status()
            self.assertEqual(still_failed.state, "failed")
            self.assertEqual(still_failed.reason_code, "warmup_timeout")
            self.assertFalse(still_failed.model_ready)
            self.assertEqual(runtime.probe_calls, 0)

            recovered = manager.retry()
            self.assertEqual(recovered.state, "ready")
            self.assertEqual(recovered.warmup, "ready")
            self.assertTrue(recovered.model_ready)
            self.assertEqual(runtime.load_calls, 2)
            self.assertEqual(runtime.probe_calls, 1)
            self.assertEqual(
                [event[:2] for event in events[-2:]],
                [("warming", "warming"), ("ready", "ready")],
            )
            self.assertIn(("failed", "failed", "warmup_timeout"), events)

    def test_late_probe_completion_after_timeout_cannot_flip_ready(self):
        with tempfile.TemporaryDirectory(prefix="knowu-probe-timeout-") as temp_name:
            root = Path(temp_name)
            write_local_model(root)
            settings = ModelSettings(
                model_id="BAAI/bge-m3",
                revision="main",
                precision="fp32",
                dim=1024,
                manifest_path=root / "model_manifest.json",
                install_root=root / "models",
                policy=make_policy(["http://127.0.0.1:9"]),
                state_dir=root / "state",
            )
            runtime = BlockingProbeRuntime()
            manager = ModelManager(settings, runtime=runtime, warmup_timeout_ms=2000)
            future = manager.ensure_ready_async()
            self.assertTrue(runtime.probe_started.wait(timeout=5))
            result = future.result(timeout=10)
            self.assertEqual(result.state, "failed")
            self.assertEqual(result.reason_code, "warmup_timeout")
            self.assertFalse(result.model_ready)
            runtime.release_probe.set()
            deadline = time.monotonic() + 3.0
            while manager._run_lock.locked() and time.monotonic() < deadline:
                time.sleep(0.01)
            self.assertFalse(manager._run_lock.locked())
            still_failed = manager.status()
            self.assertEqual(still_failed.state, "failed")
            self.assertEqual(still_failed.reason_code, "warmup_timeout")
            self.assertFalse(still_failed.model_ready)
            recovered = manager.retry()
            self.assertEqual(recovered.state, "ready")
            self.assertTrue(recovered.model_ready)
            self.assertEqual(runtime.probe_calls, 2)


if __name__ == "__main__":
    unittest.main()
