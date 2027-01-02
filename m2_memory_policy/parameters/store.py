"""Runtime parameter store: authoritative defaults + validated external overrides."""

from __future__ import annotations

import copy
import json
from pathlib import Path
from typing import Any

from common.diagnostics import Diagnostic

from .constraints import ConstraintViolation, check_cross_constraints, check_value
from .errors import ParameterError
from .registry import ParameterRegistry, load_registry

_FILE_LABEL_DEFAULT = "external parameter overrides (not configured)"
_TOP_LEVEL_FIELDS = {"schema_version", "overrides"}


class ParameterStore:
    """Resolve effective values by key from the registry plus an optional override file.

    Failure policy (EB-PARAM-03):
    - missing override file -> structured warning, authoritative defaults are used;
    - corrupt JSON / wrong envelope -> PARAM_FILE_INVALID (fail);
    - unknown key -> PARAM_UNKNOWN_KEY (fail);
    - inactive key -> PARAM_NOT_V1_ACTIVE (fail, never silently null);
    - non-overridable key -> PARAM_READ_ONLY (fail);
    - invalid type/value/range/cross-key -> PARAM_INVALID_TYPE / PARAM_INVALID_VALUE /
      PARAM_CROSS_CONSTRAINT (fail).
    ``reload()`` refreshes hot keys only and keeps restart-only keys at their
    start-time value while emitting PARAM_RESTART_REQUIRED warnings.
    Legacy ``anchor.overflow_policy="reject_new"`` normalizes to ``archive_lru``
    in memory with a PARAM_LEGACY_MIGRATED diagnostic; the parameter file is
    never rewritten here (persistent migration belongs to SettingsService and
    requires the P0 plugin-parameter gate).
    """

    def __init__(self, overrides_path: str | Path | None = None) -> None:
        self._registry: ParameterRegistry = load_registry()
        self._path: Path | None = Path(overrides_path) if overrides_path is not None else None
        self._closed = False
        overrides, alerts = self._read_overrides()
        self._values: dict[str, Any] = self._candidate_values(overrides)
        self._alerts: tuple[Diagnostic, ...] = tuple(alerts)

    # ------------------------------------------------------------------ public
    @property
    def source_path(self) -> str | None:
        return str(self._path) if self._path is not None else None

    @property
    def alerts(self) -> tuple[Diagnostic, ...]:
        return self._alerts

    def active_keys(self) -> tuple[str, ...]:
        return tuple(sorted(key for key, spec in self._registry.specs.items() if spec["v1_active"]))

    def get(self, key: str) -> Any:
        self._ensure_open()
        spec = self._registry.specs.get(key)
        if spec is None:
            raise ParameterError(
                "PARAM_UNKNOWN_KEY",
                f"未知参数键：{key}",
                file=self.source_path,
                key=key,
                expected="registered M2 parameter key",
                actual=key,
            )
        if not spec["v1_active"]:
            raise ParameterError(
                "PARAM_NOT_V1_ACTIVE",
                f"参数键在 V1 未启用：{key}（status={spec['status']}）",
                file=self.source_path,
                key=key,
                expected="v1_active=true",
                actual=spec["status"],
            )
        return copy.deepcopy(self._values[key])

    def get_int(self, key: str) -> int:
        value = self.get(key)
        if not isinstance(value, int) or isinstance(value, bool):
            raise ParameterError(
                "PARAM_INVALID_TYPE",
                f"参数 {key} 不是整数",
                file=self.source_path,
                key=key,
                expected="integer",
                actual=value,
            )
        return value

    def get_str(self, key: str) -> str:
        value = self.get(key)
        if not isinstance(value, str):
            raise ParameterError(
                "PARAM_INVALID_TYPE",
                f"参数 {key} 不是字符串",
                file=self.source_path,
                key=key,
                expected="string",
                actual=value,
            )
        return value

    def get_bool(self, key: str) -> bool:
        value = self.get(key)
        if not isinstance(value, bool):
            raise ParameterError(
                "PARAM_INVALID_TYPE",
                f"参数 {key} 不是布尔值",
                file=self.source_path,
                key=key,
                expected="boolean",
                actual=value,
            )
        return value

    def get_list(self, key: str) -> list[Any]:
        value = self.get(key)
        if not isinstance(value, list):
            raise ParameterError(
                "PARAM_INVALID_TYPE",
                f"参数 {key} 不是数组",
                file=self.source_path,
                key=key,
                expected="array",
                actual=value,
            )
        return value

    def reload(self) -> tuple[Diagnostic, ...]:
        """Re-read the override file; apply hot keys only (atomic on failure)."""

        self._ensure_open()
        overrides, alerts = self._read_overrides()
        candidate = self._candidate_values(overrides)
        effective = dict(candidate)
        new_alerts = list(alerts)
        for key, spec in sorted(self._registry.specs.items()):
            if not spec["v1_active"] or spec["reloadable"] == "hot":
                continue
            effective[key] = self._values[key]
            if candidate[key] != self._values[key]:
                new_alerts.append(
                    Diagnostic(
                        code="PARAM_RESTART_REQUIRED",
                        message=f"参数 {key} 标为 restart 生效，新覆盖值将在下次启动生效",
                        severity="warning",
                        details={
                            "file": self.source_path,
                            "key": key,
                            "expected": "restart to apply",
                            "actual": candidate[key],
                            "action": "kept start-time value",
                        },
                    )
                )
        self._validate_effective(effective)
        self._values = effective
        self._alerts = tuple(new_alerts)
        return self._alerts

    def close(self) -> None:
        self._closed = True

    # --------------------------------------------------------------- internals
    def _ensure_open(self) -> None:
        if self._closed:
            raise RuntimeError("ParameterStore is closed")

    def _file_label(self) -> str:
        return str(self._path) if self._path is not None else _FILE_LABEL_DEFAULT

    def _read_overrides(self) -> tuple[dict[str, Any], list[Diagnostic]]:
        if self._path is None:
            return {}, []
        path = self._path
        label = str(path)
        if not path.exists():
            return {}, [
                Diagnostic(
                    code="PARAM_FILE_MISSING",
                    message=f"参数覆盖文件不存在，使用权威默认值：{label}",
                    severity="warning",
                    details={
                        "file": label,
                        "key": None,
                        "expected": "existing JSON overrides file",
                        "actual": "missing",
                        "action": "using authoritative defaults",
                    },
                )
            ]
        try:
            text = path.read_text(encoding="utf-8")
        except OSError as exc:
            raise ParameterError(
                "PARAM_FILE_INVALID",
                f"无法读取参数覆盖文件：{label}",
                file=label,
                expected="readable UTF-8 JSON file",
                actual=type(exc).__name__,
            ) from exc
        try:
            document = json.loads(text)
        except json.JSONDecodeError as exc:
            raise ParameterError(
                "PARAM_FILE_INVALID",
                f"参数覆盖文件 JSON 损坏：{label}（{exc.msg}，第 {exc.lineno} 行第 {exc.colno} 列）",
                file=label,
                expected="valid JSON object",
                actual=f"JSONDecodeError: {exc.msg} at {exc.lineno}:{exc.colno}",
            ) from exc
        if not isinstance(document, dict):
            raise ParameterError(
                "PARAM_FILE_INVALID",
                f"参数覆盖文件顶层必须是对象：{label}",
                file=label,
                expected="JSON object",
                actual=type(document).__name__,
            )
        extra_fields = sorted(set(document) - _TOP_LEVEL_FIELDS)
        if extra_fields:
            raise ParameterError(
                "PARAM_FILE_INVALID",
                f"参数覆盖文件含未知顶层字段：{extra_fields}",
                file=label,
                key=None,
                expected="top-level keys: schema_version, overrides",
                actual=extra_fields,
            )
        if document.get("schema_version") != 1:
            raise ParameterError(
                "PARAM_FILE_INVALID",
                "参数覆盖文件 schema_version 必须为 1",
                file=label,
                expected=1,
                actual=document.get("schema_version"),
            )
        overrides = document.get("overrides", {})
        if not isinstance(overrides, dict):
            raise ParameterError(
                "PARAM_FILE_INVALID",
                "参数覆盖文件 overrides 必须是对象",
                file=label,
                expected="object mapping parameter keys to values",
                actual=type(overrides).__name__,
            )
        alerts: list[Diagnostic] = []
        normalized = dict(overrides)
        if normalized.get("anchor.overflow_policy") == "reject_new":
            # v5.1.2: reject_new is retired.  An old explicit configuration
            # loads cleanly by mapping it to archive_lru in memory only; the
            # on-disk file is left untouched for SettingsService to migrate
            # (backup/atomic write/audit/reload) after the P0 gate.
            normalized["anchor.overflow_policy"] = "archive_lru"
            alerts.append(
                Diagnostic(
                    code="PARAM_LEGACY_MIGRATED",
                    message="旧锚点超限策略 reject_new 已停用，内存中归一为 archive_lru（不修改参数文件）",
                    severity="warning",
                    details={
                        "file": label,
                        "key": "anchor.overflow_policy",
                        "old_value": "reject_new",
                        "new_value": "archive_lru",
                        "action": "in-memory normalization; persistent migration owned by SettingsService",
                    },
                )
            )
        return normalized, alerts

    def _candidate_values(self, overrides: dict[str, Any]) -> dict[str, Any]:
        candidate = {
            key: copy.deepcopy(spec["default"])
            for key, spec in self._registry.specs.items()
            if spec["v1_active"]
        }
        label = self._file_label()
        for key in sorted(overrides):
            value = overrides[key]
            spec = self._registry.specs.get(key)
            if spec is None:
                raise ParameterError(
                    "PARAM_UNKNOWN_KEY",
                    f"参数覆盖文件含未知键：{key}",
                    file=label,
                    key=key,
                    expected="registered M2 parameter key",
                    actual=key,
                )
            if not spec["v1_active"]:
                raise ParameterError(
                    "PARAM_NOT_V1_ACTIVE",
                    f"参数键在 V1 未启用，禁止写入覆盖值：{key}",
                    file=label,
                    key=key,
                    expected="v1_active=true",
                    actual=spec["status"],
                )
            if not spec["overridable"]:
                raise ParameterError(
                    "PARAM_READ_ONLY",
                    f"参数键不可外置覆盖：{key}",
                    file=label,
                    key=key,
                    expected="non-overridable fixed value",
                    actual=value,
                )
            candidate[key] = copy.deepcopy(value)
        self._validate_effective(candidate)
        return candidate

    def _validate_effective(self, values: dict[str, Any]) -> None:
        label = self._file_label()
        # Pass 1: own type/range/format constraints only, so an invalid value is
        # always reported against the offending key rather than a dependent key.
        # Pass 2: constraints that reference other resolved parameter values.
        for resolved_pass in (None, values):
            for key, spec in sorted(self._registry.specs.items()):
                if not spec["v1_active"]:
                    continue
                try:
                    check_value(spec, values[key], resolved_pass)
                except ConstraintViolation as exc:
                    raise ParameterError(
                        exc.code,
                        f"参数 {key} 取值非法：{exc}",
                        file=label,
                        key=key,
                        expected=spec.get("contract_constraints"),
                        actual=values[key],
                    ) from exc
        try:
            check_cross_constraints(self._registry.cross_key_constraints, values)
        except ConstraintViolation as exc:
            raise ParameterError(
                exc.code,
                f"跨键约束不满足：{exc}",
                file=label,
                key=exc.key,
                expected=exc.expected,
                actual=exc.actual,
            ) from exc
