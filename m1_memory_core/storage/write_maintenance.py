"""Write handlers for sidecar metadata, snapshot maintenance and sidecar rebuild."""

from __future__ import annotations

from typing import Any, Mapping

from .errors import StorageError
from .operations import (
    CreateBackupOp,
    RebuildSidecarOp,
    RebuildSnapshotsOp,
    RefreshSnapshotParamsOp,
    SidecarEdgeMetaOp,
    SidecarNodeMetaOp,
)
from .pure import compose_params_hash, compose_related_weight, state_hash
from .records import (
    ChannelState,
    ReplayReport,
    SnapshotView,
    WriteContext,
)
from .replay import fold_related_events
from .rowmap import edge_from_row, event_from_row, scene_from_row, snapshot_from_row
from .settings import EdgeComposeParams
from .sidecar import EdgeMetaResolved, NodeMetaResolved, SidecarRebuildReport
from .store_log import StoreLogDraft
from .validation import ANCHOR_ID_RE
from .write_common import OpOutcome, PostCommitOutcome, TxEnv


def _related_edges(env: TxEnv) -> list[Any]:
    rows = env.conn.execute(
        "SELECT e.*, s.state AS state FROM edges e"
        " JOIN edge_effective_state s ON s.edge_id = e.id"
        " WHERE e.type = 'related' ORDER BY e.id"
    ).fetchall()
    return [edge_from_row(row) for row in rows]


def _events_for_edge(env: TxEnv, edge_id: str, after_seq: int | None = None) -> list[Any]:
    if after_seq is None:
        rows = env.conn.execute(
            "SELECT * FROM edge_events WHERE edge_id = ? ORDER BY seq", (edge_id,)
        ).fetchall()
    else:
        rows = env.conn.execute(
            "SELECT * FROM edge_events WHERE edge_id = ? AND seq > ? ORDER BY seq", (edge_id, after_seq)
        ).fetchall()
    return [event_from_row(row) for row in rows]


def _snapshot_map(conn: Any) -> dict[str, SnapshotView]:
    rows = conn.execute("SELECT * FROM edge_snapshot").fetchall()
    return {row["edge_id"]: snapshot_from_row(row) for row in rows}


def _truth_states(env: TxEnv) -> tuple[dict[str, ChannelState], int, int]:
    related = _related_edges(env)
    states: dict[str, ChannelState] = {}
    events_total = 0
    for edge in related:
        events = _events_for_edge(env, edge.id)
        events_total += len(events)
        states[edge.id] = fold_related_events(edge.id, events, env.params)
    return states, len(related), events_total


def _state_view(edge_id: str, state: ChannelState, updated_at: str) -> SnapshotView:
    return SnapshotView(
        edge_id=edge_id,
        u=state.u,
        a=state.a,
        p=state.p,
        weight=state.weight,
        params_hash=state.params_hash,
        last_event_seq=state.last_event_seq or 0,
        updated_at=updated_at,
    )


def _diff_rows(
    expected: Mapping[str, SnapshotView],
    actual: Mapping[str, SnapshotView],
    tolerance: float,
) -> tuple[float, float, list[str]]:
    max_channel_diff = 0.0
    max_weight_diff = 0.0
    mismatched: set[str] = set()
    for edge_id in set(expected) | set(actual):
        left = expected.get(edge_id)
        right = actual.get(edge_id)
        if left is None or right is None:
            mismatched.add(edge_id)
            continue
        channel_diff = max(abs(left.u - right.u), abs(left.a - right.a), abs(left.p - right.p))
        weight_diff = abs(left.weight - right.weight)
        max_channel_diff = max(max_channel_diff, channel_diff)
        max_weight_diff = max(max_weight_diff, weight_diff)
        if (
            channel_diff > tolerance
            or weight_diff > tolerance
            or left.params_hash != right.params_hash
            or left.last_event_seq != right.last_event_seq
        ):
            mismatched.add(edge_id)
    return max_channel_diff, max_weight_diff, sorted(mismatched)


def handle_refresh_snapshot_params(env: TxEnv, op: RefreshSnapshotParamsOp) -> OpOutcome:
    if not isinstance(op.params, EdgeComposeParams):
        raise StorageError("E_WRITE_OPERATION_INVALID", "params must be EdgeComposeParams")
    new_hash = compose_params_hash(op.params)
    rows = env.conn.execute(
        "SELECT s.* FROM edge_snapshot s JOIN edges e ON e.id = s.edge_id WHERE e.type = 'related'"
    ).fetchall()
    updated = 0
    for row in rows:
        snapshot = snapshot_from_row(row)
        weight = compose_related_weight(snapshot.u, snapshot.a, snapshot.p, op.params)
        if snapshot.params_hash != new_hash or snapshot.weight != weight:
            env.conn.execute(
                "UPDATE edge_snapshot SET weight = ?, params_hash = ? WHERE edge_id = ?",
                (weight, new_hash, snapshot.edge_id),
            )
            updated += 1
    if updated == 0:
        return OpOutcome(value=0)
    draft = StoreLogDraft(
        event_type="migration",
        object_kind="bank",
        object_id=env.engine.bank_id,
        before=None,
        after={"version": 1, "hash": state_hash({"params_hash": new_hash, "rows": updated})},
        extra={"snapshot_params_refresh": True, "updated_rows": updated, "params_hash": new_hash},
    )
    return OpOutcome(value=updated, drafts=[draft])


def handle_rebuild_snapshots(env: TxEnv, op: RebuildSnapshotsOp) -> OpOutcome:
    if op.mode not in ("full", "incremental"):
        raise StorageError("E_WRITE_OPERATION_INVALID", "rebuild mode must be full or incremental")
    if not isinstance(op.params, EdgeComposeParams):
        raise StorageError("E_WRITE_OPERATION_INVALID", "params must be EdgeComposeParams")
    if isinstance(op.batch_events, bool) or not isinstance(op.batch_events, int) or op.batch_events < 1:
        raise StorageError("E_WRITE_OPERATION_INVALID", "batch_events must be a positive integer")
    if (
        isinstance(op.tolerance, bool)
        or not isinstance(op.tolerance, (int, float))
        or op.tolerance < 0
    ):
        raise StorageError("E_WRITE_OPERATION_INVALID", "tolerance must be a number >= 0")
    before_rows = _snapshot_map(env.conn)
    truth, related_count, truth_events = _truth_states(env)
    events_replayed = 0
    new_rows: dict[str, SnapshotView] = {}
    if op.mode == "full":
        events_replayed = truth_events
        new_rows = {edge_id: _state_view(edge_id, state, env.now) for edge_id, state in truth.items()}
        comparison_actual = before_rows if before_rows else new_rows
    else:
        related = _related_edges(env)
        for edge in related:
            snapshot = before_rows.get(edge.id)
            watermark = snapshot.last_event_seq if snapshot is not None else None
            eligible = snapshot is not None and edge.status == "active" and watermark is not None
            if eligible:
                boundary_rows = env.conn.execute(
                    "SELECT 1 FROM edge_events WHERE edge_id = ? AND seq > ? AND kind IN"
                    " ('edge_archive', 'edge_restore') LIMIT 1",
                    (edge.id, watermark),
                ).fetchone()
                if boundary_rows is not None:
                    eligible = False
            if eligible and snapshot is not None:
                after_events = _events_for_edge(env, edge.id, after_seq=watermark)
                events_replayed += len(after_events)
                state = fold_related_events(
                    edge.id,
                    after_events,
                    op.params,
                    initial_u=snapshot.u,
                    initial_a=snapshot.a,
                    initial_p=snapshot.p,
                    initial_archived=False,
                    initial_last_seq=watermark,
                )
            else:
                all_events = _events_for_edge(env, edge.id)
                events_replayed += len(all_events)
                state = fold_related_events(edge.id, all_events, op.params)
            new_rows[edge.id] = _state_view(edge.id, state, env.now)
        comparison_actual = truth_states_as_views(truth, env.now)
    env.conn.execute("DELETE FROM edge_snapshot")
    for edge_id in sorted(new_rows):
        row = new_rows[edge_id]
        env.conn.execute(
            "INSERT INTO edge_snapshot(edge_id, u, a, p, weight, params_hash, last_event_seq, updated_at)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (
                row.edge_id,
                row.u,
                row.a,
                row.p,
                row.weight,
                row.params_hash,
                row.last_event_seq,
                row.updated_at,
            ),
        )
    max_channel_diff, max_weight_diff, mismatched = _diff_rows(comparison_actual, new_rows, float(op.tolerance))
    params_digest = compose_params_hash(op.params)
    verdict = "pass" if not mismatched else "fail"
    report = ReplayReport(
        report_id=env.new_id("report"),
        mode=op.mode,
        generated_at=env.now,
        events_replayed=events_replayed,
        related_edges=related_count,
        snapshot_rows=len(new_rows),
        max_abs_diff_channels=max_channel_diff,
        max_abs_diff_weight=max_weight_diff,
        tolerance=float(op.tolerance),
        mismatched_edges=tuple(mismatched),
        verdict=verdict,
        params_hash=params_digest,
    )
    draft = StoreLogDraft(
        event_type="migration",
        object_kind="bank",
        object_id=env.engine.bank_id,
        before=None,
        after={"version": 1, "hash": state_hash(report.to_dict())},
        extra={"snapshot_rebuild": True, "mode": op.mode, "report_id": report.report_id, "verdict": verdict},
    )

    def _post() -> PostCommitOutcome:
        warnings: list[dict[str, Any]] = []
        try:
            env.engine.write_report("replay", report.to_dict())
        except OSError as exc:
            warnings.append(
                {
                    "code": "report_pending",
                    "message": "replay report could not be written",
                    "details": {"reason": type(exc).__name__},
                }
            )
        return PostCommitOutcome(warnings=warnings)

    return OpOutcome(value=report, drafts=[draft], post_commit=[_post])


def truth_states_as_views(states: Mapping[str, ChannelState], updated_at: str) -> dict[str, SnapshotView]:
    return {edge_id: _state_view(edge_id, state, updated_at) for edge_id, state in states.items()}


def handle_sidecar_node_meta(env: TxEnv, op: SidecarNodeMetaOp) -> OpOutcome:
    record = op.record
    if not isinstance(record.object_id, str) or not record.object_id.strip():
        raise StorageError("E_SIDECAR_INVALID", "object_id must be non-empty")
    exists = env.conn.execute("SELECT 1 FROM nodes WHERE id = ?", (record.object_id,)).fetchone()
    if exists is None:
        raise StorageError("E_NODE_NOT_FOUND", "节点不存在", details={"node_id": record.object_id})
    is_anchor = record.object_id.startswith("anchor:v1:")
    match = ANCHOR_ID_RE.match(record.object_id)
    anchor_kind = match.group(1) if match else None
    validated = env.sidecar_files.validate_node_meta(record, is_anchor=is_anchor, anchor_kind=anchor_kind)
    version = env.sidecar_files.next_node_meta_version(record.object_id)
    payload = {
        "v": 1,
        "object_id": record.object_id,
        "meta_version": version,
        **validated,
        "updated_at": env.now,
        "updated_by": env.ctx.actor.id,
        "op_id": env.ctx.operation_id,
    }

    def _post() -> PostCommitOutcome:
        warnings: list[dict[str, Any]] = []
        try:
            env.sidecar_files.append_node_meta_record(payload)
        except OSError as exc:
            warnings.append(
                {
                    "code": "sidecar_pending",
                    "message": "sidecar append failed; defaults/previous version remain readable",
                    "details": {"object_kind": "node", "object_id": record.object_id, "reason": type(exc).__name__},
                }
            )
        draft = StoreLogDraft(
            event_type="sidecar_meta_write",
            object_kind="sidecar",
            object_id=record.object_id,
            before=None,
            after={"version": version, "hash": state_hash(payload)},
            extra={"target": "node_meta", "record": payload},
        )
        return PostCommitOutcome(warnings=warnings, log_drafts=[draft])

    resolved = NodeMetaResolved(
        object_id=record.object_id,
        meta_version=version,
        scope=validated["scope"],
        valid_from=validated["valid_from"],
        valid_until=validated["valid_until"],
        polarity=validated["polarity"],
        anchor=validated["anchor"],
    )
    return OpOutcome(value=resolved, post_commit=[_post])


def handle_sidecar_edge_meta(env: TxEnv, op: SidecarEdgeMetaOp) -> OpOutcome:
    record = op.record
    if not isinstance(record.object_id, str) or not record.object_id.strip():
        raise StorageError("E_SIDECAR_INVALID", "object_id must be non-empty")
    exists = env.conn.execute("SELECT 1 FROM edges WHERE id = ?", (record.object_id,)).fetchone()
    if exists is None:
        raise StorageError("E_EDGE_NOT_FOUND", "边不存在", details={"edge_id": record.object_id})
    validated = env.sidecar_files.validate_edge_meta(record)
    version = env.sidecar_files.next_edge_meta_version(record.object_id)
    payload = {
        "v": 1,
        "object_id": record.object_id,
        "meta_version": version,
        **validated,
        "updated_at": env.now,
        "updated_by": env.ctx.actor.id,
        "op_id": env.ctx.operation_id,
    }

    def _post() -> PostCommitOutcome:
        warnings: list[dict[str, Any]] = []
        try:
            env.sidecar_files.append_edge_meta_record(payload)
        except OSError as exc:
            warnings.append(
                {
                    "code": "sidecar_pending",
                    "message": "sidecar append failed; defaults/previous version remain readable",
                    "details": {"object_kind": "edge", "object_id": record.object_id, "reason": type(exc).__name__},
                }
            )
        draft = StoreLogDraft(
            event_type="sidecar_meta_write",
            object_kind="sidecar",
            object_id=record.object_id,
            before=None,
            after={"version": version, "hash": state_hash(payload)},
            extra={"target": "edge_meta", "record": payload},
        )
        return PostCommitOutcome(warnings=warnings, log_drafts=[draft])

    resolved = EdgeMetaResolved(
        object_id=record.object_id,
        meta_version=version,
        scope=validated["scope"],
        valid_from=validated["valid_from"],
        valid_until=validated["valid_until"],
        polarity=validated["polarity"],
    )
    return OpOutcome(value=resolved, post_commit=[_post])


def handle_rebuild_sidecar(env: TxEnv, op: RebuildSidecarOp) -> OpOutcome:
    node_ids = [row["id"] for row in env.conn.execute("SELECT id FROM nodes ORDER BY id").fetchall()]
    edge_ids = [row["id"] for row in env.conn.execute("SELECT id FROM edges ORDER BY id").fetchall()]
    scenes = [
        scene_from_row(row)
        for row in env.conn.execute("SELECT * FROM scenes ORDER BY scene_id").fetchall()
    ]
    report: SidecarRebuildReport = env.sidecar_files.rebuild(
        env.engine.store_log,
        bank_dir=env.engine.bank_dir,
        node_ids=node_ids,
        edge_ids=edge_ids,
        scenes=scenes,
    )
    draft = StoreLogDraft(
        event_type="migration",
        object_kind="bank",
        object_id=env.engine.bank_id,
        before=None,
        after={"version": 1, "hash": state_hash(report.to_dict())},
        extra={"sidecar_rebuild": True},
    )

    def _post() -> PostCommitOutcome:
        warnings: list[dict[str, Any]] = []
        try:
            env.engine.write_report("sidecar-rebuild", report.to_dict())
        except OSError as exc:
            warnings.append(
                {
                    "code": "report_pending",
                    "message": "sidecar rebuild report could not be written",
                    "details": {"reason": type(exc).__name__},
                }
            )
        return PostCommitOutcome(warnings=warnings)

    return OpOutcome(value=report, drafts=[draft], post_commit=[_post])


def handle_create_backup(env: TxEnv, op: CreateBackupOp) -> OpOutcome:
    """Create a consistent whole-bank backup (DB via Online Backup API + sidecar/logs/reports)."""

    import hashlib
    import json
    import os
    import shutil
    import sqlite3
    import uuid
    from pathlib import Path

    engine = env.engine
    stamp = env.now_dt.strftime("%Y%m%dT%H%M%S%fZ")
    if op.destination is None:
        base = engine.backups_dir / f"bank-backup-{stamp}"
    else:
        candidate = Path(op.destination)
        base = candidate if candidate.is_absolute() else (engine.bank_dir / candidate)
    destination = base
    suffix = 1
    while destination.exists():
        destination = base.with_name(f"{base.name}-{suffix}")
        suffix += 1
    destination.mkdir(parents=True, exist_ok=False)
    backup_db_path = destination / "main.knowu.db"
    source = sqlite3.connect(f"file:{engine.db_path.resolve().as_posix()}?mode=ro", uri=True)
    target = sqlite3.connect(str(backup_db_path))
    try:
        source.backup(target)
        target.commit()
    finally:
        target.close()
        source.close()
    check = sqlite3.connect(f"file:{backup_db_path.resolve().as_posix()}?mode=ro", uri=True)
    try:
        integrity = check.execute("PRAGMA integrity_check").fetchone()[0]
        schema_version = int(check.execute("PRAGMA user_version").fetchone()[0])
    finally:
        check.close()
    if integrity != "ok":
        raise StorageError(
            "E_BACKUP_VERIFICATION_FAILED",
            "备份库 integrity_check 未通过",
            details={"integrity": integrity},
        )
    db_bytes = backup_db_path.stat().st_size
    db_sha = hashlib.sha256(backup_db_path.read_bytes()).hexdigest()
    files: list[dict[str, Any]] = []
    copied: list[str] = []
    for name in ("sidecar", "logs", "reports"):
        source_dir = engine.bank_dir / name
        if not source_dir.is_dir():
            continue
        target_dir = destination / name
        shutil.copytree(source_dir, target_dir)
        copied.append(name)
        for path in sorted(target_dir.rglob("*")):
            if path.is_file():
                files.append(
                    {
                        "path": path.relative_to(destination).as_posix(),
                        "bytes": path.stat().st_size,
                        "sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
                    }
                )
    backup_id = f"backup:{uuid.uuid4().hex}"
    manifest = {
        "schema_version": 1,
        "backup_id": backup_id,
        "created_at": env.now,
        "bank_id": engine.bank_id,
        "source_schema_version": schema_version,
        "database": {
            "path": "main.knowu.db",
            "bytes": db_bytes,
            "sha256": db_sha,
            "integrity_check": integrity,
        },
        "included_directories": copied,
        "files": files,
    }
    manifest_path = destination / "backup_manifest.json"
    temp = destination / f".backup_manifest.{uuid.uuid4().hex}.tmp"
    with open(temp, "w", encoding="utf-8", newline="\n") as handle:
        handle.write(json.dumps(manifest, ensure_ascii=False, indent=2, sort_keys=True) + "\n")
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(temp, manifest_path)
    result = dict(manifest)
    result["directory"] = str(destination)
    result["manifest_path"] = str(manifest_path)
    draft = StoreLogDraft(
        event_type="migration",
        object_kind="bank",
        object_id=engine.bank_id,
        before=None,
        after={"version": 1, "hash": state_hash(manifest)},
        extra={
            "bank_backup": True,
            "backup_id": backup_id,
            "created_at": env.now,
            "files_count": len(files),
        },
    )
    return OpOutcome(value=result, drafts=[draft])
