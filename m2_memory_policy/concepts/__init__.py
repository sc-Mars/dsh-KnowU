"""Concept promotion as ordinary upper-node reuse with evidence (v5.1 M-158).

component_id: m2_memory_policy.concepts
change_reason: 承载概念升格：普通上位节点复用、阈值与证据、操作记录（不自动写边）。
"""

from .service import ConceptPromotionService

__all__ = ["ConceptPromotionService"]
