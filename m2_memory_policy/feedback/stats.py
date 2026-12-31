"""Feedback observability helpers: G_t exclusion of history_backfill and ledger coverage."""

from __future__ import annotations

from typing import Any, Mapping

from m1_memory_core.storage import FeedbackLedgerStore, MemoryEngine


def _provenance_of(evidence: Any) -> set[str]:
    values: set[str] = set()
    for item in evidence or ():
        if isinstance(item, Mapping) and isinstance(item.get("provenance"), str):
            values.add(item["provenance"])
    return values


def compute_g_t(engine: MemoryEngine, *, scene_id: str | None = None) -> dict[str, Any]:
    """Sum positive U-channel retrieval gain, EXCLUDING history_backfill provenance.

    G_t is derived from append-only ``edge_events`` (actor_kind='U'); any delta whose
    evidence carries ``provenance=history_backfill`` (apply or rollback) is excluded so the
    weak historical prior never inflates the gain metric. Subsequent real U feedback (T2)
    contributes normally.
    """

    per_edge: dict[str, float] = {}
    excluded = 0
    counted = 0
    for event in engine.ledger.read_events():
        if event.kind != "related_delta" or event.actor_kind != "U":
            continue
        provenances = _provenance_of(event.evidence)
        if any(value == "history_backfill" or value.startswith("history_backfill") for value in provenances):
            excluded += 1
            continue
        if scene_id is not None:
            edge = engine.edges.get(event.edge_id)
            if edge is None:
                continue
            node = engine.nodes.get(edge.src_id) or engine.nodes.get(edge.dst_id)
            if node is None or node.scene_id != scene_id:
                continue
        delta = float(event.magnitude) if event.direction == "+" else -float(event.magnitude)
        per_edge[event.edge_id] = per_edge.get(event.edge_id, 0.0) + delta
        counted += 1
    clamped = {edge_id: max(0.0, round(value, 10)) for edge_id, value in sorted(per_edge.items())}
    return {
        "g_t": round(sum(clamped.values()), 10),
        "per_edge": clamped,
        "u_events_counted": counted,
        "history_backfill_events_excluded": excluded,
    }


def feedback_coverage(engine: MemoryEngine, *, scene_id: str | None = None) -> dict[str, Any]:
    """Exposure/feedback coverage from ledger rows (exposed ids vs attributed ids)."""

    ledger = getattr(engine, "feedback", None) or FeedbackLedgerStore(engine)
    rows = ledger.list(scene_id=scene_id)
    exposed_total = 0
    covered_total = 0
    events = 0
    for row in rows:
        events += 1
        exposed = set(row.get("exposed_snapshot") or [])
        mentioned = set(row.get("used_ids") or []) | set(row.get("unused_ids") or []) | set(row.get("rejected_ids") or [])
        if exposed:
            exposed_total += len(exposed)
            covered_total += len(exposed & mentioned)
        else:
            exposed_total += len(mentioned)
            covered_total += len(mentioned)
    return {
        "events": events,
        "exposed_total": exposed_total,
        "covered_total": covered_total,
        "ratio": (covered_total / exposed_total) if exposed_total else 0.0,
    }
