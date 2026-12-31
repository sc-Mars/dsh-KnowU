"""Manifest-driven file downloads: source fallback, Range resume, bounded retries, per-target lock.

Requests are plain HTTP(S) GETs for manifest files only (never HEAD; file sizes
come from the local manifest, so a source that omits Content-Length on HEAD
does not matter). They carry no memory content or user query.
Redirects are accepted only over https (or loopback http for local tests), for
at most MAX_REDIRECT_HOPS hops, and only to configured source hosts or the
explicitly permitted CDN host families of the same vendor (see policy.py).
"""

from __future__ import annotations

import hashlib
import http.client
import os
import shutil
import ssl
import time
from dataclasses import dataclass
from http import HTTPStatus
from pathlib import Path
from typing import Any, Callable, Iterable
from urllib.parse import urljoin, urlsplit

from m5_platform.artifacts import ArtifactSpec, ArtifactVerificationError, ArtifactVerifier

from .disk import precheck_disk_space
from .errors import DownloadError
from .fsutil import move_to_quarantine
from .locks import FileLock
from .manifest import ModelManifest, build_model_file_urls
from .policy import (
    DOWNLOAD_USER_AGENT,
    MAX_REDIRECT_HOPS,
    DownloadPolicy,
    is_loopback_literal,
    ms_to_seconds,
    redirect_host_allowed,
)

_REDIRECT_STATUSES = (
    HTTPStatus.MOVED_PERMANENTLY,
    HTTPStatus.FOUND,
    HTTPStatus.SEE_OTHER,
    HTTPStatus.TEMPORARY_REDIRECT,
    HTTPStatus.PERMANENT_REDIRECT,
)
_RETRYABLE_HTTP_STATUSES = (HTTPStatus.REQUEST_TIMEOUT, HTTPStatus.TOO_MANY_REQUESTS)
_BENIGN_VERIFY_CODES = ("ARTIFACT_MISSING", "ARTIFACT_SIZE_MISMATCH", "ARTIFACT_SHA256_MISMATCH")


@dataclass(frozen=True)
class DownloadOutcome:
    relative_path: str
    target: str
    downloaded_bytes: int
    resumed_from: int
    source_url: str
    skipped: bool


@dataclass(frozen=True)
class DownloadReport:
    outcomes: tuple[DownloadOutcome, ...]
    verified_files: int
    total_files: int
    downloaded_bytes: int
    skipped_files: int


def _validate_request_url(url: str) -> str:
    if not isinstance(url, str) or not url:
        raise DownloadError("DOWNLOAD_SOURCE_INVALID", "下载 URL 必须是非空字符串")
    if any((not character.isprintable()) or character.isspace() for character in url):
        raise DownloadError("DOWNLOAD_SOURCE_INVALID", "下载 URL 不得含空白或控制字符", details={"url": url})
    parsed = urlsplit(url)
    if not parsed.hostname:
        raise DownloadError("DOWNLOAD_SOURCE_INVALID", "下载 URL 缺少主机名", details={"url": url})
    if parsed.username or parsed.password:
        raise DownloadError("DOWNLOAD_SOURCE_INVALID", "下载 URL 不得内嵌凭据", details={"url": url})
    if parsed.scheme == "https":
        return url
    if parsed.scheme == "http" and is_loopback_literal(parsed.hostname):
        return url
    raise DownloadError(
        "DOWNLOAD_SOURCE_REJECTED",
        "下载 URL 只允许 https，或本机回环 http://127.0.0.1 / http://[::1]",
        details={"url": url, "scheme": parsed.scheme},
    )


def _verify_existing(verifier: ArtifactVerifier, spec: ArtifactSpec) -> bool:
    try:
        verifier.verify(ArtifactSpec(spec.relative_path, spec.size, spec.sha256))
    except ArtifactVerificationError as exc:
        if exc.code in _BENIGN_VERIFY_CODES:
            return False
        raise DownloadError("ARTIFACT_PATH_INVALID", exc.message, details=dict(exc.details)) from exc
    return True


def _move_bad_file(path: Path, quarantine_root: str | Path | None, hint: str) -> None:
    if not path.exists():
        return
    if quarantine_root is not None:
        move_to_quarantine(path, quarantine_root, hint)
    else:
        os.replace(path, path.with_name(f"{path.name}.knowu-bad"))


def _lock_name(spec: ArtifactSpec) -> str:
    digest = hashlib.sha256(spec.relative_path.encode("utf-8")).hexdigest()
    return f"{digest}.knowu.lock"


def _sleep_backoff(policy: DownloadPolicy, attempt: int, sleep_fn: Callable[[float], None]) -> None:
    exponent = max(attempt - 1, 0)
    delay_ms = min(policy.retry_backoff_max_ms, policy.retry_backoff_base_ms * (1 << exponent))
    if delay_ms > 0:
        sleep_fn(ms_to_seconds(delay_ms))


def _parse_content_range(value: str | None) -> tuple[int, int, int]:
    if not value:
        raise DownloadError("DOWNLOAD_CONTENT_RANGE_INVALID", "206 响应缺少 Content-Range", retryable=True)
    unit, separator, rest = value.partition(" ")
    span, slash, total_text = rest.partition("/")
    start_text, dash, end_text = span.partition("-")
    if unit.lower() != "bytes" or not separator or not slash or not dash:
        raise DownloadError("DOWNLOAD_CONTENT_RANGE_INVALID", "Content-Range 格式非法", details={"value": value}, retryable=True)
    try:
        start = int(start_text)
        end = int(end_text)
        total = int(total_text)
    except ValueError as exc:
        raise DownloadError("DOWNLOAD_CONTENT_RANGE_INVALID", "Content-Range 数字非法", details={"value": value}, retryable=True) from exc
    return start, end, total


def _open_response(
    url: str,
    offset: int,
    policy: DownloadPolicy,
    allowed_hosts: set[str],
) -> tuple[http.client.HTTPConnection, http.client.HTTPResponse, str]:
    import socket

    current = url
    source_host = (urlsplit(url).hostname or "").lower()
    visited: set[str] = set()
    hops = 0
    while True:
        _validate_request_url(current)
        if current in visited:
            raise DownloadError("DOWNLOAD_REDIRECT_LOOP", "下载重定向出现循环", details={"url": current})
        visited.add(current)
        parsed = urlsplit(current)
        host = parsed.hostname or ""
        port = parsed.port
        request_path = parsed.path or "/"
        if parsed.query:
            request_path = f"{request_path}?{parsed.query}"
        connect_timeout = ms_to_seconds(policy.connect_timeout_ms)
        read_timeout = ms_to_seconds(policy.read_timeout_ms)
        if parsed.scheme == "https":
            conn: http.client.HTTPConnection = http.client.HTTPSConnection(
                host,
                port,
                timeout=connect_timeout,
                context=ssl.create_default_context(),
            )
        else:
            conn = http.client.HTTPConnection(host, port, timeout=connect_timeout)
        headers = {"Accept-Encoding": "identity", "User-Agent": DOWNLOAD_USER_AGENT}
        if offset > 0:
            headers["Range"] = f"bytes={offset}-"
        try:
            conn.request("GET", request_path, headers=headers)
            if conn.sock is not None:
                conn.sock.settimeout(read_timeout)
            response = conn.getresponse()
        except (socket.timeout, TimeoutError) as exc:
            conn.close()
            raise DownloadError("DOWNLOAD_TIMEOUT", f"连接或读取超时（{host}）", details={"host": host}, retryable=True) from exc
        except (OSError, http.client.HTTPException) as exc:
            conn.close()
            raise DownloadError(
                "DOWNLOAD_CONNECT_FAILED",
                f"无法连接分发源（{host}）",
                details={"host": host, "error": type(exc).__name__},
                retryable=True,
            ) from exc
        if response.status in _REDIRECT_STATUSES:
            location = response.getheader("Location")
            response.close()
            conn.close()
            if not location:
                raise DownloadError("DOWNLOAD_REDIRECT_INVALID", "重定向响应缺少 Location", details={"url": current})
            redirected = urljoin(current, location)
            redirected_parsed = urlsplit(redirected)
            redirected_host = (redirected_parsed.hostname or "").lower()
            if redirected_parsed.scheme == "https":
                pass
            elif redirected_parsed.scheme == "http" and is_loopback_literal(redirected_host):
                pass
            else:
                raise DownloadError(
                    "DOWNLOAD_REDIRECT_REJECTED",
                    "重定向目标只允许 https，或本机回环 http 测试源",
                    details={"from": current, "to_host": redirected_host, "scheme": redirected_parsed.scheme},
                )
            if redirected_parsed.username or redirected_parsed.password:
                raise DownloadError(
                    "DOWNLOAD_REDIRECT_REJECTED",
                    "重定向目标不得内嵌凭据",
                    details={"from": current, "to_host": redirected_host},
                )
            if not redirect_host_allowed(redirected_host, allowed_hosts, source_host):
                raise DownloadError(
                    "DOWNLOAD_REDIRECT_REJECTED",
                    "重定向目标主机不在下载源许可的 CDN 白名单内",
                    details={"from": current, "to_host": redirected_host},
                )
            hops += 1
            if hops > MAX_REDIRECT_HOPS:
                raise DownloadError(
                    "DOWNLOAD_REDIRECT_LIMIT",
                    f"重定向次数超过上限 {MAX_REDIRECT_HOPS}",
                    details={"from": current, "to_host": redirected_host, "max_redirects": MAX_REDIRECT_HOPS},
                )
            current = redirected
            continue
        return conn, response, current


def _attempt_download(
    url: str,
    spec: ArtifactSpec,
    part_path: Path,
    part_relative: str,
    target_path: Path,
    verifier: ArtifactVerifier,
    offset: int,
    allowed_hosts: set[str],
    policy: DownloadPolicy,
    quarantine_root: str | Path | None,
) -> tuple[int, int, str]:
    conn, response, final_url = _open_response(url, offset, policy, allowed_hosts)
    written = 0
    write_offset = 0
    try:
        if response.status == HTTPStatus.PARTIAL_CONTENT:
            start, _end, total = _parse_content_range(response.getheader("Content-Range"))
            if start != offset or total != spec.size:
                raise DownloadError(
                    "DOWNLOAD_CONTENT_RANGE_INVALID",
                    "Content-Range 与本地续传位置或清单大小不一致",
                    details={"start": start, "expected_start": offset, "total": total, "expected_total": spec.size},
                    retryable=True,
                )
            mode = "ab"
            write_offset = offset
        elif response.status == HTTPStatus.OK:
            mode = "wb"
            write_offset = 0
        else:
            body = None
            try:
                body = response.read(min(io_buffer(), spec.size)) if spec.size > 0 else b""
            except Exception:  # noqa: BLE001 - diagnostic body is best effort
                body = None
            retryable = response.status in _RETRYABLE_HTTP_STATUSES or response.status >= HTTPStatus.INTERNAL_SERVER_ERROR
            code = "DOWNLOAD_RANGE_NOT_SATISFIABLE" if response.status == HTTPStatus.REQUESTED_RANGE_NOT_SATISFIABLE else "DOWNLOAD_HTTP_ERROR"
            raise DownloadError(
                code,
                f"分发源返回 HTTP {response.status}",
                details={"status": response.status, "path": spec.relative_path},
                retryable=retryable,
            )
        try:
            with part_path.open(mode) as handle:
                while True:
                    chunk = response.read(io_buffer())
                    if not chunk:
                        break
                    if write_offset + written + len(chunk) > spec.size:
                        raise DownloadError(
                            "ARTIFACT_SIZE_MISMATCH",
                            f"下载内容超过清单大小：{spec.relative_path}",
                            details={"path": spec.relative_path, "expected": spec.size},
                            retryable=True,
                        )
                    handle.write(chunk)
                    written += len(chunk)
                handle.flush()
                os.fsync(handle.fileno())
        except DownloadError:
            raise
        except (OSError, http.client.HTTPException) as exc:
            raise DownloadError(
                "DOWNLOAD_READ_FAILED",
                f"下载过程中断：{spec.relative_path}",
                details={"path": spec.relative_path, "error": type(exc).__name__},
                retryable=True,
            ) from exc
    finally:
        try:
            response.close()
        except Exception:  # noqa: BLE001 - best effort cleanup
            pass
        try:
            conn.close()
        except Exception:  # noqa: BLE001 - best effort cleanup
            pass
    actual_size = part_path.stat().st_size
    if actual_size != spec.size:
        raise DownloadError(
            "DOWNLOAD_INCOMPLETE",
            f"下载字节数不足：{spec.relative_path}",
            details={"path": spec.relative_path, "expected": spec.size, "actual": actual_size},
            retryable=True,
        )
    try:
        verifier.verify(ArtifactSpec(part_relative, spec.size, spec.sha256))
    except ArtifactVerificationError as exc:
        _move_bad_file(part_path, quarantine_root, part_relative)
        raise DownloadError(
            "ARTIFACT_SHA256_MISMATCH" if exc.code == "ARTIFACT_SHA256_MISMATCH" else "ARTIFACT_SIZE_MISMATCH",
            f"下载内容未通过大小或 SHA-256 校验：{spec.relative_path}",
            details={"path": spec.relative_path, "cause_code": exc.code},
            retryable=True,
        ) from exc
    os.replace(part_path, target_path)
    return written, write_offset, final_url


def io_buffer() -> int:
    """Read buffer size from the standard library instead of hard-coding a policy value."""

    import io

    return io.DEFAULT_BUFFER_SIZE


def fetch_file(
    urls: Iterable[str],
    spec: ArtifactSpec,
    target_root: str | Path,
    policy: DownloadPolicy,
    *,
    quarantine_root: str | Path | None = None,
    lock_root: str | Path | None = None,
    lock_timeout_ms: int | None = None,
    sleep_fn: Callable[[float], None] = time.sleep,
    progress: Callable[[str, int], None] | None = None,
) -> DownloadOutcome:
    """Fetch one manifest file from an ordered list of whitelisted URLs."""

    url_list = tuple(urls)
    if not url_list:
        raise DownloadError("DOWNLOAD_SOURCE_INVALID", "没有可用的分发源地址", details={"path": spec.relative_path})
    validated_urls = tuple(_validate_request_url(url) for url in url_list)
    allowed_hosts = {urlsplit(url).hostname for url in validated_urls}
    root = Path(target_root)
    verifier = ArtifactVerifier(root)
    part_relative = f"{spec.relative_path}.part"
    if lock_root is not None:
        lock_path = Path(lock_root) / _lock_name(spec)
    else:
        lock_path = verifier.target_path(spec.relative_path).with_name(_lock_name(spec))
    timeout_ms = policy.lock_timeout_ms if lock_timeout_ms is None else lock_timeout_ms
    with FileLock(lock_path, timeout_ms, policy.lock_poll_ms):
        # Resolve paths under the per-target lock: concurrent downloaders must not
        # observe a transient Windows path-resolution result during atomic rename.
        target_path = verifier.target_path(spec.relative_path)
        target_path.parent.mkdir(parents=True, exist_ok=True)
        part_path = verifier.target_path(part_relative)
        if _verify_existing(verifier, spec):
            if part_path.exists():
                _move_bad_file(part_path, quarantine_root, part_relative)
            return DownloadOutcome(
                relative_path=spec.relative_path,
                target=str(target_path),
                downloaded_bytes=0,
                resumed_from=0,
                source_url="",
                skipped=True,
            )
        if target_path.exists() and quarantine_root is not None:
            _move_bad_file(target_path, quarantine_root, spec.relative_path)
        if part_path.exists() and not part_path.is_file():
            raise DownloadError("ARTIFACT_PATH_INVALID", f"续传临时路径不是普通文件：{part_relative}")
        offset = part_path.stat().st_size if policy.resume_enabled and part_path.is_file() else 0
        if part_path.exists() and (not policy.resume_enabled or offset > spec.size):
            _move_bad_file(part_path, quarantine_root, part_relative)
            offset = 0
        if offset == spec.size and offset > 0:
            if _verify_existing(verifier, ArtifactSpec(part_relative, spec.size, spec.sha256)):
                os.replace(part_path, target_path)
                return DownloadOutcome(
                    relative_path=spec.relative_path,
                    target=str(target_path),
                    downloaded_bytes=0,
                    resumed_from=offset,
                    source_url="",
                    skipped=True,
                )
            _move_bad_file(part_path, quarantine_root, part_relative)
            offset = 0
        last_error: DownloadError | None = None
        range_reset_used = False
        for url in validated_urls:
            attempt = 0
            while attempt <= policy.max_retries:
                attempt += 1
                if part_path.exists():
                    current_offset = part_path.stat().st_size if policy.resume_enabled else 0
                else:
                    current_offset = 0
                try:
                    written, resumed_from, used_url = _attempt_download(
                        url,
                        spec,
                        part_path,
                        part_relative,
                        target_path,
                        verifier,
                        current_offset,
                        allowed_hosts,
                        policy,
                        quarantine_root,
                    )
                except DownloadError as exc:
                    last_error = exc
                    if exc.code == "DOWNLOAD_RANGE_NOT_SATISFIABLE" and not range_reset_used:
                        range_reset_used = True
                        _move_bad_file(part_path, quarantine_root, part_relative)
                        continue
                    if exc.retryable and attempt <= policy.max_retries:
                        _sleep_backoff(policy, attempt, sleep_fn)
                        continue
                    break
                if progress is not None:
                    progress(spec.relative_path, written)
                return DownloadOutcome(
                    relative_path=spec.relative_path,
                    target=str(target_path),
                    downloaded_bytes=written,
                    resumed_from=resumed_from,
                    source_url=used_url,
                    skipped=False,
                )
        code = last_error.code if last_error is not None else "DOWNLOAD_FAILED"
        message = last_error.message if last_error is not None else "所有分发源均失败"
        raise DownloadError(
            "DOWNLOAD_FAILED",
            f"文件下载失败（全部 {len(validated_urls)} 个分发源已尝试）：{spec.relative_path}；最后错误：{message}",
            details={
                "path": spec.relative_path,
                "source_count": len(validated_urls),
                "last_error_code": code,
            },
            retryable=True,
        ) from last_error


def download_files(
    manifest: ModelManifest,
    target_root: str | Path,
    policy: DownloadPolicy,
    *,
    quarantine_root: str | Path | None = None,
    lock_root: str | Path | None = None,
    progress: Callable[[str, int], None] | None = None,
    sleep_fn: Callable[[float], None] | None = None,
    usage_fn: Callable[[Any], Any] | None = None,
) -> DownloadReport:
    """Verify/download every file in a model manifest (precheck disk before any request)."""

    root = Path(target_root)
    verifier = ArtifactVerifier(root)
    missing = [spec for spec in manifest.files if not _verify_existing(verifier, spec)]
    required = sum(spec.size for spec in missing)
    usage = usage_fn if usage_fn is not None else shutil.disk_usage
    precheck_disk_space(root, required, policy.disk_reserve_bytes, usage_fn=usage)
    sleeper = sleep_fn if sleep_fn is not None else time.sleep
    outcomes: list[DownloadOutcome] = []
    for spec in manifest.files:
        urls = build_model_file_urls(manifest, spec, policy.sources)
        outcome = fetch_file(
            urls,
            spec,
            root,
            policy,
            quarantine_root=quarantine_root,
            lock_root=lock_root,
            progress=progress,
            sleep_fn=sleeper,
        )
        outcomes.append(outcome)
    skipped = sum(1 for outcome in outcomes if outcome.skipped)
    return DownloadReport(
        outcomes=tuple(outcomes),
        verified_files=len(outcomes),
        total_files=len(manifest.files),
        downloaded_bytes=sum(outcome.downloaded_bytes for outcome in outcomes),
        skipped_files=skipped,
    )
