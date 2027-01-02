"""Atomic retrieval P-link write handler (single SQLite write transaction).

The dedupe read, related-edge get-or-create, P channel step computation, delta
append, snapshot update and ``edge_events`` ledger row all happen inside the
engine's existing ``BEGIN IMMEDIATE`` transaction.  SQLite's write lock
serializes the read-check-append unit across threads, engines and processes;
the append-only edge ledger remains the authoritative same-round record.
"""

from __future__ import annotations

import math
from typing import Any, Mapping

from .errors import StorageError
from .operations import RelatedCreateOp, RetrievalPLinkOp
from .replay import fold_related_events
from .rowmap import edge_from_row, event_from_row
from .write_common import OpOutcome, TxEnv
from .write_edges import (
    _append_related_delta,
    _load_events,
    _load_snapshot,
    handle_related_create,
)


def round_pair_recorded_in_tx(
    conn: Any,
    edge_id: str,
    query_id: str,
    query_round_id: str,
) -> bool:
    """Return whether the ledger already has a P delta for this exact round.

    This is the transaction-local counterpart of
    ``WritePolicyService._round_pair_recorded`` and uses the same matching
    rules: structured observation fields match exactly; legacy note-only
    observations match only an exact ``query_round_id=<round>`` token from
    ``note.split("; ")`` (never a substring or prefix).
    """

    qid = query_id.strip()
    rows = conn.execute(
        "SELECT * FROM edge_events WHERE edge_id = ? AND kind = 'related_delta'"
        " AND actor_kind = 'P' ORDER BY seq",
        (edge_id,),
    ).fetchall()
    for row in rows:
        event = event_from_row(row)
        evidence = tuple(event.evidence or ())
        has_event = any(
            isinstance(item, Mapping)
            and item.get("kind") == "event"
            and item.get("event_id") == qid
            for item in evidence
        )
        if not has_event:
            continue
        for item in evidence:
            if not isinstance(item, Mapping) or item.get("kind") != "observation":
                continue
            if "query_round_id" in item:
                if (
                    item.get("query_round_id") == query_round_id
                    and item.get("query_id") == qid
                ):
                    return True
            else:
                tokens = str(item.get("note") or "").split("; ")
                if f"query_round_id={query_round_id}" in tokens:
                    return True
    return False


def _validate_p_step(step: Any) -> float:
    if (
        isinstance(step, bool)
        or not isinstance(step, (int, float))
        or not math.isfinite(float(step))
        or float(step) <= 0
    ):
        raise StorageError(
            "E_CHANNEL_OUT_OF_RANGE",
            "P link step must be a finite number > 0",
            details={"step": step},
        )
    return float(step)


def _p_step(env: TxEnv, current: float, step: Any) -> dict[str, Any]:
    """Saturating P+ step using the same rounding as M2 channel_step."""

    step_value = _validate_p_step(step)
    current_value = float(current)
    if not math.isfinite(current_value) or current_value < 0:
        raise StorageError(
            "E_CHANNEL_OUT_OF_RANGE",
            "P channel current value must be a finite number >= 0",
            details={"current": current},
        )
    cap = env.params.channel_cap("P")
    effective = min(step_value, max(0.0, cap - current_value))
    if effective <= 0:
        return {"magnitude": 0.0, "noop": True, "next": current_value}
    next_value = min(cap, current_value + effective)
    return {
        "magnitude": round(effective, 12),
        "noop": False,
        "next": round(next_value, 10),
    }


def handle_retrieval_p_link(env: TxEnv, op: RetrievalPLinkOp) -> OpOutcome:
    if not isinstance(op.query_id, str) or not op.query_id.strip():
        raise StorageError(
            "E_EDGE_VALIDATION",
            "query_id must be a non-empty string",
            details={"field": "query_id"},
        )
    if op.query_round_id is not None and (
        not isinstance(op.query_round_id, str) or not op.query_round_id.strip()
    ):
        raise StorageError(
            "E_EDGE_VALIDATION",
            "query_round_id must be a non-empty string or None",
            details={"field": "query_round_id"},
        )
    _validate_p_step(op.step)

    if op.a_id == op.b_id:
        raise StorageError(
            "E_EDGE_VALIDATION",
            "self-loop is not allowed",
            details={"reason": "self_loop"},
        )
    src_id, dst_id = (
        (op.a_id, op.b_id) if op.a_id < op.b_id else (op.b_id, op.a_id)
    )
    row = env.conn.execute(
        "SELECT e.*, s.state AS state FROM edges e"
        " JOIN edge_effective_state s ON s.edge_id = e.id"
        " WHERE e.type = 'related' AND e.src_id = ? AND e.dst_id = ?",
        (src_id, dst_id),
    ).fetchone()
    if row is not None:
        edge = edge_from_row(row)
        # Existing-edge fast path: the persistent ledger lookup happens before
        # any P step/cap computation, snapshot read or delta append.
        if (
            op.query_round_id is not None
            and round_pair_recorded_in_tx(
                env.conn, edge.id, op.query_id, op.query_round_id
            )
        ):
            return OpOutcome(
                value={
                    "status": "deduped",
                    "edge_id": edge.id,
                    "magnitude": 0.0,
                    "next": None,
                    "created": False,
                }
            )
        drafts: list[Any] = []
        created = False
    else:
        # Preserve the old new-edge path's "noop before edge creation" check.
        if _p_step(env, 0.0, op.step)["noop"]:
            return OpOutcome(
                value={
                    "status": "noop",
                    "edge_id": None,
                    "magnitude": 0.0,
                    "next": 0.0,
                    "created": False,
                }
            )
        create_outcome = handle_related_create(
            env, RelatedCreateOp(op.a_id, op.b_id, (), False)
        )
        edge = create_outcome.value
        drafts = list(create_outcome.drafts)
        created = True

    if created:
        current_p = 0.0
    elif edge.status != "active" or edge.revoked:
        # Mirrors EdgeStore.get_snapshot's zeroed view for non-active edges;
        # _append_related_delta then raises the existing lifecycle error.
        current_p = 0.0
    else:
        snapshot = _load_snapshot(env.conn, edge.id)
        if snapshot is None:
            state = fold_related_events(
                edge.id, _load_events(env.conn, edge.id), env.params
            )
            current_p = state.p
        else:
            current_p = snapshot.p

    step = _p_step(env, current_p, op.step)
    if step["noop"]:
        return OpOutcome(
            value={
                "status": "noop",
                "edge_id": edge.id,
                "magnitude": 0.0,
                "next": step["next"],
                "created": created,
            },
            drafts=drafts,
        )

    snapshot = _append_related_delta(
        env,
        edge,
        channel="P",
        direction="+",
        magnitude=step["magnitude"],
        evidence=op.evidence,
        drafts=drafts,
    )
    return OpOutcome(
        value={
            "status": "created" if created else "strengthened",
            "edge_id": edge.id,
            "magnitude": step["magnitude"],
            "next": step["next"],
            "created": created,
            "snapshot_p": float(snapshot.p),
        },
        drafts=drafts,
    )
