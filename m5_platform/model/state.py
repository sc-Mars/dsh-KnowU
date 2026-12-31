"""Model-layer value objects and the injectable loading/probe port."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol

from common.diagnostics import KnowUError

from m5_platform.download import DownloadPolicy, ModelManifest

STATE_ABSENT = "absent"
STATE_WARMING = "warming"
STATE_READY = "ready"
STATE_FAILED = "failed"


class ModelLoadError(KnowUError):
    """Structured model loading/inference-probe failure (never a fake ready)."""

    def __init__(
        self,
        code: str,
        message: str,
        *,
        retryable: bool = True,
        details: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(code, message, details=details)
        self.retryable = bool(retryable)


class ModelRuntimePort(Protocol):
    """Injected concrete loader + inference probe (real runtime supplied by packaging)."""

    def load(self, model_dir: Path, manifest: ModelManifest) -> None: ...

    def probe(self) -> None: ...


class NullModelRuntime:
    """V1 default when no concrete loader is injected: honest failure, never ready."""

    def load(self, model_dir: Path, manifest: ModelManifest) -> None:
        raise ModelLoadError(
            "embedding_load_failed",
            "当前运行环境未注入模型加载器；模型文件已校验，但不会标记为 ready",
            retryable=True,
        )

    def probe(self) -> None:
        raise ModelLoadError("embedding_load_failed", "当前运行环境未注入模型推理探针", retryable=True)


@dataclass(frozen=True)
class ModelSettings:
    model_id: str
    revision: str
    precision: str
    dim: int
    manifest_path: Path
    install_root: Path
    policy: DownloadPolicy
    state_dir: Path | None = None


@dataclass(frozen=True)
class SemanticAvailability:
    """Degradation decision consumed by retrieval; keyword path never waits on downloads."""

    usable: bool
    reason_code: str | None


@dataclass(frozen=True)
class ModelStatus:
    state: str
    warmup: str
    model_ready: bool
    model_id: str
    revision: str
    precision: str
    dim: int
    verified_files: int
    total_files: int
    bytes_verified: int
    bytes_total: int
    downloaded_bytes: int
    reason_code: str | None
    reason_message: str
    retryable: bool
    auto_download: bool
    updated_at: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": 1,
            "state": self.state,
            "warmup": self.warmup,
            "model_ready": self.model_ready,
            "model_id": self.model_id,
            "revision": self.revision,
            "precision": self.precision,
            "dim": self.dim,
            "verified_files": self.verified_files,
            "total_files": self.total_files,
            "bytes_verified": self.bytes_verified,
            "bytes_total": self.bytes_total,
            "downloaded_bytes": self.downloaded_bytes,
            "reason_code": self.reason_code,
            "reason_message": self.reason_message,
            "retryable": self.retryable,
            "auto_download": self.auto_download,
            "updated_at": self.updated_at,
        }
