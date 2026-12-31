"""Cross-domain structured diagnostics contract.

component_id: common.diagnostics
change_reason: 提供全仓共享的结构化诊断值对象与可携带错误码的基础异常。
"""

from ._model import Diagnostic, KnowUError

__all__ = ["Diagnostic", "KnowUError"]
