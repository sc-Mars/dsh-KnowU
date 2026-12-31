"""Write handlers for nodes, references and scenes."""

from __future__ import annotations

from typing import Any, Mapping

from .clock import to_rfc3339_millis
from .errors import StorageError
from .operations import (
    NodeArchiveOp,
    NodeCreateOp,
    NodeRestoreOp,
    NodeUpdateOp,
    ReferenceAttachOp,
    SceneBindOp,
)
from .pure import anchor_id, canonical_json, normalize_workspace_path
from .records import (
    ArchiveAudit,
    NodeCreate,
    NodeRecord,
    UNSET,
    WriteContext,
)
from .rowmap import json_text, node_from_row, scene_from_row
from .store_log import StoreLogDraft
from .validation import (
    FieldValidationError,
    NODE_STATUSES,
    validate_anchor_identity,
    validate_evidence,
    validate_original_index_refs,
    validate_original_pointer,
    validate_source_refs,
)
from .write_common import OpOutcome, PostCommitOutcome, TxEnv, archive_extra, require_confirmed_user_archive

_NODE_COLUMNS = (
    "id",
    "scene_id",
    "title",
    "body",
    "source_kind",
    "source_refs",
    "evidence",
    "reference_text",
    "reference_pointers",
    "original_index_refs",
    "type",
    "status",
    "created_at",
    "updated_at",
    "revision",
)


def _node_validation(exc: FieldValidationError, code: str = "E_NODE_VALIDATION") -> StorageError:
    return StorageError(code, str(exc), details={"field": exc.field})


def _validate_node_fields(
    fields: Mapping[str, Any],
    env: TxEnv,
    *,
    node_id: str,
) -> dict[str, Any]:
    limits = env.limits
    title = fields.get("title")
    if not isinstance(title, str) or not title.strip():
        raise FieldValidationError("title", "title must be a non-empty string")
    if len(title.strip()) > limits.title_max_chars:
        raise FieldValidationError("title", f"title must be <= {limits.title_max_chars} characters")
    body = fields.get("body")
    if not isinstance(body, str):
        raise FieldValidationError("body", "body must be a string")
    if len(body) > limits.body_max_chars:
        raise FieldValidationError("body", f"body must be <= {limits.body_max_chars} characters")
    source_kind = fields.get("source_kind")
    if not isinstance(source_kind, str) or not source_kind.strip():
        raise FieldValidationError("source_kind", "source_kind must be a non-empty string")
    source_refs = validate_source_refs(fields.get("source_refs") or ())
    if not body.strip() and source_kind != "retrieval_event":
        raise FieldValidationError("body", "empty body is only allowed for source_kind='retrieval_event'")
    if not body.strip():
        if not any(
            isinstance(item, Mapping) and item.get("kind") == "event" and item.get("event_id")
            for item in source_refs
        ):
            raise FieldValidationError(
                "source_refs", "empty-body retrieval_event nodes require an event source reference"
            )
    reference_text = fields.get("reference_text")
    pointers = fields.get("reference_pointers") or ()
    index_refs = validate_original_index_refs(fields.get("original_index_refs") or ())
    if reference_text is not None:
        if not isinstance(reference_text, str) or not reference_text.strip():
            raise FieldValidationError("reference_text", "reference_text must be non-empty when present")
        if len(reference_text) > limits.reference_text_max_chars:
            raise FieldValidationError(
                "reference_text", f"reference_text must be <= {limits.reference_text_max_chars} characters"
            )
        if reference_text == body:
            raise FieldValidationError("reference_text", "reference_text must differ from body")
        if isinstance(pointers, (str, bytes)) or not isinstance(pointers, (list, tuple)) or len(pointers) < 1:
            raise FieldValidationError("reference_pointers", "reference_text requires at least one pointer")
        normalized_pointers = [
            dict(validate_original_pointer(item, f"reference_pointers[{index}]"))
            for index, item in enumerate(pointers)
        ]
    else:
        if pointers is not None and isinstance(pointers, (str, bytes)):
            raise FieldValidationError("reference_pointers", "reference_pointers must be an array")
        if pointers is not None and len(pointers) > 0:
            raise FieldValidationError("reference_pointers", "pointers require a non-empty reference_text")
        normalized_pointers = []
    evidence = validate_evidence(
        fields.get("evidence") or (),
        node_reference_text=reference_text if isinstance(reference_text, str) else None,
    )
    content_tag = fields.get("type")
    if content_tag is not None and not isinstance(content_tag, str):
        raise FieldValidationError("type", "type must be NULL or a string")
    validate_anchor_identity(node_id, title, content_tag)
    status = fields.get("status", "active")
    if status not in NODE_STATUSES:
        raise FieldValidationError("status", f"status must be one of {NODE_STATUSES}")
    scene_id = fields.get("scene_id")
    if scene_id is not None:
        if not isinstance(scene_id, str) or not scene_id.strip():
            raise FieldValidationError("scene_id", "scene_id must be NULL or a non-empty string")
        exists = env.conn.execute("SELECT 1 FROM scenes WHERE scene_id = ?", (scene_id,)).fetchone()
        if exists is None:
            raise StorageError("E_SCENE_NOT_FOUND", "scene does not exist", details={"scene_id": scene_id})
    return {
        "title": title,
        "body": body,
        "source_kind": source_kind,
        "source_refs": [dict(item) for item in source_refs],
        "evidence": [dict(item) for item in evidence],
        "reference_text": reference_text,
        "reference_pointers": normalized_pointers,
        "original_index_refs": list(index_refs),
        "type": content_tag,
        "status": status,
        "scene_id": scene_id,
    }


def _insert_node(env: TxEnv, record: NodeRecord) -> None:
    env.conn.execute(
        "INSERT INTO nodes(id, scene_id, title, body, source_kind, source_refs, evidence, reference_text,"
        " reference_pointers, original_index_refs, type, status, created_at, updated_at, revision)"
        " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            record.id,
            record.scene_id,
            record.title,
            record.body,
            record.source_kind,
            json_text(list(record.source_refs)),
            json_text(list(record.evidence)),
            record.reference_text,
            json_text(list(record.reference_pointers)),
            json_text(list(record.original_index_refs)),
            record.type,
            record.status,
            record.created_at,
            record.updated_at,
            record.revision,
        ),
    )


def _update_node_row(env: TxEnv, record: NodeRecord) -> None:
    cursor = env.conn.execute(
        "UPDATE nodes SET scene_id = ?, title = ?, body = ?, source_kind = ?, source_refs = ?, evidence = ?,"
        " reference_text = ?, reference_pointers = ?, original_index_refs = ?, type = ?, status = ?,"
        " updated_at = ?, revision = ? WHERE id = ? AND revision = ?",
        (
            record.scene_id,
            record.title,
            record.body,
            record.source_kind,
            json_text(list(record.source_refs)),
            json_text(list(record.evidence)),
            record.reference_text,
            json_text(list(record.reference_pointers)),
            json_text(list(record.original_index_refs)),
            record.type,
            record.status,
            record.updated_at,
            record.revision,
            record.id,
            record.revision - 1,
        ),
    )
    if cursor.rowcount != 1:
        raise StorageError(
            "E_NODE_REVISION_CONFLICT",
            "节点 revision 不匹配",
            details={"node_id": record.id, "expected_revision": record.revision - 1},
        )


def _load_node(conn: Any, node_id: str) -> NodeRecord | None:
    row = conn.execute("SELECT * FROM nodes WHERE id = ?", (node_id,)).fetchone()
    return node_from_row(row) if row is not None else None


def _require_node(conn: Any, node_id: str) -> NodeRecord:
    record = _load_node(conn, node_id)
    if record is None:
        raise StorageError("E_NODE_NOT_FOUND", "节点不存在", details={"node_id": node_id})
    return record


def _draft(
    event_type: str,
    object_kind: str,
    object_id: str,
    *,
    before: Mapping[str, Any] | None = None,
    after: Mapping[str, Any] | None = None,
    extra: Mapping[str, Any] | None = None,
    pointer_refs: tuple[str, ...] | None = None,
) -> StoreLogDraft:
    return StoreLogDraft(
        event_type=event_type,
        object_kind=object_kind,
        object_id=object_id,
        before=before,
        after=after,
        extra=dict(extra or {}),
        pointer_refs=pointer_refs,
    )


def handle_node_create(env: TxEnv, op: NodeCreateOp) -> OpOutcome:
    node: NodeCreate = op.node
    node_id = node.id or env.new_id("node")
    if not isinstance(node_id, str) or not node_id.strip():
        raise StorageError("E_NODE_VALIDATION", "id must be non-empty", details={"field": "id"})
    raw_fields = {
        "scene_id": node.scene_id,
        "title": node.title,
        "body": node.body,
        "source_kind": node.source_kind,
        "source_refs": node.source_refs,
        "evidence": node.evidence,
        "reference_text": node.reference_text,
        "reference_pointers": node.reference_pointers,
        "original_index_refs": node.original_index_refs,
        "type": node.type,
        "status": node.status if node.status is not None else "active",
    }
    try:
        fields = _validate_node_fields(raw_fields, env, node_id=node_id)
    except FieldValidationError as exc:
        raise _node_validation(exc) from exc
    if env.conn.execute("SELECT 1 FROM nodes WHERE id = ?", (node_id,)).fetchone() is not None:
        raise StorageError("E_NODE_ALREADY_EXISTS", "节点 id 已存在", details={"node_id": node_id})
    record = NodeRecord(
        id=node_id,
        scene_id=fields["scene_id"],
        title=fields["title"],
        body=fields["body"],
        source_kind=fields["source_kind"],
        source_refs=tuple(fields["source_refs"]),
        evidence=tuple(fields["evidence"]),
        reference_text=fields["reference_text"],
        reference_pointers=tuple(fields["reference_pointers"]),
        original_index_refs=tuple(fields["original_index_refs"]),
        type=fields["type"],
        status=fields["status"],
        created_at=env.now,
        updated_at=env.now,
        revision=1,
    )
    _insert_node(env, record)
    draft = _draft(
        "node_create",
        "node",
        record.id,
        before=None,
        after={"version": 1, "hash": record.state_hash()},
        extra={
            "scene_id": record.scene_id,
            "is_anchor": record.id.startswith("anchor:v1:"),
            "has_reference": record.reference_text is not None,
        },
    )
    return OpOutcome(value=record, drafts=[draft])


def handle_node_update(env: TxEnv, op: NodeUpdateOp) -> OpOutcome:
    current = _require_node(env.conn, op.node_id)
    if isinstance(op.expected_revision, bool) or op.expected_revision != current.revision:
        raise StorageError(
            "E_NODE_REVISION_CONFLICT",
            "节点 revision 不匹配",
            details={"node_id": current.id, "expected_revision": op.expected_revision, "actual_revision": current.revision},
        )
    patch = op.patch
    provided: list[str] = []
    raw_fields: dict[str, Any] = {
        "scene_id": current.scene_id,
        "title": current.title,
        "body": current.body,
        "source_kind": current.source_kind,
        "source_refs": list(current.source_refs),
        "evidence": list(current.evidence),
        "reference_text": current.reference_text,
        "reference_pointers": list(current.reference_pointers),
        "original_index_refs": list(current.original_index_refs),
        "type": current.type,
        "status": current.status,
    }
    for name in ("title", "body", "source_kind", "source_refs", "evidence", "type"):
        value = getattr(patch, name)
        if value is not UNSET:
            raw_fields[name] = list(value) if name in ("source_refs", "evidence") and value is not None else value
            provided.append(name)
    if not provided:
        raise StorageError("E_NODE_VALIDATION", "patch must contain at least one field", details={"field": "patch"})
    try:
        fields = _validate_node_fields(raw_fields, env, node_id=current.id)
    except FieldValidationError as exc:
        raise _node_validation(exc) from exc
    changed: list[str] = []
    for name in provided:
        old_value = getattr(current, name)
        new_value = fields[name]
        if name in ("source_refs", "evidence"):
            old_value = [dict(item) for item in old_value]
            new_value = [dict(item) for item in new_value]
        if old_value != new_value:
            changed.append(name)
    if not changed:
        # No-op update (e.g. idempotent retry): do not bump revision, do not
        # touch updated_at and do not append a node_update audit entry.
        return OpOutcome(value=current, drafts=[])
    updated = NodeRecord(
        id=current.id,
        scene_id=fields["scene_id"],
        title=fields["title"],
        body=fields["body"],
        source_kind=fields["source_kind"],
        source_refs=tuple(fields["source_refs"]),
        evidence=tuple(fields["evidence"]),
        reference_text=fields["reference_text"],
        reference_pointers=tuple(fields["reference_pointers"]),
        original_index_refs=tuple(fields["original_index_refs"]),
        type=fields["type"],
        status=fields["status"],
        created_at=current.created_at,
        updated_at=env.now,
        revision=current.revision + 1,
    )
    _update_node_row(env, updated)
    before_hash = current.state_hash()
    after_hash = updated.state_hash()
    extra: dict[str, Any] = {
        "changed_fields": changed,
        "revision_before": current.revision,
        "revision_after": updated.revision,
        "before_sha256": before_hash,
        "after_sha256": after_hash,
    }
    if op.keep_previous_body and current.body != updated.body:
        # Only the append-only store log (audit) carries the previous body when
        # explicitly enabled; the node table never keeps it as a searchable copy.
        extra["previous_body"] = current.body
        extra["previous_body_scope"] = "audit_only"
    draft = _draft(
        "node_update",
        "node",
        updated.id,
        before={"version": current.revision, "hash": before_hash},
        after={"version": updated.revision, "hash": after_hash},
        extra=extra,
    )
    return OpOutcome(value=updated, drafts=[draft])


def handle_reference_attach(env: TxEnv, op: ReferenceAttachOp) -> OpOutcome:
    current = _require_node(env.conn, op.node_id)
    if isinstance(op.expected_revision, bool) or op.expected_revision != current.revision:
        raise StorageError(
            "E_NODE_REVISION_CONFLICT",
            "节点 revision 不匹配",
            details={"node_id": current.id, "expected_revision": op.expected_revision, "actual_revision": current.revision},
        )
    if not isinstance(op.text, str) or not op.text.strip():
        raise StorageError("E_NODE_VALIDATION", "reference_text must be non-empty", details={"field": "reference_text"})
    if len(op.text) > env.limits.reference_text_max_chars:
        raise StorageError(
            "E_NODE_VALIDATION",
            f"reference_text must be <= {env.limits.reference_text_max_chars} characters",
            details={"field": "reference_text"},
        )
    if op.text == current.body:
        raise StorageError(
            "E_NODE_VALIDATION", "reference_text must differ from body", details={"field": "reference_text"}
        )
    if isinstance(op.pointers, (str, bytes)) or len(op.pointers) < 1:
        raise StorageError(
            "E_NODE_VALIDATION", "at least one pointer is required", details={"field": "reference_pointers"}
        )
    try:
        pointers = [
            dict(validate_original_pointer(item, f"reference_pointers[{index}]"))
            for index, item in enumerate(op.pointers)
        ]
        index_refs = validate_original_index_refs(op.index_refs)
    except FieldValidationError as exc:
        raise _node_validation(exc) from exc
    updated = NodeRecord(
        id=current.id,
        scene_id=current.scene_id,
        title=current.title,
        body=current.body,
        source_kind=current.source_kind,
        source_refs=current.source_refs,
        evidence=current.evidence,
        reference_text=op.text,
        reference_pointers=tuple(pointers),
        original_index_refs=tuple(index_refs),
        type=current.type,
        status=current.status,
        created_at=current.created_at,
        updated_at=env.now,
        revision=current.revision + 1,
    )
    _update_node_row(env, updated)
    pointer_refs = tuple(
        f"{item['host']}:{item['session']}:{item['turn']}:{item['offset']['start']}-{item['offset']['end']}"
        for item in pointers
    ) + tuple(index_refs)
    draft = _draft(
        "reference_attach",
        "node",
        updated.id,
        before={"version": current.revision, "hash": current.state_hash()},
        after={"version": updated.revision, "hash": updated.state_hash()},
        extra={"reference_chars": len(op.text), "pointer_count": len(pointers)},
        pointer_refs=pointer_refs,
    )
    return OpOutcome(value=updated, drafts=[draft])


def handle_scene_bind(env: TxEnv, op: SceneBindOp) -> OpOutcome:
    try:
        normalized = normalize_workspace_path(op.workspace_path)
        anchor = anchor_id("scene", normalized)
    except ValueError as exc:
        raise StorageError("E_SCENE_INVALID_PATH", str(exc), details={"field": "workspace_path"}) from exc
    existing_scene = env.conn.execute("SELECT * FROM scenes WHERE workspace_path = ?", (normalized,)).fetchone()
    if existing_scene is not None:
        if existing_scene["scene_anchor_id"] != anchor:
            raise StorageError("E_SCENE_BIND_CONFLICT", "场景绑定的锚点与确定性锚点不一致")
        return OpOutcome(value=scene_from_row(existing_scene))
    other = env.conn.execute("SELECT * FROM scenes WHERE scene_anchor_id = ?", (anchor,)).fetchone()
    if other is not None:
        raise StorageError(
            "E_SCENE_BIND_CONFLICT",
            "锚点已绑定其他工作区",
            details={"scene_id": other["scene_id"]},
        )
    anchor_row = env.conn.execute("SELECT * FROM nodes WHERE id = ?", (anchor,)).fetchone()
    drafts: list[StoreLogDraft] = []
    post_actions: list[Any] = []
    if anchor_row is not None:
        anchor_record = node_from_row(anchor_row)
        if anchor_record.status != "active":
            raise StorageError("E_SCENE_BIND_CONFLICT", "场景锚点不是 active 状态")
        try:
            validate_anchor_identity(anchor_record.id, anchor_record.title, anchor_record.type)
        except FieldValidationError as exc:
            raise _node_validation(exc, "E_ANCHOR_INVALID") from exc
        reused = True
        before = {"version": anchor_record.revision, "hash": anchor_record.state_hash()}
    else:
        anchor_record = NodeRecord(
            id=anchor,
            scene_id=None,
            title="场景锚点",
            body=canonical_json({"kind": "scene", "workspace_path": normalized}),
            source_kind="system",
            source_refs=({"kind": "uri", "uri": f"workspace:{normalized}"},),
            evidence=({"kind": "observation", "note": "场景锚点由工作区绑定创建"},),
            reference_text=None,
            reference_pointers=(),
            original_index_refs=(),
            type=None,
            status="active",
            created_at=env.now,
            updated_at=env.now,
            revision=1,
        )
        _insert_node(env, anchor_record)
        reused = False
        before = None
    scene_id = env.new_id("scene")
    env.conn.execute(
        "INSERT INTO scenes(scene_id, workspace_path, scene_anchor_id, created_at, updated_at)"
        " VALUES (?, ?, ?, ?, ?)",
        (scene_id, normalized, anchor, env.now, env.now),
    )
    if reused:
        updated_anchor = NodeRecord(
            id=anchor_record.id,
            scene_id=scene_id,
            title=anchor_record.title,
            body=anchor_record.body,
            source_kind=anchor_record.source_kind,
            source_refs=anchor_record.source_refs,
            evidence=anchor_record.evidence,
            reference_text=anchor_record.reference_text,
            reference_pointers=anchor_record.reference_pointers,
            original_index_refs=anchor_record.original_index_refs,
            type=anchor_record.type,
            status=anchor_record.status,
            created_at=anchor_record.created_at,
            updated_at=env.now,
            revision=anchor_record.revision + 1,
        )
        env.conn.execute(
            "UPDATE nodes SET scene_id = ?, updated_at = ?, revision = ? WHERE id = ?",
            (scene_id, env.now, updated_anchor.revision, updated_anchor.id),
        )
        drafts.append(
            _draft(
                "node_update",
                "node",
                anchor,
                before=before,
                after={"version": updated_anchor.revision, "hash": updated_anchor.state_hash()},
                extra={"scene_binding": {"scene_id": scene_id, "workspace_path": normalized}},
            )
        )
    else:
        env.conn.execute("UPDATE nodes SET scene_id = ? WHERE id = ?", (scene_id, anchor))
        updated_anchor = NodeRecord(
            id=anchor_record.id,
            scene_id=scene_id,
            title=anchor_record.title,
            body=anchor_record.body,
            source_kind=anchor_record.source_kind,
            source_refs=anchor_record.source_refs,
            evidence=anchor_record.evidence,
            reference_text=anchor_record.reference_text,
            reference_pointers=anchor_record.reference_pointers,
            original_index_refs=anchor_record.original_index_refs,
            type=anchor_record.type,
            status=anchor_record.status,
            created_at=anchor_record.created_at,
            updated_at=anchor_record.updated_at,
            revision=anchor_record.revision,
        )
        drafts.append(
            _draft(
                "node_create",
                "node",
                anchor,
                before=None,
                after={"version": 1, "hash": updated_anchor.state_hash()},
                extra={
                    "scene_binding": {"scene_id": scene_id, "workspace_path": normalized},
                    "is_anchor": True,
                },
            )
        )
    scene_record = scene_from_row(
        env.conn.execute("SELECT * FROM scenes WHERE scene_id = ?", (scene_id,)).fetchone()
    )
    # N3 hook (5738): T-1826 anchor policy can create the automatic structural
    # edge inside this same write transaction without editing this file. Each
    # hook is isolated by a SAVEPOINT so a failing hook never blocks binding.
    hooks = tuple(getattr(env.engine, "scene_bind_hooks", ()) or ())
    for index, hook in enumerate(hooks):
        savepoint = f"scene_bind_hook_{index}"
        env.conn.execute(f"SAVEPOINT {savepoint}")
        try:
            hook_outcome = hook(env, scene_record, updated_anchor)
            if hook_outcome:
                drafts.extend(list(hook_outcome))
            env.conn.execute(f"RELEASE SAVEPOINT {savepoint}")
        except Exception as exc:  # noqa: BLE001 - hook faults degrade, never block bind
            try:
                env.conn.execute(f"ROLLBACK TO SAVEPOINT {savepoint}")
                env.conn.execute(f"RELEASE SAVEPOINT {savepoint}")
            except Exception:  # noqa: BLE001 - savepoint cleanup is best effort
                pass
            drafts.append(
                _draft(
                    "scene_bind_hook_degraded",
                    "scene",
                    scene_id,
                    before=None,
                    after=None,
                    extra={
                        "hook": getattr(hook, "__qualname__", type(hook).__name__),
                        "reason": type(exc).__name__,
                        "error_code": getattr(exc, "code", None),
                    },
                )
            )

    def _write_anchor_meta() -> PostCommitOutcome:
        from .sidecar import NodeMetaWrite

        meta = NodeMetaWrite(
            object_id=anchor,
            scope="general",
            valid_from=None,
            valid_until=None,
            polarity="none",
            anchor={
                "kind": "scene",
                "bind_key": normalized,
                "binding": {"scene_id": scene_id, "workspace_path": normalized},
            },
        )
        try:
            validated = env.sidecar_files.validate_node_meta(meta, is_anchor=True, anchor_kind="scene")
            version = env.sidecar_files.next_node_meta_version(anchor)
            record = {
                "v": 1,
                "object_id": anchor,
                "meta_version": version,
                **validated,
                "updated_at": env.now,
                "updated_by": env.ctx.actor.id,
                "op_id": env.ctx.operation_id,
            }
            warnings: list[dict[str, Any]] = []
            try:
                env.sidecar_files.append_node_meta_record(record)
            except OSError as exc:
                warnings.append(
                    {
                        "code": "sidecar_pending",
                        "message": "sidecar append failed; defaults/previous version remain readable",
                        "details": {"object_kind": "node", "object_id": anchor, "reason": type(exc).__name__},
                    }
                )
            from .pure import state_hash

            draft = StoreLogDraft(
                event_type="sidecar_meta_write",
                object_kind="sidecar",
                object_id=anchor,
                before=None,
                after={"version": version, "hash": state_hash(record)},
                extra={"target": "node_meta", "record": record},
            )
            return PostCommitOutcome(warnings=warnings, log_drafts=[draft])
        except Exception as exc:  # noqa: BLE001 - metadata failure must not fail scene binding
            return PostCommitOutcome(
                warnings=[
                    {
                        "code": "sidecar_pending",
                        "message": "sidecar metadata could not be prepared",
                        "details": {"object_kind": "node", "object_id": anchor, "reason": type(exc).__name__},
                    }
                ]
            )

    post_actions.append(_write_anchor_meta)
    return OpOutcome(value=scene_record, drafts=drafts, post_commit=post_actions)


def handle_node_archive(env: TxEnv, op: NodeArchiveOp) -> OpOutcome:
    current = _require_node(env.conn, op.node_id)
    audit = require_confirmed_user_archive(env.ctx, op.audit)
    if current.status == "rejected":
        raise StorageError(
            "E_NODE_STATUS_CONFLICT",
            "rejected 节点不可归档",
            details={"node_id": current.id, "status": current.status},
        )
    if current.status == "archived":
        return OpOutcome(value=current)
    updated = NodeRecord(
        id=current.id,
        scene_id=current.scene_id,
        title=current.title,
        body=current.body,
        source_kind=current.source_kind,
        source_refs=current.source_refs,
        evidence=current.evidence,
        reference_text=current.reference_text,
        reference_pointers=current.reference_pointers,
        original_index_refs=current.original_index_refs,
        type=current.type,
        status="archived",
        created_at=current.created_at,
        updated_at=env.now,
        revision=current.revision + 1,
    )
    env.conn.execute(
        "UPDATE nodes SET status = 'archived', revision = ?, updated_at = ? WHERE id = ? AND revision = ?",
        (updated.revision, updated.updated_at, updated.id, current.revision),
    )
    draft = _draft(
        "node_archive",
        "node",
        updated.id,
        before={"version": current.revision, "hash": current.state_hash()},
        after={"version": updated.revision, "hash": updated.state_hash()},
        extra={
            "archive": archive_extra(
                env.ctx, audit, action="archive", state_before="active", state_after="archived"
            )
        },
    )
    return OpOutcome(value=updated, drafts=[draft])


def handle_node_restore(env: TxEnv, op: NodeRestoreOp) -> OpOutcome:
    current = _require_node(env.conn, op.node_id)
    if op.audit is not None and op.audit.operation_id != env.ctx.operation_id:
        raise StorageError("E_WRITE_CONTEXT_INVALID", "archive audit operation_id 与写入上下文不一致")
    if current.status == "rejected":
        raise StorageError(
            "E_NODE_STATUS_CONFLICT",
            "rejected 节点不可恢复",
            details={"node_id": current.id, "status": current.status},
        )
    if current.status == "active":
        return OpOutcome(value=current)
    updated = NodeRecord(
        id=current.id,
        scene_id=current.scene_id,
        title=current.title,
        body=current.body,
        source_kind=current.source_kind,
        source_refs=current.source_refs,
        evidence=current.evidence,
        reference_text=current.reference_text,
        reference_pointers=current.reference_pointers,
        original_index_refs=current.original_index_refs,
        type=current.type,
        status="active",
        created_at=current.created_at,
        updated_at=env.now,
        revision=current.revision + 1,
    )
    env.conn.execute(
        "UPDATE nodes SET status = 'active', revision = ?, updated_at = ? WHERE id = ? AND revision = ?",
        (updated.revision, updated.updated_at, updated.id, current.revision),
    )
    draft = _draft(
        "node_restore",
        "node",
        updated.id,
        before={"version": current.revision, "hash": current.state_hash()},
        after={"version": updated.revision, "hash": updated.state_hash()},
        extra={
            "archive": archive_extra(
                env.ctx, op.audit, action="restore", state_before="archived", state_after="active"
            )
        },
    )
    return OpOutcome(value=updated, drafts=[draft])
