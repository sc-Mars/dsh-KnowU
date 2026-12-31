"""V1 retrieval and reference chain over the memory store (M1 stable capability).

component_id: m1_memory_core.retrieval
change_reason: 承载 V1 关键词与语义检索、两档返回与钻取、query_id 待反馈与节点参考原文链路，索引仅作可重建派生缓存。
"""

from .cache import CACHE_FILE_NAME
from .assoc import RelatedExpansionAdapter
from .defaults import FailClosedHostOriginalReader
from .embeddings import (
    DEGRADATION_REASONS,
    cosine_similarity,
    degradation_reason,
    normalize_embedding_status,
)
from .errors import RetrievalError
from .expansion import RelatedExpansionPort, split_recall_and_graph
from .log_reference_index import (
    LogReferenceIndex,
    keyword_token_hashes,
    keyword_tokens,
    make_log_pointer,
)
from .log_search import LogSearchService
from .models import EmbeddingStatus, FeedbackEvent, FullTierLinkRequest
from .ports import EmbeddingPort, FeedbackPort, FullTierLinkPort, HostOriginalReader
from .query_opt import (
    TASK_KINDS,
    analyze_query,
    extract_task_elements,
    rrf_fuse,
)
from .reference import (
    OriginalChainLinker,
    OriginalChainLinkPort,
    probe_pointer_readback,
    read_pointer_slice,
    verify_pointer_readback,
)
from .routing import (
    SceneRoutingPolicy,
    node_scene_weight,
    policy_from_settings,
    resolve_fused_scenes,
    scene_allowed,
)
from .service import RetrievalService
from .seeds import SeedCollector
from .settings import RetrievalSettings
from .structural import (
    StructuralQueryService,
    StructuralSettings,
    structural_query,
)
from .supersede_chain import supersede_chain
from .text import (
    TRADITIONAL_SIMPLIFIED_MAP,
    build_match_expr,
    build_original_index_ref,
    build_simple_tier,
    canonical_pointer,
    extract_query_terms,
    extract_terms,
    mode_for_channels,
    normalize_term_title,
    plan_reference_slice,
    render_preview,
    segment_text,
    validate_pointer,
)

__all__ = [
    "CACHE_FILE_NAME",
    "DEGRADATION_REASONS",
    "EmbeddingPort",
    "EmbeddingStatus",
    "FailClosedHostOriginalReader",
    "FeedbackEvent",
    "FeedbackPort",
    "FullTierLinkPort",
    "FullTierLinkRequest",
    "HostOriginalReader",
    "LogReferenceIndex",
    "LogSearchService",
    "OriginalChainLinkPort",
    "OriginalChainLinker",
    "RelatedExpansionPort",
    "RelatedExpansionAdapter",
    "RetrievalError",
    "RetrievalService",
    "RetrievalSettings",
    "SceneRoutingPolicy",
    "SeedCollector",
    "StructuralQueryService",
    "StructuralSettings",
    "TRADITIONAL_SIMPLIFIED_MAP",
    "TASK_KINDS",
    "analyze_query",
    "build_match_expr",
    "build_original_index_ref",
    "build_simple_tier",
    "canonical_pointer",
    "cosine_similarity",
    "degradation_reason",
    "extract_terms",
    "extract_query_terms",
    "extract_task_elements",
    "mode_for_channels",
    "node_scene_weight",
    "normalize_embedding_status",
    "normalize_term_title",
    "plan_reference_slice",
    "policy_from_settings",
    "probe_pointer_readback",
    "read_pointer_slice",
    "render_preview",
    "resolve_fused_scenes",
    "rrf_fuse",
    "scene_allowed",
    "segment_text",
    "split_recall_and_graph",
    "structural_query",
    "supersede_chain",
    "validate_pointer",
    "verify_pointer_readback",
    "keyword_token_hashes",
    "keyword_tokens",
    "make_log_pointer",
]
