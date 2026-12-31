"""V1 retrieval and reference chain over the memory store (M1 stable capability).

component_id: m1_memory_core.retrieval
change_reason: 承载 V1 关键词与语义检索、两档返回与钻取、query_id 待反馈与节点参考原文链路，索引仅作可重建派生缓存。
"""

from .cache import CACHE_FILE_NAME
from .defaults import FailClosedHostOriginalReader
from .embeddings import (
    DEGRADATION_REASONS,
    cosine_similarity,
    degradation_reason,
    normalize_embedding_status,
)
from .errors import RetrievalError
from .models import EmbeddingStatus, FeedbackEvent, FullTierLinkRequest
from .ports import EmbeddingPort, FeedbackPort, FullTierLinkPort, HostOriginalReader
from .service import RetrievalService
from .settings import RetrievalSettings
from .text import (
    build_match_expr,
    build_original_index_ref,
    build_simple_tier,
    canonical_pointer,
    extract_terms,
    mode_for_channels,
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
    "RetrievalError",
    "RetrievalService",
    "RetrievalSettings",
    "build_match_expr",
    "build_original_index_ref",
    "build_simple_tier",
    "canonical_pointer",
    "cosine_similarity",
    "degradation_reason",
    "extract_terms",
    "mode_for_channels",
    "normalize_embedding_status",
    "plan_reference_slice",
    "render_preview",
    "segment_text",
    "validate_pointer",
]
