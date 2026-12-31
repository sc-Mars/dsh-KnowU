"""External configuration loader owned by the composition root."""

from __future__ import annotations

import json
import math
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from common.diagnostics import KnowUError

_SCHEMA_VERSION = 1
_REQUIRED_FIELDS = (
    "schema_version",
    "data_root",
    "parameters_file",
    "bank_file_name",
    "bank_dir_pattern",
)
_OPTIONAL_FIELDS = ("archive_confirmation_ttl_seconds",)


class ConfigError(KnowUError):
    """Structured application-config error."""


@dataclass(frozen=True)
class AppConfig:
    schema_version: int
    data_root: Path
    parameters_file: Path
    bank_file_name: str
    bank_dir_pattern: str
    source_file: Path
    archive_confirmation_ttl_seconds: float | None = None


def _invalid(message: str, *, key: str | None = None, expected: Any = None, actual: Any = None, file: str | None = None) -> ConfigError:
    return ConfigError(
        "COMPOSITION_CONFIG_INVALID",
        message,
        details={"file": file, "key": key, "expected": expected, "actual": actual},
    )


def load_app_config(path: str | Path) -> AppConfig:
    """Read external JSON config; relative paths resolve against the config file directory."""

    source = Path(path)
    label = str(source)
    if not source.is_file():
        raise _invalid("应用配置文件不存在", key=None, expected="existing JSON config file", actual=label, file=label)
    try:
        document = json.loads(source.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise _invalid("应用配置文件无法解析", expected="valid JSON object", actual=str(exc), file=label) from exc
    if not isinstance(document, dict):
        raise _invalid("应用配置顶层必须是对象", expected="JSON object", actual=type(document).__name__, file=label)
    missing = [field for field in _REQUIRED_FIELDS if field not in document]
    if missing:
        raise _invalid(f"应用配置缺少必填字段：{missing}", key=",".join(missing), expected=list(_REQUIRED_FIELDS), actual=sorted(document), file=label)
    unknown = sorted(set(document) - set(_REQUIRED_FIELDS) - set(_OPTIONAL_FIELDS))
    if unknown:
        raise _invalid(f"应用配置含未知字段：{unknown}", key=",".join(unknown), expected=list(_REQUIRED_FIELDS), actual=sorted(document), file=label)
    if document["schema_version"] != _SCHEMA_VERSION:
        raise _invalid("schema_version 必须为 1", key="schema_version", expected=_SCHEMA_VERSION, actual=document["schema_version"], file=label)
    for field in ("data_root", "parameters_file", "bank_file_name", "bank_dir_pattern"):
        if not isinstance(document[field], str) or not document[field].strip():
            raise _invalid(f"{field} 必须是非空字符串", key=field, expected="non-empty string", actual=document[field], file=label)
    bank_file_name = document["bank_file_name"]
    if any(separator in bank_file_name for separator in ("/", "\\")) or bank_file_name in (".", ".."):
        raise _invalid("bank_file_name 必须是纯文件名", key="bank_file_name", expected="file name without separators", actual=bank_file_name, file=label)
    bank_dir_pattern = document["bank_dir_pattern"]
    if "{bank_id}" not in bank_dir_pattern or bank_dir_pattern.startswith("/") or "\\" in bank_dir_pattern or ".." in bank_dir_pattern:
        raise _invalid(
            "bank_dir_pattern 必须是含 {bank_id} 的相对 POSIX 目录模板",
            key="bank_dir_pattern",
            expected="relative pattern containing {bank_id}",
            actual=bank_dir_pattern,
            file=label,
        )
    base_dir = source.resolve().parent
    ttl = document.get("archive_confirmation_ttl_seconds")
    if ttl is not None:
        if (
            isinstance(ttl, bool)
            or not isinstance(ttl, (int, float))
            or not math.isfinite(float(ttl))
            or float(ttl) <= 0
        ):
            raise _invalid(
                "archive_confirmation_ttl_seconds 必须是大于 0 的有限数字",
                key="archive_confirmation_ttl_seconds",
                expected="number > 0",
                actual=ttl,
                file=label,
            )
        ttl = float(ttl)
    data_root = Path(document["data_root"])
    if not data_root.is_absolute():
        data_root = (base_dir / data_root).resolve()
    parameters_file = Path(document["parameters_file"])
    if not parameters_file.is_absolute():
        parameters_file = (base_dir / parameters_file).resolve()
    return AppConfig(
        schema_version=_SCHEMA_VERSION,
        data_root=data_root,
        parameters_file=parameters_file,
        bank_file_name=bank_file_name,
        bank_dir_pattern=bank_dir_pattern,
        source_file=source.resolve(),
        archive_confirmation_ttl_seconds=ttl,
    )
