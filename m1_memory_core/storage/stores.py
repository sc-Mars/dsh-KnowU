"""Public read/write facades for nodes, scenes, edges, ledger and sidecar."""

from __future__ import annotations

from contextlib import contextmanager
from typing import Any, Iterator, Mapping, Sequence

from .db import open_read_connection
from .errors import StorageError
from .operations import (
    EdgeArchiveOp,
    EdgeRevokeOp,
    EdgeRestoreOp,
    NodeArchiveOp,
    NodeCreateOp,
    NodeRestoreOp,
    NodeUpdateOp,
    RebuildSidecarOp,
    RebuildSnapshotsOp,
    ReferenceAttachOp,
    RelatedCreateOp,
    RelatedDeltaOp,
    RetrievalPLinkOp,
    RelationOpAppendOp,
    RelationOpCorrectionOp,
    SceneBindOp,
    SegmentArchiveOp,
    SegmentRestoreOp,
    SidecarEdgeMetaOp,
    SidecarNodeMetaOp,
    StructuralCreateOp,
    SupersedeCreateOp,
)
from .pure import compose_params_hash, compose_related_weight, normalize_workspace_path
from .records import (
    Actor,
    ArchiveAudit,
    ChannelState,
    EdgeEvent,
    EdgeRecord,
    EdgeRevocationRecord,
    NodeCreate,
    NodePatch,
    NodeRecord,
    NodeRelationOpRecord,
    ReplayReport,
    SceneRecord,
    SegmentRecord,
    SnapshotView,
    WriteContext,
)
from .replay import fold_related_events
from .rowmap import (
    edge_from_row,
    event_from_row,
    node_from_row,
    relation_op_from_row,
    revocation_from_row,
    scene_from_row,
    segment_from_row,
    snapshot_from_row,
)
from .settings import EdgeComposeParams
from .sidecar import (
    EdgeMetaResolved,
    EdgeMetaWrite,
    NodeMetaResolved,
    NodeMetaWrite,
    SidecarRebuildReport,
)


@contextmanager
def _read(engine: Any) -> Iterator[Any]:
    conn = open_read_connection(engine.db_path, engine.storage_limits)
    try:
        yield conn
    finally:
        conn.close()


class NodeStore:
    def __init__(self, engine: Any) -> None:
        self._engine = engine

    # ------------------------------------------------------------------ writes
    def insert(self, node: NodeCreate, ctx: WriteContext) -> NodeRecord:
        return self._engine.submit(NodeCreateOp(node), ctx).first

    def update(
        self,
        node_id: str,
        patch: NodePatch,
        expected_revision: int,
        ctx: WriteContext,
        *,
        keep_previous_body: bool = False,
    ) -> NodeRecord:
        return self._engine.submit(
            NodeUpdateOp(node_id, patch, expected_revision, keep_previous_body), ctx
        ).first

    def attach_reference_text(
        self,
        node_id: str,
        text: str,
        pointers: Sequence[Mapping[str, Any]],
        index_refs: Sequence[str],
        expected_revision: int,
        ctx: WriteContext,
    ) -> NodeRecord:
        return self._engine.submit(
            ReferenceAttachOp(node_id, text, pointers, index_refs, expected_revision), ctx
        ).first

    def archive(self, node_id: str, ctx: WriteContext, audit: ArchiveAudit | None = None) -> NodeRecord:
        return self._engine.submit(NodeArchiveOp(node_id, audit), ctx).first

    def restore(self, node_id: str, ctx: WriteContext, audit: ArchiveAudit | None = None) -> NodeRecord:
        return self._engine.submit(NodeRestoreOp(node_id, audit), ctx).first

    # ------------------------------------------------------------------ reads
    def get(self, node_id: str) -> NodeRecord | None:
        with _read(self._engine) as conn:
            row = conn.execute("SELECT * FROM nodes WHERE id = ?", (node_id,)).fetchone()
        return node_from_row(row) if row is not None else None

    def exists(self, node_id: str) -> bool:
        with _read(self._engine) as conn:
            return conn.execute("SELECT 1 FROM nodes WHERE id = ?", (node_id,)).fetchone() is not None

    def list(
        self,
        *,
        status: str | None = None,
        effective_status: str | None = None,
        scene_id: str | None = None,
        content_tag: str | None = None,
        title: str | None = None,
        exclude_anchors: bool = False,
        limit: int | None = None,
        offset: int = 0,
    ) -> tuple[NodeRecord, ...]:
        if isinstance(offset, bool) or not isinstance(offset, int) or offset < 0:
            raise StorageError("E_QUERY_INVALID", "offset must be an integer >= 0")
        if limit is not None and (isinstance(limit, bool) or not isinstance(limit, int) or limit < 0):
            raise StorageError("E_QUERY_INVALID", "limit must be None or an integer >= 0")
        clauses: list[str] = []
        params: list[Any] = []
        if status is not None:
            clauses.append("status = ?")
            params.append(status)
        if effective_status is not None:
            if effective_status == "active":
                clauses.append(
                    "status = 'active' AND NOT EXISTS (SELECT 1 FROM edges e"
                    " JOIN edge_effective_state s ON s.edge_id = e.id"
                    " WHERE e.type = 'supersede' AND e.src_id = nodes.id AND s.state = 'active')"
                )
            elif effective_status == "superseded":
                clauses.append(
                    "status = 'active' AND EXISTS (SELECT 1 FROM edges e"
                    " JOIN edge_effective_state s ON s.edge_id = e.id"
                    " WHERE e.type = 'supersede' AND e.src_id = nodes.id AND s.state = 'active')"
                )
            elif effective_status in ("archived", "rejected"):
                clauses.append("status = ?")
                params.append(effective_status)
            else:
                raise StorageError(
                    "E_QUERY_INVALID",
                    "effective_status must be active, superseded, archived or rejected",
                )
        if scene_id is not None:
            clauses.append("scene_id = ?")
            params.append(scene_id)
        if content_tag is not None:
            clauses.append("type = ?")
            params.append(content_tag)
        if title is not None:
            clauses.append("title = ?")
            params.append(title)
        if exclude_anchors:
            clauses.append("substr(id, 1, 10) <> 'anchor:v1:'")
        where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
        sql = f"SELECT * FROM nodes{where} ORDER BY created_at, id"
        if limit is not None:
            sql += " LIMIT ? OFFSET ?"
            params.extend((limit, offset))
        with _read(self._engine) as conn:
            rows = conn.execute(sql, params).fetchall()
        return tuple(node_from_row(row) for row in rows)

    def list_by_title(
        self,
        title: str,
        *,
        statuses: Sequence[str] = ("active",),
        exclude_anchors: bool = True,
        scene_id: str | None = None,
    ) -> tuple[NodeRecord, ...]:
        clauses = ["title = ?"]
        params: list[Any] = [title]
        if statuses:
            placeholders = ",".join("?" for _ in statuses)
            clauses.append(f"status IN ({placeholders})")
            params.extend(statuses)
        if exclude_anchors:
            clauses.append("substr(id, 1, 10) <> 'anchor:v1:'")
        if scene_id is not None:
            clauses.append("scene_id = ?")
            params.append(scene_id)
        with _read(self._engine) as conn:
            rows = conn.execute(
                f"SELECT * FROM nodes WHERE {' AND '.join(clauses)} ORDER BY updated_at DESC, id", params
            ).fetchall()
        return tuple(node_from_row(row) for row in rows)

    def count(self, status: str | None = None) -> int:
        with _read(self._engine) as conn:
            if status is None:
                row = conn.execute("SELECT COUNT(*) FROM nodes").fetchone()
            else:
                row = conn.execute("SELECT COUNT(*) FROM nodes WHERE status = ?", (status,)).fetchone()
        return int(row[0])

    def effective_status(self, node_id: str) -> str | None:
        with _read(self._engine) as conn:
            row = conn.execute("SELECT status FROM nodes WHERE id = ?", (node_id,)).fetchone()
            if row is None:
                return None
            stored = str(row["status"])
            if stored != "active":
                # 显式 archived / rejected 优先于派生 superseded。
                return stored
            superseded = conn.execute(
                "SELECT 1 FROM edges e JOIN edge_effective_state s ON s.edge_id = e.id"
                " WHERE e.type = 'supersede' AND e.src_id = ? AND s.state = 'active' LIMIT 1",
                (node_id,),
            ).fetchone()
            return "superseded" if superseded is not None else "active"


class SceneRegistry:
    def __init__(self, engine: Any) -> None:
        self._engine = engine

    def bind_workspace(self, workspace_path: str, ctx: WriteContext) -> SceneRecord:
        return self._engine.submit(SceneBindOp(workspace_path), ctx).first

    def get(self, scene_id: str) -> SceneRecord | None:
        with _read(self._engine) as conn:
            row = conn.execute("SELECT * FROM scenes WHERE scene_id = ?", (scene_id,)).fetchone()
        return scene_from_row(row) if row is not None else None

    def get_by_workspace_path(self, workspace_path: str) -> SceneRecord | None:
        try:
            normalized = normalize_workspace_path(workspace_path)
        except ValueError:
            return None
        with _read(self._engine) as conn:
            row = conn.execute("SELECT * FROM scenes WHERE workspace_path = ?", (normalized,)).fetchone()
        return scene_from_row(row) if row is not None else None

    def list(self) -> tuple[SceneRecord, ...]:
        with _read(self._engine) as conn:
            rows = conn.execute("SELECT * FROM scenes ORDER BY scene_id").fetchall()
        return tuple(scene_from_row(row) for row in rows)


class EdgeStore:
    def __init__(self, engine: Any) -> None:
        self._engine = engine

    # ------------------------------------------------------------------ writes
    def _actor_id(self, actor: Actor | None, ctx: WriteContext) -> str:
        chosen = actor if actor is not None else ctx.actor
        if not isinstance(chosen, Actor):
            raise StorageError("E_WRITE_OPERATION_INVALID", "actor must be an Actor")
        return chosen.id

    def create_structural(
        self,
        src_id: str,
        dst_id: str,
        evidence: Sequence[Mapping[str, Any]],
        actor: Actor | None,
        ctx: WriteContext,
    ) -> EdgeRecord:
        return self._engine.submit(
            StructuralCreateOp(src_id, dst_id, evidence, self._actor_id(actor, ctx)), ctx
        ).first

    def create_supersede(
        self,
        old_id: str,
        new_id: str,
        evidence: Sequence[Mapping[str, Any]],
        actor: Actor | None,
        ctx: WriteContext,
    ) -> EdgeRecord:
        return self._engine.submit(
            SupersedeCreateOp(old_id, new_id, evidence, self._actor_id(actor, ctx)), ctx
        ).first

    def get_or_create_related(
        self,
        a_id: str,
        b_id: str,
        actor: Actor | None,
        ctx: WriteContext,
        *,
        initial_deltas: Sequence[Any] = (),
    ) -> EdgeRecord:
        self._actor_id(actor, ctx)
        return self._engine.submit(RelatedCreateOp(a_id, b_id, tuple(initial_deltas), False), ctx).first

    def create_related(
        self,
        a_id: str,
        b_id: str,
        actor: Actor | None,
        ctx: WriteContext,
        *,
        initial_deltas: Sequence[Any] = (),
    ) -> EdgeRecord:
        self._actor_id(actor, ctx)
        return self._engine.submit(RelatedCreateOp(a_id, b_id, tuple(initial_deltas), True), ctx).first

    def append_related_delta(
        self,
        edge_id: str,
        channel: str,
        direction: str,
        magnitude: float,
        evidence: Sequence[Mapping[str, Any]],
        actor: Actor | None,
        params: EdgeComposeParams | None,
        ctx: WriteContext,
    ) -> SnapshotView:
        self._actor_id(actor, ctx)
        if params is not None and params != self._engine.edge_params:
            raise StorageError(
                "E_PARAM_INJECTION_MISMATCH",
                "append_related_delta must use the engine's injected EdgeComposeParams",
            )
        return self._engine.submit(RelatedDeltaOp(edge_id, channel, direction, magnitude, evidence), ctx).first

    def apply_retrieval_p_link(
        self,
        a_id: str,
        b_id: str,
        *,
        query_id: str,
        query_round_id: str | None,
        evidence: Sequence[Mapping[str, Any]],
        step: float,
        actor: Actor | None,
        ctx: WriteContext,
    ) -> dict[str, Any]:
        """Atomically dedupe + get/create related edge + apply one P delta.

        The dedupe check and append share one SQLite write transaction, so
        concurrent/retried calls for the same (edge, query_id, query_round_id)
        produce exactly one P delta and one round ledger event.
        """

        self._actor_id(actor, ctx)
        return self._engine.submit(
            RetrievalPLinkOp(
                a_id,
                b_id,
                query_id,
                query_round_id,
                tuple(evidence),
                step,
            ),
            ctx,
        ).first

    def archive_edge(
        self,
        edge_id: str,
        evidence: Sequence[Mapping[str, Any]],
        ctx: WriteContext,
        audit: ArchiveAudit | None = None,
    ) -> EdgeRecord:
        return self._engine.submit(EdgeArchiveOp(edge_id, evidence, audit), ctx).first

    def restore_edge(
        self,
        edge_id: str,
        evidence: Sequence[Mapping[str, Any]],
        ctx: WriteContext,
        audit: ArchiveAudit | None = None,
    ) -> EdgeRecord:
        return self._engine.submit(EdgeRestoreOp(edge_id, evidence, audit), ctx).first

    def revoke_edge(
        self,
        edge_id: str,
        created_by_op_id: str,
        rollback_op_id: str,
        evidence: Sequence[Mapping[str, Any]],
        ctx: WriteContext,
    ) -> EdgeRevocationRecord:
        """Revoke one supersede edge (only valid inside/after a registered rollback).

        Standalone revocation of arbitrary edges is rejected by the write
        handler: ``rollback_op_id`` must reference a committed rollback record
        whose ``rollback_of_op_id`` is the creator of that edge.
        """

        return self._engine.submit(
            EdgeRevokeOp(edge_id, created_by_op_id, rollback_op_id, evidence), ctx
        ).first

    # ------------------------------------------------------------------ reads
    def get(self, edge_id: str) -> EdgeRecord | None:
        with _read(self._engine) as conn:
            row = conn.execute(
                "SELECT e.*, s.state AS state FROM edges e"
                " JOIN edge_effective_state s ON s.edge_id = e.id WHERE e.id = ?",
                (edge_id,),
            ).fetchone()
        return edge_from_row(row) if row is not None else None

    def effective_state(self, edge_id: str) -> str | None:
        with _read(self._engine) as conn:
            row = conn.execute(
                "SELECT state FROM edge_effective_state WHERE edge_id = ?", (edge_id,)
            ).fetchone()
        return None if row is None else str(row["state"])

    def get_related_between(self, a_id: str, b_id: str) -> EdgeRecord | None:
        if a_id == b_id:
            return None
        src_id, dst_id = (a_id, b_id) if a_id < b_id else (b_id, a_id)
        with _read(self._engine) as conn:
            row = conn.execute(
                "SELECT e.*, s.state AS state FROM edges e"
                " JOIN edge_effective_state s ON s.edge_id = e.id"
                " WHERE e.type = 'related' AND e.src_id = ? AND e.dst_id = ?",
                (src_id, dst_id),
            ).fetchone()
        return edge_from_row(row) if row is not None else None

    def list(
        self,
        *,
        edge_type: str | None = None,
        status: str | None = None,
        src_id: str | None = None,
        dst_id: str | None = None,
        node_id: str | None = None,
        limit: int | None = None,
    ) -> tuple[EdgeRecord, ...]:
        if limit is not None and (isinstance(limit, bool) or not isinstance(limit, int) or limit < 0):
            raise StorageError("E_QUERY_INVALID", "limit must be None or an integer >= 0")
        clauses: list[str] = []
        params: list[Any] = []
        if edge_type is not None:
            clauses.append("e.type = ?")
            params.append(edge_type)
        if status is not None:
            if status == "active":
                clauses.append("s.state = 'active'")
            elif status == "archived":
                clauses.append("s.state IN ('archived','revoked')")
            else:
                raise StorageError(
                    "E_QUERY_INVALID",
                    "status must be 'active' or 'archived' (derived lifecycle filter)",
                )
        if src_id is not None:
            clauses.append("e.src_id = ?")
            params.append(src_id)
        if dst_id is not None:
            clauses.append("e.dst_id = ?")
            params.append(dst_id)
        if node_id is not None:
            clauses.append("(e.src_id = ? OR e.dst_id = ?)")
            params.extend((node_id, node_id))
        where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
        sql = (
            "SELECT e.*, s.state AS state FROM edges e"
            " JOIN edge_effective_state s ON s.edge_id = e.id"
            f"{where} ORDER BY e.created_at, e.id"
        )
        if limit is not None:
            sql += " LIMIT ?"
            params.append(limit)
        with _read(self._engine) as conn:
            rows = conn.execute(sql, params).fetchall()
        return tuple(edge_from_row(row) for row in rows)

    def get_snapshot(self, edge_id: str, params: EdgeComposeParams | None = None) -> SnapshotView | None:
        effective = params or self._engine.edge_params
        with _read(self._engine) as conn:
            row = conn.execute("SELECT * FROM edge_snapshot WHERE edge_id = ?", (edge_id,)).fetchone()
            if row is None:
                return None
            edge_row = conn.execute(
                "SELECT e.type, s.state FROM edges e"
                " JOIN edge_effective_state s ON s.edge_id = e.id WHERE e.id = ?",
                (edge_id,),
            ).fetchone()
            if edge_row is None or edge_row["type"] != "related":
                return None
            snapshot = snapshot_from_row(row)
            if str(edge_row["state"]) != "active":
                u = a = p = 0.0
            else:
                u, a, p = snapshot.u, snapshot.a, snapshot.p
            weight = compose_related_weight(u, a, p, effective)
            return SnapshotView(
                edge_id=edge_id,
                u=u,
                a=a,
                p=p,
                weight=weight,
                params_hash=compose_params_hash(effective),
                last_event_seq=snapshot.last_event_seq,
                updated_at=snapshot.updated_at,
            )

    def related_strength(self, edge_id: str, params: EdgeComposeParams) -> float | None:
        with _read(self._engine) as conn:
            edge_row = conn.execute(
                "SELECT e.type, s.state FROM edges e"
                " JOIN edge_effective_state s ON s.edge_id = e.id WHERE e.id = ?",
                (edge_id,),
            ).fetchone()
            if edge_row is None or edge_row["type"] != "related":
                return None
            if str(edge_row["state"]) != "active":
                return 0.0
            row = conn.execute("SELECT * FROM edge_snapshot WHERE edge_id = ?", (edge_id,)).fetchone()
            if row is not None:
                snapshot = snapshot_from_row(row)
                return compose_related_weight(snapshot.u, snapshot.a, snapshot.p, params)
            event_rows = conn.execute(
                "SELECT * FROM edge_events WHERE edge_id = ? ORDER BY seq", (edge_id,)
            ).fetchall()
        state = fold_related_events(edge_id, [event_from_row(item) for item in event_rows], params)
        return state.weight


class EdgeLedger:
    def __init__(self, engine: Any) -> None:
        self._engine = engine

    # ------------------------------------------------------------------ reads
    def _active_archived_ranges(self, conn: Any) -> list[tuple[int, int]]:
        rows = conn.execute(
            "SELECT s.seq_from, s.seq_to FROM edge_event_segments s WHERE s.record_kind = 'archive'"
            " AND NOT EXISTS (SELECT 1 FROM edge_event_segments r WHERE r.segment_id = s.segment_id"
            " AND r.record_kind = 'restore') ORDER BY s.seq_from"
        ).fetchall()
        return [(int(row["seq_from"]), int(row["seq_to"])) for row in rows]

    def read_events(
        self,
        edge_id: str | None = None,
        *,
        view: str = "all",
        after_seq: int | None = None,
        limit: int | None = None,
    ) -> tuple[EdgeEvent, ...]:
        if view not in ("all", "main"):
            raise StorageError("E_QUERY_INVALID", "view must be 'all' or 'main'")
        if limit is not None and (
            isinstance(limit, bool) or not isinstance(limit, int) or limit < 0
        ):
            raise StorageError("E_QUERY_INVALID", "limit must be None or an integer >= 0")
        if limit == 0:
            return ()
        clauses: list[str] = []
        params: list[Any] = []
        if edge_id is not None:
            clauses.append("edge_id = ?")
            params.append(edge_id)
        if after_seq is not None:
            clauses.append("seq > ?")
            params.append(after_seq)
        where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
        with _read(self._engine) as conn:
            rows = conn.execute(f"SELECT * FROM edge_events{where} ORDER BY seq", params).fetchall()
            ranges = self._active_archived_ranges(conn) if view == "main" else []
        events: list[EdgeEvent] = []
        for row in rows:
            if any(start <= int(row["seq"]) <= end for start, end in ranges):
                continue
            events.append(event_from_row(row))
            if limit is not None and len(events) >= limit:
                break
        return tuple(events)

    def latest_seq(self) -> int:
        with _read(self._engine) as conn:
            row = conn.execute("SELECT COALESCE(MAX(seq), 0) FROM edge_events").fetchone()
        return int(row[0])

    def replay(
        self,
        edge_ids: Sequence[str] | None = None,
        *,
        params: EdgeComposeParams | None = None,
        view: str = "all",
    ) -> dict[str, ChannelState]:
        effective = params or self._engine.edge_params
        events = self.read_events(view=view)
        grouped: dict[str, list[EdgeEvent]] = {}
        for event in events:
            grouped.setdefault(event.edge_id, []).append(event)
        with _read(self._engine) as conn:
            if edge_ids is None:
                edge_rows = conn.execute(
                    "SELECT e.*, s.state AS state FROM edges e"
                    " JOIN edge_effective_state s ON s.edge_id = e.id ORDER BY e.id"
                ).fetchall()
            else:
                ids = [edge_id for edge_id in edge_ids]
                if not ids:
                    edge_rows = []
                else:
                    placeholders = ",".join("?" for _ in ids)
                    edge_rows = conn.execute(
                        "SELECT e.*, s.state AS state FROM edges e"
                        " JOIN edge_effective_state s ON s.edge_id = e.id"
                        f" WHERE e.id IN ({placeholders}) ORDER BY e.id",
                        ids,
                    ).fetchall()
        states: dict[str, ChannelState] = {}
        for row in edge_rows:
            edge = edge_from_row(row)
            edge_events = grouped.get(edge.id, [])
            if edge.type == "related":
                states[edge.id] = fold_related_events(edge.id, edge_events, effective)
            else:
                max_seq = max((event.seq for event in edge_events), default=None)
                states[edge.id] = ChannelState(
                    edge_id=edge.id,
                    u=0.0,
                    a=0.0,
                    p=0.0,
                    accum_u=0.0,
                    accum_a=0.0,
                    accum_p=0.0,
                    archived=edge.effective_state != "active",
                    weight=0.0,
                    last_event_seq=max_seq,
                    params_hash=compose_params_hash(effective),
                )
        return states

    # ------------------------------------------------------------------ maintenance writes
    def rebuild_snapshots(
        self,
        mode: str,
        params: EdgeComposeParams | None,
        batch_events: int,
        ctx: WriteContext,
    ) -> ReplayReport:
        effective = params or self._engine.edge_params
        return self._engine.submit(
            RebuildSnapshotsOp(
                mode=mode,
                params=effective,
                batch_events=batch_events,
                tolerance=self._engine.storage_limits.replay_tolerance,
            ),
            ctx,
        ).first

    def verify_snapshots(self, params: EdgeComposeParams | None, tolerance: float) -> ReplayReport:
        effective = params or self._engine.edge_params
        if isinstance(tolerance, bool) or not isinstance(tolerance, (int, float)) or tolerance < 0:
            raise StorageError("E_QUERY_INVALID", "tolerance must be a number >= 0")
        events = self.read_events(view="all")
        grouped: dict[str, list[EdgeEvent]] = {}
        for event in events:
            grouped.setdefault(event.edge_id, []).append(event)
        with _read(self._engine) as conn:
            edge_rows = conn.execute(
                "SELECT e.*, s.state AS state FROM edges e"
                " JOIN edge_effective_state s ON s.edge_id = e.id"
                " WHERE e.type = 'related' ORDER BY e.id"
            ).fetchall()
            snapshot_rows = conn.execute("SELECT * FROM edge_snapshot").fetchall()
        truth: dict[str, SnapshotView] = {}
        events_replayed = 0
        for row in edge_rows:
            edge = edge_from_row(row)
            edge_events = grouped.get(edge.id, [])
            events_replayed += len(edge_events)
            state = fold_related_events(edge.id, edge_events, effective)
            truth[edge.id] = SnapshotView(
                edge_id=edge.id,
                u=state.u,
                a=state.a,
                p=state.p,
                weight=state.weight,
                params_hash=state.params_hash,
                last_event_seq=state.last_event_seq or 0,
                updated_at="",
            )
        actual = {row["edge_id"]: snapshot_from_row(row) for row in snapshot_rows}
        max_channel_diff = 0.0
        max_weight_diff = 0.0
        mismatched: set[str] = set()
        for edge_id in set(truth) | set(actual):
            left = truth.get(edge_id)
            right = actual.get(edge_id)
            if left is None or right is None:
                mismatched.add(edge_id)
                continue
            channel_diff = max(abs(left.u - right.u), abs(left.a - right.a), abs(left.p - right.p))
            weight_diff = abs(left.weight - right.weight)
            max_channel_diff = max(max_channel_diff, channel_diff)
            max_weight_diff = max(max_weight_diff, weight_diff)
            if (
                channel_diff > float(tolerance)
                or weight_diff > float(tolerance)
                or left.params_hash != right.params_hash
                or left.last_event_seq != right.last_event_seq
            ):
                mismatched.add(edge_id)
        report = ReplayReport(
            report_id=self._engine.id_factory.new("report"),
            mode="verify",
            generated_at=self._engine.now_rfc3339(),
            events_replayed=events_replayed,
            related_edges=len(edge_rows),
            snapshot_rows=len(snapshot_rows),
            max_abs_diff_channels=max_channel_diff,
            max_abs_diff_weight=max_weight_diff,
            tolerance=float(tolerance),
            mismatched_edges=tuple(sorted(mismatched)),
            verdict="pass" if not mismatched else "fail",
            params_hash=compose_params_hash(effective),
        )
        self._engine.write_report("replay", report.to_dict())
        return report

    # ------------------------------------------------------------------ edge-event segments
    def archive_event_segment(
        self,
        seq_from: int,
        seq_to: int,
        batch_id: str,
        operation_id: str,
        actor: Actor | None,
        ctx: WriteContext,
    ) -> SegmentRecord:
        if operation_id != ctx.operation_id:
            raise StorageError("E_WRITE_CONTEXT_INVALID", "operation_id must match the write context")
        if actor is not None and actor != ctx.actor:
            raise StorageError("E_WRITE_CONTEXT_INVALID", "actor must match the write context")
        return self._engine.submit(SegmentArchiveOp(seq_from, seq_to, batch_id), ctx).first

    def restore_event_segment(
        self,
        segment_id: str,
        batch_id: str,
        operation_id: str,
        actor: Actor | None,
        ctx: WriteContext,
        *,
        rollback_of_batch_id: str | None = None,
    ) -> SegmentRecord:
        if operation_id != ctx.operation_id:
            raise StorageError("E_WRITE_CONTEXT_INVALID", "operation_id must match the write context")
        if actor is not None and actor != ctx.actor:
            raise StorageError("E_WRITE_CONTEXT_INVALID", "actor must match the write context")
        return self._engine.submit(
            SegmentRestoreOp(segment_id, batch_id, rollback_of_batch_id), ctx
        ).first

    def event_segments(
        self, *, segment_id: str | None = None, include_restored: bool = True
    ) -> tuple[SegmentRecord, ...]:
        with _read(self._engine) as conn:
            rows = conn.execute("SELECT * FROM edge_event_segments ORDER BY record_seq").fetchall()
        records = [segment_from_row(row) for row in rows]
        if segment_id is not None:
            records = [record for record in records if record.segment_id == segment_id]
        if not include_restored:
            restored = {record.segment_id for record in records if record.record_kind == "restore"}
            records = [record for record in records if record.record_kind == "archive" and record.segment_id not in restored]
        return tuple(records)

    def archived_segments(self) -> tuple[SegmentRecord, ...]:
        return self.event_segments(include_restored=False)

    def excluded_ranges(self) -> tuple[tuple[int, int], ...]:
        with _read(self._engine) as conn:
            return tuple(self._active_archived_ranges(conn))


class RelationOpsStore:
    """Read-only queries plus append-only writes for node_relation_ops / edge_revocations."""

    def __init__(self, engine: Any) -> None:
        self._engine = engine

    # ------------------------------------------------------------------ reads
    def get(self, op_id: str) -> NodeRelationOpRecord | None:
        with _read(self._engine) as conn:
            row = conn.execute(
                "SELECT * FROM node_relation_ops WHERE op_id = ?", (op_id,)
            ).fetchone()
        return relation_op_from_row(row) if row is not None else None

    def list(
        self,
        *,
        action: str | None = None,
        batch_id: str | None = None,
        rollback_of_op_id: str | None = None,
        limit: int | None = None,
        offset: int = 0,
    ) -> tuple[NodeRelationOpRecord, ...]:
        if isinstance(offset, bool) or not isinstance(offset, int) or offset < 0:
            raise StorageError("E_QUERY_INVALID", "offset must be an integer >= 0")
        if limit is not None and (isinstance(limit, bool) or not isinstance(limit, int) or limit < 0):
            raise StorageError("E_QUERY_INVALID", "limit must be None or an integer >= 0")
        clauses: list[str] = []
        params: list[Any] = []
        for column, value in (
            ("action", action),
            ("batch_id", batch_id),
            ("rollback_of_op_id", rollback_of_op_id),
        ):
            if value is not None:
                clauses.append(f"{column} = ?")
                params.append(value)
        where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
        sql = f"SELECT * FROM node_relation_ops{where} ORDER BY created_at, rowid"
        if limit is not None:
            sql += " LIMIT ? OFFSET ?"
            params.extend((limit, offset))
        elif offset:
            sql += " LIMIT -1 OFFSET ?"
            params.append(offset)
        with _read(self._engine) as conn:
            rows = conn.execute(sql, params).fetchall()
        return tuple(relation_op_from_row(row) for row in rows)

    def find_by_confirmation_token(self, token_ref: str) -> NodeRelationOpRecord | None:
        if not isinstance(token_ref, str) or not token_ref:
            return None
        with _read(self._engine) as conn:
            row = conn.execute(
                "SELECT * FROM node_relation_ops"
                " WHERE json_extract(metadata, '$.token_ref') = ?"
                " ORDER BY created_at, rowid LIMIT 1",
                (token_ref,),
            ).fetchone()
        return relation_op_from_row(row) if row is not None else None

    def latest_rollback_of(self, op_id: str) -> NodeRelationOpRecord | None:
        with _read(self._engine) as conn:
            row = conn.execute(
                "SELECT * FROM node_relation_ops WHERE action = 'rollback' AND rollback_of_op_id = ?"
                " ORDER BY created_at DESC, rowid DESC LIMIT 1",
                (op_id,),
            ).fetchone()
        return relation_op_from_row(row) if row is not None else None

    def revocation(self, edge_id: str) -> EdgeRevocationRecord | None:
        with _read(self._engine) as conn:
            row = conn.execute(
                "SELECT * FROM edge_revocations WHERE edge_id = ?", (edge_id,)
            ).fetchone()
        return revocation_from_row(row) if row is not None else None

    def revocations(
        self, *, rollback_op_id: str | None = None
    ) -> tuple[EdgeRevocationRecord, ...]:
        with _read(self._engine) as conn:
            if rollback_op_id is None:
                rows = conn.execute(
                    "SELECT * FROM edge_revocations ORDER BY created_at, edge_id"
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM edge_revocations WHERE rollback_op_id = ?"
                    " ORDER BY created_at, edge_id",
                    (rollback_op_id,),
                ).fetchall()
        return tuple(revocation_from_row(row) for row in rows)

    # ------------------------------------------------------------------ append writes
    def _context(self, operation_id: str, actor: Actor | None) -> WriteContext:
        return self._engine.issue_context(
            operation_id=operation_id,
            actor=actor if actor is not None else Actor("program", "program:relation-ops"),
        )

    def append(
        self,
        *,
        action: str,
        actor_id: str,
        source_node_ids: Sequence[str],
        target_node_ids: Sequence[str],
        before_snapshot: Mapping[str, Any],
        after_snapshot: Mapping[str, Any],
        evidence: Sequence[Mapping[str, Any]],
        operation_id: str,
        basis: str | None = None,
        reviewer_kind: str | None = None,
        reviewer: str | None = None,
        confidence: float | None = None,
        batch_id: str | None = None,
        manifest_ref: str | None = None,
        metadata: Mapping[str, Any] | None = None,
        op_id: str | None = None,
        ctx: WriteContext | None = None,
        actor: Actor | None = None,
    ) -> str:
        context = ctx or self._context(operation_id, actor)
        return self._engine.submit(
            RelationOpAppendOp(
                action=action,
                actor_id=actor_id,
                source_node_ids=tuple(source_node_ids),
                target_node_ids=tuple(target_node_ids),
                before_snapshot=dict(before_snapshot),
                after_snapshot=dict(after_snapshot),
                evidence=tuple(evidence),
                operation_id=operation_id,
                basis=basis,
                reviewer_kind=reviewer_kind,
                reviewer=reviewer,
                confidence=confidence,
                batch_id=batch_id,
                manifest_ref=manifest_ref,
                metadata=dict(metadata or {}),
                op_id=op_id,
            ),
            context,
            ).first

    def record(
        self,
        *,
        action: str,
        actor_id: str,
        source_node_ids: Sequence[str],
        target_node_ids: Sequence[str],
        before_snapshot: Mapping[str, Any],
        after_snapshot: Mapping[str, Any],
        evidence: Sequence[Mapping[str, Any]],
        operation_id: str,
        basis: str | None = None,
        reviewer_kind: str | None = None,
        reviewer: str | None = None,
        confidence: float | None = None,
        batch_id: str | None = None,
        manifest_ref: str | None = None,
        metadata: Mapping[str, Any] | None = None,
        rollback_of_op_id: str | None = None,
        op_id: str | None = None,
        ctx: WriteContext | None = None,
        actor: Actor | None = None,
    ) -> str:
        """Append one keep/review/supersede/rollback record via RelationOpRecordOp."""

        from .operations import RelationOpRecordOp

        context = ctx or self._context(operation_id, actor)
        return self._engine.submit(
            RelationOpRecordOp(
                action=action,
                actor_id=actor_id,
                source_node_ids=tuple(source_node_ids),
                target_node_ids=tuple(target_node_ids),
                before_snapshot=dict(before_snapshot),
                after_snapshot=dict(after_snapshot),
                evidence=tuple(evidence),
                operation_id=operation_id,
                basis=basis,
                reviewer_kind=reviewer_kind,
                reviewer=reviewer,
                confidence=confidence,
                batch_id=batch_id,
                manifest_ref=manifest_ref,
                metadata=dict(metadata or {}),
                rollback_of_op_id=rollback_of_op_id,
                op_id=op_id,
            ),
            context,
        ).first

    def append_correction(
        self,
        *,
        original_op_id: str,
        action: str,
        actor_id: str,
        source_node_ids: Sequence[str],
        target_node_ids: Sequence[str],
        before_snapshot: Mapping[str, Any],
        after_snapshot: Mapping[str, Any],
        evidence: Sequence[Mapping[str, Any]],
        operation_id: str,
        basis: str | None = None,
        reviewer_kind: str | None = None,
        reviewer: str | None = None,
        confidence: float | None = None,
        batch_id: str | None = None,
        manifest_ref: str | None = None,
        metadata: Mapping[str, Any] | None = None,
        op_id: str | None = None,
        ctx: WriteContext | None = None,
        actor: Actor | None = None,
    ) -> str:
        context = ctx or self._context(operation_id, actor)
        return self._engine.submit(
            RelationOpCorrectionOp(
                original_op_id=original_op_id,
                action=action,
                actor_id=actor_id,
                source_node_ids=tuple(source_node_ids),
                target_node_ids=tuple(target_node_ids),
                before_snapshot=dict(before_snapshot),
                after_snapshot=dict(after_snapshot),
                evidence=tuple(evidence),
                operation_id=operation_id,
                basis=basis,
                reviewer_kind=reviewer_kind,
                reviewer=reviewer,
                confidence=confidence,
                batch_id=batch_id,
                manifest_ref=manifest_ref,
                metadata=dict(metadata or {}),
                op_id=op_id,
            ),
            context,
        ).first


class SidecarStore:
    def __init__(self, engine: Any) -> None:
        self._engine = engine

    @property
    def node_meta_path(self) -> Any:
        return self._engine.sidecar_files.node_meta_path

    @property
    def edge_meta_path(self) -> Any:
        return self._engine.sidecar_files.edge_meta_path

    def append_node_meta(self, record: NodeMetaWrite, ctx: WriteContext) -> NodeMetaResolved:
        return self._engine.submit(SidecarNodeMetaOp(record), ctx).first

    def read_node_meta(self, node_id: str) -> NodeMetaResolved:
        return self._engine.sidecar_files.read_node_meta(node_id)

    def append_edge_meta(self, record: EdgeMetaWrite, ctx: WriteContext) -> EdgeMetaResolved:
        return self._engine.submit(SidecarEdgeMetaOp(record), ctx).first

    def read_edge_meta(self, edge_id: str) -> EdgeMetaResolved:
        return self._engine.sidecar_files.read_edge_meta(edge_id)

    def rebuild(self, ctx: Any = None) -> SidecarRebuildReport:
        if not isinstance(ctx, WriteContext):
            ctx = self._engine.issue_context(
                operation_id=self._engine.id_factory.new("op"),
                actor=Actor("program", "program:sidecar-rebuild"),
            )
        return self._engine.submit(RebuildSidecarOp(), ctx).first
