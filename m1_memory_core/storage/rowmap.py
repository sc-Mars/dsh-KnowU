"""Row <-> record mapping helpers shared by read stores and write handlers."""

from __future__ import annotations

import json
import sqlite3
from typing import Any, Mapping

from .pure import canonical_json
from .records import EdgeEvent, EdgeRecord, NodeRecord, SceneRecord, SegmentRecord, SnapshotView


def json_text(value: Any) -> str:
    return canonical_json(value)


def json_list(value: Any) -> tuple[Any, ...]:
    if isinstance(value, str):
        parsed = json.loads(value)
    else:
        parsed = value
    return tuple(parsed) if isinstance(parsed, list) else ()


def node_from_row(row: sqlite3.Row | Mapping[str, Any]) -> NodeRecord:
    return NodeRecord(
        id=row["id"],
        scene_id=row["scene_id"],
        title=row["title"],
        body=row["body"],
        source_kind=row["source_kind"],
        source_refs=json_list(row["source_refs"]),
        evidence=json_list(row["evidence"]),
        reference_text=row["reference_text"],
        reference_pointers=json_list(row["reference_pointers"]),
        original_index_refs=tuple(json_list(row["original_index_refs"])),
        type=row["type"],
        status=row["status"],
        created_at=row["created_at"],
        updated_at=row["updated_at"],
        revision=int(row["revision"]),
    )


def scene_from_row(row: sqlite3.Row | Mapping[str, Any]) -> SceneRecord:
    return SceneRecord(
        scene_id=row["scene_id"],
        workspace_path=row["workspace_path"],
        scene_anchor_id=row["scene_anchor_id"],
        created_at=row["created_at"],
        updated_at=row["updated_at"],
    )


def edge_from_row(row: sqlite3.Row | Mapping[str, Any]) -> EdgeRecord:
    return EdgeRecord(
        id=row["id"],
        type=row["type"],
        src_id=row["src_id"],
        dst_id=row["dst_id"],
        evidence=json_list(row["evidence"]),
        created_by=row["created_by"],
        created_at=row["created_at"],
        updated_at=row["updated_at"],
        status=row["status"],
    )


def event_from_row(row: sqlite3.Row | Mapping[str, Any]) -> EdgeEvent:
    return EdgeEvent(
        seq=int(row["seq"]),
        event_id=row["event_id"],
        edge_id=row["edge_id"],
        kind=row["kind"],
        actor_kind=row["actor_kind"],
        direction=row["direction"],
        magnitude=float(row["magnitude"]),
        evidence=json_list(row["evidence"]),
        time=row["time"],
        operation_id=row["operation_id"],
    )


def snapshot_from_row(row: sqlite3.Row | Mapping[str, Any]) -> SnapshotView:
    return SnapshotView(
        edge_id=row["edge_id"],
        u=float(row["u"]),
        a=float(row["a"]),
        p=float(row["p"]),
        weight=float(row["weight"]),
        params_hash=row["params_hash"],
        last_event_seq=int(row["last_event_seq"]),
        updated_at=row["updated_at"],
    )


def segment_from_row(row: sqlite3.Row | Mapping[str, Any]) -> SegmentRecord:
    return SegmentRecord(
        record_seq=int(row["record_seq"]),
        segment_id=row["segment_id"],
        record_kind=row["record_kind"],
        batch_id=row["batch_id"],
        rollback_of_batch_id=row["rollback_of_batch_id"],
        seq_from=int(row["seq_from"]),
        seq_to=int(row["seq_to"]),
        event_count=int(row["event_count"]),
        events_hash=row["events_hash"],
        actor_kind=row["actor_kind"],
        actor_id=row["actor_id"],
        at=row["at"],
        operation_id=row["operation_id"],
    )
