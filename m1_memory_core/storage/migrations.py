"""Numbered schema migration catalog (frozen SQL resources) and SQL statement splitter."""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from importlib import resources

from .pure import sha256_hex

LATEST_SCHEMA_VERSION = 5
MIGRATION_RESOURCE_DIR = "migrations"
_CATALOG = (
    (1, "0001_initial_v5", "0001_initial_v5.sql"),
    (2, "0002_edge_event_archive_segments", "0002_edge_event_archive_segments.sql"),
    (3, "0003_edge_lifecycle_and_relations", "0003_edge_lifecycle_and_relations.sql"),
    (4, "0004_feedback_ledger", "0004_feedback_ledger.sql"),
    (5, "0005_governance_stores", "0005_governance_stores.sql"),
)


@dataclass(frozen=True)
class Migration:
    version: int
    name: str
    filename: str
    sql: str
    checksum: str
    requires_fk_off: bool = False


def load_migrations() -> tuple[Migration, ...]:
    """Load bundled migration SQL bytes (verbatim contract copies) and their sha256 checksums."""

    result: list[Migration] = []
    base = resources.files("m1_memory_core.storage").joinpath(MIGRATION_RESOURCE_DIR)
    for version, name, filename in _CATALOG:
        data = base.joinpath(filename).read_bytes()
        result.append(
            Migration(
                version=version,
                name=name,
                filename=filename,
                sql=data.decode("utf-8"),
                checksum=sha256_hex(data),
                requires_fk_off=(version == 3),
            )
        )
    return tuple(result)


def split_sql_statements(script: str) -> list[str]:
    """Split a SQL script into complete statements, keeping trigger bodies intact."""

    statements: list[str] = []
    buffer: list[str] = []
    for line in script.splitlines(keepends=True):
        buffer.append(line)
        candidate = "".join(buffer)
        if sqlite3.complete_statement(candidate):
            statements.append(candidate.strip())
            buffer = []
    tail = "".join(buffer).strip()
    if tail:
        meaningful = [line for line in tail.splitlines() if line.strip() and not line.strip().startswith("--")]
        if meaningful:
            statements.append(tail)
    return statements
