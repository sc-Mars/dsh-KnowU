import hashlib
import tempfile
import unittest
from pathlib import Path

from m5_platform.artifacts import (
    ArtifactSpec,
    ArtifactVerificationError,
    ArtifactVerifier,
    validate_relative_target,
)


class ArtifactManifestTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="knowu-artifacts-")
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.payload = b"knowu-model-bytes"
        self.sha256 = hashlib.sha256(self.payload).hexdigest()

    def write(self, relative_path, data=None):
        target = self.root / relative_path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(self.payload if data is None else data)
        return target

    def test_relative_target_validation(self):
        self.assertEqual(validate_relative_target("model/onnx/tokenizer.json"), "model/onnx/tokenizer.json")
        for path in ("/abs/path", "../escape", "a/../b", "a\\b", "C:/x", ""):
            with self.subTest(path=path):
                with self.assertRaises(ArtifactVerificationError):
                    validate_relative_target(path)

    def test_artifact_spec_validates_size_and_sha_format(self):
        spec = ArtifactSpec("model.bin", len(self.payload), self.sha256)
        self.assertEqual(spec.relative_path, "model.bin")
        with self.assertRaises(ArtifactVerificationError):
            ArtifactSpec("model.bin", -1, self.sha256)
        with self.assertRaises(ArtifactVerificationError):
            ArtifactSpec("model.bin", len(self.payload), "A" * 64)
        with self.assertRaises(ArtifactVerificationError):
            ArtifactSpec("model.bin", len(self.payload), "abc")
        with self.assertRaises(ArtifactVerificationError):
            ArtifactSpec("../model.bin", len(self.payload), self.sha256)

    def test_verify_accepts_matching_file(self):
        self.write("model/weights.bin")
        verifier = ArtifactVerifier(self.root)
        spec = ArtifactSpec("model/weights.bin", len(self.payload), self.sha256)
        self.assertIsNone(verifier.verify(spec))
        self.assertEqual(verifier.target_path("model/weights.bin"), (self.root / "model/weights.bin").resolve())

    def test_verify_rejects_missing_size_and_hash_mismatch(self):
        verifier = ArtifactVerifier(self.root)
        missing = ArtifactSpec("model/missing.bin", len(self.payload), self.sha256)
        with self.assertRaises(ArtifactVerificationError) as ctx:
            verifier.verify(missing)
        self.assertEqual(ctx.exception.code, "ARTIFACT_MISSING")

        self.write("model/size.bin")
        with self.assertRaises(ArtifactVerificationError) as ctx:
            verifier.verify(ArtifactSpec("model/size.bin", len(self.payload) + 1, self.sha256))
        self.assertEqual(ctx.exception.code, "ARTIFACT_SIZE_MISMATCH")

        self.write("model/hash.bin")
        wrong_hash = hashlib.sha256(b"other").hexdigest()
        with self.assertRaises(ArtifactVerificationError) as ctx:
            verifier.verify(ArtifactSpec("model/hash.bin", len(self.payload), wrong_hash))
        self.assertEqual(ctx.exception.code, "ARTIFACT_SHA256_MISMATCH")
        self.assertEqual(ctx.exception.details["expected"], wrong_hash)

    def test_target_path_stays_under_root_even_for_symlinked_parent(self):
        outside = Path(self._tmp.name).parent / "knowu-outside-target.txt"
        outside.write_text("outside", encoding="utf-8")
        self.addCleanup(lambda: outside.unlink() if outside.exists() else None)
        link = self.root / "linked.bin"
        try:
            link.symlink_to(outside)
        except (OSError, NotImplementedError):
            self.skipTest("symlink creation not permitted on this host")
        verifier = ArtifactVerifier(self.root)
        with self.assertRaises(ArtifactVerificationError) as ctx:
            verifier.target_path("linked.bin")
        self.assertEqual(ctx.exception.code, "ARTIFACT_PATH_ESCAPE")
