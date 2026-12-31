"""Atomic word/concept node upsert on top of the ordinary nodes table and term_keys."""

from __future__ import annotations

from typing import Any

from .errors import StorageError
from .operations import NodeCreateOp, NodeUpdateOp, TermUpsertOp
from .records import NodePatch
from .rowmap import node_from_row
from .store_log import StoreLogDraft
from .stores import _read
from .write_common import OpOutcome, TxEnv
from .write_nodes import handle_node_create, handle_node_update


def _term_key(scene_id: str, normalized_title: str) -> str:
    return scene_id + "\u0000" + normalized_title


def _term_draft(
    *,
    term_key: str,
    node_id: str,
    created: bool,
    via: str,
    scene_id: str,
    normalized_title: str,
    source_refs_added: int,
) -> StoreLogDraft:
    return StoreLogDraft(
        event_type="term_upsert",
        object_kind="term_key",
        object_id=term_key,
        before=None,
        after={
            "node_id": node_id,
            "created": created,
            "via": via,
            "scene_id": scene_id,
            "normalized_title": normalized_title,
            "source_refs_added": source_refs_added,
        },
        extra={"action": "get_or_create"},
    )


def handle_term_upsert(env: TxEnv, op: TermUpsertOp) -> OpOutcome:
    """Look up term_keys, reuse an ordinary same-title node or create one atomically."""

    scene_id = op.scene_id
    normalized_title = op.normalized_title
    if not isinstance(scene_id, str) or not scene_id.strip():
        raise StorageError(
            "E_TERM_NORMALIZE_INVALID",
            "scene_id must be a non-empty string for term upsert",
            details={"field": "scene_id"},
        )
    if not isinstance(normalized_title, str) or not normalized_title:
        raise StorageError(
            "E_TERM_NORMALIZE_INVALID",
            "normalized_title must be a non-empty string",
            details={"field": "normalized_title"},
        )
    node = op.node
    if node.scene_id != scene_id:
        raise StorageError(
            "E_NODE_VALIDATION",
            "term node scene_id must match the term upsert scene_id",
            details={"field": "scene_id"},
        )
    if node.type not in (None, ""):
        raise StorageError(
            "E_NODE_VALIDATION",
            "word/concept nodes are ordinary nodes without a new content type",
            details={"field": "type"},
        )

    key = _term_key(scene_id, normalized_title)
    row = env.conn.execute("SELECT * FROM term_keys WHERE term_key = ?", (key,)).fetchone()
    target_id: str | None = None
    reused = False
    created = False
    via = ""
    record = None
    drafts: list[StoreLogDraft] = []

    if row is not None:
        candidate_id = row["node_id"]
        candidate_row = env.conn.execute(
            "SELECT * FROM nodes WHERE id = ?", (candidate_id,)
        ).fetchone()
        if candidate_row is not None and candidate_row["status"] == "active":
            target_id = candidate_id
            record = node_from_row(candidate_row)
            reused = True
            via = "term_keys"

    if target_id is None and op.preferred_node_id:
        preferred = op.preferred_node_id
        if isinstance(preferred, str) and preferred and not preferred.startswith("anchor:v1:"):
            preferred_row = env.conn.execute(
                "SELECT * FROM nodes WHERE id = ?", (preferred,)
            ).fetchone()
            if preferred_row is not None and preferred_row["status"] == "active":
                target_id = preferred
                record = node_from_row(preferred_row)
                reused = True
                via = "preferred"

    if target_id is None:
        create_outcome = handle_node_create(env, NodeCreateOp(node))
        created_record = create_outcome.value
        target_id = created_record.id
        record = created_record
        created = True
        via = "created"
        drafts.extend(create_outcome.drafts)

    if row is None:
        env.conn.execute(
            "INSERT INTO term_keys(term_key, scene_id, normalized_title, node_id, created_at)"
            " VALUES (?, ?, ?, ?, ?)",
            (key, scene_id, normalized_title, target_id, env.now),
        )
    elif row["node_id"] != target_id:
        # term_keys is a derived lookup index; re-bind it when its old node is no
        # longer active so the same scene/title resolves to the new ordinary node.
        env.conn.execute(
            "UPDATE term_keys SET node_id = ?, created_at = ? WHERE term_key = ?",
            (target_id, env.now, key),
        )

    added_refs = 0
    if reused and record is not None:
        merged = [dict(item) for item in record.source_refs]
        for ref in node.source_refs:
            candidate = dict(ref)
            if candidate not in merged:
                merged.append(candidate)
                added_refs += 1
        if added_refs:
            update_outcome = handle_node_update(
                env,
                NodeUpdateOp(
                    node_id=target_id,
                    patch=NodePatch(source_refs=merged),
                    expected_revision=record.revision,
                ),
            )
            record = update_outcome.value
            drafts.extend(update_outcome.drafts)

    drafts.append(
        _term_draft(
            term_key=key,
            node_id=target_id,
            created=created,
            via=via,
            scene_id=scene_id,
            normalized_title=normalized_title,
            source_refs_added=added_refs,
        )
    )
    return OpOutcome(
        value={
            "node_id": target_id,
            "created": created,
            "reused": reused,
            "via": via,
            "scene_id": scene_id,
            "normalized_title": normalized_title,
            "term_key": key,
            "source_refs_added": added_refs,
            "title": record.title if record is not None else node.title,
            "revision": record.revision if record is not None else None,
        },
        drafts=drafts,
    )


class TermKeyStore:
    """Read-only lookups for the derived term_keys index (no second node source of truth)."""

    def __init__(self, engine: Any) -> None:
        self._engine = engine

    @staticmethod
    def _record(row: Any) -> dict[str, Any]:
        return {
            "term_key": row["term_key"],
            "scene_id": row["scene_id"],
            "normalized_title": row["normalized_title"],
            "node_id": row["node_id"],
            "created_at": row["created_at"],
        }

    def get(self, scene_id: str, normalized_title: str) -> dict[str, Any] | None:
        if not isinstance(scene_id, str) or not isinstance(normalized_title, str):
            return None
        with _read(self._engine) as conn:
            row = conn.execute(
                "SELECT * FROM term_keys WHERE term_key = ?",
                (_term_key(scene_id, normalized_title),),
            ).fetchone()
        return self._record(row) if row is not None else None

    def get_by_key(self, term_key: str) -> dict[str, Any] | None:
        if not isinstance(term_key, str):
            return None
        with _read(self._engine) as conn:
            row = conn.execute(
                "SELECT * FROM term_keys WHERE term_key = ?", (term_key,)
            ).fetchone()
        return self._record(row) if row is not None else None

    def node_id_for(self, scene_id: str, normalized_title: str) -> str | None:
        record = self.get(scene_id, normalized_title)
        return record["node_id"] if record is not None else None

    def list(self, *, scene_id: str | None = None) -> tuple[dict[str, Any], ...]:
        clauses: list[str] = []
        params: list[Any] = []
        if scene_id is not None:
            clauses.append("scene_id = ?")
            params.append(scene_id)
        where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
        with _read(self._engine) as conn:
            rows = conn.execute(
                "SELECT * FROM term_keys" + where + " ORDER BY scene_id, normalized_title, term_key",
                params,
            ).fetchall()
        return tuple(self._record(row) for row in rows)

    def count(self, *, scene_id: str | None = None) -> int:
        with _read(self._engine) as conn:
            if scene_id is None:
                row = conn.execute("SELECT COUNT(*) AS n FROM term_keys").fetchone()
            else:
                row = conn.execute(
                    "SELECT COUNT(*) AS n FROM term_keys WHERE scene_id = ?", (scene_id,)
                ).fetchone()
        return int(row["n"])


__all__ = ["TermKeyStore", "handle_term_upsert"]
