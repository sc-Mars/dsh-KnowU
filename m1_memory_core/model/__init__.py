"""Frozen v5.0.0 memory vocabulary (stable structure contract).

component_id: m1_memory_core.model
change_reason: 承载冻结的节点/边稳定词汇与边界常量，只在记忆结构契约变更时修改。
"""

from .vocabulary import (
    ANCHOR_ID_PREFIX,
    EDGE_CHANNELS,
    EDGE_KINDS,
    NODE_STATUS_DERIVED,
    NODE_STATUS_STORED,
    SCENE_ANCHOR_ID_PREFIX,
    AnchorKind,
    DerivedNodeStatus,
    EdgeChannel,
    EdgeKind,
    EdgeStatus,
    NodeStatus,
    Polarity,
)

__all__ = [
    "ANCHOR_ID_PREFIX",
    "EDGE_CHANNELS",
    "EDGE_KINDS",
    "NODE_STATUS_DERIVED",
    "NODE_STATUS_STORED",
    "SCENE_ANCHOR_ID_PREFIX",
    "AnchorKind",
    "DerivedNodeStatus",
    "EdgeChannel",
    "EdgeKind",
    "EdgeStatus",
    "NodeStatus",
    "Polarity",
]
