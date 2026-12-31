"""M3 orchestration wrapper over M1 schema migration, reconciliation and rollback."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from m1_memory_core.storage import (
    LATEST_SCHEMA_VERSION,
    Clock,
    MigrationReport,
    RollbackReport,
    SchemaMigrator,
)


class DatabaseMigrationService:
    """Thin governance entry: no duplicate schema rules; delegates to M1 public storage API."""

    def __init__(self, *, busy_timeout_ms: int, clock: Clock | None = None) -> None:
        if isinstance(busy_timeout_ms, bool) or not isinstance(busy_timeout_ms, int) or busy_timeout_ms < 1:
            raise ValueError("busy_timeout_ms must be a positive integer")
        self._busy_timeout_ms = busy_timeout_ms
        self._clock = clock

    def _migrator(self, bank_db_path: str | Path, bank_dir: str | Path) -> SchemaMigrator:
        return SchemaMigrator(
            bank_db_path,
            bank_dir,
            busy_timeout_ms=self._busy_timeout_ms,
            clock=self._clock,
        )

    def migrate_bank(
        self,
        bank_db_path: str | Path,
        bank_dir: str | Path,
        *,
        target_version: int = LATEST_SCHEMA_VERSION,
    ) -> MigrationReport:
        return self._migrator(bank_db_path, bank_dir).migrate(bank_db_path, target_version)

    def rollback_bank(
        self,
        bank_db_path: str | Path,
        bank_dir: str | Path,
        backup_manifest_path: str | Path,
    ) -> RollbackReport:
        return self._migrator(bank_db_path, bank_dir).rollback(backup_manifest_path)

    def reconcile_bank(self, bank_db_path: str | Path, bank_dir: str | Path) -> dict[str, Any]:
        return self._migrator(bank_db_path, bank_dir).reconcile(bank_db_path)
