"""Read fields from mapping or attribute based read models (NodeView compatible)."""

from __future__ import annotations

from typing import Any, Mapping


def field_of(source: Any, name: str, default: Any = None) -> Any:
    if source is None:
        return default
    if isinstance(source, Mapping):
        return source.get(name, default)
    return getattr(source, name, default)
