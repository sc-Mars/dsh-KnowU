"""Injected configuration value objects (no defaults owned by business code)."""

from __future__ import annotations

import math
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .errors import StorageError

_BANK_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")


def _num(name: str, value: Any) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(float(value)):
        raise ValueError(f"{name} must be a finite number")
    return float(value)


def _int(name: str, value: Any, minimum: int = 0) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < minimum:
        raise ValueError(f"{name} must be an integer >= {minimum}")
    return value


@dataclass(frozen=True)
class EdgeComposeParams:
    """Read-time related-edge composition parameters injected from the M2 source."""

    w_cap: float
    w_cap_ratio: float
    cap_u: float
    cap_a: float
    cap_p: float

    def __post_init__(self) -> None:
        for name in ("w_cap", "w_cap_ratio", "cap_u", "cap_a", "cap_p"):
            value = _num(name, getattr(self, name))
            if value <= 0:
                raise ValueError(f"{name} must be > 0")
            object.__setattr__(self, name, value)

    def channel_cap(self, channel: str) -> float:
        caps = {"U": self.cap_u, "A": self.cap_a, "P": self.cap_p}
        if channel not in caps:
            raise KeyError(channel)
        return caps[channel]


@dataclass(frozen=True)
class NodeLimits:
    """Node field length limits injected from the M2 source (Unicode code points)."""

    title_max_chars: int
    body_max_chars: int
    reference_text_max_chars: int
    scope_max_chars: int

    def __post_init__(self) -> None:
        for name in ("title_max_chars", "body_max_chars", "reference_text_max_chars", "scope_max_chars"):
            object.__setattr__(self, name, _int(name, getattr(self, name), 1))


@dataclass(frozen=True)
class StorageLimits:
    """Storage concurrency, log, snapshot and migration limits injected from configuration."""

    busy_timeout_ms: int
    write_queue_max: int
    tx_batch_max: int
    wal_autocheckpoint_pages: int
    log_segment_max_bytes: int
    rebuild_batch_events: int
    replay_tolerance: float

    def __post_init__(self) -> None:
        object.__setattr__(self, "busy_timeout_ms", _int("busy_timeout_ms", self.busy_timeout_ms, 1))
        object.__setattr__(self, "write_queue_max", _int("write_queue_max", self.write_queue_max, 1))
        object.__setattr__(self, "tx_batch_max", _int("tx_batch_max", self.tx_batch_max, 1))
        object.__setattr__(
            self, "wal_autocheckpoint_pages", _int("wal_autocheckpoint_pages", self.wal_autocheckpoint_pages, 0)
        )
        object.__setattr__(self, "log_segment_max_bytes", _int("log_segment_max_bytes", self.log_segment_max_bytes, 1))
        object.__setattr__(self, "rebuild_batch_events", _int("rebuild_batch_events", self.rebuild_batch_events, 1))
        tolerance = _num("replay_tolerance", self.replay_tolerance)
        if tolerance < 0:
            raise ValueError("replay_tolerance must be >= 0")
        object.__setattr__(self, "replay_tolerance", tolerance)


@dataclass(frozen=True)
class BankSettings:
    """Filesystem layout settings owned by runtime configuration and injected by composition."""

    data_root: Path
    bank_file_name: str
    bank_dir_pattern: str

    def __post_init__(self) -> None:
        object.__setattr__(self, "data_root", Path(self.data_root))
        if not self.bank_file_name or any(sep in self.bank_file_name for sep in ("/", "\\")):
            raise ValueError("bank_file_name must be a plain file name")
        if self.bank_file_name in (".", ".."):
            raise ValueError("bank_file_name must not be a dot segment")
        if "{bank_id}" not in self.bank_dir_pattern:
            raise ValueError("bank_dir_pattern must contain {bank_id}")
        pattern_path = Path(self.bank_dir_pattern)
        if pattern_path.is_absolute() or ".." in pattern_path.parts or "\\" in self.bank_dir_pattern:
            raise ValueError("bank_dir_pattern must be a relative POSIX path")

    def bank_dir(self, bank_id: str) -> Path:
        if not isinstance(bank_id, str) or not _BANK_ID_RE.match(bank_id) or ".." in bank_id:
            raise StorageError(
                "E_BANK_ID_INVALID",
                "bank_id 必须是非空安全的标识",
                details={"bank_id": bank_id if isinstance(bank_id, str) else type(bank_id).__name__},
            )
        try:
            relative = self.bank_dir_pattern.format(bank_id=bank_id)
        except (KeyError, IndexError, ValueError) as exc:
            raise StorageError(
                "E_STORAGE_CONFIG_INVALID", "bank_dir_pattern 无法展开", details={"field": "bank_dir_pattern"}
            ) from exc
        relative_path = Path(relative)
        if relative_path.is_absolute() or ".." in relative_path.parts:
            raise StorageError(
                "E_STORAGE_CONFIG_INVALID",
                "bank_dir_pattern 展开后越出 data_root",
                details={"field": "bank_dir_pattern"},
            )
        return self.data_root / relative_path
