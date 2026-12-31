"""Manifest loaders: the packaged model manifest and the portable runtime manifest.

Both manifests are external artefacts read from an injected path. They never
contain machine-specific absolute paths; every file path is a validated
POSIX-relative path, and the model manifest is the single authority for which
model files may be fetched (``onnx/`` entries are always rejected).
"""

from __future__ import annotations

import json
import platform
import re
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Any
from urllib.parse import quote, urlsplit

from m5_platform.artifacts import ArtifactSpec, ArtifactVerificationError, validate_relative_target

from .errors import DownloadError
from .policy import validate_download_source_url

_DEFAULT_URL_TEMPLATE = "/{model_id}/resolve/{revision}/{path}"
_PRECISIONS = ("fp32", "fp16", "int8")
_ARCHIVE_FORMATS = ("zip", "tar.gz")
_FORBIDDEN_MODEL_SEGMENTS = ("onnx",)
# Source-override keys are host names only (lowercase, dot-separated labels).
_SOURCE_HOST_PATTERN = re.compile(r"^[a-z0-9](?:[a-z0-9-]*[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]*[a-z0-9])?)+$")


def _validate_path_template(template: Any, field: str, error_code: str) -> str:
    if not isinstance(template, str) or not template.startswith("/") or "{path}" not in template:
        raise DownloadError(error_code, f"清单字段 {field} 必须是以 / 开头且含 {{path}} 的路径模板", details={"field": field, "template": template})
    if "://" in template or ".." in template.split("/"):
        raise DownloadError(error_code, f"清单字段 {field} 只能是路径模板，不得含主机或 ..", details={"field": field, "template": template})
    try:
        template.format(model_id="model", revision="revision", path="file")
    except (KeyError, IndexError, ValueError) as exc:
        raise DownloadError(error_code, f"清单字段 {field} 含未知或非法的格式占位符", details={"field": field, "template": template}) from exc
    return template


def _validate_revision(value: Any, field: str, error_code: str) -> str:
    if not isinstance(value, str) or not value:
        raise DownloadError(error_code, f"清单字段 {field} 必须是非空字符串", details={"field": field})
    if "/" in value or "\\" in value or value in (".", ".."):
        raise DownloadError(error_code, f"清单字段 {field} 不得含路径分隔符", details={"field": field, "value": value})
    return value


def _source_override_mapping(document: dict[str, Any], field: str, error_code: str) -> tuple[tuple[str, str], ...]:
    """Parse an optional {source host -> setting} map (host key, parent-domain fallback)."""

    raw = document.get(field)
    if raw is None:
        return ()
    if not isinstance(raw, dict):
        raise DownloadError(error_code, f"清单字段 {field} 必须是对象（源主机 -> 值）", details={"field": field})
    entries: list[tuple[str, str]] = []
    for host, value in raw.items():
        if not isinstance(host, str) or not _SOURCE_HOST_PATTERN.match(host):
            raise DownloadError(error_code, f"清单字段 {field} 的键必须是主机名", details={"field": field, "host": host})
        entries.append((host, value))
    return tuple(sorted(entries))


def _source_override(mapping: tuple[tuple[str, str], ...], host: str) -> str | None:
    """Resolve a per-source setting: exact host first, then parent domains."""

    table = dict(mapping)
    candidate = (host or "").strip().lower().rstrip(".")
    while candidate:
        if candidate in table:
            return table[candidate]
        candidate = candidate.partition(".")[2]
    return None


def _load_json_document(path: str | Path, error_code: str) -> dict[str, Any]:
    source = Path(path)
    label = str(source)
    if not source.is_file():
        raise DownloadError(error_code, f"清单文件不存在：{label}", details={"path": label})
    try:
        document = json.loads(source.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise DownloadError(
            error_code,
            f"清单文件无法解析：{label}",
            details={"path": label, "error": type(exc).__name__},
        ) from exc
    if not isinstance(document, dict):
        raise DownloadError(error_code, "清单顶层必须是 JSON 对象", details={"path": label})
    return document


def _non_empty_string(document: dict[str, Any], field: str, error_code: str) -> str:
    value = document.get(field)
    if not isinstance(value, str) or not value:
        raise DownloadError(error_code, f"清单字段 {field} 必须是非空字符串", details={"field": field})
    return value


def _positive_int(value: Any, field: str, error_code: str) -> int:
    if not isinstance(value, int) or isinstance(value, bool) or value <= 0:
        raise DownloadError(error_code, f"清单字段 {field} 必须是正整数", details={"field": field, "value": value})
    return value


def _spec_from_entry(entry: Any, error_code: str) -> ArtifactSpec:
    if not isinstance(entry, dict):
        raise DownloadError(error_code, "清单条目必须是对象", details={"entry": entry})
    if not all(field in entry for field in ("path", "size", "sha256")):
        raise DownloadError(error_code, "清单条目缺少必填字段 path/size/sha256", details={"keys": sorted(entry)})
    try:
        return ArtifactSpec(entry["path"], entry["size"], entry["sha256"])
    except ArtifactVerificationError as exc:
        raise DownloadError(error_code, exc.message, details=dict(exc.details)) from exc


@dataclass(frozen=True)
class ModelManifest:
    manifest_version: str
    model_id: str
    revision: str
    precision: str
    dim: int
    url_path_template: str
    excluded_path_prefixes: tuple[str, ...]
    files: tuple[ArtifactSpec, ...]
    # Optional per-source overrides keyed by source host (matched exactly, then
    # by parent domain). Missing entries fall back to url_path_template / revision.
    source_url_templates: tuple[tuple[str, str], ...] = ()
    source_revisions: tuple[tuple[str, str], ...] = ()

    def file_paths(self) -> tuple[str, ...]:
        return tuple(spec.relative_path for spec in self.files)

    def spec_for(self, relative_path: str) -> ArtifactSpec | None:
        for spec in self.files:
            if spec.relative_path == relative_path:
                return spec
        return None

    @property
    def total_bytes(self) -> int:
        return sum(spec.size for spec in self.files)


def model_manifest_from_document(document: dict[str, Any], *, error_code: str = "MODEL_MANIFEST_INVALID") -> ModelManifest:
    if document.get("schema_version") != 1:
        raise DownloadError(error_code, "模型清单 schema_version 必须为 1", details={"schema_version": document.get("schema_version")})
    manifest_version = _non_empty_string(document, "manifest_version", error_code)
    model_id = _non_empty_string(document, "model_id", error_code)
    revision = _non_empty_string(document, "revision", error_code)
    if "\\" in model_id or any(part in ("", ".", "..") for part in model_id.split("/")):
        raise DownloadError(error_code, "清单 model_id 必须是安全的模型标识（允许斜杠分段）", details={"model_id": model_id})
    if "/" in revision or "\\" in revision or revision in (".", ".."):
        raise DownloadError(error_code, "清单 revision 不得含路径分隔符", details={"revision": revision})
    precision = _non_empty_string(document, "precision", error_code)
    if precision not in _PRECISIONS:
        raise DownloadError(error_code, f"清单 precision 必须属于 {_PRECISIONS}", details={"precision": precision})
    dim = _positive_int(document.get("dim"), "dim", error_code)
    template = _validate_path_template(document.get("url_path_template", _DEFAULT_URL_TEMPLATE), "url_path_template", error_code)
    source_url_templates = tuple(
        (host, _validate_path_template(value, f"source_url_templates[{host}]", error_code))
        for host, value in _source_override_mapping(document, "source_url_templates", error_code)
    )
    source_revisions = tuple(
        (host, _validate_revision(value, f"source_revisions[{host}]", error_code))
        for host, value in _source_override_mapping(document, "source_revisions", error_code)
    )
    excluded_raw = document.get("excluded_path_prefixes", ["onnx/"])
    if not isinstance(excluded_raw, list) or any(not isinstance(item, str) or not item for item in excluded_raw):
        raise DownloadError(error_code, "excluded_path_prefixes 必须是非空字符串数组", details={"value": excluded_raw})
    excluded = tuple(sorted(set(excluded_raw) | {"onnx/"}))
    raw_files = document.get("files")
    if not isinstance(raw_files, list) or not raw_files:
        raise DownloadError(error_code, "模型清单 files 必须是非空数组", details={"field": "files"})
    files: list[ArtifactSpec] = []
    seen: set[str] = set()
    seen_folded: set[str] = set()
    for entry in raw_files:
        spec = _spec_from_entry(entry, error_code)
        folded = spec.relative_path.casefold()
        if spec.relative_path in seen or folded in seen_folded:
            raise DownloadError(error_code, f"模型清单包含重复路径：{spec.relative_path}", details={"path": spec.relative_path})
        seen.add(spec.relative_path)
        seen_folded.add(folded)
        parts = PurePosixPath(spec.relative_path).parts
        if any(segment in _FORBIDDEN_MODEL_SEGMENTS for segment in parts):
            raise DownloadError(error_code, f"模型清单不得包含排除目录条目：{spec.relative_path}", details={"path": spec.relative_path})
        if any(spec.relative_path.startswith(prefix) for prefix in excluded):
            raise DownloadError(error_code, f"模型清单不得包含排除前缀条目：{spec.relative_path}", details={"path": spec.relative_path})
        files.append(spec)
    return ModelManifest(
        manifest_version=manifest_version,
        model_id=model_id,
        revision=revision,
        precision=precision,
        dim=dim,
        url_path_template=template,
        excluded_path_prefixes=excluded,
        files=tuple(files),
        source_url_templates=source_url_templates,
        source_revisions=source_revisions,
    )


def load_model_manifest(path: str | Path) -> ModelManifest:
    document = _load_json_document(path, "MODEL_MANIFEST_INVALID")
    return model_manifest_from_document(document)


def build_model_file_urls(manifest: ModelManifest, spec: ArtifactSpec, sources: tuple[str, ...]) -> tuple[str, ...]:
    """Build one URL per whitelisted source for exactly one manifest file.

    Each source may use its own path template and revision through the manifest's
    optional ``source_url_templates`` / ``source_revisions`` maps (keyed by source
    host name, with parent-domain fallback). Sources without an entry use the
    manifest-wide ``url_path_template`` and ``revision`` (Hugging Face layout).
    """

    model_id = quote(manifest.model_id, safe="/")
    relative = quote(validate_relative_target(spec.relative_path), safe="/")
    urls: list[str] = []
    for source in sources:
        validated = validate_download_source_url(source)
        host = (urlsplit(validated).hostname or "").lower()
        template = _source_override(manifest.source_url_templates, host) or manifest.url_path_template
        revision = quote(_source_override(manifest.source_revisions, host) or manifest.revision, safe="")
        rendered = template.format(model_id=model_id, revision=revision, path=relative)
        urls.append(f"{validated}{rendered}")
    return tuple(urls)


@dataclass(frozen=True)
class RuntimeArchive:
    name: str
    format: str
    size: int
    sha256: str
    urls: tuple[str, ...]


@dataclass(frozen=True)
class RuntimeTarget:
    platform: str
    version: str
    archive: RuntimeArchive
    python_executable: str
    files: tuple[ArtifactSpec, ...]

    def file_paths(self) -> tuple[str, ...]:
        return tuple(spec.relative_path for spec in self.files)

    @property
    def total_extracted_bytes(self) -> int:
        return sum(spec.size for spec in self.files)


@dataclass(frozen=True)
class RuntimeManifest:
    manifest_version: str
    targets: dict[str, RuntimeTarget]

    def available_platforms(self) -> tuple[str, ...]:
        return tuple(sorted(self.targets))

    def select(self, platform_tag: str) -> RuntimeTarget:
        target = self.targets.get(platform_tag)
        if target is None:
            raise DownloadError(
                "RUNTIME_PLATFORM_UNSUPPORTED",
                f"运行时清单没有当前平台 {platform_tag} 的条目",
                details={"platform": platform_tag, "available": list(self.available_platforms())},
            )
        return target


def _validate_version(version: Any, error_code: str) -> str:
    if not isinstance(version, str) or not version:
        raise DownloadError(error_code, "运行时 version 必须是非空字符串", details={"version": version})
    if version in (".", "..") or any(separator in version for separator in ("/", "\\", ":")):
        raise DownloadError(error_code, "运行时 version 不得含路径分隔符", details={"version": version})
    if not all(character.isalnum() or character in "._-+" for character in version):
        raise DownloadError(error_code, "运行时 version 含非法字符", details={"version": version})
    return version


def _runtime_target_from_document(platform_tag: str, entry: Any, error_code: str) -> RuntimeTarget:
    if not isinstance(entry, dict):
        raise DownloadError(error_code, f"运行时平台条目必须是对象：{platform_tag}", details={"platform": platform_tag})
    version = _validate_version(entry.get("version"), error_code)
    archive_doc = entry.get("archive")
    if not isinstance(archive_doc, dict):
        raise DownloadError(error_code, "运行时条目缺少 archive 对象", details={"platform": platform_tag})
    archive_name = archive_doc.get("name")
    if not isinstance(archive_name, str) or not archive_name or "/" in archive_name or "\\" in archive_name:
        raise DownloadError(error_code, "运行时 archive.name 必须是纯文件名", details={"name": archive_name})
    validate_relative_target(archive_name)
    archive_format = archive_doc.get("format")
    if archive_format not in _ARCHIVE_FORMATS:
        raise DownloadError(error_code, f"运行时 archive.format 必须属于 {_ARCHIVE_FORMATS}", details={"format": archive_format})
    archive_spec = _spec_from_entry(
        {"path": archive_name, "size": archive_doc.get("size"), "sha256": archive_doc.get("sha256")},
        error_code,
    )
    url_values = list(archive_doc.get("urls") or []) + list(archive_doc.get("mirrors") or [])
    if not url_values:
        raise DownloadError(error_code, "运行时 archive 至少需要一个 urls 或 mirrors 地址", details={"platform": platform_tag})
    ordered_urls: list[str] = []
    for url in url_values:
        try:
            validated = validate_download_source_url(url)
        except DownloadError as exc:
            raise DownloadError(error_code, exc.message, details=dict(exc.details)) from exc
        if validated not in ordered_urls:
            ordered_urls.append(validated)
    raw_files = entry.get("files")
    if not isinstance(raw_files, list) or not raw_files:
        raise DownloadError(error_code, "运行时 files 必须是非空数组", details={"platform": platform_tag})
    files: list[ArtifactSpec] = []
    seen: set[str] = set()
    seen_folded: set[str] = set()
    for item in raw_files:
        spec = _spec_from_entry(item, error_code)
        folded = spec.relative_path.casefold()
        if spec.relative_path in seen or folded in seen_folded:
            raise DownloadError(error_code, f"运行时清单包含重复路径：{spec.relative_path}", details={"path": spec.relative_path})
        seen.add(spec.relative_path)
        seen_folded.add(folded)
        files.append(spec)
    python_executable = entry.get("python_executable")
    if not isinstance(python_executable, str):
        raise DownloadError(error_code, "运行时条目缺少 python_executable", details={"platform": platform_tag})
    normalized_python = validate_relative_target(python_executable)
    if normalized_python not in seen:
        raise DownloadError(
            error_code,
            "运行时 python_executable 必须出现在 files 文件清单中",
            details={"python_executable": normalized_python},
        )
    return RuntimeTarget(
        platform=platform_tag,
        version=version,
        archive=RuntimeArchive(
            name=archive_name,
            format=archive_format,
            size=archive_spec.size,
            sha256=archive_spec.sha256,
            urls=tuple(ordered_urls),
        ),
        python_executable=normalized_python,
        files=tuple(files),
    )


def runtime_manifest_from_document(document: dict[str, Any], *, error_code: str = "RUNTIME_MANIFEST_INVALID") -> RuntimeManifest:
    if document.get("schema_version") != 1:
        raise DownloadError(error_code, "运行时清单 schema_version 必须为 1", details={"schema_version": document.get("schema_version")})
    manifest_version = _non_empty_string(document, "manifest_version", error_code)
    raw_targets = document.get("targets")
    if not isinstance(raw_targets, dict):
        raise DownloadError(error_code, "运行时清单 targets 必须是对象", details={"field": "targets"})
    targets: dict[str, RuntimeTarget] = {}
    for platform_tag, entry in raw_targets.items():
        if not isinstance(platform_tag, str) or not platform_tag:
            raise DownloadError(error_code, "运行时平台键必须是非空字符串", details={"platform": platform_tag})
        targets[platform_tag] = _runtime_target_from_document(platform_tag, entry, error_code)
    return RuntimeManifest(manifest_version=manifest_version, targets=targets)


def load_runtime_manifest(path: str | Path) -> RuntimeManifest:
    document = _load_json_document(path, "RUNTIME_MANIFEST_INVALID")
    return runtime_manifest_from_document(document)


def default_platform_tag() -> str:
    system = platform.system().lower()
    machine = platform.machine().lower()
    system_map = {"windows": "win", "linux": "linux", "darwin": "darwin"}
    machine_map = {"x86_64": "x64", "amd64": "x64", "aarch64": "arm64", "arm64": "arm64"}
    return f"{system_map.get(system, system)}-{machine_map.get(machine, machine)}"
