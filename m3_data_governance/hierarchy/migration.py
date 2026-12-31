"""One-time controlled migration of legacy hierarchy data to structural edges (5741).

Legacy v4 databases stored their own ``hierarchy_nodes`` / ``hierarchy_members``
tables and ``relation='hierarchy'`` edges.  v5.1 has exactly three edge kinds
(``related``/``structural``/``supersede``) and NO hierarchy node/edge type or
table.  This module offers the one-shot migration contract:

* source: a separate legacy SQLite database (``source_db_path``) or legacy
  tables that happen to live next to the bank DB; it is opened read-only;
* candidates: valid legacy parent/child pairs only
  (``edges.relation/type='hierarchy'`` with an explicit ``direction`` marker,
  and ``hierarchy_members`` rows whose ``hierarchy_nodes`` parent id resolves);
* target: active ``structural`` edges child -> parent created through the M1
  public write port, with evidence carrying the legacy source pointer;
* dedupe: by ``(child, parent)`` pair, existing structural edges are reused;
* batches: sized by the registered ``maintenance.batch_max_nodes`` parameter
  (or an explicit constructor/test override) and recorded in a JSON manifest;
* rollback: archives exactly the edges created/restored by the manifest
  (evidence + audit), never deletes rows and never touches unrelated edges;
* after a successful run the legacy tables are no longer read or written by
  the product (tables themselves are retained, never dropped).
"""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from typing import Any, Mapping, Sequence
from uuid import uuid4

from common.diagnostics import KnowUError
from m1_memory_core.storage import Actor, ArchiveAudit
from m2_memory_policy.parameters import ParameterStore

MIGRATION_CREATED_BY = "program:hierarchy-migration"
MIGRATION_ACTOR_KIND = "migration"
LEGACY_TABLES = ("hierarchy_nodes", "hierarchy_members")


class HierarchyMigrationError(KnowUError):
    """Stable {code, message, details} error raised by legacy hierarchy migration."""

    def __init__(self, code: str, message: str, *, details: Mapping[str, Any] | None = None) -> None:
        super().__init__(code, message, details=details)


def _open_readonly(path: Path) -> sqlite3.Connection:
    uri = path.resolve().as_uri() + "?mode=ro"
    conn = sqlite3.connect(uri, uri=True, timeout=5.0, isolation_level=None)
    conn.row_factory = sqlite3.Row
    return conn


def _table_names(conn: sqlite3.Connection) -> set[str]:
    rows = conn.execute("SELECT name FROM sqlite_master WHERE type IN ('table','view')").fetchall()
    return {str(row["name"]) for row in rows}


def _columns(conn: sqlite3.Connection, table: str) -> set[str]:
    rows = conn.execute(f"PRAGMA table_info({table})").fetchall()
    return {str(row["name"]) for row in rows}


class LegacyHierarchyMigration:
    """Plan/apply/rollback the one-time legacy hierarchy -> structural migration."""

    def __init__(
        self,
        engine: Any,
        *,
        parameters: Any | None = None,
        batch_size: int | None = None,
    ) -> None:
        self._engine = engine
        self._parameters = parameters
        if batch_size is not None and (
            isinstance(batch_size, bool) or not isinstance(batch_size, int) or batch_size < 1
        ):
            raise ValueError("batch_size must be an integer >= 1")
        self._batch_size = batch_size

    # ------------------------------------------------------------- parameters
    def _resolved_batch_size(self) -> int:
        if self._batch_size is not None:
            return self._batch_size
        if self._parameters is None:
            self._parameters = ParameterStore()
        value = int(self._parameters.get_int("maintenance.batch_max_nodes"))
        if value < 1:
            raise HierarchyMigrationError(
                "E_HIERARCHY_MIGRATION_CONFIG", "maintenance.batch_max_nodes must be >= 1"
            )
        return value

    # ------------------------------------------------------------- legacy scan
    def _scan_legacy(
        self, source_path: Path
    ) -> tuple[list[dict[str, Any]], list[dict[str, Any]], set[str], bool]:
        conn = _open_readonly(source_path)
        try:
            tables = _table_names(conn)
            legacy_tables = [name for name in LEGACY_TABLES if name in tables]
            legacy_relation_rows = 0
            candidates: dict[tuple[str, str], dict[str, Any]] = {}
            skipped: list[dict[str, Any]] = []

            def add_candidate(
                child: Any, parent: Any, source_ref: str, *, origin: str
            ) -> None:
                if not isinstance(child, str) or not child.strip() or not isinstance(parent, str) or not parent.strip():
                    skipped.append(
                        {
                            "source": source_ref,
                            "origin": origin,
                            "reason": "invalid_endpoint",
                            "child": child,
                            "parent": parent,
                        }
                    )
                    return
                child = child.strip()
                parent = parent.strip()
                if child == parent:
                    skipped.append(
                        {
                            "source": source_ref,
                            "origin": origin,
                            "reason": "self_loop",
                            "child": child,
                            "parent": parent,
                        }
                    )
                    return
                entry = candidates.get((child, parent))
                if entry is None:
                    entry = {
                        "child_id": child,
                        "parent_id": parent,
                        "sources": [],
                        "origins": [],
                    }
                    candidates[(child, parent)] = entry
                if source_ref not in entry["sources"]:
                    entry["sources"].append(source_ref)
                if origin not in entry["origins"]:
                    entry["origins"].append(origin)

            if "edges" in tables:
                columns = _columns(conn, "edges")
                relation_column = "relation" if "relation" in columns else (
                    "type" if "type" in columns else None
                )
                has_direction = "direction" in columns
                if relation_column is not None:
                    rows = conn.execute(
                        f"SELECT * FROM edges WHERE {relation_column} = 'hierarchy' ORDER BY src_id, dst_id"
                    ).fetchall()
                    for row in rows:
                        legacy_relation_rows += 1
                        row_keys = set(row.keys())
                        edge_id = str(row["id"]) if "id" in row_keys else (
                            f"{row['src_id']}->{row['dst_id']}"
                        )
                        source_ref = f"legacy:edges:{edge_id}"
                        direction = str(row["direction"]) if has_direction and row["direction"] is not None else ""
                        src = str(row["src_id"])
                        dst = str(row["dst_id"])
                        if direction == "up":
                            # legacy direction marker: child is on the src side
                            add_candidate(src, dst, source_ref, origin="legacy_edges")
                        elif direction == "down":
                            add_candidate(dst, src, source_ref, origin="legacy_edges")
                        else:
                            skipped.append(
                                {
                                    "source": source_ref,
                                    "origin": "legacy_edges",
                                    "reason": "invalid_or_missing_direction",
                                    "direction": direction or None,
                                    "src_id": src,
                                    "dst_id": dst,
                                }
                            )

            if "hierarchy_nodes" in tables and "hierarchy_members" in tables:
                member_columns = _columns(conn, "hierarchy_members")
                if {"node_id", "card_id"} <= member_columns:
                    rows = conn.execute(
                        "SELECT m.node_id AS parent_id, m.card_id AS child_id"
                        " FROM hierarchy_members m"
                        " JOIN hierarchy_nodes n ON n.id = m.node_id"
                        " ORDER BY m.node_id, m.card_id"
                    ).fetchall()
                    for row in rows:
                        source_ref = (
                            f"legacy:hierarchy_members:{row['parent_id']}/{row['child_id']}"
                        )
                        add_candidate(
                            row["child_id"],
                            row["parent_id"],
                            source_ref,
                            origin="legacy_hierarchy_tables",
                        )
            return (
                list(candidates.values()),
                skipped,
                set(legacy_tables),
                bool(legacy_relation_rows),
            )
        finally:
            conn.close()

    # ------------------------------------------------------------- evidence
    @staticmethod
    def _evidence(child_id: str, parent_id: str, sources: Sequence[str], batch_id: str) -> list[dict[str, Any]]:
        note = "legacy hierarchy source: " + "; ".join(sources)
        if len(note) > 1800:
            note = note[:1797] + "..."
        return [
            {
                "kind": "event",
                "event_id": f"migration:hierarchy:{batch_id}:{child_id}->{parent_id}",
            },
            {"kind": "observation", "note": note},
        ]

    # ------------------------------------------------------------- apply
    def run(
        self,
        *,
        source_db_path: str | Path | None = None,
        dry_run: bool = False,
    ) -> dict[str, Any]:
        """Apply (or plan) the migration; returns a report and writes a manifest."""

        run_id = f"hierarchy-mig-{uuid4().hex[:12]}"
        source_path = Path(source_db_path) if source_db_path is not None else Path(self._engine.db_path)
        if not source_path.is_file():
            raise HierarchyMigrationError(
                "E_HIERARCHY_SOURCE_MISSING",
                "legacy hierarchy source database does not exist",
                details={"source_db": str(source_path)},
            )
        raw_candidates, skipped, legacy_tables, legacy_relation_rows = self._scan_legacy(source_path)
        tables_present = set(legacy_tables)
        if not tables_present and not legacy_relation_rows:
            status = "no_legacy_tables"
            manifest = {
                "kind": "hierarchy-migration-manifest",
                "run_id": run_id,
                "status": status,
                "created_at": self._engine.now_rfc3339(),
                "source_db": str(source_path),
                "legacy_tables_present": sorted(tables_present),
                "legacy_relation_rows": legacy_relation_rows,
                "batches": [],
                "valid_candidates": 0,
                "skipped": skipped,
                "legacy_read_write_stopped": True,
                "notes": "no legacy hierarchy tables/relations found; nothing to migrate",
            }
            manifest_path = self._write_manifest(manifest)
            return self._report(status, manifest, manifest_path, [])

        # Validate candidates against target nodes (only resolvable pairs become edges).
        valid: list[dict[str, Any]] = []
        for candidate in sorted(
            raw_candidates, key=lambda item: (item["child_id"], item["parent_id"])
        ):
            child_id = candidate["child_id"]
            parent_id = candidate["parent_id"]
            if self._engine.nodes.get(child_id) is None or self._engine.nodes.get(parent_id) is None:
                skipped.append(
                    {
                        "source": ", ".join(candidate["sources"]),
                        "origins": list(candidate["origins"]),
                        "reason": "node_missing_in_target",
                        "child": child_id,
                        "parent": parent_id,
                    }
                )
                continue
            valid.append(candidate)
        if not valid:
            status = "no_valid_relations"
            manifest = {
                "kind": "hierarchy-migration-manifest",
                "run_id": run_id,
                "status": status,
                "created_at": self._engine.now_rfc3339(),
                "source_db": str(source_path),
                "legacy_tables_present": sorted(tables_present),
                "legacy_relation_rows": legacy_relation_rows,
                "candidate_count": len(raw_candidates),
                "valid_candidates": 0,
                "batches": [],
                "skipped": skipped,
                "legacy_read_write_stopped": True,
                "notes": "legacy source had no resolvable/valid parent-child pairs",
            }
            manifest_path = self._write_manifest(manifest)
            return self._report(status, manifest, manifest_path, skipped)

        batch_size = self._resolved_batch_size()
        chunks = [valid[i : i + batch_size] for i in range(0, len(valid), batch_size)]
        if dry_run:
            batches = [
                {
                    "batch_id": f"{run_id}:batch-{index + 1}",
                    "index": index + 1,
                    "candidate_count": len(chunk),
                    "pairs": [
                        {"child_id": item["child_id"], "parent_id": item["parent_id"]}
                        for item in chunk
                    ],
                    "created": [],
                    "restored": [],
                    "reused": [],
                }
                for index, chunk in enumerate(chunks)
            ]
            manifest = {
                "kind": "hierarchy-migration-manifest",
                "run_id": run_id,
                "status": "dry_run",
                "created_at": self._engine.now_rfc3339(),
                "source_db": str(source_path),
                "legacy_tables_present": sorted(tables_present),
                "legacy_relation_rows": legacy_relation_rows,
                "candidate_count": len(raw_candidates),
                "valid_candidates": len(valid),
                "batch_size": batch_size,
                "batches": batches,
                "skipped": skipped,
                "legacy_read_write_stopped": False,
                "notes": "dry run: no edges were written",
            }
            manifest_path = self._write_manifest(manifest)
            return self._report("dry_run", manifest, manifest_path, skipped)

        manifest = {
            "kind": "hierarchy-migration-manifest",
            "run_id": run_id,
            "status": "in_progress",
            "created_at": self._engine.now_rfc3339(),
            "source_db": str(source_path),
            "legacy_tables_present": sorted(tables_present),
            "legacy_relation_rows": legacy_relation_rows,
            "candidate_count": len(raw_candidates),
            "valid_candidates": len(valid),
            "batch_size": batch_size,
            "batches": [],
            "skipped": skipped,
            "legacy_read_write_stopped": False,
            "errors": [],
        }
        created_count = 0
        restored_count = 0
        reused_count = 0
        failed = False
        for index, chunk in enumerate(chunks):
            batch_id = f"{run_id}:batch-{index + 1}"
            batch_record: dict[str, Any] = {
                "batch_id": batch_id,
                "index": index + 1,
                "candidate_count": len(chunk),
                "created": [],
                "restored": [],
                "reused": [],
            }
            manifest["batches"].append(batch_record)
            for item in chunk:
                child_id = item["child_id"]
                parent_id = item["parent_id"]
                existing = self._engine.edges.list(
                    edge_type="structural", src_id=child_id, dst_id=parent_id
                )
                if existing:
                    edge = existing[0]
                    if edge.status == "active":
                        batch_record["reused"].append(
                            {"edge_id": edge.id, "child_id": child_id, "parent_id": parent_id}
                        )
                        reused_count += 1
                        continue
                    if edge.created_by != MIGRATION_CREATED_BY:
                        manifest["skipped"].append(
                            {
                                "child": child_id,
                                "parent": parent_id,
                                "source": ", ".join(item["sources"]),
                                "reason": "existing_archived_structural_not_owned",
                                "edge_id": edge.id,
                            }
                        )
                        continue
                evidence = self._evidence(child_id, parent_id, item["sources"], batch_id)
                ctx = self._engine.issue_context(
                    operation_id=self._engine.id_factory.new("hierarchy-mig"),
                    actor=Actor(MIGRATION_ACTOR_KIND, MIGRATION_CREATED_BY),
                )
                try:
                    if existing:
                        edge = self._engine.edges.restore_edge(
                            existing[0].id,
                            evidence=evidence,
                            ctx=ctx,
                            audit=ArchiveAudit(
                                batch_id=batch_id,
                                operation_id=ctx.operation_id,
                                reason_code="hierarchy_migration_restore",
                            ),
                        )
                        batch_record["restored"].append(
                            {
                                "edge_id": edge.id,
                                "child_id": child_id,
                                "parent_id": parent_id,
                                "sources": list(item["sources"]),
                                "evidence": evidence,
                            }
                        )
                        restored_count += 1
                    else:
                        edge = self._engine.edges.create_structural(
                            child_id,
                            parent_id,
                            evidence,
                            Actor(MIGRATION_ACTOR_KIND, MIGRATION_CREATED_BY),
                            ctx,
                        )
                        batch_record["created"].append(
                            {
                                "edge_id": edge.id,
                                "child_id": child_id,
                                "parent_id": parent_id,
                                "sources": list(item["sources"]),
                                "evidence": evidence,
                            }
                        )
                        created_count += 1
                except Exception as exc:  # noqa: BLE001 - partial failure is returned + manifest-backed
                    failed = True
                    manifest["errors"].append(
                        {
                            "batch_id": batch_id,
                            "child_id": child_id,
                            "parent_id": parent_id,
                            "code": getattr(exc, "code", None) or type(exc).__name__,
                            "message": str(exc)[:400],
                        }
                    )
                    break
            if failed:
                break
        manifest["status"] = "failed_partial" if failed else "completed"
        manifest["finished_at"] = self._engine.now_rfc3339()
        manifest["created_count"] = created_count
        manifest["restored_count"] = restored_count
        manifest["reused_count"] = reused_count
        manifest["legacy_read_write_stopped"] = not failed
        manifest["notes"] = (
            "legacy tables retained (never dropped); product paths only read structural edges"
        )
        manifest_path = self._write_manifest(manifest)
        return self._report(manifest["status"], manifest, manifest_path, manifest["skipped"])

    # ------------------------------------------------------------- rollback
    def rollback(self, manifest: str | Path | Mapping[str, Any]) -> dict[str, Any]:
        """Archive the structural edges created/restored by one migration manifest."""

        document = self._load_manifest(manifest)
        archived: list[str] = []
        skipped: list[dict[str, Any]] = []
        for batch in document.get("batches") or []:
            batch_id = str(batch.get("batch_id") or "")
            entries = list(batch.get("created") or []) + list(batch.get("restored") or [])
            for entry in entries:
                edge_id = entry.get("edge_id") if isinstance(entry, Mapping) else None
                if not isinstance(edge_id, str) or not edge_id:
                    continue
                edge = self._engine.edges.get(edge_id)
                if edge is None:
                    skipped.append({"edge_id": edge_id, "reason": "edge_missing"})
                    continue
                if edge.type != "structural" or edge.created_by != MIGRATION_CREATED_BY:
                    skipped.append({"edge_id": edge_id, "reason": "not_owned_by_migration"})
                    continue
                if edge.status == "archived":
                    skipped.append({"edge_id": edge_id, "reason": "already_archived"})
                    continue
                ctx = self._engine.issue_context(
                    operation_id=self._engine.id_factory.new("hierarchy-mig-rollback"),
                    actor=Actor(MIGRATION_ACTOR_KIND, MIGRATION_CREATED_BY),
                )
                evidence = [
                    {"kind": "event", "event_id": f"migration:hierarchy_rollback:{batch_id}"}
                ]
                self._engine.edges.archive_edge(
                    edge_id,
                    evidence=evidence,
                    ctx=ctx,
                    audit=ArchiveAudit(
                        batch_id=batch_id,
                        operation_id=ctx.operation_id,
                        reason_code="hierarchy_migration_rollback",
                    ),
                )
                archived.append(edge_id)
        return {
            "ok": True,
            "status": "rolled_back" if archived else "noop",
            "run_id": document.get("run_id"),
            "archived_edge_ids": archived,
            "archived_count": len(archived),
            "skipped": skipped,
            "rows_preserved": True,
        }

    # ------------------------------------------------------------- helpers
    def _write_manifest(self, manifest: dict[str, Any]) -> str:
        return self._engine.write_report("hierarchy-migration-manifest", manifest)

    def _load_manifest(self, manifest: str | Path | Mapping[str, Any]) -> dict[str, Any]:
        if isinstance(manifest, Mapping):
            document = dict(manifest)
            if document.get("kind") != "hierarchy-migration-manifest":
                raise HierarchyMigrationError(
                    "E_HIERARCHY_MANIFEST_INVALID",
                    "object is not a hierarchy migration manifest",
                )
            return document
        if not isinstance(manifest, (str, Path)):
            raise HierarchyMigrationError(
                "E_HIERARCHY_MANIFEST_INVALID", "manifest must be a path or an object"
            )
        path = Path(manifest)
        if not path.is_absolute():
            path = Path(self._engine.bank_dir) / path
        try:
            document = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise HierarchyMigrationError(
                "E_HIERARCHY_MANIFEST_INVALID",
                "migration manifest cannot be read",
                details={"path": str(path)},
            ) from exc
        if not isinstance(document, dict) or document.get("kind") != "hierarchy-migration-manifest":
            raise HierarchyMigrationError(
                "E_HIERARCHY_MANIFEST_INVALID", "file is not a hierarchy migration manifest"
            )
        return document

    @staticmethod
    def _report(
        status: str,
        manifest: Mapping[str, Any],
        manifest_path: str,
        skipped: Sequence[Mapping[str, Any]],
    ) -> dict[str, Any]:
        batches = list(manifest.get("batches") or [])
        created = sum(len(batch.get("created") or []) for batch in batches)
        restored = sum(len(batch.get("restored") or []) for batch in batches)
        reused = sum(len(batch.get("reused") or []) for batch in batches)
        ok = status in ("completed", "no_legacy_tables", "no_valid_relations", "dry_run")
        return {
            "ok": ok,
            "status": status,
            "run_id": manifest.get("run_id"),
            "source_db": manifest.get("source_db"),
            "legacy_tables_present": list(manifest.get("legacy_tables_present") or []),
            "candidate_count": int(manifest.get("candidate_count") or 0),
            "valid_candidates": int(manifest.get("valid_candidates") or 0),
            "created_count": created,
            "restored_count": restored,
            "reused_count": reused,
            "batch_count": len(batches),
            "batches": batches,
            "skipped": list(skipped),
            "errors": list(manifest.get("errors") or []),
            "manifest_path": manifest_path,
            "legacy_read_write_stopped": bool(manifest.get("legacy_read_write_stopped")),
            "notes": manifest.get("notes"),
        }


def migrate_legacy_hierarchy(
    engine: Any,
    *,
    source_db_path: str | Path | None = None,
    parameters: Any | None = None,
    batch_size: int | None = None,
    dry_run: bool = False,
) -> dict[str, Any]:
    return LegacyHierarchyMigration(
        engine, parameters=parameters, batch_size=batch_size
    ).run(source_db_path=source_db_path, dry_run=dry_run)


def rollback_hierarchy_migration(
    engine: Any, manifest: str | Path | Mapping[str, Any]
) -> dict[str, Any]:
    return LegacyHierarchyMigration(engine).rollback(manifest)
