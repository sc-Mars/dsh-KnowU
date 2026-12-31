"""M2 injection gating and title-only rendering policy component.

component_id: m2_memory_policy.injection
change_reason: 注入门控与标题呈现：四类来源门控、条目上限与去重不补位、锚点排除与身份行、可见开关与无命中行为、曝光 rcpt 绑定及状态统计；并提供检索/存储端口适配。
"""

from .adapters import EngineInjectionStorageAdapter, RetrievalInjectionAdapter
from .errors import InjectionError
from .ids import filter_knowledge_node_ids, is_anchor_id, short_id
from .no_hit import NO_HIT_MESSAGE, NO_HIT_MESSAGE_CODE, active_query_no_result
from .normalize import normalize_title
from .policy import (
    InjectionConfigurationError,
    InjectionPolicy,
    ParameterSource,
    TitleNormalizeFlags,
    load_injection_policy,
)
from .ports import InjectionRetrievalPort, InjectionStoragePort
from .provenance import candidate_from_node, classify_provenance
from .render import (
    format_session_summary,
    render_block,
    render_entry,
    render_injection_text,
)
from .selection import select_injection, select_injection_with_details
from .service import InjectionService
from .state import (
    ExposureRegistry,
    InMemorySessionStateStore,
    SessionSeen,
    SessionState,
    SessionStateStore,
)
from .stats import StatusStats, compute_status_stats, stats_from_active_ids, with_status_stats
from .types import (
    DRILL_HINT,
    ExposureRecord,
    InjectionBlock,
    InjectionCandidate,
    InjectionContext,
    InjectionEntry,
    InjectionResult,
    InjectionSelection,
    InjectionStats,
    SelectedCandidate,
    SessionCounts,
    SourceCategory,
)

__all__ = [
    "DRILL_HINT",
    "EngineInjectionStorageAdapter",
    "ExposureRecord",
    "ExposureRegistry",
    "InMemorySessionStateStore",
    "InjectionBlock",
    "InjectionCandidate",
    "InjectionConfigurationError",
    "InjectionContext",
    "InjectionEntry",
    "InjectionError",
    "InjectionPolicy",
    "InjectionResult",
    "InjectionRetrievalPort",
    "InjectionSelection",
    "InjectionService",
    "InjectionStats",
    "InjectionStoragePort",
    "NO_HIT_MESSAGE",
    "NO_HIT_MESSAGE_CODE",
    "ParameterSource",
    "SelectedCandidate",
    "SessionCounts",
    "SessionSeen",
    "SessionState",
    "SessionStateStore",
    "SourceCategory",
    "StatusStats",
    "TitleNormalizeFlags",
    "RetrievalInjectionAdapter",
    "active_query_no_result",
    "candidate_from_node",
    "classify_provenance",
    "compute_status_stats",
    "filter_knowledge_node_ids",
    "format_session_summary",
    "is_anchor_id",
    "load_injection_policy",
    "normalize_title",
    "render_block",
    "render_entry",
    "render_injection_text",
    "select_injection",
    "select_injection_with_details",
    "short_id",
    "stats_from_active_ids",
    "with_status_stats",
]
