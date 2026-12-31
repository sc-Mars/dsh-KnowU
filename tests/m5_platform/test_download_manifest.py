import copy
import json
import tempfile
import unittest
from pathlib import Path

from m2_memory_policy.parameters import ParameterStore
from m5_platform.artifacts import ArtifactSpec
from m5_platform.download import (
    DownloadError,
    DownloadPolicy,
    build_model_file_urls,
    download_policy_from_store,
    load_model_manifest,
    load_runtime_manifest,
    model_manifest_from_document,
    redirect_host_allowed,
    runtime_manifest_from_document,
)
from tests.m5_platform.support import build_zip, file_entry, model_manifest_document, runtime_tarball, sha256_hex

ROOT = Path(__file__).resolve().parents[2]

EXPECTED_MODEL_FILES = {
    "1_Pooling/config.json",
    "colbert_linear.pt",
    "config.json",
    "config_sentence_transformers.json",
    "modules.json",
    "pytorch_model.bin",
    "sentence_bert_config.json",
    "sentencepiece.bpe.model",
    "sparse_linear.pt",
    "special_tokens_map.json",
    "tokenizer.json",
    "tokenizer_config.json",
}
EXPECTED_MODEL_BYTES = 2295419991


class PackagedModelManifestTests(unittest.TestCase):
    def setUp(self):
        self.manifest = load_model_manifest(ROOT / "model_manifest.json")

    def test_root_manifest_is_complete_v5_manifest_without_onnx_or_redundant_assets(self):
        self.assertEqual(self.manifest.model_id, "BAAI/bge-m3")
        self.assertEqual(self.manifest.precision, "fp32")
        self.assertEqual(self.manifest.dim, 1024)
        self.assertEqual(self.manifest.revision, "main")
        self.assertEqual(set(self.manifest.file_paths()), EXPECTED_MODEL_FILES)
        self.assertEqual(len(self.manifest.files), 12)
        self.assertEqual(self.manifest.total_bytes, EXPECTED_MODEL_BYTES)
        self.assertIn("onnx/", self.manifest.excluded_path_prefixes)
        for spec in self.manifest.files:
            self.assertIsInstance(spec, ArtifactSpec)
            self.assertFalse(spec.relative_path.startswith("onnx/"))
            self.assertNotIn("onnx", spec.relative_path.split("/"))
            self.assertNotIn("imgs/", spec.relative_path)
            self.assertNotIn(spec.relative_path, ("README.md", ".gitattributes", "long.jpg"))
            self.assertNotIn(":", spec.relative_path)
            self.assertFalse(spec.relative_path.startswith("/"))
            self.assertEqual(len(spec.sha256), 64)
            self.assertGreater(spec.size, 0)
        raw = json.loads((ROOT / "model_manifest.json").read_text(encoding="utf-8"))
        text = json.dumps(raw)
        self.assertNotIn(":\\\\", text)
        self.assertNotIn("D:/", text)
        self.assertNotIn("D:\\\\", text)

    def test_model_manifest_hashes_match_reference_values_for_a_sample(self):
        by_path = {spec.relative_path: spec for spec in self.manifest.files}
        self.assertEqual(by_path["config.json"].size, 687)
        self.assertEqual(by_path["config.json"].sha256, "26159e7ad065073448460117eb24b7a4572f6f4e78eadff65dc0a11c052449fa")
        self.assertEqual(by_path["tokenizer.json"].size, 17098108)
        self.assertEqual(by_path["pytorch_model.bin"].size, 2271145830)

    def test_packaged_manifest_builds_modelscope_urls_with_its_own_template_and_revision(self):
        self.assertEqual(
            dict(self.manifest.source_url_templates),
            {"modelscope.cn": "/models/{model_id}/resolve/{revision}/{path}"},
        )
        self.assertEqual(dict(self.manifest.source_revisions), {"modelscope.cn": "master"})
        config = self.manifest.spec_for("config.json")
        self.assertIsNotNone(config)
        urls = build_model_file_urls(
            self.manifest,
            config,
            ("https://hf-mirror.com", "https://modelscope.cn", "https://huggingface.co"),
        )
        self.assertEqual(
            urls,
            (
                "https://hf-mirror.com/BAAI/bge-m3/resolve/main/config.json",
                "https://modelscope.cn/models/BAAI/bge-m3/resolve/master/config.json",
                "https://huggingface.co/BAAI/bge-m3/resolve/main/config.json",
            ),
        )


class ModelManifestValidationTests(unittest.TestCase):
    def setUp(self):
        self.document = model_manifest_document({"config.json": b"{}", "tokenizer.json": b"[]"})

    def test_valid_document_round_trip(self):
        manifest = model_manifest_from_document(self.document)
        self.assertEqual(manifest.file_paths(), ("config.json", "tokenizer.json"))
        self.assertEqual(manifest.total_bytes, 4)

    def test_rejects_onnx_entries_duplicate_paths_and_bad_entries(self):
        with_onnx = copy.deepcopy(self.document)
        with_onnx["files"].append(file_entry("onnx/model.onnx", b"x"))
        with self.assertRaises(DownloadError) as ctx:
            model_manifest_from_document(with_onnx)
        self.assertEqual(ctx.exception.code, "MODEL_MANIFEST_INVALID")

        nested_onnx = copy.deepcopy(self.document)
        nested_onnx["files"].append(file_entry("nested/onnx/model.bin", b"x"))
        with self.assertRaises(DownloadError) as ctx:
            model_manifest_from_document(nested_onnx)
        self.assertEqual(ctx.exception.code, "MODEL_MANIFEST_INVALID")

        duplicate = copy.deepcopy(self.document)
        duplicate["files"].append(dict(duplicate["files"][0]))
        with self.assertRaises(DownloadError):
            model_manifest_from_document(duplicate)

        case_duplicate = copy.deepcopy(self.document)
        case_duplicate["files"].append({"path": "CONFIG.json", "size": 2, "sha256": sha256_hex(b"{}")})
        with self.assertRaises(DownloadError):
            model_manifest_from_document(case_duplicate)

        missing = copy.deepcopy(self.document)
        del missing["files"][0]["sha256"]
        with self.assertRaises(DownloadError):
            model_manifest_from_document(missing)

        absolute = copy.deepcopy(self.document)
        absolute["files"][0]["path"] = "/absolute/config.json"
        with self.assertRaises(DownloadError):
            model_manifest_from_document(absolute)

        bad_hash = copy.deepcopy(self.document)
        bad_hash["files"][0]["sha256"] = "A" * 64
        with self.assertRaises(DownloadError):
            model_manifest_from_document(bad_hash)

        empty = copy.deepcopy(self.document)
        empty["files"] = []
        with self.assertRaises(DownloadError):
            model_manifest_from_document(empty)

    def test_rejects_bad_schema_precision_template_and_missing_manifest_file(self):
        for mutate in (
            lambda doc: doc.update({"schema_version": 2}),
            lambda doc: doc.update({"precision": "int4"}),
            lambda doc: doc.update({"dim": 0}),
            lambda doc: doc.update({"model_id": "../escape"}),
            lambda doc: doc.update({"url_path_template": "https://evil.example/{path}"}),
            lambda doc: doc.update({"url_path_template": "/no-placeholder"}),
        ):
            document = copy.deepcopy(self.document)
            mutate(document)
            with self.assertRaises(DownloadError):
                model_manifest_from_document(document)
        with tempfile.TemporaryDirectory() as temp:
            with self.assertRaises(DownloadError) as ctx:
                load_model_manifest(Path(temp) / "missing.json")
            self.assertEqual(ctx.exception.code, "MODEL_MANIFEST_INVALID")

    def test_build_urls_uses_sources_and_quotes_path(self):
        document = model_manifest_document({"folder/a b.json": b"data"})
        manifest = model_manifest_from_document(document)
        spec = manifest.files[0]
        urls = build_model_file_urls(
            manifest,
            spec,
            ("https://hf-mirror.com/", "http://127.0.0.1:9999"),
        )
        self.assertEqual(
            urls,
            (
                "https://hf-mirror.com/BAAI/bge-m3/resolve/main/folder/a%20b.json",
                "http://127.0.0.1:9999/BAAI/bge-m3/resolve/main/folder/a%20b.json",
            ),
        )
        with self.assertRaises(DownloadError) as ctx:
            build_model_file_urls(manifest, spec, ("http://example.com",))
        self.assertEqual(ctx.exception.code, "DOWNLOAD_SOURCE_REJECTED")

    def test_source_specific_template_and_revision_apply_per_source_with_fallback(self):
        document = copy.deepcopy(self.document)
        document["source_url_templates"] = {"modelscope.cn": "/models/{model_id}/resolve/{revision}/{path}"}
        document["source_revisions"] = {"modelscope.cn": "master"}
        manifest = model_manifest_from_document(document)
        spec = manifest.files[0]
        urls = build_model_file_urls(
            manifest,
            spec,
            (
                "https://hf-mirror.com",
                "https://modelscope.cn",
                "https://huggingface.co",
                "https://www.modelscope.cn",
            ),
        )
        self.assertEqual(
            urls,
            (
                "https://hf-mirror.com/BAAI/bge-m3/resolve/main/config.json",
                "https://modelscope.cn/models/BAAI/bge-m3/resolve/master/config.json",
                "https://huggingface.co/BAAI/bge-m3/resolve/main/config.json",
                "https://www.modelscope.cn/models/BAAI/bge-m3/resolve/master/config.json",
            ),
        )

    def test_rejects_invalid_source_override_maps(self):
        def with_override(field, value):
            document = copy.deepcopy(self.document)
            document[field] = value
            return document

        cases = [
            with_override("source_url_templates", []),
            with_override("source_url_templates", {"https://modelscope.cn": "/models/{model_id}/resolve/{revision}/{path}"}),
            with_override("source_url_templates", {"Modelscope.cn": "/models/{model_id}/resolve/{revision}/{path}"}),
            with_override("source_url_templates", {"localhost": "/models/{model_id}/resolve/{revision}/{path}"}),
            with_override("source_url_templates", {"modelscope.cn": "https://evil.example/{path}"}),
            with_override("source_url_templates", {"modelscope.cn": "/no-placeholder"}),
            with_override("source_url_templates", {"modelscope.cn": "/models/{model_id}/resolve/{bogus}/{path}"}),
            with_override("source_revisions", []),
            with_override("source_revisions", {"modelscope.cn": ""}),
            with_override("source_revisions", {"modelscope.cn": "feature/x"}),
            with_override("source_revisions", {"modelscope.cn": ".."}),
        ]
        for document in cases:
            with self.subTest(document=document):
                with self.assertRaises(DownloadError) as ctx:
                    model_manifest_from_document(document)
                self.assertEqual(ctx.exception.code, "MODEL_MANIFEST_INVALID")


class DownloadPolicyTests(unittest.TestCase):
    def test_policy_validation_rejects_external_http_and_bad_numbers(self):
        with self.assertRaises(DownloadError):
            DownloadPolicy(
                sources=("http://example.com",),
                connect_timeout_ms=100,
                read_timeout_ms=100,
                max_retries=0,
                retry_backoff_base_ms=1,
                retry_backoff_max_ms=2,
                resume_enabled=True,
                disk_reserve_bytes=0,
                lock_timeout_ms=10,
                lock_poll_ms=1,
            )
        for field, value in (
            ("connect_timeout_ms", 0),
            ("read_timeout_ms", -1),
            ("max_retries", -1),
            ("lock_poll_ms", 0),
            ("resume_enabled", "yes"),
        ):
            kwargs = dict(
                sources=("https://hf-mirror.com",),
                connect_timeout_ms=100,
                read_timeout_ms=100,
                max_retries=1,
                retry_backoff_base_ms=1,
                retry_backoff_max_ms=2,
                resume_enabled=True,
                disk_reserve_bytes=0,
                lock_timeout_ms=10,
                lock_poll_ms=1,
            )
            kwargs[field] = value
            with self.subTest(field=field):
                with self.assertRaises(DownloadError) as ctx:
                    DownloadPolicy(**kwargs)
                self.assertEqual(ctx.exception.code, "DOWNLOAD_POLICY_INVALID")
        with self.assertRaises(DownloadError):
            DownloadPolicy(
                sources=("https://hf-mirror.com",),
                connect_timeout_ms=100,
                read_timeout_ms=100,
                max_retries=1,
                retry_backoff_base_ms=10,
                retry_backoff_max_ms=5,
                resume_enabled=True,
                disk_reserve_bytes=0,
                lock_timeout_ms=10,
                lock_poll_ms=1,
            )

    def test_policy_maps_registered_m2_keys_only(self):
        class FakeStore:
            def __init__(self):
                self.values = {
                    "model.embedding.sources": ["https://hf-mirror.com", "https://modelscope.cn", "https://huggingface.co"],
                    "model.embedding.connect_timeout_ms": 111,
                    "model.embedding.read_timeout_ms": 222,
                    "model.embedding.max_retries": 4,
                    "model.embedding.retry_backoff_base_ms": 333,
                    "model.embedding.retry_backoff_max_ms": 4444,
                    "model.embedding.resume_enabled": False,
                    "model.embedding.disk_reserve_bytes": 5555,
                    "access.lock.timeout_ms": 666,
                    "engine.retry_interval_ms": 77,
                }
                self.requested = []

            def get_list(self, key):
                self.requested.append(key)
                return list(self.values[key])

            def get_int(self, key):
                self.requested.append(key)
                return self.values[key]

            def get_bool(self, key):
                self.requested.append(key)
                return self.values[key]

        store = FakeStore()
        policy = download_policy_from_store(store)
        self.assertEqual(policy.sources, ("https://hf-mirror.com", "https://modelscope.cn", "https://huggingface.co"))
        self.assertEqual(policy.connect_timeout_ms, 111)
        self.assertEqual(policy.read_timeout_ms, 222)
        self.assertEqual(policy.max_retries, 4)
        self.assertEqual(policy.retry_backoff_base_ms, 333)
        self.assertEqual(policy.retry_backoff_max_ms, 4444)
        self.assertFalse(policy.resume_enabled)
        self.assertEqual(policy.disk_reserve_bytes, 5555)
        self.assertEqual(policy.lock_timeout_ms, 666)
        self.assertEqual(policy.lock_poll_ms, 77)
        self.assertEqual(
            set(store.requested),
            {
                "model.embedding.sources",
                "model.embedding.connect_timeout_ms",
                "model.embedding.read_timeout_ms",
                "model.embedding.max_retries",
                "model.embedding.retry_backoff_base_ms",
                "model.embedding.retry_backoff_max_ms",
                "model.embedding.resume_enabled",
                "model.embedding.disk_reserve_bytes",
                "access.lock.timeout_ms",
                "engine.retry_interval_ms",
            },
        )


class DefaultModelSourceOrderTests(unittest.TestCase):
    def test_registry_default_sources_are_hf_mirror_then_modelscope_then_huggingface(self):
        expected = ["https://hf-mirror.com", "https://modelscope.cn", "https://huggingface.co"]
        store = ParameterStore()
        self.assertEqual(store.get("model.embedding.sources"), expected)
        policy = download_policy_from_store(store)
        self.assertEqual(policy.sources, tuple(expected))


class RedirectAllowlistTests(unittest.TestCase):
    def test_allows_vendor_cdn_hosts_of_the_same_source_family(self):
        cases = [
            ("cdn-lfs.huggingface.co", {"hf-mirror.com"}, "hf-mirror.com"),
            ("xet.huggingface.co", {"hf-mirror.com"}, "hf-mirror.com"),
            ("us.aws.cdn.hf.co", {"hf-mirror.com"}, "hf-mirror.com"),
            ("cas-bridge.xethub.hf.co", {"hf-mirror.com"}, "hf-mirror.com"),
            ("cdn-lfs.hf.co", {"huggingface.co"}, "huggingface.co"),
            ("CDN-LFS.HUGGINGFACE.CO", {"hf-mirror.com"}, "hf-mirror.com"),
            ("cdn-lfs-cn-1.modelscope.cn", {"modelscope.cn"}, "modelscope.cn"),
            ("cdn-lfs-ap-1.modelscope.ai", {"www.modelscope.cn"}, "www.modelscope.cn"),
            ("hf-mirror.com", {"hf-mirror.com"}, "hf-mirror.com"),
            ("huggingface.co", {"hf-mirror.com", "huggingface.co"}, "hf-mirror.com"),
        ]
        for host, allowed_hosts, source_host in cases:
            with self.subTest(host=host, source_host=source_host):
                self.assertTrue(redirect_host_allowed(host, allowed_hosts, source_host))

    def test_rejects_unapproved_cross_vendor_and_lookalike_hosts(self):
        cases = [
            ("evil.example", {"hf-mirror.com"}, "hf-mirror.com"),
            ("huggingface.co.evil.example", {"hf-mirror.com"}, "hf-mirror.com"),
            ("evil-huggingface.co", {"hf-mirror.com"}, "hf-mirror.com"),
            ("notmodelscope.cn", {"modelscope.cn"}, "modelscope.cn"),
            ("cdn-lfs.huggingface.co", {"modelscope.cn"}, "modelscope.cn"),
            ("cdn-lfs-cn-1.modelscope.cn", {"hf-mirror.com"}, "hf-mirror.com"),
            ("", {"hf-mirror.com"}, "hf-mirror.com"),
        ]
        for host, allowed_hosts, source_host in cases:
            with self.subTest(host=host, source_host=source_host):
                self.assertFalse(redirect_host_allowed(host, allowed_hosts, source_host))

    def test_rejects_arbitrary_host_when_source_host_has_no_declared_family(self):
        self.assertTrue(redirect_host_allowed("127.0.0.1", {"127.0.0.1"}, "127.0.0.1"))
        self.assertFalse(redirect_host_allowed("cdn-lfs.huggingface.co", {"downloads.example.com"}, "downloads.example.com"))


class RuntimeManifestValidationTests(unittest.TestCase):
    def setUp(self):
        self.archive = build_zip({"python/python.exe": b"fake-python", "lib/site.py": b"site"})
        self.files = {"python/python.exe": b"fake-python", "lib/site.py": b"site"}
        self.document = runtime_tarball(
            "runtime.zip",
            "zip",
            self.archive,
            self.files,
            urls=["https://downloads.example.com/runtime.zip"],
            mirrors=["https://mirror.example.com/runtime.zip"],
        )

    def test_valid_runtime_manifest_selects_platform_and_preserves_order(self):
        manifest = runtime_manifest_from_document(self.document)
        self.assertEqual(manifest.available_platforms(), ("test-os-x64",))
        target = manifest.select("test-os-x64")
        self.assertEqual(target.version, "3.12.7-1")
        self.assertEqual(target.python_executable, "python/python.exe")
        self.assertEqual(target.archive.size, len(self.archive))
        self.assertEqual(target.archive.sha256, sha256_hex(self.archive))
        self.assertEqual(
            target.archive.urls,
            ("https://downloads.example.com/runtime.zip", "https://mirror.example.com/runtime.zip"),
        )
        self.assertEqual(target.total_extracted_bytes, len(b"fake-python") + len(b"site"))
        with self.assertRaises(DownloadError) as ctx:
            manifest.select("plan9-x64")
        self.assertEqual(ctx.exception.code, "RUNTIME_PLATFORM_UNSUPPORTED")

    def test_rejects_invalid_runtime_manifest_fields(self):
        def mutated(mutator):
            document = copy.deepcopy(self.document)
            mutator(document["targets"]["test-os-x64"])
            return document

        cases = [
            mutated(lambda target: target.update({"version": "../escape"})),
            mutated(lambda target: target.update({"python_executable": "python/missing.exe"})),
            mutated(lambda target: target["archive"].update({"format": "rar"})),
            mutated(lambda target: target["archive"].update({"name": "dir/runtime.zip"})),
            mutated(lambda target: target["archive"].update({"urls": ["http://example.com/runtime.zip"]})),
            mutated(lambda target: target["archive"].update({"urls": [], "mirrors": []})),
            mutated(lambda target: target["files"].append(dict(target["files"][0]))),
            mutated(lambda target: target["files"].append(file_entry("../escape.txt", b"x"))),
            mutated(lambda target: target.update({"files": []})),
        ]
        for document in cases:
            with self.subTest(document=document):
                with self.assertRaises(DownloadError) as ctx:
                    runtime_manifest_from_document(document)
                self.assertEqual(ctx.exception.code, "RUNTIME_MANIFEST_INVALID")

    def test_config_manifest_declares_a_win_x64_target_with_public_sources(self):
        manifest = load_runtime_manifest(ROOT / "config" / "runtime_manifest.json")
        self.assertEqual(manifest.available_platforms(), ("win-x64",))
        target = manifest.select("win-x64")
        self.assertEqual(target.python_executable, "python.exe")
        self.assertGreater(len(target.files), 1000)
        self.assertEqual(
            target.archive.urls,
            (
                "https://www.modelscope.cn/datasets/sc-Mars/knowu-runtime/resolve/master/knowu-runtime-5.0.0-win-x64.zip",
                "https://github.com/sc-Mars/dsh-KnowU/releases/download/v5.0.0/knowu-runtime-5.0.0-win-x64.zip",
            ),
        )
        with self.assertRaises(DownloadError) as ctx:
            manifest.select("plan9-x64")
        self.assertEqual(ctx.exception.code, "RUNTIME_PLATFORM_UNSUPPORTED")
        text = (ROOT / "config" / "runtime_manifest.json").read_text(encoding="utf-8")
        self.assertNotIn("D:/", text)
        self.assertNotIn("D:\\\\", text)
        self.assertNotIn("127.0.0.1", text)


if __name__ == "__main__":
    unittest.main()
