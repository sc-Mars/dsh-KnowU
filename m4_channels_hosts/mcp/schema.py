"""Small JSON Schema subset validator for MCP tool arguments (no third-party deps)."""

from __future__ import annotations

import copy
from typing import Any, Mapping


class SchemaViolation(Exception):
    """Raised when arguments do not match the tool input schema."""

    def __init__(self, message: str, *, path: str = "$") -> None:
        super().__init__(message)
        self.message = message
        self.path = path


def _is_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _check_type(expected: str, value: Any) -> bool:
    if expected == "object":
        return isinstance(value, Mapping)
    if expected == "array":
        return isinstance(value, list)
    if expected == "string":
        return isinstance(value, str)
    if expected == "integer":
        return isinstance(value, int) and not isinstance(value, bool)
    if expected == "number":
        return _is_number(value)
    if expected == "boolean":
        return isinstance(value, bool)
    if expected == "null":
        return value is None
    return False


def validate_instance(schema: Mapping[str, Any], value: Any, *, path: str = "$") -> None:
    """Validate value against the supported JSON Schema subset; raise SchemaViolation."""

    if "anyOf" in schema:
        errors: list[str] = []
        for option in schema["anyOf"]:
            try:
                validate_instance(option, value, path=path)
                break
            except SchemaViolation as exc:
                errors.append(exc.message)
        else:
            raise SchemaViolation("不满足 anyOf 任一约束：" + "; ".join(errors), path=path)
    expected = schema.get("type")
    if isinstance(expected, list):
        if not any(_check_type(item, value) for item in expected):
            raise SchemaViolation(f"{path} 类型必须是 {expected} 之一", path=path)
    elif isinstance(expected, str):
        if not _check_type(expected, value):
            raise SchemaViolation(f"{path} 类型必须是 {expected}", path=path)
    if "enum" in schema and value not in schema["enum"]:
        raise SchemaViolation(f"{path} 必须是枚举值之一：{schema['enum']}", path=path)
    if isinstance(value, str):
        if "minLength" in schema and len(value) < int(schema["minLength"]):
            raise SchemaViolation(f"{path} 长度不得小于 {schema['minLength']}", path=path)
        if "maxLength" in schema and len(value) > int(schema["maxLength"]):
            raise SchemaViolation(f"{path} 长度不得超过 {schema['maxLength']}", path=path)
    if _is_number(value):
        if "minimum" in schema and value < schema["minimum"]:
            raise SchemaViolation(f"{path} 不得小于 {schema['minimum']}", path=path)
        if "maximum" in schema and value > schema["maximum"]:
            raise SchemaViolation(f"{path} 不得超过 {schema['maximum']}", path=path)
    if isinstance(value, (list, tuple)):
        if "maxItems" in schema and len(value) > int(schema["maxItems"]):
            raise SchemaViolation(f"{path} 元素个数不得超过 {schema['maxItems']}", path=path)
        if "minItems" in schema and len(value) < int(schema["minItems"]):
            raise SchemaViolation(f"{path} 元素个数不得少于 {schema['minItems']}", path=path)
        item_schema = schema.get("items")
        if isinstance(item_schema, Mapping):
            for index, item in enumerate(value):
                validate_instance(item_schema, item, path=f"{path}[{index}]")
    if isinstance(value, Mapping):
        properties = schema.get("properties") or {}
        for required in schema.get("required", []):
            if required not in value:
                raise SchemaViolation(f"缺少必填字段 {required}", path=path)
        additional = schema.get("additionalProperties", True)
        for key, item in value.items():
            child_path = f"{path}.{key}"
            if key in properties:
                validate_instance(properties[key], item, path=child_path)
            elif isinstance(additional, bool) and not additional:
                raise SchemaViolation(f"不允许的字段 {key}", path=child_path)
            elif isinstance(additional, Mapping):
                validate_instance(additional, item, path=child_path)


def apply_defaults(schema: Mapping[str, Any], value: Any) -> Any:
    """Return a copy with object-property defaults filled in (recursively)."""

    if not isinstance(schema, Mapping):
        return value
    if isinstance(value, Mapping):
        properties = schema.get("properties") or {}
        result = copy.deepcopy(dict(value))
        for key, prop_schema in properties.items():
            if key not in result and isinstance(prop_schema, Mapping) and "default" in prop_schema:
                result[key] = copy.deepcopy(prop_schema["default"])
            elif key in result:
                result[key] = apply_defaults(prop_schema, result[key])
        return result
    if isinstance(value, list) and isinstance(schema.get("items"), Mapping):
        return [apply_defaults(schema["items"], item) for item in value]
    return copy.deepcopy(value)
