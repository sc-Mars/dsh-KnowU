"""Deterministic related-edge replay and event-segment hashing (pure functions)."""

from __future__ import annotations

from typing import Any, Mapping, Sequence

from .errors import StorageError
from .pure import canonical_json, compose_params_hash, compose_related_weight, sha256_hex
from .records import ChannelState, EdgeEvent
from .settings import EdgeComposeParams


def _field(event: Any, name: str) -> Any:
    if isinstance(event, Mapping):
        return event.get(name)
    return getattr(event, name)


def fold_related_events(
    edge_id: str,
    events: Sequence[Any],
    params: EdgeComposeParams,
    *,
    initial_u: float = 0.0,
    initial_a: float = 0.0,
    initial_p: float = 0.0,
    initial_archived: bool = False,
    initial_last_seq: int | None = None,
) -> ChannelState:
    """Fold one related edge's events in ascending seq order (MS-SNAP-05/06)."""

    accum = {"U": float(initial_u), "A": float(initial_a), "P": float(initial_p)}
    archived = bool(initial_archived)
    last_seq = initial_last_seq
    for event in events:
        seq = int(_field(event, "seq"))
        if last_seq is not None and seq <= last_seq:
            continue
        kind = _field(event, "kind")
        if kind == "edge_created":
            archived = False
        elif kind == "related_delta":
            if archived:
                raise StorageError(
                    "E_REPLAY_INVARIANT",
                    "相关边归档期间出现 related_delta 事件",
                    details={"edge_id": edge_id, "seq": seq},
                )
            channel = _field(event, "actor_kind")
            if channel not in accum:
                raise StorageError(
                    "E_REPLAY_INVARIANT",
                    "related_delta 的 actor_kind 非法",
                    details={"edge_id": edge_id, "seq": seq, "actor_kind": channel},
                )
            magnitude = float(_field(event, "magnitude"))
            direction = _field(event, "direction")
            if direction == "+":
                value = accum[channel] + magnitude
            elif direction == "-":
                value = accum[channel] - magnitude
            else:
                raise StorageError(
                    "E_REPLAY_INVARIANT",
                    "related_delta 的 direction 非法",
                    details={"edge_id": edge_id, "seq": seq, "direction": direction},
                )
            accum[channel] = max(0.0, value)
        elif kind == "edge_archive":
            archived = True
        elif kind == "edge_restore":
            archived = False
        last_seq = seq
    visible = (0.0, 0.0, 0.0) if archived else (accum["U"], accum["A"], accum["P"])
    weight = compose_related_weight(visible[0], visible[1], visible[2], params)
    return ChannelState(
        edge_id=edge_id,
        u=visible[0],
        a=visible[1],
        p=visible[2],
        accum_u=accum["U"],
        accum_a=accum["A"],
        accum_p=accum["P"],
        archived=archived,
        weight=weight,
        last_event_seq=last_seq,
        params_hash=compose_params_hash(params),
    )


def events_hash(events: Sequence[Any]) -> str:
    """AR-EVENT-02 canonical event hash over a contiguous seq range."""

    lines: list[str] = []
    for event in events:
        if isinstance(event, EdgeEvent):
            payload = event.hash_dict()
        elif isinstance(event, Mapping):
            payload = {
                "seq": event.get("seq"),
                "event_id": event.get("event_id"),
                "edge_id": event.get("edge_id"),
                "kind": event.get("kind"),
                "actor_kind": event.get("actor_kind"),
                "direction": event.get("direction"),
                "magnitude": event.get("magnitude"),
                "evidence": event.get("evidence"),
                "time": event.get("time"),
                "operation_id": event.get("operation_id"),
            }
            if isinstance(payload["evidence"], str):
                import json

                payload["evidence"] = json.loads(payload["evidence"])
        else:
            raise TypeError("event must be EdgeEvent or mapping")
        lines.append(canonical_json(payload))
    return sha256_hex("\n".join(lines))
