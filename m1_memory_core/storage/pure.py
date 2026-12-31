"""Deterministic pure functions frozen by the memory-storage contract."""

from __future__ import annotations

import hashlib
import json
import math
import re
import unicodedata
from typing import Any, Mapping

from .settings import EdgeComposeParams

GENESIS_PREV_HASH = "0" * 64
ANCHOR_TITLES: Mapping[str, str] = {
    "scene": "场景锚点",
    "session": "会话锚点",
    "ide": "IDE 锚点",
    "global": "全局锚点",
}


def canonical_json(value: Any) -> str:
    """Sorted-key UTF-8 JSON without insignificant whitespace."""

    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)


def sha256_hex(value: str | bytes) -> str:
    data = value.encode("utf-8") if isinstance(value, str) else value
    return hashlib.sha256(data).hexdigest()


def state_hash(value: Mapping[str, Any]) -> str:
    """Hash an object's serialisable state (used in before/after audit refs)."""

    return sha256_hex(canonical_json(dict(value)))


def compose_related_weight(u: float, a: float, p: float, params: EdgeComposeParams) -> float:
    """The single related-edge formula: w = w_cap * min(1, w_cap_ratio * (u + a + p))."""

    for name, value in (("u", u), ("a", a), ("p", p)):
        if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(float(value)):
            raise ValueError(f"{name} must be a finite number")
        if value < 0:
            raise ValueError(f"{name} must be >= 0")
    return params.w_cap * min(1.0, params.w_cap_ratio * (float(u) + float(a) + float(p)))


def params_hash(w_cap: float, w_cap_ratio: float) -> str:
    """sha256 of canonical JSON {w_cap, w_cap_ratio}."""

    return sha256_hex(canonical_json({"w_cap": w_cap, "w_cap_ratio": w_cap_ratio}))


def compose_params_hash(params: EdgeComposeParams) -> str:
    return params_hash(params.w_cap, params.w_cap_ratio)


def normalize_workspace_path(raw: str) -> str:
    """Normalize an absolute workspace path into a deterministic scene key.

    Implements the frozen lexical algorithm: NFC, trim, backslash to slash,
    collapse slashes, resolve dot segments, drop trailing slash (except root),
    casefold path text and keep a Windows drive letter uppercase. Symlinks are
    deliberately not resolved.
    """

    if not isinstance(raw, str):
        raise ValueError("workspace path must be a string")
    value = unicodedata.normalize("NFC", raw).strip()
    if not value:
        raise ValueError("workspace path is required")
    value = value.replace("\\", "/")
    prefix = ""
    rest = ""
    if re.match(r"^[A-Za-z]:", value):
        if len(value) < 3 or value[2] != "/":
            raise ValueError("absolute path required")
        prefix = value[0].upper() + ":"
        rest = value[2:]
    elif value.startswith("//"):
        prefix = "//"
        rest = value[2:]
        if not rest.strip("/"):
            raise ValueError("UNC path requires a share name")
    elif value.startswith("/"):
        prefix = "/"
        rest = value[1:]
    else:
        raise ValueError("absolute path required")
    parts: list[str] = []
    for part in rest.split("/"):
        if part in ("", "."):
            continue
        if part == "..":
            if parts:
                parts.pop()
            continue
        parts.append(part)
    body = "/".join(parts).casefold()
    if prefix == "/":
        return "/" + body if body else "/"
    if prefix == "//":
        return "//" + body
    return prefix + ("/" + body if body else "/")


def anchor_id(kind: str, normalized_bind_key: str) -> str:
    """Deterministic anchor id: anchor:v1:<kind>:<sha256(normalized key)[:32]>."""

    if kind not in ANCHOR_TITLES:
        raise ValueError(f"unknown anchor kind: {kind}")
    if not isinstance(normalized_bind_key, str) or not normalized_bind_key:
        raise ValueError("normalized bind key must be a non-empty string")
    digest = sha256_hex(unicodedata.normalize("NFC", normalized_bind_key))[:32]
    return f"anchor:v1:{kind}:{digest}"
