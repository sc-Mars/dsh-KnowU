"""Deterministic feedback ledger replay and derived exposure-state rebuild (5703/5729)."""

from __future__ import annotations

import hashlib
import json
from typing import Any, Mapping

from m1_memory_core.storage import (
    Actor,
    EdgeComposeParams,
    FeedbackExposureSyncOp,
    FeedbackLedgerStore,
    MemoryEngine,
    compose_related_weight,
)

_CHANNELS = ("U", "A", "P")


def _canonical(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _compose_params(snapshot: Mapping[str, Any]) -> EdgeComposeParams | None:
    keys = ("edge.w_cap", "edge.w_cap_ratio", "edge.channel_cap.u", "edge.channel_cap.a", "edge.channel_cap.p")
    if not all(key in snapshot for key in keys):
        return None
    return EdgeComposeParams(
        float(snapshot["edge.w_cap"]),
        float(snapshot["edge.w_cap_ratio"]),
        float(snapshot["edge.channel_cap.u"]),
        float(snapshot["edge.channel_cap.a"]),
        float(snapshot["edge.channel_cap.p"]),
    )


def replay_feedback_ledger(
    engine: MemoryEngine,
    *,
    tolerance: float | None = None,
    ledger: FeedbackLedgerStore | None = None,
    include_event_weights: bool = True,
) -> dict[str, Any]:
    """Replay feedback_events in seq order and compare with online edge snapshots.

    Non-feedback deltas on the same edge (creation signals, P links) are folded first as a
    deterministic baseline, then every applied ledger delta is replayed on top. Weight is
    recomputed with the engine's current compose parameters and compared to the online
    snapshot within ``edge.snapshot.replay_tolerance`` (default 1e-9).
    """

    tol = float(engine.storage_limits.replay_tolerance if tolerance is None else tolerance)
    ledger = ledger or getattr(engine, "feedback", None) or FeedbackLedgerStore(engine)
    rows = ledger.list()
    feedback_event_ids = {row["event_id"] for row in rows}

    max_channel_diff = 0.0
    max_weight_diff = 0.0
    max_chain_diff = 0.0
    deltas_replayed = 0
    rows_realtime = 0
    rows_backfill = 0
    params_hash_mismatches: list[str] = []
    event_weights: list[dict[str, Any]] = []
    running: dict[str, dict[str, float]] = {}
    touched_edges: set[str] = set()

    for row in rows:
        if row.get("batch_id") is None:
            rows_realtime += 1
        else:
            rows_backfill += 1
        snapshot = row.get("params_snapshot") or {}
        if _sha256(_canonical(snapshot)) != row.get("params_hash"):
            params_hash_mismatches.append(row["event_id"])
        event_compose = _compose_params(snapshot)
        for delta in row.get("channel_deltas") or []:
            if not delta.get("applied"):
                continue
            edge_id = delta["edge_id"]
            channel = delta["channel"]
            direction = delta["direction"]
            magnitude = float(delta["magnitude"])
            before = float(delta["before"])
            after = float(delta["after"])
            current = running.setdefault(edge_id, {"U": 0.0, "A": 0.0, "P": 0.0})
            expected_after = before + magnitude if direction == "+" else max(0.0, before - magnitude)
            max_chain_diff = max(max_chain_diff, abs(expected_after - after))
            current[channel] = after
            touched_edges.add(edge_id)
            deltas_replayed += 1
            if include_event_weights and event_compose is not None:
                weight = compose_related_weight(current["U"], current["A"], current["P"], event_compose)
                event_weights.append(
                    {
                        "seq": row["seq"],
                        "edge_id": edge_id,
                        "weight": weight,
                        "params_hash": row.get("params_hash"),
                    }
                )

    mismatched: set[str] = set()
    if max_chain_diff > tol:
        mismatched.add("<ledger-delta-consistency>")
    for edge_id in sorted(touched_edges):
        baseline = {"U": 0.0, "A": 0.0, "P": 0.0}
        for event in engine.ledger.read_events(edge_id):
            if event.kind != "related_delta" or event.actor_kind not in baseline:
                continue
            is_feedback = any(
                isinstance(item, Mapping)
                and item.get("kind") == "event"
                and item.get("event_id") in feedback_event_ids
                for item in event.evidence
            )
            if is_feedback:
                continue
            channel = event.actor_kind
            if event.direction == "+":
                baseline[channel] += float(event.magnitude)
            else:
                baseline[channel] = max(0.0, baseline[channel] - float(event.magnitude))
        state = dict(baseline)
        for row in rows:
            for delta in row.get("channel_deltas") or []:
                if not delta.get("applied") or delta.get("edge_id") != edge_id:
                    continue
                channel = delta["channel"]
                magnitude = float(delta["magnitude"])
                if delta["direction"] == "+":
                    state[channel] += magnitude
                else:
                    state[channel] = max(0.0, state[channel] - magnitude)
        online = engine.edges.get_snapshot(edge_id, engine.edge_params)
        if online is None:
            mismatched.add(edge_id)
            continue
        online_values = {"U": online.u, "A": online.a, "P": online.p}
        for channel in _CHANNELS:
            diff = abs(state[channel] - online_values[channel])
            max_channel_diff = max(max_channel_diff, diff)
            if diff > tol:
                mismatched.add(edge_id)
        weight = compose_related_weight(state["U"], state["A"], state["P"], engine.edge_params)
        weight_diff = abs(weight - online.weight)
        max_weight_diff = max(max_weight_diff, weight_diff)
        if weight_diff > tol:
            mismatched.add(edge_id)

    verdict = "pass" if not mismatched and not params_hash_mismatches else "fail"
    return {
        "verdict": verdict,
        "tolerance": tol,
        "events_replayed": rows_realtime,
        "backfill_rows": rows_backfill,
        "deltas_replayed": deltas_replayed,
        "edges_checked": len(touched_edges),
        "max_abs_diff_channels": max_channel_diff,
        "max_abs_diff_weight": max_weight_diff,
        "max_chain_diff": max_chain_diff,
        "mismatched_edges": sorted(mismatched),
        "params_hash_mismatches": params_hash_mismatches,
        "event_weights": event_weights if include_event_weights else [],
        "ledger_seq": rows[-1]["seq"] if rows else 0,
    }


def rebuild_exposure_state(
    engine: MemoryEngine,
    *,
    ledger: FeedbackLedgerStore | None = None,
    actor: Actor | None = None,
) -> dict[str, Any]:
    """Rebuild the derived edge_exposure_state cache from feedback_events attribution.

    The rebuild is upsert-only (zero DELETE): every related edge gets a state row, untouched
    edges get consecutive_unadopted=0 / last_signal_seq=0.
    """

    ledger = ledger or getattr(engine, "feedback", None) or FeedbackLedgerStore(engine)
    rows = ledger.list()
    computed: dict[str, dict[str, Any]] = {}
    rows_scanned = 0
    for row in rows:
        rows_scanned += 1
        attribution = row.get("attribution") or {}
        exposure = attribution.get("exposure") or {}
        for edge_id in exposure.get("reset") or []:
            computed[edge_id] = {
                "edge_id": edge_id,
                "consecutive_unadopted": 0,
                "last_signal_seq": int(row["seq"]),
                "updated_at": row["created_at"],
            }
        for item in exposure.get("incremented") or []:
            if not isinstance(item, Mapping):
                continue
            edge_id = item.get("edge_id")
            if not isinstance(edge_id, str):
                continue
            old = int((computed.get(edge_id) or {}).get("consecutive_unadopted", 0))
            value = item.get("consecutive_unadopted")
            new_value = int(value) if isinstance(value, int) and not isinstance(value, bool) else old + 1
            computed[edge_id] = {
                "edge_id": edge_id,
                "consecutive_unadopted": max(0, new_value),
                "last_signal_seq": int(row["seq"]),
                "updated_at": row["created_at"],
            }
    before = {item["edge_id"]: item["consecutive_unadopted"] for item in ledger.exposure_state()}
    states: list[dict[str, Any]] = []
    now = engine.now_rfc3339()
    for edge in engine.edges.list(edge_type="related"):
        entry = computed.get(edge.id)
        if entry is None:
            entry = {
                "edge_id": edge.id,
                "consecutive_unadopted": 0,
                "last_signal_seq": 0,
                "updated_at": now,
            }
        states.append(entry)
    ctx = engine.issue_context(
        operation_id=engine.id_factory.new("op"),
        actor=actor or Actor("program", "program:feedback-replay"),
    )
    result = engine.submit(FeedbackExposureSyncOp(states=states), ctx).first
    after = {item["edge_id"]: item["consecutive_unadopted"] for item in ledger.exposure_state()}
    return {
        "rows_scanned": rows_scanned,
        "edges_synced": int(result.get("upserted", 0)),
        "rebuilt": after,
        "diffs_fixed": sorted(edge_id for edge_id in set(before) | set(after) if before.get(edge_id) != after.get(edge_id)),
    }
