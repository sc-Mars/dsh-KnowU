"""Pure verification helpers for whitelist-driven model/runtime downloads.

No network client lives here: the download pipeline owns fetching. This component
only answers "is this manifest entry safe and does this file match it?".
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

from common.diagnostics import KnowUError

_SHA256_HEX_LENGTH = 64
_HEX_DIGITS = frozenset("0123456789abcdef")
_HASH_CHUNK_BYTES = 1024 * 1024


class ArtifactVerificationError(KnowUError):
    """Structured artifact manifest/verification error."""


def validate_relative_target(relative_path: str) -> str:
    """Validate a manifest-relative POSIX path (no absolute paths, drives or '..')."""

    if not isinstance(relative_path, str) or not relative_path:
        raise ArtifactVerificationError(
            "ARTIFACT_MANIFEST_INVALID",
            "清单条目路径必须是非空字符串",
            details={"path": relative_path},
        )
    if "\\" in relative_path or ":" in relative_path:
        raise ArtifactVerificationError(
            "ARTIFACT_PATH_INVALID",
            f"清单条目路径必须是相对 POSIX 路径：{relative_path!r}",
            details={"path": relative_path},
        )
    candidate = PurePosixPath(relative_path)
    if candidate.is_absolute() or any(part in ("", ".", "..") for part in candidate.parts):
        raise ArtifactVerificationError(
            "ARTIFACT_PATH_INVALID",
            f"清单条目路径不得为绝对路径或含 . / ..：{relative_path!r}",
            details={"path": relative_path},
        )
    return candidate.as_posix()


@dataclass(frozen=True)
class ArtifactSpec:
    """One manifest entry: relative path, byte size and SHA-256."""

    relative_path: str
    size: int
    sha256: str

    def __post_init__(self) -> None:
        validate_relative_target(self.relative_path)
        if not isinstance(self.size, int) or isinstance(self.size, bool) or self.size < 0:
            raise ArtifactVerificationError(
                "ARTIFACT_MANIFEST_INVALID",
                "清单条目 size 必须是非负整数",
                details={"path": self.relative_path, "size": self.size},
            )
        if (
            not isinstance(self.sha256, str)
            or len(self.sha256) != _SHA256_HEX_LENGTH
            or any(char not in _HEX_DIGITS for char in self.sha256)
        ):
            raise ArtifactVerificationError(
                "ARTIFACT_MANIFEST_INVALID",
                "清单条目 sha256 必须是 64 位小写十六进制",
                details={"path": self.relative_path, "sha256": self.sha256},
            )


class ArtifactVerifier:
    """Resolve manifest paths under a target root and verify bytes on disk."""

    def __init__(self, root: str | Path) -> None:
        self._root = Path(root)

    def target_path(self, relative_path: str) -> Path:
        normalized = validate_relative_target(relative_path)
        root = self._root.resolve()
        target = (root / normalized).resolve()
        if not target.is_relative_to(root) or target == root:
            raise ArtifactVerificationError(
                "ARTIFACT_PATH_ESCAPE",
                f"清单条目解析后越出目标根目录：{relative_path!r}",
                details={"path": relative_path},
            )
        return target

    def verify(self, spec: ArtifactSpec) -> None:
        target = self.target_path(spec.relative_path)
        if not target.is_file():
            raise ArtifactVerificationError(
                "ARTIFACT_MISSING",
                f"制品文件不存在：{spec.relative_path}",
                details={"path": spec.relative_path},
            )
        actual_size = target.stat().st_size
        if actual_size != spec.size:
            raise ArtifactVerificationError(
                "ARTIFACT_SIZE_MISMATCH",
                f"制品大小不匹配：{spec.relative_path}",
                details={"path": spec.relative_path, "expected": spec.size, "actual": actual_size},
            )
        digest = hashlib.sha256()
        with target.open("rb") as handle:
            while True:
                chunk = handle.read(_HASH_CHUNK_BYTES)
                if not chunk:
                    break
                digest.update(chunk)
        actual_sha256 = digest.hexdigest()
        if actual_sha256 != spec.sha256:
            raise ArtifactVerificationError(
                "ARTIFACT_SHA256_MISMATCH",
                f"制品 SHA-256 不匹配：{spec.relative_path}",
                details={"path": spec.relative_path, "expected": spec.sha256, "actual": actual_sha256},
            )
