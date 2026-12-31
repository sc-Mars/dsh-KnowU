"""Monotonic schema migrations with pre-migration online backup, report and rollback."""

from __future__ import annotations

import json
import os
import sqlite3
import time
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping, Sequence

from .clock import Clock, SystemClock, to_rfc3339_millis
from .errors import StorageError
from .migrations import LATEST_SCHEMA_VERSION, Migration, load_migrations, split_sql_statements
from .pure import canonical_json, sha256_hex

_KNOWN_TABLES_ORDER = {
    "schema_migrations": "version",
    "nodes": "id",
    "scenes": "scene_id",
    "edges": "id",
    "edge_events": "seq",
    "edge_snapshot": "edge_id",
    "edge_event_segments": "record_seq",
    "node_relation_ops": "op_id",
    "edge_revocations": "edge_id",
    "feedback_events": "seq",
    "edge_exposure_state": "edge_id",
    "candidate_nodes": "candidate_id",
    "candidate_events": "seq",
    "term_keys": "term_key",
    "anchor_bindings": "anchor_id",
    "consolidation_jobs": "job_id",
}
_REQUIRED_TABLES = tuple(_KNOWN_TABLES_ORDER)
_EXPECTED_TRIGGERS = {
    "trg_nodes_no_delete",
    "trg_nodes_immutable_identity",
    "trg_nodes_anchor_type_insert",
    "trg_nodes_anchor_type_update",
    "trg_scene_anchor_prefix",
    "trg_scene_anchor_prefix_update",
    "trg_edges_no_delete",
    "trg_edges_immutable_identity",
    "trg_edge_events_guard_related_delta",
    "trg_edge_events_guard_created",
    "trg_edge_events_guard_archive",
    "trg_edge_events_guard_restore",
    "trg_edge_events_no_update",
    "trg_edge_events_no_delete",
    "trg_snapshot_related_only_insert",
    "trg_snapshot_related_only_update",
    "trg_snapshot_watermark_insert",
    "trg_snapshot_watermark_update",
    "trg_edge_event_segments_no_update",
    "trg_edge_event_segments_no_delete",
    "trg_edge_event_segments_guard_archive_range",
    "trg_edge_event_segments_guard_archive_overlap",
    "trg_edge_event_segments_guard_restore",
    "trg_edge_revocations_no_update",
    "trg_edge_revocations_no_delete",
    "trg_edge_revocations_guard",
    "trg_node_relation_ops_no_update",
    "trg_node_relation_ops_no_delete",
    "trg_node_relation_ops_guard_review",
    "trg_node_relation_ops_guard_merge_split",
    "trg_node_relation_ops_guard_keep_batch",
    "trg_node_relation_ops_guard_promote",
    "trg_node_relation_ops_guard_history_backfill",
    "trg_feedback_events_no_update",
    "trg_feedback_events_no_delete",
    "trg_candidate_nodes_no_delete",
    "trg_candidate_events_no_update",
    "trg_candidate_events_no_delete",
}


@dataclass(frozen=True)
class MigrationReport:
    data: Mapping[str, Any]

    @property
    def status(self) -> str:
        return str(self.data.get("status"))

    def to_dict(self) -> dict[str, Any]:
        return dict(self.data)


@dataclass(frozen=True)
class RollbackReport:
    data: Mapping[str, Any]

    @property
    def status(self) -> str:
        return str(self.data.get("status"))

    def to_dict(self) -> dict[str, Any]:
        return dict(self.data)


def _stamp(moment: datetime) -> str:
    return moment.astimezone(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")


def _write_json_atomic(path: Path, payload: Mapping[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
    data = json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
    with open(temp, "w", encoding="utf-8", newline="\n") as handle:
        handle.write(data)
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(temp, path)


def _file_sha256(path: Path) -> str:
    return sha256_hex(path.read_bytes())


class SchemaMigrator:
    """Applies numbered migrations one transaction each, after a verified online backup."""

    def __init__(
        self,
        db_path: str | Path,
        bank_dir: str | Path,
        *,
        busy_timeout_ms: int,
        clock: Clock | None = None,
    ) -> None:
        self._db_path = Path(db_path)
        self._bank_dir = Path(bank_dir)
        if isinstance(busy_timeout_ms, bool) or not isinstance(busy_timeout_ms, int) or busy_timeout_ms < 1:
            raise ValueError("busy_timeout_ms must be a positive integer")
        self._busy_timeout_ms = busy_timeout_ms
        self._clock = clock or SystemClock()
        self._migrations: tuple[Migration, ...] = load_migrations()

    # ------------------------------------------------------------------ public
    def migrate(
        self,
        bank_db_path: str | Path | None = None,
        current_version: int = LATEST_SCHEMA_VERSION,
    ) -> MigrationReport:
        """Migrate to ``current_version`` (must be 1 or the latest supported version)."""

        db_path = Path(bank_db_path) if bank_db_path is not None else self._db_path
        bank_dir = self._bank_dir if bank_db_path is None else db_path.parent
        target = self._validate_target(current_version)
        started_at = to_rfc3339_millis(self._clock.now())
        started = time.perf_counter()
        self._ensure_dirs(bank_dir)
        conn = self._connect(db_path)
        try:
            user_version = self._read_user_version(conn)
            if user_version > LATEST_SCHEMA_VERSION:
                raise StorageError(
                    "E_SCHEMA_FUTURE",
                    "数据库 schema 版本高于当前程序支持的版本",
                    details={"user_version": user_version, "supported": LATEST_SCHEMA_VERSION},
                )
            if user_version > target:
                raise StorageError(
                    "E_SCHEMA_FUTURE",
                    "数据库 schema 版本高于本次目标版本",
                    details={"user_version": user_version, "supported": target},
                )
            if user_version == target:
                self._validate_existing(conn, target)
                finished_at = to_rfc3339_millis(self._clock.now())
                return MigrationReport(
                    {
                        "report_id": f"report:{uuid.uuid4().hex}",
                        "status": "success",
                        "started_at": started_at,
                        "finished_at": finished_at,
                        "duration_ms": int((time.perf_counter() - started) * 1000),
                        "source": {"schema_version": user_version},
                        "target": {"schema_version": target},
                        "backup": None,
                        "counts_before": {},
                        "counts_after": {},
                        "checksums_before": {},
                        "checksums_after": {},
                        "samples": [],
                        "mapping": {"applied_versions": []},
                        "unmapped": [],
                        "warnings": [],
                        "rollback": None,
                    }
                )
            if user_version == 0 and self._existing_user_tables(conn):
                raise StorageError(
                    "E_SCHEMA_INVALID",
                    "schema 版本为 0 但数据库已含用户表",
                    details={"tables": self._existing_user_tables(conn)},
                )
            if user_version > 0:
                self._validate_existing(conn, user_version)
            pending = [migration for migration in self._migrations if user_version < migration.version <= target]
            counts_before, checksums_before = self._counts_and_checksums(conn)
            samples_before = self._sample(conn)
            stamp = _stamp(self._clock.now())
            created_at = to_rfc3339_millis(self._clock.now())
            backup = self._backup(
                conn, bank_dir, user_version, target, stamp, counts_before, checksums_before, created_at
            )
            report_path = bank_dir / "reports" / f"migration-{stamp}.json"
            suffix = 1
            while report_path.exists():
                report_path = bank_dir / "reports" / f"migration-{stamp}-{suffix}.json"
                suffix += 1
            report_rel = report_path.relative_to(bank_dir).as_posix()
            applied: list[str] = []
            per_version: list[dict[str, Any]] = []
            migration_warnings = self._migration_warnings(conn, user_version, target)
            try:
                for migration in pending:
                    version_started = time.perf_counter()
                    if migration.requires_fk_off:
                        # PRAGMA foreign_keys cannot be changed inside a transaction.
                        # legacy_alter_table keeps ALTER TABLE ... RENAME from reparsing
                        # still-existing triggers/views that point at the rebuilt table
                        # while it is temporarily absent (standard SQLite rebuild recipe).
                        conn.execute("PRAGMA foreign_keys = OFF")
                        conn.execute("PRAGMA legacy_alter_table = ON")
                    conn.execute("BEGIN IMMEDIATE")
                    try:
                        for statement in split_sql_statements(migration.sql):
                            conn.execute(statement)
                        duration_ms = int((time.perf_counter() - version_started) * 1000)
                        conn.execute(
                            "INSERT INTO schema_migrations(version, name, checksum, applied_at, report_ref, duration_ms)"
                            " VALUES (?, ?, ?, ?, ?, ?)",
                            (
                                migration.version,
                                migration.name,
                                migration.checksum,
                                to_rfc3339_millis(self._clock.now()),
                                report_rel,
                                duration_ms,
                            ),
                        )
                        conn.execute(f"PRAGMA user_version = {int(migration.version)}")
                        conn.execute("COMMIT")
                    except Exception:
                        conn.execute("ROLLBACK")
                        raise
                    finally:
                        if migration.requires_fk_off:
                            conn.execute("PRAGMA legacy_alter_table = OFF")
                            conn.execute("PRAGMA foreign_keys = ON")
                    if migration.requires_fk_off:
                        violations = conn.execute("PRAGMA foreign_key_check").fetchall()
                        if violations:
                            raise StorageError(
                                "E_MIGRATION_FOREIGN_KEY_CHECK_FAILED",
                                "迁移后 foreign_key_check 存在违规",
                                details={
                                    "count": len(violations),
                                    "tables": sorted({str(row[0]) for row in violations}),
                                },
                            )
                    applied.append(migration.name)
                    per_version.append({"version": migration.version, "duration_ms": duration_ms})
                status = "success"
                counts_after, checksums_after = self._counts_and_checksums(conn)
                samples_after = self._sample(conn)
                rollback_info = {
                    "backup_path": backup["path"],
                    "procedure": "restore backup via SQLite Online Backup API in a maintenance window",
                }
            except Exception as exc:  # noqa: BLE001 - converted to a structured report
                restored = self._restore_backup(conn, bank_dir / backup["path"])
                status = "rolled_back" if restored else "failed"
                counts_after, checksums_after = self._counts_and_checksums(conn)
                samples_after = self._sample(conn)
                rollback_info = {
                    "backup_path": backup["path"],
                    "procedure": "restore backup via SQLite Online Backup API in a maintenance window",
                }
                finished_at = to_rfc3339_millis(self._clock.now())
                report = {
                    "report_id": f"migration:{uuid.uuid4().hex}",
                    "status": status,
                    "started_at": started_at,
                    "finished_at": finished_at,
                    "duration_ms": int((time.perf_counter() - started) * 1000),
                    "source": {"schema_version": user_version},
                    "target": {"schema_version": target},
                    "backup": self._public_backup(backup),
                    "counts_before": counts_before,
                    "counts_after": counts_after,
                    "checksums_before": checksums_before,
                    "checksums_after": checksums_after,
                    "samples": self._compare_samples(samples_before, samples_after),
                    "mapping": {"applied_versions": applied, "per_version": per_version},
                    "unmapped": [],
                    "warnings": migration_warnings + [
                        {
                            "code": "migration_failed",
                            "message": type(exc).__name__,
                            "restored_from_backup": restored,
                        }
                    ],
                    "rollback": rollback_info,
                }
                _write_json_atomic(report_path, report)
                return MigrationReport(report)
            finished_at = to_rfc3339_millis(self._clock.now())
            report = {
                "report_id": f"migration:{uuid.uuid4().hex}",
                "status": status,
                "started_at": started_at,
                "finished_at": finished_at,
                "duration_ms": int((time.perf_counter() - started) * 1000),
                "source": {"schema_version": user_version},
                "target": {"schema_version": target},
                "backup": self._public_backup(backup),
                "counts_before": counts_before,
                "counts_after": counts_after,
                "checksums_before": checksums_before,
                "checksums_after": checksums_after,
                "samples": self._compare_samples(samples_before, samples_after),
                "mapping": {"applied_versions": applied, "per_version": per_version},
                "unmapped": [],
                "warnings": migration_warnings,
                "rollback": rollback_info,
            }
            _write_json_atomic(report_path, report)
            return MigrationReport(report)
        finally:
            conn.close()

    def rollback(self, backup_manifest_path: str | Path) -> RollbackReport:
        manifest_path = Path(backup_manifest_path)
        if not manifest_path.is_absolute():
            candidate = self._bank_dir / manifest_path
            manifest_path = candidate if candidate.exists() else Path.cwd() / manifest_path
        if not manifest_path.is_file():
            raise StorageError(
                "E_ROLLBACK_MANIFEST_NOT_FOUND",
                "备份 manifest 不存在",
                details={"manifest": manifest_path.name},
            )
        started_at = to_rfc3339_millis(self._clock.now())
        started = time.perf_counter()
        try:
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise StorageError("E_ROLLBACK_MANIFEST_INVALID", "备份 manifest 无法解析") from exc
        required = ("backup_path", "sha256", "bytes", "from_version", "to_version", "created_at", "counts")
        missing = [field for field in required if field not in manifest]
        if missing:
            raise StorageError(
                "E_ROLLBACK_MANIFEST_INVALID",
                "备份 manifest 字段缺失",
                details={"missing": missing},
            )
        backup_path = Path(manifest["backup_path"])
        if not backup_path.is_absolute():
            backup_path = self._bank_dir / backup_path
        self._verify_backup_file(backup_path, manifest["sha256"], int(manifest["bytes"]))
        conn = self._connect(self._db_path)
        try:
            counts_before, checksums_before = self._counts_and_checksums(conn)
            version_before = self._read_user_version(conn)
            if not self._restore_backup(conn, backup_path):
                raise StorageError("E_ROLLBACK_FAILED", "备份恢复失败")
            conn.execute("PRAGMA journal_mode = WAL")
            counts_after, checksums_after = self._counts_and_checksums(conn)
            version_after = self._read_user_version(conn)
            status = "success" if version_after == int(manifest["from_version"]) else "failed"
            report = {
                "report_id": f"rollback:{uuid.uuid4().hex}",
                "status": status,
                "started_at": started_at,
                "finished_at": to_rfc3339_millis(self._clock.now()),
                "duration_ms": int((time.perf_counter() - started) * 1000),
                "manifest_path": manifest_path.name,
                "backup": {
                    "path": manifest["backup_path"],
                    "sha256": manifest["sha256"],
                    "bytes": int(manifest["bytes"]),
                },
                "schema_version_before": version_before,
                "schema_version_after": version_after,
                "counts_before": counts_before,
                "counts_after": counts_after,
                "checksums_before": checksums_before,
                "checksums_after": checksums_after,
                "warnings": [] if status == "success" else [{"code": "rollback_version_mismatch"}],
            }
            report_path = self._bank_dir / "reports" / f"rollback-{_stamp(self._clock.now())}.json"
            suffix = 1
            while report_path.exists():
                report_path = (
                    self._bank_dir / "reports" / f"rollback-{_stamp(self._clock.now())}-{suffix}.json"
                )
                suffix += 1
            _write_json_atomic(report_path, report)
            return RollbackReport(report)
        finally:
            conn.close()

    def reconcile(self, bank_db_path: str | Path | None = None) -> dict[str, Any]:
        """Read-only structural reconciliation against the bundled migration catalog."""

        db_path = Path(bank_db_path) if bank_db_path is not None else self._db_path
        conn = self._connect_readonly(db_path)
        violations: list[str] = []
        try:
            user_version = self._read_user_version(conn)
            tables = sorted(self._existing_user_tables(conn))
            triggers = sorted(
                row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='trigger'").fetchall()
            )
            if user_version != LATEST_SCHEMA_VERSION:
                violations.append(f"user_version={user_version}, expected {LATEST_SCHEMA_VERSION}")
            if set(tables) != set(_REQUIRED_TABLES):
                violations.append(f"tables={tables}")
            if set(triggers) != _EXPECTED_TRIGGERS:
                violations.append(
                    "triggers missing="
                    + ",".join(sorted(_EXPECTED_TRIGGERS - set(triggers)))
                    + " extra="
                    + ",".join(sorted(set(triggers) - _EXPECTED_TRIGGERS))
                )
            try:
                self._validate_existing(conn, LATEST_SCHEMA_VERSION)
            except StorageError as exc:
                violations.append(exc.code)
            integrity = conn.execute("PRAGMA integrity_check").fetchone()[0]
            if integrity != "ok":
                violations.append(f"integrity_check={integrity}")
            counts, checksums = self._counts_and_checksums(conn)
            rows = [
                {"version": row["version"], "name": row["name"], "checksum": row["checksum"]}
                for row in conn.execute(
                    "SELECT version, name, checksum FROM schema_migrations ORDER BY version"
                ).fetchall()
            ]
            return {
                "ok": not violations,
                "user_version": user_version,
                "tables": tables,
                "triggers": triggers,
                "schema_migrations": rows,
                "counts": counts,
                "checksums": checksums,
                "violations": violations,
            }
        finally:
            conn.close()

    # --------------------------------------------------------------- internals
    def _migration_warnings(
        self, conn: sqlite3.Connection, user_version: int, target: int
    ) -> list[dict[str, Any]]:
        """Read-only pre-flight checks that surface data reconciliations in the report."""

        warnings: list[dict[str, Any]] = []
        if user_version < 3 <= target:
            tables = set(self._existing_user_tables(conn))
            if {"edges", "edge_events"} <= tables:
                columns = {str(row[1]) for row in conn.execute("PRAGMA table_info(edges)").fetchall()}
                if "status" in columns:
                    rows = conn.execute(
                        "SELECT e.id FROM edges e WHERE e.type = 'related' AND e.status = 'active'"
                        " AND COALESCE((SELECT ev.kind FROM edge_events ev WHERE ev.edge_id = e.id"
                        " AND ev.kind IN ('edge_archive','edge_restore') ORDER BY ev.seq DESC LIMIT 1), '')"
                        " = 'edge_archive' ORDER BY e.id"
                    ).fetchall()
                    if rows:
                        warnings.append(
                            {
                                "code": "edge_snapshot_reconcile_required",
                                "message": "v2 edges.status=active 与归档事件矛盾；迁移已追加 edge_restore，"
                                "相关边快照需 verify_snapshots/rebuild_snapshots 对账重算",
                                "edge_ids": [str(row["id"]) for row in rows],
                            }
                        )
        return warnings

    def _validate_target(self, target: Any) -> int:
        if isinstance(target, bool) or not isinstance(target, int) or not (1 <= target <= LATEST_SCHEMA_VERSION):
            raise StorageError(
                "E_SCHEMA_TARGET_INVALID",
                "目标 schema 版本必须为已发布迁移版本",
                details={"target": target, "supported": list(range(1, LATEST_SCHEMA_VERSION + 1))},
            )
        return target

    def _ensure_dirs(self, bank_dir: Path) -> None:
        self._bank_dir.mkdir(parents=True, exist_ok=True)
        bank_dir.mkdir(parents=True, exist_ok=True)
        for name in ("backups", "reports", "logs", "sidecar"):
            (bank_dir / name).mkdir(parents=True, exist_ok=True)

    def _connect(self, db_path: Path) -> sqlite3.Connection:
        db_path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(db_path), timeout=self._busy_timeout_ms / 1000.0, isolation_level=None)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
        conn.execute(f"PRAGMA busy_timeout = {self._busy_timeout_ms}")
        conn.execute("PRAGMA journal_mode = WAL")
        conn.execute("PRAGMA synchronous = FULL")
        return conn

    def _connect_readonly(self, db_path: Path) -> sqlite3.Connection:
        if not db_path.is_file():
            raise StorageError("E_BANK_NOT_FOUND", "记忆库文件不存在", details={"file": db_path.name})
        uri = db_path.resolve().as_uri() + "?mode=ro"
        conn = sqlite3.connect(uri, uri=True, timeout=self._busy_timeout_ms / 1000.0, isolation_level=None)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA query_only = ON")
        conn.execute(f"PRAGMA busy_timeout = {self._busy_timeout_ms}")
        return conn

    def _read_user_version(self, conn: sqlite3.Connection) -> int:
        return int(conn.execute("PRAGMA user_version").fetchone()[0])

    def _existing_user_tables(self, conn: sqlite3.Connection) -> list[str]:
        rows = conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' ORDER BY name"
        ).fetchall()
        return [str(row[0]) for row in rows]

    def _validate_existing(self, conn: sqlite3.Connection, version: int) -> None:
        migrations = {migration.version: migration for migration in self._migrations}
        try:
            rows = conn.execute(
                "SELECT version, name, checksum FROM schema_migrations ORDER BY version"
            ).fetchall()
        except sqlite3.Error as exc:
            raise StorageError(
                "E_SCHEMA_CHECKSUM_MISMATCH",
                "schema_migrations 表不可读或缺失",
                details={"version": version},
            ) from exc
        found = {int(row["version"]): row for row in rows}
        for expected in range(1, version + 1):
            migration = migrations.get(expected)
            row = found.get(expected)
            if migration is None or row is None:
                raise StorageError(
                    "E_SCHEMA_CHECKSUM_MISMATCH",
                    "schema_migrations 缺少连续迁移记录",
                    details={"missing_version": expected},
                )
            if row["name"] != migration.name or row["checksum"] != migration.checksum:
                raise StorageError(
                    "E_SCHEMA_CHECKSUM_MISMATCH",
                    "已记录迁移与当前迁移脚本不一致",
                    details={"version": expected, "expected": migration.checksum, "actual": row["checksum"]},
                )
        extra = sorted(version_key for version_key in found if version_key > version)
        if extra:
            raise StorageError(
                "E_SCHEMA_FUTURE",
                "schema_migrations 含高于当前版本的记录",
                details={"versions": extra, "supported": version},
            )

    def _counts_and_checksums(self, conn: sqlite3.Connection) -> tuple[dict[str, int], dict[str, str]]:
        counts: dict[str, int] = {}
        checksums: dict[str, str] = {}
        existing = set(self._existing_user_tables(conn))
        for table, order_column in _KNOWN_TABLES_ORDER.items():
            if table not in existing:
                continue
            rows = conn.execute(f"SELECT * FROM {table} ORDER BY {order_column}").fetchall()
            counts[table] = len(rows)
            payload = [dict(row) for row in rows]
            checksums[f"{table}:sha256"] = sha256_hex(canonical_json(payload))
        return counts, checksums

    def _sample(self, conn: sqlite3.Connection) -> dict[tuple[str, str], str]:
        existing = set(self._existing_user_tables(conn))
        samples: dict[tuple[str, str], str] = {}
        projections = {
            "nodes": (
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
            ),
            # v5.1 drops edges.status; compare the retained-column projection so
            # the report reflects preserved data rather than the intentional
            # schema projection change.
            "edges": (
                "id",
                "type",
                "src_id",
                "dst_id",
                "evidence",
                "created_by",
                "created_at",
                "updated_at",
            ),
        }
        for table, columns in projections.items():
            if table not in existing:
                continue
            available = {str(row[1]) for row in conn.execute(f"PRAGMA table_info({table})").fetchall()}
            selected = [column for column in columns if column in available]
            if not selected:
                continue
            rows = conn.execute(
                f"SELECT {', '.join(selected)} FROM {table} ORDER BY id LIMIT 3"
            ).fetchall()
            for row in rows:
                samples[(table, str(row["id"]))] = sha256_hex(canonical_json(dict(row)))
        return samples

    def _compare_samples(
        self, before: Mapping[tuple[str, str], str], after: Mapping[tuple[str, str], str]
    ) -> list[dict[str, Any]]:
        result: list[dict[str, Any]] = []
        for (table, object_id), digest in sorted(before.items()):
            after_digest = after.get((table, object_id))
            result.append(
                {
                    "kind": table,
                    "id": object_id,
                    "before_hash": digest,
                    "after_hash": after_digest,
                    "match": after_digest == digest,
                }
            )
        return result

    def _backup(
        self,
        conn: sqlite3.Connection,
        bank_dir: Path,
        from_version: int,
        to_version: int,
        stamp: str,
        counts: Mapping[str, int],
        checksums: Mapping[str, str],
        created_at: str,
    ) -> dict[str, Any]:
        backups_dir = bank_dir / "backups"
        backups_dir.mkdir(parents=True, exist_ok=True)
        base = f"pre-migrate-v{from_version}-to-v{to_version}-{stamp}"
        backup_path = backups_dir / f"{base}.db"
        suffix = 1
        while backup_path.exists():
            backup_path = backups_dir / f"{base}-{suffix}.db"
            suffix += 1
        backup_conn = sqlite3.connect(str(backup_path))
        try:
            conn.backup(backup_conn)
            backup_conn.commit()
        finally:
            backup_conn.close()
        check_conn = sqlite3.connect(f"file:{backup_path.as_posix()}?mode=ro", uri=True)
        try:
            integrity = check_conn.execute("PRAGMA integrity_check").fetchone()[0]
        finally:
            check_conn.close()
        if integrity != "ok":
            raise StorageError(
                "E_BACKUP_VERIFICATION_FAILED",
                "迁移前备份 integrity_check 未通过",
                details={"integrity": integrity},
            )
        sha = _file_sha256(backup_path)
        size = backup_path.stat().st_size
        manifest_path = backups_dir / f"{backup_path.name}.manifest.json"
        manifest = {
            "backup_path": f"backups/{backup_path.name}",
            "sha256": sha,
            "bytes": size,
            "from_version": from_version,
            "to_version": to_version,
            "created_at": created_at,
            "counts": dict(counts),
            "content_checksums": dict(checksums),
            "integrity_check": integrity,
        }
        _write_json_atomic(manifest_path, manifest)
        return {
            "path": f"backups/{backup_path.name}",
            "manifest_path": f"backups/{manifest_path.name}",
            "sha256": sha,
            "bytes": size,
        }

    def _public_backup(self, backup: Mapping[str, Any]) -> dict[str, Any]:
        return {
            "path": backup["path"],
            "manifest_path": backup["manifest_path"],
            "sha256": backup["sha256"],
            "bytes": backup["bytes"],
        }

    def _verify_backup_file(self, path: Path, expected_sha: str, expected_bytes: int) -> None:
        if not path.is_file():
            raise StorageError("E_BACKUP_NOT_FOUND", "备份文件不存在", details={"file": path.name})
        actual_bytes = path.stat().st_size
        actual_sha = _file_sha256(path)
        if actual_bytes != expected_bytes or actual_sha != expected_sha:
            raise StorageError(
                "E_BACKUP_VERIFICATION_FAILED",
                "备份文件与 manifest 不一致",
                details={"expected_bytes": expected_bytes, "actual_bytes": actual_bytes},
            )
        conn = sqlite3.connect(f"file:{path.as_posix()}?mode=ro", uri=True)
        try:
            integrity = conn.execute("PRAGMA integrity_check").fetchone()[0]
        finally:
            conn.close()
        if integrity != "ok":
            raise StorageError(
                "E_BACKUP_VERIFICATION_FAILED",
                "备份文件 integrity_check 未通过",
                details={"integrity": integrity},
            )

    def _restore_backup(self, conn: sqlite3.Connection, backup_path: Path) -> bool:
        try:
            source = sqlite3.connect(f"file:{backup_path.as_posix()}?mode=ro", uri=True)
            try:
                source.backup(conn)
            finally:
                source.close()
            conn.execute("PRAGMA foreign_keys = ON")
            return True
        except sqlite3.Error:
            return False
