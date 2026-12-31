"""Scene soft routing / fan-out fusion helpers for v5.1.0 (KU-PRD-C-5760).

Existing scene resolution (``m4_channels_hosts.mcp.scenes`` / ``facade.ensure_scene``)
stays the only source of scene identity.  This module only consumes the
resolved primary scene + ordered scene scope and the injected ``RetrievalSettings``
(no new mandatory ``scene_id`` input, no concept classifier, no node type change).

Rules implemented here:

* ``scene.route.enabled=False`` -> equal-weight multi-workspace query: every
  resolved scene in ``scene_scope`` is fused with weight 1.0.
* route enabled + ``scene.route.cross_scene_enabled=False`` -> only the current
  (primary) scene is fused.
* route enabled + cross-scene enabled -> fuse ``primary`` + the remaining
  resolved scenes, capped by ``scene.route.max_fused_scenes``.
* current-session scene weight (``scene.route.current_session_weight``) applies
  to the primary/current scene; other fused scenes get
  ``scene.cross_scene_weight_factor`` (default 0.8 from the registry).  Nodes
  without a scene are global and stay at 1.0.
* legacy direct calls without ``scene_scope`` keep the historical semantics:
  no current-session multiplier, yet the configured cross-scene factor still
  down-weights nodes belonging to another scene.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Sequence


@dataclass(frozen=True)
class SceneRoutingPolicy:
    enabled: bool
    max_fused_scenes: int
    current_session_weight: float
    cross_scene_enabled: bool
    cross_scene_weight_factor: float | None


def policy_from_settings(settings: Any) -> SceneRoutingPolicy:
    return SceneRoutingPolicy(
        enabled=bool(settings.scene_route_enabled),
        max_fused_scenes=int(settings.scene_route_max_fused_scenes),
        current_session_weight=float(settings.scene_route_current_session_weight),
        cross_scene_enabled=bool(settings.scene_route_cross_scene_enabled),
        cross_scene_weight_factor=(
            None
            if settings.cross_scene_weight_factor is None
            else float(settings.cross_scene_weight_factor)
        ),
    )


def resolve_fused_scenes(
    primary_scene_id: str,
    scene_scope: Sequence[str] | None,
    policy: SceneRoutingPolicy,
) -> tuple[str, ...] | None:
    """Return the effective fused scene ids, or ``None`` when no scope was given."""

    if scene_scope is None:
        return None
    scope = [item for item in scene_scope if isinstance(item, str) and item]
    if not policy.enabled:
        # Equal-weight multi-workspace query: keep the whole requested scope.
        return tuple(scope) if primary_scene_id in scope else tuple([primary_scene_id, *scope])
    if not policy.cross_scene_enabled:
        return (primary_scene_id,)
    ordered = [primary_scene_id] + [item for item in scope if item != primary_scene_id]
    limit = max(1, policy.max_fused_scenes)
    return tuple(ordered[:limit])


def node_scene_weight(
    node_scene_id: str | None,
    primary_scene_id: str,
    fused_scene_ids: tuple[str, ...] | None,
    policy: SceneRoutingPolicy,
) -> float:
    """Weight applied to one node's fused score for scene routing."""

    if not policy.enabled:
        return 1.0
    if node_scene_id is None:
        return 1.0
    if fused_scene_ids is None:
        # Legacy direct-service path: only the historical cross-scene factor.
        if node_scene_id != primary_scene_id and policy.cross_scene_weight_factor is not None:
            return policy.cross_scene_weight_factor
        return 1.0
    if node_scene_id == primary_scene_id:
        return policy.current_session_weight
    if node_scene_id in fused_scene_ids and policy.cross_scene_weight_factor is not None:
        return policy.cross_scene_weight_factor
    return 1.0


def scene_allowed(
    node_scene_id: str | None,
    fused_scene_ids: tuple[str, ...] | None,
) -> bool:
    if fused_scene_ids is None:
        return True
    if node_scene_id is None:
        return True
    return node_scene_id in fused_scene_ids


def routing_metadata(
    policy: SceneRoutingPolicy,
    primary_scene_id: str,
    fused_scene_ids: tuple[str, ...] | None,
    scene_scope: Sequence[str] | None,
) -> dict[str, Any]:
    return {
        "enabled": policy.enabled,
        "cross_scene_enabled": policy.cross_scene_enabled,
        "max_fused_scenes": policy.max_fused_scenes,
        "current_session_weight": policy.current_session_weight,
        "cross_scene_weight_factor": policy.cross_scene_weight_factor,
        "primary_scene_id": primary_scene_id,
        "requested_scene_ids": list(scene_scope) if scene_scope is not None else None,
        "fused_scene_ids": list(fused_scene_ids) if fused_scene_ids is not None else None,
        "fanout_scenes": len(fused_scene_ids) if fused_scene_ids is not None else None,
        "weighting": (
            "equal"
            if not policy.enabled
            else ("current_session_only" if not policy.cross_scene_enabled else "current_session_plus_cross_scene")
        ),
    }
