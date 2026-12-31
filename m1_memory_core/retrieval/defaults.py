"""Default port implementations for the retrieval reference chain."""

from __future__ import annotations

from typing import Any, Mapping

from common.diagnostics import KnowUError


class FailClosedHostOriginalReader:
    """Default HostOriginalReader: no host transcript access -> explicit failure, never fake text."""

    def read_slice(self, pointer: Mapping[str, Any]) -> str:
        raise KnowUError(
            "reference_host_unavailable",
            "宿主原文读取器尚未接入（DSH 会话原文读取归宿主适配）；verify_host=true 时按 fail-closed 拒绝回读",
        )
