"""Whitelist-driven downloads, manifest validation, locks and loopback transport.

component_id: m5_platform.download
change_reason: 管理模型与便携运行时的白名单分发源下载管线：清单与策略、多源回退、断点续传、同目标锁、有界重试、磁盘预检、逐文件校验与回环健康探针。
"""

from .disk import DiskSpaceReport, precheck_disk_space
from .errors import DownloadError
from .fsutil import (
    atomic_write_json,
    atomic_write_text,
    move_to_quarantine,
    quarantine_extra_files,
    read_json_object,
    unique_run_id,
    utc_now_iso,
)
from .http_health import HealthProbe, probe_engine_health
from .locks import FileLock
from .manifest import (
    ModelManifest,
    RuntimeArchive,
    RuntimeManifest,
    RuntimeTarget,
    build_model_file_urls,
    default_platform_tag,
    load_model_manifest,
    load_runtime_manifest,
    model_manifest_from_document,
    runtime_manifest_from_document,
)
from .notices import NETWORK_EXCEPTION_NOTICE, NoticeResult, NoticeStore
from .policy import (
    DOWNLOAD_USER_AGENT,
    MAX_REDIRECT_HOPS,
    DownloadPolicy,
    download_policy_from_store,
    ms_to_seconds,
    redirect_host_allowed,
    validate_download_source_url,
    validate_source_url,
)
from .transfer import DownloadOutcome, DownloadReport, download_files, fetch_file

__all__ = [
    "DiskSpaceReport",
    "DOWNLOAD_USER_AGENT",
    "DownloadError",
    "DownloadOutcome",
    "DownloadPolicy",
    "DownloadReport",
    "FileLock",
    "HealthProbe",
    "MAX_REDIRECT_HOPS",
    "ModelManifest",
    "NETWORK_EXCEPTION_NOTICE",
    "NoticeResult",
    "NoticeStore",
    "RuntimeArchive",
    "RuntimeManifest",
    "RuntimeTarget",
    "atomic_write_json",
    "atomic_write_text",
    "build_model_file_urls",
    "default_platform_tag",
    "download_files",
    "download_policy_from_store",
    "fetch_file",
    "load_model_manifest",
    "load_runtime_manifest",
    "model_manifest_from_document",
    "move_to_quarantine",
    "ms_to_seconds",
    "precheck_disk_space",
    "probe_engine_health",
    "quarantine_extra_files",
    "read_json_object",
    "redirect_host_allowed",
    "runtime_manifest_from_document",
    "unique_run_id",
    "utc_now_iso",
    "validate_download_source_url",
    "validate_source_url",
]
