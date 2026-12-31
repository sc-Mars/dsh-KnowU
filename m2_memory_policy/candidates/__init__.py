"""Candidate capture / confirmation admission service (v5.1, KU-PRD-C-5712).

component_id: m2_memory_policy.candidates
change_reason: 新增候选队列服务：pending→submitted→confirmed/rejected 状态机、pending 隔离、确认写门与 append-only 候选审计。
"""

from .service import CandidateService, CandidateSettings

__all__ = ["CandidateService", "CandidateSettings"]
