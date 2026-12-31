"""Manifest-driven artifact path safety, size and SHA-256 verification.

component_id: m5_platform.artifacts
change_reason: 管理模型与便携运行时清单条目的相对路径安全、大小与哈希校验。
"""

from .verification import (
    ArtifactSpec,
    ArtifactVerificationError,
    ArtifactVerifier,
    validate_relative_target,
)

__all__ = [
    "ArtifactSpec",
    "ArtifactVerificationError",
    "ArtifactVerifier",
    "validate_relative_target",
]
