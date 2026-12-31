"""Portable runtime first-boot provisioning into a version-isolated private directory.

Flow: disk precheck -> whitelisted archive download (multi-source) -> archive
size/SHA-256 verification -> archive member-list validation against the manifest
(no extra/missing/unsafe members) -> staging extraction -> per-file size/SHA-256
verification -> atomic rename to ``<install_root>/<version>/``. Existing versions
are never upgraded, modified in place, or removed (invalid copies are quarantined).
"""

from __future__ import annotations

import os
import shutil
import tarfile
import time
import uuid
import zipfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

from m5_platform.artifacts import ArtifactSpec, ArtifactVerificationError, ArtifactVerifier, validate_relative_target
from m5_platform.download import (
    DownloadError,
    DownloadPolicy,
    FileLock,
    NoticeResult,
    NoticeStore,
    RuntimeManifest,
    RuntimeTarget,
    atomic_write_json,
    default_platform_tag,
    fetch_file,
    move_to_quarantine,
    precheck_disk_space,
    read_json_object,
    utc_now_iso,
)

_INSTALL_MARKER = "runtime-install.json"


@dataclass(frozen=True)
class RuntimeInstallation:
    manifest_version: str
    platform: str
    version: str
    root: Path
    python_executable: Path
    archive_sha256: str
    files_verified: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "manifest_version": self.manifest_version,
            "platform": self.platform,
            "version": self.version,
            "root": str(self.root),
            "python_executable": str(self.python_executable),
            "archive_sha256": self.archive_sha256,
            "files_verified": self.files_verified,
        }


def _normalize_member_name(name: str) -> str:
    if not isinstance(name, str) or not name or "\\" in name:
        raise DownloadError("RUNTIME_ARCHIVE_UNSAFE_MEMBER", "运行时归档包含非法成员路径", details={"member": name})
    try:
        normalized = validate_relative_target(name)
    except ArtifactVerificationError as exc:
        raise DownloadError("RUNTIME_ARCHIVE_UNSAFE_MEMBER", exc.message, details={"member": name}) from exc
    if normalized != name:
        raise DownloadError("RUNTIME_ARCHIVE_UNSAFE_MEMBER", "运行时归档成员路径必须已规范化", details={"member": name})
    return normalized


def _list_zip_files(archive_path: Path) -> tuple[str, ...]:
    try:
        with zipfile.ZipFile(archive_path) as archive:
            return tuple(
                info.filename
                for info in archive.infolist()
                if not info.is_dir()
            )
    except (OSError, zipfile.BadZipFile) as exc:
        raise DownloadError("RUNTIME_ARCHIVE_INVALID", "运行时 zip 归档无法读取", details={"error": type(exc).__name__}) from exc


def _list_tar_files(archive_path: Path) -> tuple[str, ...]:
    try:
        with tarfile.open(archive_path, "r:gz") as archive:
            names: list[str] = []
            for member in archive.getmembers():
                if member.isdir():
                    continue
                if not member.isfile():
                    raise DownloadError(
                        "RUNTIME_ARCHIVE_UNSAFE_MEMBER",
                        "运行时归档只允许普通文件与目录，拒绝链接或设备条目",
                        details={"member": member.name},
                    )
                names.append(member.name)
            return tuple(names)
    except DownloadError:
        raise
    except (OSError, tarfile.TarError) as exc:
        raise DownloadError("RUNTIME_ARCHIVE_INVALID", "运行时 tar.gz 归档无法读取", details={"error": type(exc).__name__}) from exc


def _inspect_archive(archive_path: Path, archive_format: str, expected_paths: tuple[str, ...]) -> None:
    names = _list_zip_files(archive_path) if archive_format == "zip" else _list_tar_files(archive_path)
    checked: list[str] = []
    for name in names:
        checked.append(_normalize_member_name(name))
    if len(checked) != len(set(checked)):
        raise DownloadError("RUNTIME_ARCHIVE_MEMBER_DUPLICATE", "运行时归档包含重复文件成员")
    found = set(checked)
    expected = set(expected_paths)
    extra = sorted(found - expected)
    if extra:
        raise DownloadError(
            "RUNTIME_ARCHIVE_EXTRA_MEMBER",
            f"运行时归档包含清单外成员：{extra}",
            details={"extra": extra},
        )
    missing = sorted(expected - found)
    if missing:
        raise DownloadError(
            "RUNTIME_ARCHIVE_MISSING_MEMBER",
            f"运行时归档缺少清单内成员：{missing}",
            details={"missing": missing},
        )


def _extract_zip(archive_path: Path, target: RuntimeTarget, staging: Path, verifier: ArtifactVerifier) -> None:
    try:
        with zipfile.ZipFile(archive_path) as archive:
            mapping = {info.filename: info for info in archive.infolist() if not info.is_dir()}
            for spec in target.files:
                info = mapping.get(spec.relative_path)
                if info is None:
                    raise DownloadError("RUNTIME_ARCHIVE_MISSING_MEMBER", f"运行时归档缺少成员：{spec.relative_path}")
                destination = verifier.target_path(spec.relative_path)
                destination.parent.mkdir(parents=True, exist_ok=True)
                with archive.open(info) as source, destination.open("wb") as sink:
                    shutil.copyfileobj(source, sink)
    except DownloadError:
        raise
    except (OSError, zipfile.BadZipFile) as exc:
        raise DownloadError("RUNTIME_ARCHIVE_INVALID", "运行时 zip 归档解包失败", details={"error": type(exc).__name__}) from exc


def _extract_tar(archive_path: Path, target: RuntimeTarget, staging: Path, verifier: ArtifactVerifier) -> None:
    try:
        with tarfile.open(archive_path, "r:gz") as archive:
            mapping = {member.name: member for member in archive.getmembers() if not member.isdir()}
            for spec in target.files:
                member = mapping.get(spec.relative_path)
                if member is None:
                    raise DownloadError("RUNTIME_ARCHIVE_MISSING_MEMBER", f"运行时归档缺少成员：{spec.relative_path}")
                source = archive.extractfile(member)
                if source is None:
                    raise DownloadError("RUNTIME_ARCHIVE_UNSAFE_MEMBER", f"运行时归档成员无法读取：{spec.relative_path}")
                destination = verifier.target_path(spec.relative_path)
                destination.parent.mkdir(parents=True, exist_ok=True)
                with source, destination.open("wb") as sink:
                    shutil.copyfileobj(source, sink)
    except DownloadError:
        raise
    except (OSError, tarfile.TarError) as exc:
        raise DownloadError("RUNTIME_ARCHIVE_INVALID", "运行时 tar.gz 归档解包失败", details={"error": type(exc).__name__}) from exc


class RuntimeProvisioner:
    """Ensures exactly the manifest's runtime version is installed and verified."""

    def __init__(
        self,
        install_root: str | Path,
        manifest: RuntimeManifest,
        policy: DownloadPolicy,
        *,
        platform_tag: str | None = None,
        notice_store: NoticeStore | None = None,
        sleep_fn: Callable[[float], None] | None = None,
        usage_fn: Callable[[Any], Any] | None = None,
    ) -> None:
        self._install_root = Path(install_root)
        self._manifest = manifest
        self._policy = policy
        self._platform_tag = platform_tag if platform_tag is not None else default_platform_tag()
        self._state_dir = self._install_root / ".knowu-state"
        self._quarantine_root = self._install_root / ".knowu-quarantine"
        self._locks_dir = self._install_root / ".knowu-locks"
        self._notice_store = notice_store if notice_store is not None else NoticeStore(self._state_dir)
        self._sleep_fn = sleep_fn if sleep_fn is not None else time.sleep
        self._usage_fn = usage_fn if usage_fn is not None else shutil.disk_usage

    @property
    def platform_tag(self) -> str:
        return self._platform_tag

    @property
    def manifest_version(self) -> str:
        return self._manifest.manifest_version

    @property
    def install_root(self) -> Path:
        return self._install_root

    def network_exception_notice(self, *, mark_shown: bool = False) -> NoticeResult:
        return self._notice_store.network_exception_notice(mark_shown=mark_shown)

    def show_network_exception_notice(self) -> NoticeResult:
        return self._notice_store.show_network_exception_notice()

    def _inspect_installed(self, version_dir: Path, target: RuntimeTarget) -> RuntimeInstallation | None:
        marker = read_json_object(version_dir / _INSTALL_MARKER)
        if marker is None:
            return None
        if (
            marker.get("schema_version") != 1
            or marker.get("manifest_version") != self._manifest.manifest_version
            or marker.get("platform") != target.platform
            or marker.get("version") != target.version
            or marker.get("archive_sha256") != target.archive.sha256
            or marker.get("python_executable") != target.python_executable
            or marker.get("files_verified") != len(target.files)
        ):
            return None
        verifier = ArtifactVerifier(version_dir)
        for spec in target.files:
            try:
                verifier.verify(spec)
            except ArtifactVerificationError:
                return None
        python_executable = verifier.target_path(target.python_executable)
        return RuntimeInstallation(
            manifest_version=self._manifest.manifest_version,
            platform=target.platform,
            version=target.version,
            root=version_dir,
            python_executable=python_executable,
            archive_sha256=target.archive.sha256,
            files_verified=len(target.files),
        )

    def ensure_installed(self) -> RuntimeInstallation:
        target = self._manifest.select(self._platform_tag)
        version_dir = self._install_root / target.version
        lock_path = self._locks_dir / f"{target.version}.{target.platform}.install.lock"
        with FileLock(lock_path, self._policy.lock_timeout_ms, self._policy.lock_poll_ms):
            installed = self._inspect_installed(version_dir, target)
            if installed is not None:
                return installed
            if version_dir.exists():
                move_to_quarantine(
                    version_dir,
                    self._quarantine_root,
                    relative_hint=f"runtime-{target.version}-invalid",
                )
            return self._install_target(target, version_dir)

    def _install_target(self, target: RuntimeTarget, version_dir: Path) -> RuntimeInstallation:
        required = target.archive.size + target.total_extracted_bytes
        self._install_root.mkdir(parents=True, exist_ok=True)
        precheck_disk_space(
            self._install_root,
            required,
            self._policy.disk_reserve_bytes,
            usage_fn=self._usage_fn,
        )
        downloads_root = self._install_root / ".downloads"
        archive_relative = f"archives/{target.version}-{target.archive.sha256}/{target.archive.name}"
        fetch_spec = ArtifactSpec(archive_relative, target.archive.size, target.archive.sha256)
        try:
            outcome = fetch_file(
                target.archive.urls,
                fetch_spec,
                downloads_root,
                self._policy,
                quarantine_root=self._quarantine_root,
                lock_root=self._locks_dir,
                sleep_fn=self._sleep_fn,
            )
        except DownloadError:
            raise
        except OSError as exc:
            raise DownloadError(
                "RUNTIME_INSTALL_FAILED",
                "运行时归档下载落盘失败",
                details={"error": type(exc).__name__, "version": target.version},
            ) from exc
        archive_path = Path(outcome.target)
        try:
            ArtifactVerifier(downloads_root).verify(fetch_spec)
        except ArtifactVerificationError as exc:
            raise DownloadError(
                "RUNTIME_ARCHIVE_VERIFY_FAILED",
                "运行时归档大小或 SHA-256 校验失败",
                details=dict(exc.details),
            ) from exc
        _inspect_archive(archive_path, target.archive.format, target.file_paths())
        staging_root = self._install_root / ".staging"
        staging = staging_root / f"{target.version}-{uuid.uuid4().hex}"
        staging.mkdir(parents=True, exist_ok=False)
        verifier = ArtifactVerifier(staging)
        try:
            if target.archive.format == "zip":
                _extract_zip(archive_path, target, staging, verifier)
            else:
                _extract_tar(archive_path, target, staging, verifier)
            for spec in target.files:
                verifier.verify(spec)
            marker = {
                "schema_version": 1,
                "manifest_version": self._manifest.manifest_version,
                "platform": target.platform,
                "version": target.version,
                "archive_sha256": target.archive.sha256,
                "archive_size": target.archive.size,
                "python_executable": target.python_executable,
                "files_verified": len(target.files),
                "installed_at": utc_now_iso(),
            }
            atomic_write_json(staging / _INSTALL_MARKER, marker)
            os.rename(staging, version_dir)
        except ArtifactVerificationError as exc:
            move_to_quarantine(staging, self._quarantine_root, relative_hint=f"staging-{target.version}")
            raise DownloadError(
                "RUNTIME_FILE_VERIFICATION_FAILED",
                "运行时解包后的文件未通过大小或 SHA-256 校验",
                details=dict(exc.details),
            ) from exc
        except DownloadError:
            if staging.exists():
                move_to_quarantine(staging, self._quarantine_root, relative_hint=f"staging-{target.version}")
            raise
        except OSError as exc:
            if staging.exists():
                move_to_quarantine(staging, self._quarantine_root, relative_hint=f"staging-{target.version}")
            raise DownloadError(
                "RUNTIME_INSTALL_FAILED",
                "运行时安装落盘失败",
                details={"error": type(exc).__name__, "version": target.version},
            ) from exc
        installed = self._inspect_installed(version_dir, target)
        if installed is None:
            raise DownloadError(
                "RUNTIME_INSTALL_FAILED",
                "运行时安装完成但回读校验未通过",
                details={"version": target.version},
            )
        return installed
