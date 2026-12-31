"""Declarative constraint interpreter for registry entries and override values.

The registry schema is intentionally small. It covers only the constraint kinds
frozen in v5.0.0 contracts (ranges, enums, string-array items, parameter-relative
bounds and cross-key comparisons); it is not a general JSON Schema engine.
"""

from __future__ import annotations

import math
import operator
from typing import Any, Mapping
from urllib.parse import urlsplit

_COMPARATORS = {
    ">=": operator.ge,
    "<=": operator.le,
    ">": operator.gt,
    "<": operator.lt,
    "==": operator.eq,
}


class ConstraintViolation(ValueError):
    """Internal violation translated into ParameterError by the store."""

    def __init__(
        self,
        code: str,
        message: str,
        *,
        key: str | None = None,
        expected: Any = None,
        actual: Any = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.key = key
        self.expected = expected
        self.actual = actual


def _is_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _is_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def _is_https_uri(value: str) -> bool:
    parsed = urlsplit(value)
    return parsed.scheme == "https" and bool(parsed.netloc)


def _fail(code: str, message: str, spec: Mapping[str, Any]) -> ConstraintViolation:
    return ConstraintViolation(
        code,
        message,
        key=spec.get("key"),
        expected=spec.get("contract_constraints") or "",
        actual=None,
    )


def _check_item(item_spec: Mapping[str, Any], item: Any, spec: Mapping[str, Any]) -> None:
    item_type = item_spec.get("type")
    if item_type == "string":
        if not isinstance(item, str):
            raise _fail("PARAM_INVALID_TYPE", "数组元素必须为字符串", spec)
        if item_spec.get("non_empty") and len(item) == 0:
            raise _fail("PARAM_INVALID_VALUE", "数组元素不得为空字符串", spec)
        if item_spec.get("format") == "https_uri" and not _is_https_uri(item):
            raise _fail("PARAM_INVALID_VALUE", "数组元素必须为 https URI", spec)
        if "enum" in item_spec and item not in item_spec["enum"]:
            raise _fail("PARAM_INVALID_VALUE", f"数组元素必须属于 {item_spec['enum']}", spec)
    elif item_type in ("integer", "number"):
        ok = _is_int(item) if item_type == "integer" else _is_number(item)
        if not ok:
            raise _fail("PARAM_INVALID_TYPE", f"数组元素必须为 {item_type}", spec)
        if "min" in item_spec and item < item_spec["min"]:
            raise _fail("PARAM_INVALID_VALUE", f"数组元素不得小于 {item_spec['min']}", spec)
        if "max" in item_spec and item > item_spec["max"]:
            raise _fail("PARAM_INVALID_VALUE", f"数组元素不得大于 {item_spec['max']}", spec)
    elif item_type == "enum":
        if not isinstance(item, str) or item not in item_spec.get("enum", []):
            raise _fail("PARAM_INVALID_VALUE", f"数组元素必须属于 {item_spec.get('enum', [])}", spec)
    else:
        raise _fail("PARAM_INVALID_VALUE", f"不支持的数组元素约束类型：{item_type}", spec)


def _check_scalar(spec: Mapping[str, Any], value: Any, constraints: Mapping[str, Any]) -> None:
    value_type = spec["type"]
    if value_type == "integer":
        if not _is_int(value):
            raise _fail("PARAM_INVALID_TYPE", "值必须为整数", spec)
    elif value_type == "number":
        if not _is_number(value):
            raise _fail("PARAM_INVALID_TYPE", "值必须为有限数字", spec)
    elif value_type == "boolean":
        if not isinstance(value, bool):
            raise _fail("PARAM_INVALID_TYPE", "值必须为布尔值", spec)
    elif value_type == "string":
        if not isinstance(value, str):
            raise _fail("PARAM_INVALID_TYPE", "值必须为字符串", spec)
    elif value_type == "enum":
        if not isinstance(value, str) or value not in constraints.get("enum", []):
            raise _fail("PARAM_INVALID_VALUE", f"值必须属于 {constraints.get('enum', [])}", spec)
    else:
        raise _fail("PARAM_INVALID_TYPE", f"未知标量类型：{value_type}", spec)


def check_value(spec: Mapping[str, Any], value: Any, resolved: Mapping[str, Any] | None = None) -> None:
    """Validate one parameter value; raise ConstraintViolation on failure."""

    constraints: Mapping[str, Any] = spec.get("constraints", {})
    value_type = spec["type"]
    if value_type.startswith("array<"):
        if not isinstance(value, list):
            raise _fail("PARAM_INVALID_TYPE", "值必须为数组", spec)
        item_spec = dict(constraints.get("items", {}))
        if value_type == "array<enum>" and "enum" not in item_spec:
            raise _fail("PARAM_INVALID_VALUE", "array<enum> 缺少元素枚举约束", spec)
        for item in value:
            _check_item(item_spec, item, spec)
        if "min_items" in constraints and len(value) < constraints["min_items"]:
            raise _fail("PARAM_INVALID_VALUE", f"数组元素个数不得少于 {constraints['min_items']}", spec)
        if "max_items" in constraints and len(value) > constraints["max_items"]:
            raise _fail("PARAM_INVALID_VALUE", f"数组元素个数不得多于 {constraints['max_items']}", spec)
        if constraints.get("unique") and len({repr(item) for item in value}) != len(value):
            raise _fail("PARAM_INVALID_VALUE", "数组元素不得重复", spec)
        return

    _check_scalar(spec, value, constraints)

    def violated(message: str, *, code: str = "PARAM_INVALID_VALUE") -> ConstraintViolation:
        return ConstraintViolation(
            code,
            message,
            key=spec.get("key"),
            expected=spec.get("contract_constraints") or "",
            actual=value,
        )

    if "fixed" in constraints and value != constraints["fixed"]:
        raise violated(f"值固定为 {constraints['fixed']}")
    if "enum" in constraints and value not in constraints["enum"]:
        raise violated(f"值必须属于 {constraints['enum']}")
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        if "min" in constraints and value < constraints["min"]:
            raise violated(f"值不得小于 {constraints['min']}")
        if "max" in constraints and value > constraints["max"]:
            raise violated(f"值不得大于 {constraints['max']}")
        if "exclusive_min" in constraints and value <= constraints["exclusive_min"]:
            raise violated(f"值必须大于 {constraints['exclusive_min']}")
        if "exclusive_max" in constraints and value >= constraints["exclusive_max"]:
            raise violated(f"值必须小于 {constraints['exclusive_max']}")
        if resolved is not None:
            for constraint_name, comparator in (
                ("lte_param", operator.le),
                ("lt_param", operator.lt),
                ("gte_param", operator.ge),
                ("gt_param", operator.gt),
                ("exclusive_max_param", operator.lt),
                ("exclusive_min_param", operator.gt),
            ):
                ref_key = constraints.get(constraint_name)
                if ref_key is None:
                    continue
                ref_value = resolved.get(ref_key)
                if not _is_number(ref_value):
                    raise violated(f"引用参数 {ref_key} 不可用")
                if not comparator(value, ref_value):
                    raise violated(f"值必须满足与 {ref_key} 的约束（{constraint_name}）")
    elif resolved is not None and any(
        name in constraints for name in ("lte_param", "lt_param", "gte_param", "gt_param")
    ):
        raise violated("字符串参数不支持数值型引用约束")

    if constraints.get("format") == "https_uri" and not _is_https_uri(value):
        raise violated("值必须为 https URI")


def check_cross_constraints(
    rules: tuple[Mapping[str, Any], ...] | list[Mapping[str, Any]],
    resolved: Mapping[str, Any],
) -> None:
    """Validate comparison-style cross-key constraints on resolved active values."""

    for rule in rules:
        left_key = rule["left"]
        right_key = rule["right"]
        op = rule["op"]
        rule_id = rule.get("id", "")
        expected = f"{rule_id} {left_key} {op} {right_key}".strip()
        left_value = resolved.get(left_key)
        right_value = resolved.get(right_key)
        if not (_is_number(left_value) and _is_number(right_value)):
            raise ConstraintViolation(
                "PARAM_CROSS_CONSTRAINT",
                f"跨键约束 {rule_id} 引用的参数不可用或不是数字",
                key=left_key,
                expected=expected,
                actual={"left": left_value, "right": right_value},
            )
        comparator = _COMPARATORS.get(op)
        if comparator is None:
            raise ConstraintViolation(
                "PARAM_CROSS_CONSTRAINT",
                f"不支持的跨键比较运算符：{op}",
                key=left_key,
                expected=expected,
                actual={"left": left_value, "right": right_value},
            )
        if not comparator(left_value, right_value):
            raise ConstraintViolation(
                "PARAM_CROSS_CONSTRAINT",
                f"跨键约束不满足：{left_key} {op} {right_key}",
                key=left_key,
                expected=expected,
                actual={"left": left_value, "right": right_value},
            )
