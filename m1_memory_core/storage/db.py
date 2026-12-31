"""SQLite connection helpers: WAL write connection and query-only read connections."""

from __future__ import annotations

import sqlite3
from pathlib import Path

from .settings import StorageLimits


def open_write_connection(db_path: str | Path, limits: StorageLimits) -> sqlite3.Connection:
    conn = sqlite3.connect(
        str(db_path),
        timeout=limits.busy_timeout_ms / 1000.0,
        isolation_level=None,
        check_same_thread=False,
    )
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute(f"PRAGMA busy_timeout = {limits.busy_timeout_ms}")
    conn.execute("PRAGMA journal_mode = WAL")
    conn.execute("PRAGMA synchronous = FULL")
    conn.execute(f"PRAGMA wal_autocheckpoint = {limits.wal_autocheckpoint_pages}")
    return conn


def open_read_connection(db_path: str | Path, limits: StorageLimits) -> sqlite3.Connection:
    path = Path(db_path)
    if not path.is_file():
        raise FileNotFoundError(str(path))
    uri = path.resolve().as_uri() + "?mode=ro"
    conn = sqlite3.connect(uri, uri=True, timeout=limits.busy_timeout_ms / 1000.0, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA busy_timeout = %d" % limits.busy_timeout_ms)
    conn.execute("PRAGMA query_only = ON")
    return conn
