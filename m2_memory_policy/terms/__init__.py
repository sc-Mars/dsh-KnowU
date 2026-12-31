"""Word extraction, normalization and ordinary-node write-back (v5.1 T10).

component_id: m2_memory_policy.terms
change_reason: 承接抽词回写、同词原子复用与外部化规范化参数，向检索层提供 T10 端口。
"""

from .port import TermWritebackPort
from .service import TermExtractionService, TermExtractionSettings

__all__ = [
    "TermExtractionService",
    "TermExtractionSettings",
    "TermWritebackPort",
]
