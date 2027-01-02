"""Pure feedback policy planner: T1–T7 → U/A/P channel deltas, exposure counters, attribution.

No storage access happens here: callers pass active related edge views (with current
U/A/P values), optional exposure counters and optional attribution paths; the planner
returns deterministic actions and ledger entries. Magnitudes, caps, edge limit and
attribution decay are read from the injected PolicyParams (resolved from the registry).

Receipt-only observability (v5.1.2 E4): ``receipt_channel_deltas`` mirrors
``channel_deltas`` with additive inline ``weight_before``/``weight_after``/``weight_cap``/
``weight_saturated``/``weight_delta`` computed from the same planning state, and
``not_effective_reasons`` maps a real-path reason to its subjects:
  * edge ids: ``at_cap``, ``weight_saturated``, ``max_edges_per_update``, ``zero_magnitude``;
  * node ids: ``no_incident_edges`` (action-source nodes with no active related edge),
    ``no_used_nodes`` (recorded non-used nodes when neither used nodes nor path credit exist);
  * path indexes: ``no_path_credit`` (submitted attribution paths that credited no edge).
``channel_deltas`` itself stays the ledger payload, byte-for-byte unchanged; none of the
receipt-only fields are written to feedback_events or used by replay/g_t/weight formulas.
"""

from __future__ import annotations

from typing import Any, Mapping, Sequence

from m1_memory_core.storage import compose_related_weight

from .tiers import (
    TIER_CHANNELS,
    TIER_DEFAULT_DIRECTION,
    FeedbackTierError,
    resolve_feedback_tier,
)

CHANNEL_EVIDENCE_REQUIRED_CODE = "E_CHANNEL_EVIDENCE_REQUIRED"
FEEDBACK_EVENT_INVALID_CODE = "E_FEEDBACK_EVENT_INVALID"
WRITE_REQUEST_INVALID_CODE = "E_WRITE_REQUEST_INVALID"

_CHANNELS = ("U", "A", "P")


def _policy_error(code: str, message: str, details: dict[str, Any] | None = None) -> Exception:
    from ..write.errors import PolicyError

    return PolicyError(code, message, details=details or {})


def _tier_error(exc: FeedbackTierError) -> Exception:
    return _policy_error(FEEDBACK_EVENT_INVALID_CODE, exc.message, exc.details)


def _id_list(value: Any, field: str) -> list[str]:
    if value is None:
        return []
    if not isinstance(value, (list, tuple)) or not all(isinstance(item, str) and item.strip() for item in value):
        raise _policy_error(
            FEEDBACK_EVENT_INVALID_CODE,
            f"feedback event {field} must be an array of non-empty node ids",
            {"field": field},
        )
    return list(value)


def _dedupe(values: Sequence[str]) -> list[str]:
    seen: set[str] = set()
    out: list[str] = []
    for value in values:
        if value not in seen:
            seen.add(value)
            out.append(value)
    return out


def feedback_evidence_items(channel: str, event: Mapping[str, Any], event_id: str) -> list[dict[str, Any]]:
    """Evidence attached to a related_delta action (event receipt + semantic note for A)."""

    items: list[dict[str, Any]] = [{"kind": "event", "event_id": event_id}]
    raw_evidence = event.get("evidence")
    reason = event.get("reason")
    if isinstance(raw_evidence, (list, tuple)):
        for item in raw_evidence:
            if isinstance(item, Mapping) and item.get("kind"):
                items.append(dict(item))
    if channel == "A" or isinstance(raw_evidence, str):
        notes: list[str] = []
        if isinstance(raw_evidence, str) and raw_evidence.strip():
            notes.append(raw_evidence.strip())
        if isinstance(reason, str) and reason.strip():
            notes.append(reason.strip())
        if notes:
            items.append({"kind": "observation", "note": " | ".join(notes)})
    return items


def _has_a_evidence(event: Mapping[str, Any]) -> bool:
    """A (T3/T4) requires real evidence; ``reason`` alone is NOT evidence (5723)."""

    raw = event.get("evidence")
    if isinstance(raw, str) and raw.strip():
        return True
    if isinstance(raw, (list, tuple)):
        for item in raw:
            if not isinstance(item, Mapping):
                continue
            kind = item.get("kind")
            if kind == "observation" and isinstance(item.get("note"), str) and item["note"].strip():
                return True
            if kind == "event" and isinstance(item.get("event_id"), str) and item["event_id"].strip():
                return True
            if kind == "citation" and isinstance(item.get("source_ref"), Mapping) and item["source_ref"]:
                return True
    return False


def _normalize_edges(edges: Sequence[Mapping[str, Any]] | None) -> list[dict[str, Any]]:
    normalized: list[dict[str, Any]] = []
    for edge in edges or ():
        if not isinstance(edge, Mapping):
            continue
        edge_id = edge.get("id")
        if not isinstance(edge_id, str) or not edge_id:
            continue
        edge_type = edge.get("type", "related")
        if edge_type not in (None, "related"):
            continue
        state = edge.get("state")
        if state is None:
            state = "active" if edge.get("status", "active") == "active" else "archived"
        if state != "active":
            continue
        values = {}
        for channel in _CHANNELS:
            raw = edge.get(channel.lower(), 0.0)
            if isinstance(raw, bool) or not isinstance(raw, (int, float)):
                raw = 0.0
            values[channel] = max(0.0, float(raw))
        normalized.append(
            {
                "id": edge_id,
                "src_id": edge.get("src_id"),
                "dst_id": edge.get("dst_id"),
                "type": "related",
                "state": "active",
                "u": values["U"],
                "a": values["A"],
                "p": values["P"],
            }
        )
    normalized.sort(key=lambda item: item["id"])
    return normalized


def _normalize_paths(
    paths: Sequence[Mapping[str, Any]] | None,
    edges: Sequence[Mapping[str, Any]],
    params: Any,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    edge_ids = {edge["id"] for edge in edges}
    pair_to_edge: dict[tuple[str, str], str] = {}
    for edge in edges:
        pair = tuple(sorted((str(edge.get("src_id")), str(edge.get("dst_id")))))
        pair_to_edge[pair] = edge["id"]
    max_hops = int(params.attribution_max_hops)
    decay = float(params.attribution_path_decay)
    accepted: list[dict[str, Any]] = []
    skipped: list[dict[str, Any]] = []
    for index, raw in enumerate(paths or ()):
        if not isinstance(raw, Mapping):
            skipped.append({"path_index": index, "reason": "invalid_path"})
            continue
        nodes = raw.get("nodes")
        raw_edges = raw.get("edges")
        hops_raw = raw.get("hops")
        path_edges: list[str] = []
        hops: int | None = None
        if raw_edges is not None:
            if not isinstance(raw_edges, (list, tuple)) or not all(isinstance(item, str) for item in raw_edges):
                skipped.append({"path_index": index, "reason": "invalid_path"})
                continue
            path_edges = [edge_id for edge_id in raw_edges if edge_id in edge_ids]
            hops = int(hops_raw) if isinstance(hops_raw, int) and not isinstance(hops_raw, bool) else len(raw_edges)
        elif isinstance(nodes, (list, tuple)) and len(nodes) >= 2 and all(isinstance(item, str) for item in nodes):
            hops = len(nodes) - 1
            for left, right in zip(nodes, nodes[1:]):
                pair = tuple(sorted((str(left), str(right))))
                found = pair_to_edge.get(pair)
                if found is not None:
                    path_edges.append(found)
            if len(path_edges) != hops:
                # A path with a non-edge hop cannot be attributed to a single related edge chain;
                # keep only the resolvable edges but preserve hop count for the credit.
                pass
        else:
            skipped.append({"path_index": index, "reason": "invalid_path"})
            continue
        if hops is None or hops < 1:
            skipped.append({"path_index": index, "reason": "invalid_path"})
            continue
        if hops > max_hops:
            skipped.append({"path_index": index, "reason": "path_hops_exceeds_max_hops", "hops": hops})
            continue
        if not path_edges:
            skipped.append({"path_index": index, "reason": "path_no_related_edges", "hops": hops})
            continue
        credit = round(decay ** hops, 12)
        accepted.append(
            {
                "from": raw.get("from") if raw.get("from") is not None else (nodes[0] if isinstance(nodes, (list, tuple)) and nodes else None),
                "to": raw.get("to") if raw.get("to") is not None else (nodes[-1] if isinstance(nodes, (list, tuple)) and nodes else None),
                "hops": hops,
                "credit": credit,
                "edges": sorted(set(path_edges)),
            }
        )
    return accepted, skipped


def _compose_edge_weight(u: float, a: float, p: float, params: Any) -> float:
    """Read-only related-edge weight used for receipt observability.

    The formula itself stays owned by M1 (``compose_related_weight``); nothing computed
    here is written to the ledger or to an edge snapshot.
    """

    edge_params = params.edge_compose_params() if hasattr(params, "edge_compose_params") else params
    return float(compose_related_weight(float(u), float(a), float(p), edge_params))


def plan_feedback(
    feedback_event: Mapping[str, Any],
    edges: Sequence[Mapping[str, Any]] | None,
    params: Any,
    *,
    feedback_event_id: str | None = None,
    exposure_state: Mapping[str, int] | None = None,
    paths: Sequence[Mapping[str, Any]] | None = None,
    exposed_ids: Sequence[str] | None = None,
) -> dict[str, Any]:
    """Plan one feedback event deterministically (pure; no storage access)."""

    if not isinstance(feedback_event, Mapping):
        raise _policy_error(FEEDBACK_EVENT_INVALID_CODE, "feedback event must be an object")
    event_id = feedback_event_id or feedback_event.get("feedback_event_id")
    if not isinstance(event_id, str) or not event_id.strip():
        raise _policy_error(FEEDBACK_EVENT_INVALID_CODE, "feedback_event_id is required")
    try:
        resolved = resolve_feedback_tier(
            effect=feedback_event.get("effect"),
            tier=feedback_event.get("tier"),
            tier_direction=feedback_event.get("tier_direction"),
        )
    except FeedbackTierError as exc:
        raise _tier_error(exc) from exc
    tier = resolved["tier"]
    effect = resolved["effect"]
    direction = resolved["direction"]
    if tier in ("T3", "T4") and not _has_a_evidence(feedback_event):
        raise _policy_error(
            CHANNEL_EVIDENCE_REQUIRED_CODE,
            "A 通道反馈必须携带有效 evidence（reason 不能替代证据）",
            {"channel": "A", "tier": tier},
        )

    rejected_all = _dedupe(_id_list(feedback_event.get("rejected"), "rejected"))
    rejected_set = set(rejected_all)
    used_eff = [node for node in _dedupe(_id_list(feedback_event.get("used"), "used")) if node not in rejected_set]
    unused_all = _dedupe(_id_list(feedback_event.get("unused"), "unused"))
    unused_eff = [node for node in unused_all if node not in rejected_set and node not in set(used_eff)]

    if exposed_ids is not None:
        exposed = _dedupe(_id_list(list(exposed_ids), "exposed_ids"))
    elif feedback_event.get("exposed_ids") is not None:
        exposed = _dedupe(_id_list(feedback_event.get("exposed_ids"), "exposed_ids"))
    elif feedback_event.get("exposed_snapshot") is not None:
        exposed = _dedupe(_id_list(feedback_event.get("exposed_snapshot"), "exposed_snapshot"))
    else:
        exposed = _dedupe([*used_eff, *rejected_all, *unused_eff])
    used_set, rejected_eff_set = set(used_eff), set(rejected_all)
    unadopted = [node for node in exposed if node not in used_set and node not in rejected_eff_set]

    active_edges = _normalize_edges(edges)
    incident: dict[str, list[dict[str, Any]]] = {}
    for edge in active_edges:
        for endpoint in (edge.get("src_id"), edge.get("dst_id")):
            if isinstance(endpoint, str):
                incident.setdefault(endpoint, []).append(edge)
    for node in incident:
        incident[node].sort(key=lambda item: item["id"])

    caps = {"U": float(params.cap_u), "A": float(params.cap_a), "P": float(params.cap_p)}
    tier_magnitudes = {
        "T1": float(params.tier_t1),
        "T2": float(params.tier_t2),
        "T3": float(params.tier_t3),
        "T4": float(params.tier_t4),
    }
    max_edges = int(params.max_edges_per_update)
    accepted_paths, skipped_paths = _normalize_paths(paths, active_edges, params) if (paths and not used_eff and tier in ("T2", "T3", "T4") and direction != "-") else ([], [])

    # Running per-edge channel state; actions are emitted sequentially (negative T1 first).
    state: dict[str, dict[str, float]] = {
        edge["id"]: {"U": edge["u"], "A": edge["a"], "P": edge["p"]} for edge in active_edges
    }
    initial_state = {edge_id: dict(values) for edge_id, values in state.items()}
    edge_by_id = {edge["id"]: edge for edge in active_edges}

    # edge_id -> {"actions": [...], "priority": int, "credit": float}
    groups: dict[str, dict[str, Any]] = {}

    def _group(edge_id: str) -> dict[str, Any]:
        return groups.setdefault(edge_id, {"actions": [], "priority": 9, "credit": 0.0, "kind": "tier"})

    def _note_priority(edge_id: str, priority: int, credit: float) -> None:
        group = _group(edge_id)
        group["priority"] = min(group["priority"], priority)
        group["credit"] = max(group["credit"], credit)

    def _add_action(
        edge_id: str,
        channel: str,
        action_direction: str,
        magnitude: float,
        *,
        priority: int,
        credit: float,
        kind: str,
    ) -> None:
        if edge_id not in state:
            return
        _note_priority(edge_id, priority, credit)
        group = _group(edge_id)
        if kind != "tier":
            group["kind"] = kind
        current = state[edge_id][channel]
        magnitude = round(max(0.0, float(magnitude)), 10)
        if action_direction == "+":
            cap = caps[channel]
            after = min(cap, round(current + magnitude, 10))
            if after <= current + 1e-12 or magnitude <= 0:
                group["actions"].append(
                    {
                        "edge_id": edge_id,
                        "channel": channel,
                        "direction": "+",
                        "magnitude": 0.0,
                        "before": current,
                        "after": current,
                        "applied": False,
                        "skipped_reason": "at_cap" if current >= cap - 1e-12 else "zero_magnitude",
                        "kind": kind,
                        "priority": priority,
                        "credit": credit,
                    }
                )
                return
            effective = round(after - current, 10)
        else:
            if current <= 0 or magnitude <= 0:
                return
            effective = round(min(current, magnitude), 10)
            if effective <= 0:
                return
            after = round(max(0.0, current - effective), 10)
            if after > current:
                after = current
        state[edge_id][channel] = after
        group["actions"].append(
            {
                "edge_id": edge_id,
                "channel": channel,
                "direction": action_direction,
                "magnitude": effective,
                "before": current,
                "after": after,
                "applied": True,
                "kind": kind,
                "priority": priority,
                "credit": credit,
            }
        )

    # 1) rejected nodes: T1 strong negative on ALL existing non-zero channels (any effect/tier).
    t1_magnitude = tier_magnitudes["T1"]
    t1_seen: set[tuple[str, str]] = set()

    def _add_t1(edge: Mapping[str, Any], *, priority: int = 0) -> None:
        for channel in _CHANNELS:
            key = (edge["id"], channel)
            if key in t1_seen:
                continue
            t1_seen.add(key)
            _add_action(edge["id"], channel, "-", t1_magnitude, priority=priority, credit=1.0, kind="tier")

    for node in sorted(rejected_all):
        for edge in incident.get(node, ()):
            _add_t1(edge)

    # 2) tier specific actions on used nodes / attribution paths.
    positive_credit_by_edge: dict[str, float] = {}
    for path in accepted_paths:
        for edge_id in path["edges"]:
            positive_credit_by_edge[edge_id] = max(positive_credit_by_edge.get(edge_id, 0.0), path["credit"])

    explicit_nodes = sorted(set(used_eff))
    if tier == "T1":
        for node in explicit_nodes:
            for edge in incident.get(node, ()):
                _add_t1(edge)
    elif tier in ("T2", "T3", "T4"):
        tier_channel = {"T2": "U", "T3": "A", "T4": "A"}[tier]
        applied_direction = direction or ("+" if tier in ("T2", "T4") else "+")
        magnitude = tier_magnitudes[tier]
        if explicit_nodes:
            positive_seen: set[tuple[str, str]] = set()
            for node in explicit_nodes:
                for edge in incident.get(node, ()):
                    key = (edge["id"], tier_channel)
                    if key in positive_seen:
                        continue
                    positive_seen.add(key)
                    _add_action(edge["id"], tier_channel, applied_direction, magnitude, priority=0, credit=1.0, kind="tier")
        elif accepted_paths and applied_direction == "+":
            for edge_id in sorted(positive_credit_by_edge):
                credit = positive_credit_by_edge[edge_id]
                _add_action(
                    edge_id,
                    tier_channel,
                    "+",
                    magnitude * credit,
                    priority=1,
                    credit=credit,
                    kind="tier",
                )

    # 3) exposure counters: reset edges incident to adopted/rejected nodes, increment for
    #    exposed-but-unadopted nodes (T5/T7 are zero-action silence → no exposure updates).
    exposure_updates: list[dict[str, str]] = []
    increment_counts: dict[str, int] = {}
    reset_edges: list[str] = []
    increment_edges: list[str] = []
    if tier not in ("T5", "T7"):
        reset_set: set[str] = set()
        for node in sorted(used_set | rejected_eff_set):
            for edge in incident.get(node, ()):
                reset_set.add(edge["id"])
        increment_set: set[str] = set()
        for node in sorted(unadopted):
            for edge in incident.get(node, ()):
                if edge["id"] not in reset_set:
                    increment_set.add(edge["id"])
        reset_edges = sorted(reset_set)
        increment_edges = sorted(increment_set)
        counters = exposure_state or {}
        for edge_id in reset_edges:
            exposure_updates.append({"edge_id": edge_id, "action": "reset"})
        for edge_id in increment_edges:
            old = int(counters.get(edge_id, 0) or 0)
            new_value = old + 1
            increment_counts[edge_id] = new_value
            exposure_updates.append({"edge_id": edge_id, "action": "increment"})
        # 4) T6 consecutive-unadopted weakening (only related edges, only non-zero channels).
        if bool(params.evo_enabled):
            threshold = int(params.evo_consecutive_n)
            step = float(params.evo_weaken_step)
            for edge_id in increment_edges:
                if increment_counts.get(edge_id, 0) < threshold:
                    continue
                for channel in _CHANNELS:
                    _add_action(edge_id, channel, "-", step, priority=2, credit=1.0, kind="exposure_weaken")

    # 5) single-event edge cap: explicit used_nodes first, then path credit desc, then edge_id asc.
    mutating = [edge_id for edge_id, group in groups.items() if any(a["applied"] for a in group["actions"])]
    mutating.sort(key=lambda eid: (groups[eid]["priority"], -groups[eid]["credit"], eid))
    selected = set(mutating[: max(0, max_edges)])
    channel_deltas: list[dict[str, Any]] = []
    applied_actions: list[dict[str, Any]] = []
    skipped_edges: list[dict[str, str]] = []
    for edge_id in sorted(groups):
        group = groups[edge_id]
        group_selected = edge_id in selected
        drop = (not group_selected) and any(action["applied"] for action in group["actions"])
        if drop:
            skipped_edges.append({"edge_id": edge_id, "reason": "max_edges_per_update"})
        for action in group["actions"]:
            entry = {
                "edge_id": action["edge_id"],
                "channel": action["channel"],
                "direction": action["direction"],
                "magnitude": action["magnitude"],
                "before": action["before"],
                "after": action["after"],
                "applied": bool(action["applied"]) and group_selected,
            }
            if not entry["applied"]:
                reason = action.get("skipped_reason") if not action["applied"] else None
                entry["skipped_reason"] = reason or "max_edges_per_update"
                if action["applied"]:
                    # Edge dropped by the cap: channel state is unchanged.
                    entry["before"] = initial_state[edge_id][action["channel"]]
                    entry["after"] = initial_state[edge_id][action["channel"]]
                    entry["magnitude"] = 0.0
                elif reason is None:
                    entry["magnitude"] = 0.0
            channel_deltas.append(dict(entry))
            if entry["applied"]:
                applied_actions.append(
                    {
                        **entry,
                        "kind": action["kind"],
                        "priority": action["priority"],
                        "credit": action["credit"],
                    }
                )

    strengthened_edges = {a["edge_id"] for a in applied_actions if a["direction"] == "+"}
    weakened_edges = {a["edge_id"] for a in applied_actions if a["direction"] == "-"}

    # ------------------------------------------------------------------ receipt-only observability
    # Additive response fields computed inline from the real planning path. ``channel_deltas``
    # above stays byte-for-byte the ledger payload; these copies never reach feedback_events.
    weight_cap = float(params.w_cap)
    weight_tolerance = 1e-12
    weight_state = {edge_id: dict(values) for edge_id, values in initial_state.items()}
    receipt_channel_deltas: list[dict[str, Any]] = []
    for entry in channel_deltas:
        edge_id = entry["edge_id"]
        channel = entry["channel"]
        state = weight_state[edge_id]
        weight_before = _compose_edge_weight(state["U"], state["A"], state["P"], params)
        if entry["applied"]:
            state[channel] = float(entry["after"])
        weight_after = _compose_edge_weight(state["U"], state["A"], state["P"], params)
        weight_delta = weight_after - weight_before
        weight_saturated = bool(
            entry["applied"]
            and entry["direction"] == "+"
            and weight_before >= weight_cap - weight_tolerance
            and weight_after >= weight_cap - weight_tolerance
            and weight_delta <= weight_tolerance
        )
        receipt_channel_deltas.append(
            {
                **entry,
                "weight_before": weight_before,
                "weight_after": weight_after,
                "weight_cap": weight_cap,
                "weight_saturated": weight_saturated,
                "weight_delta": weight_delta,
            }
        )

    reasons: dict[str, list[Any]] = {}

    def _reason(name: str, subject: Any) -> None:
        bucket = reasons.setdefault(name, [])
        if subject not in bucket:
            bucket.append(subject)

    for entry in receipt_channel_deltas:
        if entry["weight_saturated"]:
            _reason("weight_saturated", entry["edge_id"])
    for entry in channel_deltas:
        if entry["applied"]:
            continue
        skipped_reason = entry.get("skipped_reason")
        if isinstance(skipped_reason, str) and skipped_reason:
            _reason(skipped_reason, entry["edge_id"])
    for item in skipped_edges:
        _reason(item["reason"], item["edge_id"])

    # Nodes that were real action sources for this event but have no active related edge.
    source_nodes: set[str] = set(rejected_all)
    if tier in ("T1", "T2", "T3", "T4"):
        source_nodes.update(explicit_nodes)
    for node in sorted(source_nodes):
        if not incident.get(node):
            _reason("no_incident_edges", node)

    if tier in ("T2", "T3", "T4") and not explicit_nodes:
        path_credit_available = bool(accepted_paths and applied_direction == "+")
        if not path_credit_available:
            # No explicit used node and no attributable path: record the non-credited nodes
            # carried by the event (may be empty when the event named no node at all).
            reasons["no_used_nodes"] = sorted(set(unused_eff) | rejected_eff_set)
        if paths and applied_direction == "+" and not positive_credit_by_edge:
            reasons["no_path_credit"] = sorted(
                {
                    skipped["path_index"]
                    for skipped in skipped_paths
                    if isinstance(skipped.get("path_index"), int)
                }
            )
    not_effective_reasons = {key: sorted(value) for key, value in sorted(reasons.items())}

    supersede_candidates: list[str] = []
    correction_required = False
    if tier == "T1":
        supersede_candidates = sorted(used_set | rejected_eff_set)
        confirmed = bool(feedback_event.get("supersede_confirmed") or feedback_event.get("correction_confirmed"))
        correction_required = bool(supersede_candidates) and not confirmed
        if correction_required:
            attribution_hint = (
                "T1 只下调相关边，不建立替代边；如需替代旧结论，请显式确认后经 "
                "memory_merge(preview→confirm_token→confirm+confirmed_by=user:<id>) 或 "
                "save_memory(supersede) 建立，系统不自动替代"
            )
        else:
            attribution_hint = None
    else:
        attribution_hint = None

    attribution: dict[str, Any] = {
        "targets": [
            *({"node_id": node, "role": "used"} for node in sorted(used_set)),
            *({"node_id": node, "role": "rejected"} for node in sorted(rejected_eff_set)),
            *({"node_id": node, "role": "unused"} for node in sorted(unused_eff)),
            *(
                {"node_id": node, "role": "exposed_unadopted"}
                for node in sorted(unadopted)
                if node not in set(unused_eff)
            ),
        ],
        "target_node_ids": sorted(used_set | rejected_eff_set),
        "paths": [
            {
                "from": path.get("from"),
                "to": path.get("to"),
                "hops": path["hops"],
                "credit": path["credit"],
                "edges": path["edges"],
            }
            for path in accepted_paths
        ],
        "skipped": skipped_edges,
        "skipped_paths": skipped_paths,
        "max_edges_applied": len(selected),
        "max_edges_per_update": max_edges,
        "exposure": {
            "incremented": [
                {"edge_id": edge_id, "consecutive_unadopted": increment_counts[edge_id]}
                for edge_id in increment_edges
            ],
            "reset": reset_edges,
        },
        "correction_required": correction_required,
        "supersede_candidate_node_ids": supersede_candidates,
        "tier": tier,
        "effect": effect,
        "direction": direction,
        "explicit_tier": resolved["explicit_tier"],
        "legacy_effect": resolved["legacy_effect"],
        "label": resolved["label"],
    }
    if attribution_hint:
        attribution["correction_hint"] = attribution_hint
    if tier == "T6" or increment_counts:
        attribution["exposure_weaken_edges"] = sorted(
            {
                a["edge_id"]
                for a in applied_actions
                if a["kind"] == "exposure_weaken" and a["edge_id"] in increment_counts
            }
        )
    return {
        "feedback_event_id": event_id,
        "tier": tier,
        "effect": effect,
        "direction": direction,
        "explicit_tier": resolved["explicit_tier"],
        "legacy_effect": resolved["legacy_effect"],
        "label": resolved["label"],
        "actions": applied_actions,
        "channel_deltas": channel_deltas,
        "receipt_channel_deltas": receipt_channel_deltas,
        "not_effective_reasons": not_effective_reasons,
        "exposure_updates": exposure_updates,
        "attribution": attribution,
        "skipped": skipped_edges,
        "sets": {"U": sorted(used_set), "R": sorted(rejected_eff_set), "N": sorted(unused_eff)},
        "nodes_touched": len(used_set | rejected_eff_set | set(unused_eff)),
        "edges_strengthened": len(strengthened_edges),
        "edges_weakened": len(weakened_edges),
        "correction_required": correction_required,
        "supersede_candidate_node_ids": supersede_candidates,
        "exposed_ids": sorted(exposed),
        "exposure_counts": {edge_id: increment_counts[edge_id] for edge_id in increment_edges},
    }
