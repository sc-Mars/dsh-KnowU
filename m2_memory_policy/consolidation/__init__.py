"""Post-write persistent memory consolidation pipeline (v5.1, KU-PRD-C-5713).

component_id: m2_memory_policy.consolidation
change_reason: 新增巩固服务：持久队列、可重跑幂等、退出触发 drain、来源/去重写门与 P/A 通道边（不伪造 U）。
"""

from .service import (
    ConsolidationService,
    ConsolidationSettings,
    StructuredConclusionExtractor,
)

__all__ = [
    "ConsolidationService",
    "ConsolidationSettings",
    "StructuredConclusionExtractor",
]
