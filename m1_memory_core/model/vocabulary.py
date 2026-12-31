"""Stable memory vocabulary mirrored from the v5.0.0 storage contract.

This module intentionally defines no node-type enum and no node strength field:
all nodes (ordinary, anchor, term, concept) share one node model. Edge strengths
live only on edges.
"""

from __future__ import annotations

from enum import Enum


class EdgeKind(str, Enum):
    """The only three top-level edge kinds allowed by the frozen contract."""

    RELATED = "related"
    STRUCTURAL = "structural"
    SUPERSEDE = "supersede"


class EdgeChannel(str, Enum):
    """The three non-negative channels carried by a related edge."""

    U = "U"
    A = "A"
    P = "P"


class NodeStatus(str, Enum):
    """Node status values that may be stored."""

    ACTIVE = "active"
    ARCHIVED = "archived"
    REJECTED = "rejected"


class DerivedNodeStatus(str, Enum):
    """Node status derived at read time (never stored)."""

    SUPERSEDED = "superseded"


class EdgeStatus(str, Enum):
    """Lifecycle status stored on an edge."""

    ACTIVE = "active"
    ARCHIVED = "archived"


class Polarity(str, Enum):
    """Polarity values accepted by the node model."""

    POSITIVE = "positive"
    NEGATIVE = "negative"
    NEUTRAL = "neutral"
    NONE = "none"


class AnchorKind(str, Enum):
    """Anchor kinds, all stored in the same ordinary node table."""

    SCENE = "scene"
    SESSION = "session"
    IDE = "ide"
    GLOBAL = "global"


ANCHOR_ID_PREFIX = "anchor:v1:"
SCENE_ANCHOR_ID_PREFIX = "anchor:v1:scene:"

EDGE_KINDS: tuple[str, ...] = tuple(item.value for item in EdgeKind)
EDGE_CHANNELS: tuple[str, ...] = tuple(item.value for item in EdgeChannel)
NODE_STATUS_STORED: tuple[str, ...] = tuple(item.value for item in NodeStatus)
NODE_STATUS_DERIVED: tuple[str, ...] = tuple(item.value for item in DerivedNodeStatus)
