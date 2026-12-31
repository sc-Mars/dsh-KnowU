import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from m5_platform.download import (
    DOWNLOAD_USER_AGENT,
    DownloadError,
    load_runtime_manifest,
    runtime_manifest_from_document,
)
from m5_platform.runtime import RuntimeProvisioner
from tests.m5_platform.support import (
    LocalHTTPServer,
    build_tar_gz,
    build_zip,
    make_policy,
    runtime_tarball,
    sha256_hex,
)

ROOT = Path(__file__).resolve().parents[2]
PLATFORM = "test-os-x64"


class RuntimeProvisionerTests(unittest.TestCase):
    def setUp(self):
        self.server = LocalHTTPServer().start()
        self.addCleanup(self.server.stop)
        self._tmp = tempfile.TemporaryDirectory(prefix="knowu-runtime-")
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.install_root = self.root / "runtime"
        self.files = {
            "python/python.exe": b"fake-python-interpreter",
            "lib/site.py": b"print('site')",
        }
        self.archive = build_zip(self.files)
        self.server.state.add_file("/runtime.zip", self.archive)
        self.policy = make_policy([self.server.base_url])

    def _manifest(self, **overrides):
        values = dict(
            archive_name="runtime.zip",
            archive_format="zip",
            archive_bytes=self.archive,
            files=self.files,
            version="3.12.7-1",
            platform_tag=PLATFORM,
            urls=[self.server.base_url + "/runtime.zip"],
            mirrors=[],
        )
        values.update(overrides)
        return runtime_manifest_from_document(runtime_tarball(**values))

    def _provisioner(self, manifest=None, **overrides):
        values = dict(
            install_root=self.install_root,
            manifest=manifest or self._manifest(),
            policy=self.policy,
            platform_tag=PLATFORM,
        )
        values.update(overrides)
        return RuntimeProvisioner(**values)

    def test_installs_versioned_runtime_verifies_files_and_reuses_it(self):
        provisioner = self._provisioner()
        installation = provisioner.ensure_installed()
        self.assertEqual(installation.root, self.install_root / "3.12.7-1")
        # ArtifactVerifier resolves paths (on Windows this expands 8.3 short
        # names such as RUNNER~1), so compare the resolved interpreter path.
        self.assertEqual(
            installation.python_executable,
            (installation.root / "python" / "python.exe").resolve(),
        )
        self.assertEqual(installation.python_executable.read_bytes(), self.files["python/python.exe"])
        self.assertEqual((installation.root / "lib" / "site.py").read_bytes(), self.files["lib/site.py"])
        self.assertEqual(installation.platform, PLATFORM)
        self.assertEqual(installation.version, "3.12.7-1")
        self.assertEqual(installation.files_verified, 2)
        marker = json.loads((installation.root / "runtime-install.json").read_text(encoding="utf-8"))
        self.assertEqual(marker["schema_version"], 1)
        self.assertEqual(marker["archive_sha256"], sha256_hex(self.archive))
        self.assertEqual(marker["python_executable"], "python/python.exe")
        self.assertEqual(marker["files_verified"], 2)
        self.assertEqual(self.server.state.request_count(), 1)
        self.assertEqual(self.server.state.requests[0]["path"], "/runtime.zip")
        self.assertEqual(self.server.state.requests[0]["query"], "")
        self.assertEqual(set(self.server.state.requests[0]["headers"]), {"host", "accept-encoding", "user-agent"})
        self.assertEqual(self.server.state.requests[0]["headers"]["user-agent"], DOWNLOAD_USER_AGENT)

        again = provisioner.ensure_installed()
        self.assertEqual(again.root, installation.root)
        self.assertEqual(self.server.state.request_count(), 1)

    def test_versions_are_isolated_and_old_version_is_not_touched_or_auto_upgraded(self):
        first = self._provisioner().ensure_installed()
        first_marker = (first.root / "runtime-install.json").read_bytes()
        files_v2 = {"python/python.exe": b"fake-python-two", "lib/site.py": b"print('site2')"}
        archive_v2 = build_zip(files_v2)
        self.server.state.add_file("/runtime-v2.zip", archive_v2)
        manifest_v2 = self._manifest(
            archive_bytes=archive_v2,
            files=files_v2,
            version="3.12.8-2",
            urls=[self.server.base_url + "/runtime-v2.zip"],
        )
        second = self._provisioner(manifest=manifest_v2).ensure_installed()
        self.assertEqual(second.root, self.install_root / "3.12.8-2")
        self.assertEqual((second.root / "python" / "python.exe").read_bytes(), b"fake-python-two")
        self.assertEqual(first.root.is_dir(), True)
        self.assertEqual((first.root / "runtime-install.json").read_bytes(), first_marker)
        self.assertEqual((first.root / "python" / "python.exe").read_bytes(), self.files["python/python.exe"])
        self.assertEqual(self.server.state.request_count(), 2)

        repeated_first = self._provisioner().ensure_installed()
        self.assertEqual(repeated_first.root, first.root)
        self.assertEqual(self.server.state.request_count(), 2)
        self.assertEqual(sorted(path.name for path in self.install_root.iterdir() if path.is_dir() and not path.name.startswith(".")), ["3.12.7-1", "3.12.8-2"])

    def test_archive_hash_mismatch_is_rejected_before_extraction(self):
        wrong = "0" * 64
        manifest = self._manifest(archive_sha256=wrong)
        with self.assertRaises(DownloadError) as ctx:
            self._provisioner(manifest=manifest).ensure_installed()
        self.assertEqual(ctx.exception.code, "DOWNLOAD_FAILED")
        self.assertEqual(ctx.exception.details["last_error_code"], "ARTIFACT_SHA256_MISMATCH")
        self.assertFalse((self.install_root / "3.12.7-1").exists())
        staging = self.install_root / ".staging"
        self.assertFalse(staging.exists() and any(staging.rglob("*")))
        self.assertTrue(any(self.install_root.rglob("*.part")))

    def test_archive_with_extra_member_is_rejected_before_extraction(self):
        extra_files = dict(self.files)
        extra_files["onnx/model.onnx"] = b"onnx-extra"
        archive_with_extra = build_zip(extra_files)
        self.server.state.add_file("/runtime-extra.zip", archive_with_extra)
        manifest = self._manifest(
            archive_bytes=archive_with_extra,
            urls=[self.server.base_url + "/runtime-extra.zip"],
        )
        with self.assertRaises(DownloadError) as ctx:
            self._provisioner(manifest=manifest).ensure_installed()
        self.assertEqual(ctx.exception.code, "RUNTIME_ARCHIVE_EXTRA_MEMBER")
        self.assertEqual(ctx.exception.details["extra"], ["onnx/model.onnx"])
        self.assertFalse((self.install_root / "3.12.7-1").exists())
        staging = self.install_root / ".staging"
        self.assertFalse(staging.exists() and any(staging.rglob("*")))

    def test_archive_with_missing_member_is_rejected(self):
        partial = build_zip({"python/python.exe": self.files["python/python.exe"]})
        self.server.state.add_file("/runtime-missing.zip", partial)
        manifest = self._manifest(
            archive_bytes=partial,
            urls=[self.server.base_url + "/runtime-missing.zip"],
        )
        with self.assertRaises(DownloadError) as ctx:
            self._provisioner(manifest=manifest).ensure_installed()
        self.assertEqual(ctx.exception.code, "RUNTIME_ARCHIVE_MISSING_MEMBER")
        self.assertEqual(ctx.exception.details["missing"], ["lib/site.py"])
        self.assertFalse((self.install_root / "3.12.7-1").exists())

    def test_archive_with_path_traversal_member_is_rejected(self):
        evil_files = dict(self.files)
        evil_files["../escape.txt"] = b"evil"
        evil_archive = build_zip(evil_files)
        self.server.state.add_file("/runtime-evil.zip", evil_archive)
        manifest = self._manifest(
            archive_bytes=evil_archive,
            urls=[self.server.base_url + "/runtime-evil.zip"],
        )
        with self.assertRaises(DownloadError) as ctx:
            self._provisioner(manifest=manifest).ensure_installed()
        self.assertEqual(ctx.exception.code, "RUNTIME_ARCHIVE_UNSAFE_MEMBER")
        self.assertFalse((self.root / "escape.txt").exists())
        self.assertFalse((self.install_root / "3.12.7-1").exists())

    def test_tar_gz_symlink_is_rejected_and_valid_tar_gz_installs(self):
        tar_bytes = build_tar_gz(self.files)
        self.server.state.add_file("/runtime.tar.gz", tar_bytes)
        manifest = self._manifest(
            archive_name="runtime.tar.gz",
            archive_format="tar.gz",
            archive_bytes=tar_bytes,
            urls=[self.server.base_url + "/runtime.tar.gz"],
        )
        installed = self._provisioner(manifest=manifest).ensure_installed()
        self.assertEqual(installed.root, self.install_root / "3.12.7-1")
        self.assertEqual(installed.python_executable.read_bytes(), self.files["python/python.exe"])

        linked_bytes = build_tar_gz(self.files, symlinks={"link": "python/python.exe"})
        self.server.state.add_file("/runtime-link.tar.gz", linked_bytes)
        linked_manifest = self._manifest(
            archive_name="runtime-link.tar.gz",
            archive_format="tar.gz",
            archive_bytes=linked_bytes,
            version="3.12.7-2",
            urls=[self.server.base_url + "/runtime-link.tar.gz"],
        )
        with self.assertRaises(DownloadError) as ctx:
            self._provisioner(manifest=linked_manifest).ensure_installed()
        self.assertEqual(ctx.exception.code, "RUNTIME_ARCHIVE_UNSAFE_MEMBER")
        self.assertFalse((self.install_root / "3.12.7-2").exists())

    def test_corrupted_installed_file_is_quarantined_and_reinstalled(self):
        installation = self._provisioner().ensure_installed()
        (installation.root / "lib" / "site.py").write_bytes(b"tampered")
        repaired = self._provisioner().ensure_installed()
        self.assertEqual(repaired.root, installation.root)
        self.assertEqual((repaired.root / "lib" / "site.py").read_bytes(), self.files["lib/site.py"])
        # The previously verified archive is re-verified and reused without another outbound request.
        self.assertEqual(self.server.state.request_count(), 1)
        quarantined = [path for path in (self.install_root / ".knowu-quarantine").rglob("runtime-install.json")]
        self.assertTrue(quarantined)

    def test_disk_precheck_blocks_before_download(self):
        provisioner = self._provisioner(usage_fn=lambda anchor: SimpleNamespace(free=10))
        with self.assertRaises(DownloadError) as ctx:
            provisioner.ensure_installed()
        self.assertEqual(ctx.exception.code, "DISK_SPACE_INSUFFICIENT")
        self.assertEqual(ctx.exception.details["required_bytes"], len(self.archive) + sum(len(data) for data in self.files.values()))
        self.assertEqual(self.server.state.request_count(), 0)
        self.assertFalse((self.install_root / "3.12.7-1").exists())

    def test_mirror_fallback_installs_from_second_source(self):
        mirror = LocalHTTPServer().start()
        self.addCleanup(mirror.stop)
        mirror.state.add_file("/runtime.zip", self.archive)
        manifest = self._manifest(
            archive_bytes=self.archive,
            urls=[self.server.base_url + "/missing.zip"],
            mirrors=[mirror.base_url + "/runtime.zip"],
        )
        installation = self._provisioner(manifest=manifest).ensure_installed()
        self.assertEqual(installation.version, "3.12.7-1")
        self.assertEqual(len(self.server.state.requests_for("/missing.zip")), 1)
        self.assertEqual(len(mirror.state.requests_for("/runtime.zip")), 1)

    def test_unsupported_platform_is_reported_and_notice_is_shown_once(self):
        manifest = load_runtime_manifest(ROOT / "config" / "runtime_manifest.json")
        provisioner = self._provisioner(
            manifest=manifest,
            policy=self.policy,
            platform_tag="plan9-x64",
        )
        with self.assertRaises(DownloadError) as ctx:
            provisioner.ensure_installed()
        self.assertEqual(ctx.exception.code, "RUNTIME_PLATFORM_UNSUPPORTED")
        first = provisioner.show_network_exception_notice()
        self.assertTrue(first.first_time)
        self.assertIn("联网", first.text)
        self.assertFalse(provisioner.network_exception_notice().first_time)


if __name__ == "__main__":
    unittest.main()
