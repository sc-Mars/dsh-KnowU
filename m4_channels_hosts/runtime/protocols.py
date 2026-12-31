"""Small structural protocols shared by runtime adapters (no import-time coupling)."""

from __future__ import annotations

from typing import Any, Protocol, runtime_checkable


@runtime_checkable
class ParameterReader(Protocol):
    """Read-only view over the M2 parameter source (only getters are consumed)."""

    def get(self, key: str) -> Any: ...

    def get_int(self, key: str) -> int: ...

    def get_str(self, key: str) -> str: ...

    def get_bool(self, key: str) -> bool: ...
