"""U/A/P related-edge channel policy, read-time composition and pure edge plans."""

from __future__ import annotations

import math
from typing import Any, Mapping, Sequence

from m1_memory_core.storage import EdgeComposeParams, compose_related_weight as _m1_compose_weight

from .errors import (
    CHANNEL_EVIDENCE_REQUIRED_CODE,
    EDGE_VALIDATION_CODE,
    PolicyError,
)
from .params import PolicyParams
from .text import view_get
from .validation import is_non_empty_str, is_valid_evidence_item, is_valid_source_ref

_CHANNELS = ("U", "A", "P")
_DIRECTIONS = ("+", "-")


def compose_related_weight(
    u: float,
    a: float,
    p: float,
    params: PolicyParams | EdgeComposeParams,
) -> float:
    """Single read-time formula delegated to the M1 storage implementation."""

    if isinstance(params, PolicyParams):
        compose_params = params.edge_compose_params()
    else:
        compose_params = params
    return _m1_compose_weight(u, a, p, compose_params)


def edge_exists(weight: float, params: PolicyParams) -> bool:
    """Existence layer: w >= edge.existence_threshold counts as existing (strict less = none)."""

    return float(weight) >= params.existence_threshold


def edge_floor_pass(weight: float, params: PolicyParams) -> bool:
    """Retrieval-side optional floor (0 = off); never changes channels or lifecycle."""

    floor = params.edge_floor
    return floor <= 0 or float(weight) >= floor


def evaluate_related_edge(u: float, a: float, p: float, params: PolicyParams) -> dict[str, Any]:
    """Read-time layering: compose -> existence -> optional retrieval floor -> confidence."""

    weight = compose_related_weight(u, a, p, params)
    exists = edge_exists(weight, params)
    return {
        "u": float(u),
        "a": float(a),
        "p": float(p),
        "weight": weight,
        "exists": exists,
        "retrieval_candidate": exists and edge_floor_pass(weight, params),
        "confidence": confidence_label(u, a, p) if exists else "none",
    }


def confidence_label(u: float, a: float, p: float) -> str:
    if u > 0:
        return "high"
    if a > 0:
        return "medium"
    if p > 0:
        return "low"
    return "none"


def channel_step(actor_kind: str, direction: str, current: float, params: PolicyParams) -> dict[str, Any]:
    """Saturating non-negative step: plus min(step, cap-v), minus min(step, v)."""

    if actor_kind not in _CHANNELS:
        raise ValueError(f"unknown channel: {actor_kind}")
    if direction not in _DIRECTIONS:
        raise ValueError(f"unknown direction: {direction}")
    if isinstance(current, bool) or not isinstance(current, (int, float)) or not math.isfinite(float(current)):
        raise ValueError("current must be a finite number")
    if current < 0:
        raise ValueError("current must be >= 0")
    current_value = float(current)
    cap = params.channel_cap(actor_kind)
    step = params.channel_step(actor_kind)
    if direction == "+":
        effective = min(step, max(0.0, cap - current_value))
        if effective <= 0:
            return {"magnitude": 0.0, "noop": True, "next": current_value}
        next_value = min(cap, current_value + effective)
    else:
        effective = min(step, current_value)
        if effective <= 0:
            return {"magnitude": 0.0, "noop": True, "next": current_value}
        next_value = max(0.0, current_value - effective)
    return {
        "magnitude": round(effective, 12),
        "noop": False,
        "next": round(next_value, 10),
    }


def channel_evidence_ok(actor_kind: str, evidence: Any, node: Any = None) -> bool:
    """Channel-specific evidence rules (U: receipt/pointer, A: any valid EvidenceItem, P: statistics)."""

    if actor_kind not in _CHANNELS:
        return False
    if not isinstance(evidence, (list, tuple)) or len(evidence) < 1:
        return False
    reference_text = view_get(node, "reference_text") if node is not None else None
    if not all(is_valid_evidence_item(item, reference_text) for item in evidence):
        return False
    if actor_kind == "U":
        for item in evidence:
            if item.get("kind") == "event" and is_non_empty_str(item.get("event_id")):
                return True
            if item.get("kind") == "citation":
                source_ref = item.get("source_ref")
                if (
                    isinstance(source_ref, Mapping)
                    and source_ref.get("kind") == "pointer"
                    and is_valid_source_ref(source_ref)
                ):
                    return True
        return False
    if actor_kind == "A":
        return True
    for item in evidence:
        if item.get("kind") == "event" and is_non_empty_str(item.get("event_id")):
            return True
        if item.get("kind") == "observation" and is_non_empty_str(item.get("note")):
            return True
    return False


def ensure_channel_evidence(actor_kind: str, evidence: Any, node: Any = None) -> None:
    if not channel_evidence_ok(actor_kind, evidence, node):
        raise PolicyError(
            CHANNEL_EVIDENCE_REQUIRED_CODE,
            "通道证据不满足该通道的证据规则",
            details={"channel": actor_kind},
        )


def feedback_evidence(channel: str, feedback_event: Mapping[str, Any], feedback_event_id: str) -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = [{"kind": "event", "event_id": feedback_event_id}]
    if channel == "A":
        parts: list[str] = []
        for key in ("evidence", "reason"):
            value = feedback_event.get(key)
            if isinstance(value, str) and value.strip():
                parts.append(value.strip())
        note = " | ".join(parts).strip()
        if note:
            items.append({"kind": "observation", "note": note})
    return items


def plan_feedback_edges(
    feedback_event: Mapping[str, Any],
    edges: Sequence[Mapping[str, Any]],
    params: PolicyParams,
) -> dict[str, Any]:
    """Pure planner (v5.1): delegate to the T1–T7 feedback policy planner.

    Feedback never creates related edges between used nodes anymore (5724: result nodes
    are not interlinked); it only adjusts existing active related edges' U/A/P channels,
    exposure counters and returns the ledger-ready attribution. ``created_pairs`` is kept
    as an always-empty compatibility key for older callers.
    """

    from ..feedback.policy import plan_feedback

    plan = plan_feedback(
        feedback_event,
        edges,
        params,
        feedback_event_id=feedback_event.get("feedback_event_id"),
    )
    plan["created_pairs"] = []
    return plan


def retrieval_p_evidence(query_id: Any) -> list[dict[str, Any]]:
    if not is_non_empty_str(query_id):
        raise PolicyError(
            CHANNEL_EVIDENCE_REQUIRED_CODE,
            "query_id is required for the full-tier P link",
            details={"channel": "P"},
        )
    evidence = [
        {"kind": "event", "event_id": query_id},
        {
            "kind": "observation",
            "note": "retrieval_full_tier_p_link; role A=source_text_node, B=query_keyword_term",
        },
    ]
    if not channel_evidence_ok("P", evidence):
        raise PolicyError(
            CHANNEL_EVIDENCE_REQUIRED_CODE,
            "P 通道证据不满足统计来源规则",
            details={"channel": "P"},
        )
    return evidence


def validate_creation_signals(
    signals: Any,
    params: PolicyParams,
    node: Any = None,
    *,
    node_exists: Any = None,
) -> list[dict[str, Any]]:
    """Validate create-time edge signals before any node is persisted."""

    if signals is None:
        return []
    if not isinstance(signals, (list, tuple)):
        raise PolicyError(EDGE_VALIDATION_CODE, "edge_signals must be an array")
    normalized: list[dict[str, Any]] = []
    for signal in signals:
        if not isinstance(signal, Mapping):
            raise PolicyError(EDGE_VALIDATION_CODE, "each edge signal must be an object")
        target_id = signal.get("target_node_id")
        if not is_non_empty_str(target_id):
            raise PolicyError(EDGE_VALIDATION_CODE, "edge signal requires target_node_id")
        channel = signal.get("channel")
        if channel not in _CHANNELS:
            raise PolicyError(EDGE_VALIDATION_CODE, "edge signal channel must be U|A|P", details={"channel": channel})
        direction = signal.get("direction", "+")
        if direction not in _DIRECTIONS:
            raise PolicyError(EDGE_VALIDATION_CODE, "edge signal direction must be + or -")
        evidence = signal.get("evidence")
        if not channel_evidence_ok(channel, evidence, node):
            raise PolicyError(
                CHANNEL_EVIDENCE_REQUIRED_CODE,
                "通道证据不满足该通道的证据规则",
                details={"channel": channel},
            )
        if node_exists is not None and not node_exists(target_id):
            raise PolicyError(
                EDGE_VALIDATION_CODE,
                "related edge target node does not exist",
                details={"node_id": target_id},
            )
        normalized.append(
            {
                "target_node_id": target_id,
                "channel": channel,
                "direction": direction,
                "evidence": [dict(item) for item in evidence],
            }
        )
    return normalized
