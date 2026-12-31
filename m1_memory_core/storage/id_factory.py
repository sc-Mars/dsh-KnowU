"""Opaque identifier factory injected into the memory engine."""

from __future__ import annotations

import uuid
from typing import Protocol


class IdFactory(Protocol):
    def new(self, prefix: str) -> str: ...


class UuidIdFactory:
    """Default stable-prefix opaque identifier generator."""

    def new(self, prefix: str) -> str:
        if not isinstance(prefix, str) or not prefix.strip():
            raise ValueError("prefix must be a non-empty string")
        return f"{prefix}:{uuid.uuid4().hex}"
