"""Embedding-model lifecycle: manifest verification, non-blocking state and controls.

component_id: m5_platform.model
change_reason: 管理嵌入模型生命周期：清单驱动下载、逐文件校验、warming→ready|failed 如实状态、进度与重试控制、自动下载开关、语义可用性降级映射与 bge-m3 本地推理后端；向检索层提供 EmbeddingPort 适配，并向用户入口提供进度/重试/自动下载控制与首次联网说明。
"""

from .bge_m3 import BgeM3Runtime, EncoderBackend, SentenceTransformerBackend
from .controls import ModelControls
from .embedding_port import ModelManagerEmbeddingPort
from .manager import ModelManager
from .state import (
    STATE_ABSENT,
    STATE_FAILED,
    STATE_READY,
    STATE_WARMING,
    ModelLoadError,
    ModelRuntimePort,
    ModelSettings,
    ModelStatus,
    NullModelRuntime,
    SemanticAvailability,
)

__all__ = [
    "BgeM3Runtime",
    "EncoderBackend",
    "ModelLoadError",
    "ModelControls",
    "ModelManager",
    "ModelManagerEmbeddingPort",
    "ModelRuntimePort",
    "ModelSettings",
    "ModelStatus",
    "NullModelRuntime",
    "STATE_ABSENT",
    "STATE_FAILED",
    "STATE_READY",
    "STATE_WARMING",
    "SemanticAvailability",
    "SentenceTransformerBackend",
]
