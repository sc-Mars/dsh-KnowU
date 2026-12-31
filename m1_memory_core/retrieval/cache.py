"""Disposable derived cache (FTS, vectors, reference-index entries, query observations).

The cache lives in its own SQLite file beside the bank database. It is never a
second source of truth and can be dropped and rebuilt from ``nodes``.
"""

from __future__ import annotations

import sqlite3
from pathlib import Path

CACHE_FILE_NAME = "retrieval_cache.sqlite3"

_SCHEMA = (
    """
    CREATE TABLE IF NOT EXISTS doc_state (
        node_id TEXT PRIMARY KEY,
        content_hash TEXT NOT NULL
    )
    """,
    """
    CREATE VIRTUAL TABLE IF NOT EXISTS doc_fts USING fts5(
        node_id UNINDEXED,
        scene_id UNINDEXED,
        title_idx,
        body_idx,
        ref_idx,
        tokenize='unicode61'
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS node_vectors (
        node_id TEXT PRIMARY KEY,
        model_id TEXT NOT NULL,
        revision TEXT NOT NULL,
        precision TEXT NOT NULL,
        dim INTEGER NOT NULL,
        source_hash TEXT NOT NULL,
        vector TEXT NOT NULL,
        updated_at TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS reference_index (
        node_id TEXT NOT NULL,
        id TEXT NOT NULL,
        scene_id TEXT,
        ref_sha256 TEXT NOT NULL,
        pointer TEXT NOT NULL,
        model_id TEXT,
        revision TEXT,
        precision TEXT,
        dim INTEGER,
        vector TEXT,
        updated_at TEXT NOT NULL,
        PRIMARY KEY (node_id, id)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS query_actions (
        query_id TEXT PRIMARY KEY,
        scene_id TEXT NOT NULL,
        session_id TEXT,
        created_at REAL NOT NULL,
        expires_at REAL NOT NULL,
        payload TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS query_pending (
        query_id TEXT NOT NULL,
        node_id TEXT NOT NULL,
        read_at REAL NOT NULL,
        PRIMARY KEY (query_id, node_id)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS exposure_receipts (
        rcpt TEXT PRIMARY KEY,
        query_id TEXT NOT NULL,
        scene_id TEXT NOT NULL,
        session_id TEXT,
        created_at REAL NOT NULL,
        expires_at REAL NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS feedback_receipts (
        idem_key TEXT PRIMARY KEY,
        scene_key TEXT NOT NULL,
        created_at REAL NOT NULL,
        expires_at REAL NOT NULL,
        receipt TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS feedback_requests (
        scene_key TEXT NOT NULL,
        request_at REAL NOT NULL
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_query_pending_query ON query_pending (query_id)",
    "CREATE INDEX IF NOT EXISTS idx_feedback_requests_key ON feedback_requests (scene_key, request_at)",
)


class DerivedCache:
    def __init__(self, path: str | Path, busy_timeout_ms: int) -> None:
        self._path = Path(path)
        self._busy_timeout_ms = busy_timeout_ms

    @property
    def path(self) -> Path:
        return self._path

    def connect(self) -> sqlite3.Connection:
        try:
            self._path.parent.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            raise sqlite3.OperationalError("derived cache directory is unavailable") from exc
        connection = sqlite3.connect(str(self._path))
        try:
            connection.row_factory = sqlite3.Row
            connection.execute("PRAGMA busy_timeout = %d" % int(self._busy_timeout_ms))
            for statement in _SCHEMA:
                connection.execute(statement)
            connection.commit()
            return connection
        except Exception:
            connection.close()
            raise
