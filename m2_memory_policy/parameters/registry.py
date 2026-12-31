"""Load and validate the single authoritative parameter registry."""

from __future__ import annotations

import json
from dataclasses import dataclass
from importlib import resources
from typing import Any, Mapping

from .constraints import ConstraintViolation, check_cross_constraints, check_value
from .errors import ParameterError

REGISTRY_RESOURCE = "registry.json"
REGISTRY_LABEL = "m2_memory_policy/parameters/registry.json"
SUPPORTED_TYPES = (
    "integer",
    "number",
    "boolean",
    "string",
    "enum",
    "array<string>",
    "array<enum>",
    "array<integer>",
)
VALID_STATUSES = ("initial", "pending_calibration", "reserved_v2")
REQUIRED_FIELDS = (
    "key",
    "group",
    "type",
    "default",
    "constraints",
    "contract_constraints",
    "description",
    "reloadable",
    "status",
    "v1_active",
    "overridable",
    "owner",
    "origin",
)


@dataclass(frozen=True)
class ParameterRegistry:
    document: Mapping[str, Any]
    specs: Mapping[str, Mapping[str, Any]]
    cross_key_constraints: tuple[Mapping[str, Any], ...]


def _registry_error(message: str, *, key: str | None = None, expected: Any = None, actual: Any = None) -> ParameterError:
    return ParameterError(
        "PARAM_REGISTRY_INVALID",
        message,
        file=REGISTRY_LABEL,
        key=key,
        expected=expected,
        actual=actual,
        action="fix registry",
    )


def load_registry_document() -> dict[str, Any]:
    """Return a fresh copy of the authoritative registry document."""

    try:
        raw = resources.files("m2_memory_policy.parameters").joinpath(REGISTRY_RESOURCE).read_text(encoding="utf-8")
        document = json.loads(raw)
    except (OSError, ValueError) as exc:  # pragma: no cover - packaging corruption
        raise _registry_error(f"无法读取参数注册表：{exc}") from exc
    if not isinstance(document, dict):
        raise _registry_error("参数注册表必须是 JSON 对象")
    return document


def _validate_spec_shape(spec: Any, index: int) -> dict[str, Any]:
    if not isinstance(spec, dict):
        raise _registry_error(f"keys[{index}] 必须是对象")
    for field in REQUIRED_FIELDS:
        if field not in spec:
            raise _registry_error(f"keys[{index}] 缺少字段 {field}", key=spec.get("key"))
    key = spec["key"]
    if not isinstance(key, str) or not key:
        raise _registry_error(f"keys[{index}].key 必须是非空字符串")
    if spec["type"] not in SUPPORTED_TYPES:
        raise _registry_error(f"不支持的参数类型：{spec['type']}", key=key, expected=SUPPORTED_TYPES, actual=spec["type"])
    if not isinstance(spec["constraints"], dict):
        raise _registry_error("constraints 必须是对象", key=key)
    if spec["reloadable"] not in ("hot", "restart"):
        raise _registry_error("reloadable 只能是 hot 或 restart", key=key, actual=spec["reloadable"])
    if spec["status"] not in VALID_STATUSES:
        raise _registry_error("未知 status", key=key, expected=VALID_STATUSES, actual=spec["status"])
    for boolean_field in ("v1_active", "overridable", "calibratable"):
        if boolean_field in spec and not isinstance(spec[boolean_field], bool):
            raise _registry_error(f"{boolean_field} 必须是布尔值", key=key, actual=spec[boolean_field])
    if not isinstance(spec["description"], str) or not spec["description"]:
        raise _registry_error("description 必须是非空字符串", key=key)
    if spec["status"] != "initial" and spec["v1_active"]:
        raise _registry_error("非 initial 状态的参数不得标为 v1_active", key=key, actual=spec["status"])
    if spec["v1_active"] and spec["default"] is None:
        raise _registry_error("V1 生效参数必须声明默认值", key=key)
    if not spec["v1_active"] and spec["overridable"]:
        raise _registry_error("V1 不启用的参数不得可覆盖", key=key)
    return dict(spec)


def load_registry() -> ParameterRegistry:
    """Load, validate and return the authoritative parameter registry."""

    document = load_registry_document()
    if document.get("schema_version") != 1:
        raise _registry_error("schema_version 必须为 1", actual=document.get("schema_version"))
    raw_keys = document.get("keys")
    if not isinstance(raw_keys, list) or not raw_keys:
        raise _registry_error("keys 必须是非空数组")
    specs: dict[str, dict[str, Any]] = {}
    for index, raw_spec in enumerate(raw_keys):
        spec = _validate_spec_shape(raw_spec, index)
        if spec["key"] in specs:
            raise _registry_error("参数键重复", key=spec["key"])
        specs[spec["key"]] = spec

    active_defaults = {key: spec["default"] for key, spec in specs.items() if spec["v1_active"]}
    for key, spec in specs.items():
        if not spec["v1_active"]:
            continue
        try:
            check_value(spec, active_defaults[key], active_defaults)
        except ConstraintViolation as exc:
            raise _registry_error(
                f"默认值不满足约束：{exc}",
                key=key,
                expected=spec.get("contract_constraints"),
                actual=spec.get("default"),
            ) from exc

    raw_cross = document.get("cross_key_constraints", [])
    if not isinstance(raw_cross, list):
        raise _registry_error("cross_key_constraints 必须是数组")
    cross_rules: list[dict[str, Any]] = []
    for rule in raw_cross:
        if not isinstance(rule, dict) or not all(field in rule for field in ("left", "op", "right")):
            raise _registry_error("跨键约束条目缺少 left/op/right", actual=rule)
        for side in ("left", "right"):
            ref_key = rule[side]
            if ref_key not in active_defaults:
                raise _registry_error("跨键约束引用了未激活或不存在的参数", key=ref_key)
        cross_rules.append(dict(rule))
    try:
        check_cross_constraints(cross_rules, active_defaults)
    except ConstraintViolation as exc:
        raise _registry_error(
            f"默认值不满足跨键约束：{exc}",
            key=exc.key,
            expected=exc.expected,
            actual=exc.actual,
        ) from exc

    return ParameterRegistry(
        document=document,
        specs=specs,
        cross_key_constraints=tuple(cross_rules),
    )
