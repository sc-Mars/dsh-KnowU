"""Composition-root startup error with component attribution."""

from __future__ import annotations

from typing import Any, Iterable

from common.diagnostics import KnowUError


class StartupError(KnowUError):
    """Wraps a construction failure and names the failing component and dependencies."""

    def __init__(self, component_id: str, dependencies: Iterable[str], cause: BaseException) -> None:
        deps = tuple(dependencies)
        cause_code = getattr(cause, "code", type(cause).__name__)
        message = (
            f"启动失败：组件 {component_id}（依赖：{', '.join(deps) or '无'}）"
            f" 原因 {cause_code}: {cause}"
        )
        details: dict[str, Any] = {
            "component_id": component_id,
            "dependencies": list(deps),
            "cause_code": cause_code,
            "cause_message": str(cause),
            "cause_details": getattr(cause, "details", None),
        }
        super().__init__("STARTUP_FAILED", message, details=details)
        self.component_id = component_id
        self.dependencies = deps
        self.cause_code = cause_code
