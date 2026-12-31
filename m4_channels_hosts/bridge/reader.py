"""DSH HostOriginalReader adapter: codepoint-addressed session slices via the plugin bridge.

The DSH plugin host owns the official ``ctx.sessionData`` service and exposes a
loopback-only, token-guarded endpoint at ``{data_root}/connect/host-reader.json``.
This adapter reads that descriptor on every call (so a reused engine picks up a
late-starting plugin host) and maps failures to the frozen reference error
codes. Without a live bridge it fails closed with ``reference_host_unavailable``;
it never fabricates original text and never disables ``verify_host``.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Mapping
from urllib.parse import urlsplit

from common.diagnostics import KnowUError
from m4_channels_hosts.runtime import TransportError, http_json_request

_LOOPBACK_HOST = "127.0.0.1"
_HOST_ERROR_CODES = (
    "reference_pointer_not_found",
    "reference_pointer_out_of_range",
    "reference_host_unavailable",
    "reference_readback_failed",
)
_DESCRIPTOR_NAME = "connect/host-reader.json"
_SLICE_PATH = "/host-original/slice"


class DshHostReaderClient:
    """HostOriginalReader over the DSH plugin host bridge (read-only, loopback)."""

    def __init__(self, data_root: str | Path, *, timeout_ms: int) -> None:
        self._data_root = Path(data_root)
        self._timeout_ms = int(timeout_ms)

    @property
    def descriptor_path(self) -> Path:
        return self._data_root / _DESCRIPTOR_NAME

    def _descriptor(self) -> tuple[str, int, str]:
        path = self.descriptor_path
        try:
            raw = path.read_text(encoding="utf-8")
            document = json.loads(raw)
        except FileNotFoundError as exc:
            raise KnowUError(
                "reference_host_unavailable",
                "DSH 插件宿主原文桥未运行（未发现 host-reader 描述文件）；verify_host=true 按 fail-closed 拒绝",
                details={"reason": "descriptor_missing"},
            ) from exc
        except (OSError, ValueError) as exc:
            raise KnowUError(
                "reference_host_unavailable",
                "DSH 插件宿主原文桥描述文件不可读或不合法",
                details={"reason": "descriptor_invalid"},
            ) from exc
        if not isinstance(document, Mapping):
            raise KnowUError("reference_host_unavailable", "DSH 宿主原文桥描述文件结构不合法")
        url = document.get("url")
        token = document.get("token")
        if not isinstance(url, str) or not isinstance(token, str) or not token:
            raise KnowUError("reference_host_unavailable", "DSH 宿主原文桥描述缺少 url 或 token")
        parsed = urlsplit(url)
        if parsed.scheme != "http" or parsed.hostname != _LOOPBACK_HOST or not parsed.port:
            raise KnowUError(
                "reference_host_unavailable",
                "DSH 宿主原文桥地址必须是 127.0.0.1 回环地址",
                details={"reason": "non_loopback_bridge"},
            )
        return parsed.hostname, int(parsed.port), token

    def read_slice(self, pointer: Mapping[str, Any]) -> str:
        if not isinstance(pointer, Mapping):
            raise KnowUError("reference_pointer_not_found", "原始指针必须是对象")
        host, port, token = self._descriptor()
        try:
            response = http_json_request(
                host=host,
                port=port,
                method="POST",
                path=_SLICE_PATH,
                payload=dict(pointer),
                headers={"Authorization": f"Bearer {token}"},
                timeout_ms=self._timeout_ms,
            )
        except TransportError as exc:
            raise KnowUError(
                "reference_host_unavailable",
                "无法连接 DSH 插件宿主原文桥（宿主未运行、已重载或桥已关闭）",
                details={"transport": exc.kind},
            ) from exc
        payload = response.payload if isinstance(response.payload, Mapping) else None
        if response.status == 200 and payload is not None and payload.get("ok"):
            text = payload.get("text")
            if not isinstance(text, str):
                raise KnowUError("reference_readback_failed", "宿主原文桥返回了非文本切片")
            return text
        error = payload.get("error") if isinstance(payload, Mapping) else None
        if isinstance(error, Mapping):
            code = str(error.get("code") or "reference_readback_failed")
            message = str(error.get("message") or "宿主原文读取失败")
        else:
            code = "reference_host_unavailable" if response.status in (401, 403, 404) else "reference_readback_failed"
            message = f"宿主原文桥返回 HTTP {response.status}"
        if code not in _HOST_ERROR_CODES:
            code = "reference_readback_failed"
        raise KnowUError(code, message)


def host_reader_from_data_root(data_root: str | Path, *, timeout_ms: int) -> DshHostReaderClient:
    """Always return the fail-closed adapter; missing descriptor maps to reference_host_unavailable."""

    return DshHostReaderClient(data_root, timeout_ms=timeout_ms)


__all__ = ["DshHostReaderClient", "host_reader_from_data_root"]
