"""Injected download policy sourced from the single M2 parameter registry.

There are no default policy numbers in this module: production wiring calls
``download_policy_from_store`` and every value comes from the registered keys
listed in that function. Tests inject explicit ``DownloadPolicy`` instances.
"""

from __future__ import annotations

import ipaddress
from dataclasses import dataclass
from datetime import timedelta
from typing import Any, Iterable
from urllib.parse import urlsplit

from .errors import DownloadError

_LOOPBACK_SCHEMES = frozenset({"http"})
_SECURE_SCHEMES = frozenset({"https"})

# Explicit redirect allowlist for model downloads. A source may redirect only
# to its own host family or to the object-storage/CDN host suffixes of the same
# vendor. Entries are (source host suffix, permitted redirect host suffixes); a
# host matches a suffix when it equals it or is a subdomain of it. Vendors stay
# separate, so a ModelScope source never authorises a Hugging Face CDN host (or
# the other way round). Anything not listed here is rejected.
_REDIRECT_HOST_FAMILIES: tuple[tuple[str, tuple[str, ...]], ...] = (
    # Hugging Face / hf-mirror CDNs: cdn-lfs.huggingface.co, xet.huggingface.co,
    # cdn-lfs.hf.co, cdn-lfs-us-1.hf.co, us.aws.cdn.hf.co,
    # cas-bridge.xethub.hf.co / transfer.xethub.hf.co (all under hf.co).
    ("hf-mirror.com", ("hf-mirror.com", "huggingface.co", "hf.co")),
    ("huggingface.co", ("huggingface.co", "hf.co")),
    ("hf.co", ("hf.co", "huggingface.co")),
    # ModelScope CDNs: cdn-lfs-cn-1.modelscope.cn, cdn-lfs-ap-1.modelscope.ai.
    ("modelscope.cn", ("modelscope.cn", "modelscope.ai")),
    ("modelscope.ai", ("modelscope.ai", "modelscope.cn")),
)

# Protocol bounds for model downloads (not tunable policy). The redirect limit
# mirrors plugin/lib/runtime-bootstrap.mjs's maxRedirects=5.
MAX_REDIRECT_HOPS = 5

# Every model-download request identifies the client. Some CDNs (for example
# ModelScope's cdn-lfs-cn-1.modelscope.cn) answer requests without a
# User-Agent with HTTP 403. Keep the version in sync with package.json.
DOWNLOAD_USER_AGENT = "dsh-knowu/5.1.1"


def _host_has_suffix(host: str, suffix: str) -> bool:
    return host == suffix or host.endswith("." + suffix)


def _source_redirect_host_suffixes(source_host: str) -> tuple[str, ...]:
    host = (source_host or "").strip().lower().rstrip(".")
    for source_suffix, redirect_suffixes in _REDIRECT_HOST_FAMILIES:
        if _host_has_suffix(host, source_suffix):
            return redirect_suffixes
    return ()


def redirect_host_allowed(redirect_host: str, allowed_hosts: Iterable[str], source_host: str) -> bool:
    """Whether a redirect target host is permitted for this download.

    Allowed targets: a host in ``allowed_hosts`` (the configured source hosts
    themselves) or an explicitly listed CDN suffix belonging to the same vendor
    family as the request's original ``source_host``. Suffix matching is
    label-boundary based: ``cdn-lfs.huggingface.co`` matches ``huggingface.co``
    while ``evil-huggingface.co`` and ``huggingface.co.evil.example`` do not.
    """

    host = (redirect_host or "").strip().lower().rstrip(".")
    if not host:
        return False
    allowed = {str(item).strip().lower().rstrip(".") for item in allowed_hosts if item}
    if host in allowed:
        return True
    return any(_host_has_suffix(host, suffix) for suffix in _source_redirect_host_suffixes(source_host))


def ms_to_seconds(value_ms: int) -> float:
    """Convert milliseconds to seconds without embedding a numeric conversion constant."""

    return timedelta(milliseconds=value_ms).total_seconds()


def is_loopback_literal(hostname: str | None) -> bool:
    if not hostname:
        return False
    try:
        return ipaddress.ip_address(hostname).is_loopback
    except ValueError:
        return False


def _parse_source_url(url: str) -> Any:
    if not isinstance(url, str) or not url.strip():
        raise DownloadError("DOWNLOAD_SOURCE_INVALID", "分发源 URL 必须是非空字符串", details={"url": url})
    if any((not character.isprintable()) or character.isspace() for character in url):
        raise DownloadError("DOWNLOAD_SOURCE_INVALID", "分发源 URL 不得含空白或控制字符", details={"url": url})
    parsed = urlsplit(url)
    if parsed.username or parsed.password:
        raise DownloadError("DOWNLOAD_SOURCE_INVALID", "分发源 URL 不得内嵌凭据", details={"url": url})
    if parsed.query or parsed.fragment:
        raise DownloadError("DOWNLOAD_SOURCE_INVALID", "分发源基址不得含查询串或片段", details={"url": url})
    if not parsed.hostname:
        raise DownloadError("DOWNLOAD_SOURCE_INVALID", "分发源 URL 缺少主机名", details={"url": url})
    return parsed


def validate_source_url(url: str) -> str:
    """Production distribution sources are HTTPS only."""

    parsed = _parse_source_url(url)
    if parsed.scheme in _SECURE_SCHEMES:
        return url.rstrip("/")
    raise DownloadError(
        "DOWNLOAD_SOURCE_REJECTED",
        "分发源只允许 https",
        details={"url": url, "scheme": parsed.scheme},
    )


def validate_download_source_url(url: str) -> str:
    """Accept HTTPS sources plus explicit loopback HTTP for local test servers."""

    parsed = _parse_source_url(url)
    if parsed.scheme in _SECURE_SCHEMES:
        return url.rstrip("/")
    if parsed.scheme in _LOOPBACK_SCHEMES and is_loopback_literal(parsed.hostname):
        return url.rstrip("/")
    raise DownloadError(
        "DOWNLOAD_SOURCE_REJECTED",
        "分发源只允许 https，或本机回环测试用的 http://127.0.0.1 / http://[::1]",
        details={"url": url, "scheme": parsed.scheme},
    )


def _require_int(name: str, value: Any, minimum: int) -> None:
    if not isinstance(value, int) or isinstance(value, bool) or value < minimum:
        raise DownloadError(
            "DOWNLOAD_POLICY_INVALID",
            f"下载策略字段 {name} 必须是不小于 {minimum} 的整数",
            details={"field": name, "value": value},
        )


@dataclass(frozen=True)
class DownloadPolicy:
    """All tunable download behaviour, injected from M2 (never hard-coded in business code)."""

    sources: tuple[str, ...]
    connect_timeout_ms: int
    read_timeout_ms: int
    max_retries: int
    retry_backoff_base_ms: int
    retry_backoff_max_ms: int
    resume_enabled: bool
    disk_reserve_bytes: int
    lock_timeout_ms: int
    lock_poll_ms: int

    def __post_init__(self) -> None:
        normalized = tuple(self.sources) if isinstance(self.sources, (tuple, list)) else ()
        if not normalized:
            raise DownloadError("DOWNLOAD_POLICY_INVALID", "下载策略至少需要一个白名单分发源", details={"field": "sources"})
        checked: list[str] = []
        for source in normalized:
            checked.append(validate_download_source_url(source))
        object.__setattr__(self, "sources", tuple(checked))
        _require_int("connect_timeout_ms", self.connect_timeout_ms, 1)
        _require_int("read_timeout_ms", self.read_timeout_ms, 1)
        _require_int("max_retries", self.max_retries, 0)
        _require_int("retry_backoff_base_ms", self.retry_backoff_base_ms, 0)
        _require_int("retry_backoff_max_ms", self.retry_backoff_max_ms, 0)
        _require_int("disk_reserve_bytes", self.disk_reserve_bytes, 0)
        _require_int("lock_timeout_ms", self.lock_timeout_ms, 0)
        _require_int("lock_poll_ms", self.lock_poll_ms, 1)
        if not isinstance(self.resume_enabled, bool):
            raise DownloadError("DOWNLOAD_POLICY_INVALID", "resume_enabled 必须是布尔值", details={"field": "resume_enabled"})
        if self.retry_backoff_max_ms < self.retry_backoff_base_ms:
            raise DownloadError(
                "DOWNLOAD_POLICY_INVALID",
                "retry_backoff_max_ms 不得小于 retry_backoff_base_ms",
                details={"base": self.retry_backoff_base_ms, "max": self.retry_backoff_max_ms},
            )


def download_policy_from_store(store: Any) -> DownloadPolicy:
    """Build the policy from registered M2 keys (see the M2 parameter registry).

    Mapping (V1 reuse of existing registered download-policy keys):
    - sources                      -> model.embedding.sources
    - connect_timeout_ms           -> model.embedding.connect_timeout_ms
    - read_timeout_ms              -> model.embedding.read_timeout_ms
    - max_retries                  -> model.embedding.max_retries
    - retry_backoff_base_ms        -> model.embedding.retry_backoff_base_ms
    - retry_backoff_max_ms         -> model.embedding.retry_backoff_max_ms
    - resume_enabled               -> model.embedding.resume_enabled
    - disk_reserve_bytes           -> model.embedding.disk_reserve_bytes
    - lock_timeout_ms              -> access.lock.timeout_ms
    - lock_poll_ms                 -> engine.retry_interval_ms
    """

    return DownloadPolicy(
        sources=tuple(store.get_list("model.embedding.sources")),
        connect_timeout_ms=store.get_int("model.embedding.connect_timeout_ms"),
        read_timeout_ms=store.get_int("model.embedding.read_timeout_ms"),
        max_retries=store.get_int("model.embedding.max_retries"),
        retry_backoff_base_ms=store.get_int("model.embedding.retry_backoff_base_ms"),
        retry_backoff_max_ms=store.get_int("model.embedding.retry_backoff_max_ms"),
        resume_enabled=store.get_bool("model.embedding.resume_enabled"),
        disk_reserve_bytes=store.get_int("model.embedding.disk_reserve_bytes"),
        lock_timeout_ms=store.get_int("access.lock.timeout_ms"),
        lock_poll_ms=store.get_int("engine.retry_interval_ms"),
    )
