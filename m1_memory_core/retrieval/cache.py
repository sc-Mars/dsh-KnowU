"""Disposable derived cache (FTS, vectors, reference-index entries, query observations).

The cache lives in its own SQLite file beside the bank database. It is never a
second source of truth and can be dropped and rebuilt from ``nodes``.
"""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import tempfile
from pathlib import Path
from typing import Any, Callable, Mapping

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


# ---------------------------------------------------------------------------
# v5.1.2 D3 privacy: query artifacts persist fingerprints, lengths and counts
# only.  Raw query text is held solely in RetrievalService's bounded in-process
# query_id context (TTL = action window, LRU capacity) for same-process T10
# term writeback and P-link side effects.
# ---------------------------------------------------------------------------

ACTION_PAYLOAD_SCHEMA = 2
OBSERVATION_SCHEMA_VERSION = 2
PRIVACY_META_TABLE = "retrieval_privacy_meta"
QUERY_PAYLOAD_SCHEMA_KEY = "query_payload_schema"

QUERY_HASH_DOMAIN = b"knowu.retrieval.query.v1\x00"
TERM_HASH_DOMAIN = b"knowu.retrieval.term.v1\x00"
ELEMENT_HASH_DOMAIN = b"knowu.retrieval.observation.element.v1\x00"
REWRITE_HASH_DOMAIN = b"knowu.retrieval.observation.rewrite.v1\x00"
OBSERVATION_TERM_HASH_DOMAIN = b"knowu.retrieval.observation.term.v1\x00"

_SENSITIVE_ACTION_KEYS = ("query_text", "query_terms")
_ACTION_METADATA_KEYS = (
    "payload_schema",
    "query_fingerprint",
    "query_terms_count",
    "query_terms_fingerprints",
)
_SENSITIVE_OBSERVATION_KEYS = (
    "query_text",
    "query_terms",
    "query",
    "elements",
    "rewrites",
    "terms",
)


class _MigrationIncomplete(RuntimeError):
    """Internal marker for an incomplete scrub (never carries raw text)."""


def _fingerprint(text: str, domain: bytes) -> dict[str, Any]:
    raw = text.encode("utf-8")
    return {
        "alg": "sha256",
        "hash": hashlib.sha256(domain + raw).hexdigest(),
        "length": len(text),
        "utf8_bytes": len(raw),
    }


def query_fingerprint(query: str) -> dict[str, Any]:
    """Fingerprint a full retrieval query (domain-separated SHA-256)."""

    return _fingerprint(query, QUERY_HASH_DOMAIN)


def term_fingerprint(term: str) -> dict[str, Any]:
    """Fingerprint one whitespace-extracted query term for action payloads."""

    return _fingerprint(term, TERM_HASH_DOMAIN)


def element_fingerprint(value: str) -> dict[str, Any]:
    """Fingerprint one query-opt task element value."""

    return _fingerprint(value, ELEMENT_HASH_DOMAIN)


def rewrite_fingerprint(value: str) -> dict[str, Any]:
    """Fingerprint one query-opt rewrite string."""

    return _fingerprint(value, REWRITE_HASH_DOMAIN)


def observation_term_fingerprint(value: str) -> dict[str, Any]:
    """Fingerprint one query-opt term string."""

    return _fingerprint(value, OBSERVATION_TERM_HASH_DOMAIN)


def is_legacy_action_payload(payload: Mapping[str, Any] | None) -> bool:
    """Return True when an action payload still needs v2 sanitization."""

    if not isinstance(payload, Mapping):
        return True
    if payload.get("payload_schema") != ACTION_PAYLOAD_SCHEMA:
        return True
    return any(key in payload for key in _SENSITIVE_ACTION_KEYS)


def sanitize_action_payload(payload: Mapping[str, Any] | None) -> dict[str, Any]:
    """Project an action payload into the sanitized v2 shape (idempotent).

    Non-sensitive fields (``matches``, ``exposure_ids``, ``p_link_requested``,
    mode/degradation/top-k metadata and any future additive field) are preserved.
    Raw ``query_text`` / ``query_terms`` values are converted to fingerprints and
    never copied into the result.
    """

    source: dict[str, Any] = dict(payload or {}) if isinstance(payload, Mapping) else {}
    legacy_query = source.get("query_text")
    legacy_terms = source.get("query_terms")
    had_query = isinstance(legacy_query, str)
    had_terms = isinstance(legacy_terms, (list, tuple))

    result: dict[str, Any] = {"payload_schema": ACTION_PAYLOAD_SCHEMA}
    if had_query:
        result["query_fingerprint"] = query_fingerprint(str(legacy_query))
    elif isinstance(source.get("query_fingerprint"), Mapping):
        result["query_fingerprint"] = dict(source["query_fingerprint"])

    if had_terms:
        terms = [item for item in legacy_terms if isinstance(item, str)]
        result["query_terms_count"] = len(terms)
        result["query_terms_fingerprints"] = [term_fingerprint(item) for item in terms]
    else:
        fingerprints = source.get("query_terms_fingerprints")
        normalized_fingerprints = (
            [dict(item) for item in fingerprints if isinstance(item, Mapping)]
            if isinstance(fingerprints, (list, tuple))
            else []
        )
        result["query_terms_fingerprints"] = normalized_fingerprints
        count_value = source.get("query_terms_count")
        if isinstance(count_value, int) and not isinstance(count_value, bool) and count_value >= 0:
            result["query_terms_count"] = count_value
        else:
            result["query_terms_count"] = len(normalized_fingerprints)

    for key, value in source.items():
        if key in _SENSITIVE_ACTION_KEYS or key in _ACTION_METADATA_KEYS:
            continue
        result[key] = value
    return result


def _element_entry(value: Any) -> dict[str, Any]:
    if isinstance(value, Mapping):
        present = bool(value.get("present"))
        if present:
            return {
                "present": True,
                "hash": value.get("hash"),
                "length": int(value.get("length") or 0),
            }
        return {
            "present": False,
            "hash": None,
            "length": 0,
        }
    if isinstance(value, str) and value:
        fingerprint = element_fingerprint(value)
        return {
            "present": True,
            "hash": fingerprint["hash"],
            "length": fingerprint["length"],
        }
    return {
        "present": False,
        "hash": None,
        "length": 0,
    }


def _hash_series(
    values: Any,
    fingerprint: Callable[[str], dict[str, Any]],
) -> dict[str, Any]:
    if isinstance(values, Mapping):
        hashes = [str(item) for item in (values.get("hashes") or []) if isinstance(item, str)]
        lengths_raw = values.get("lengths")
        lengths = (
            [int(item) for item in lengths_raw]
            if isinstance(lengths_raw, (list, tuple)) and len(lengths_raw) == len(hashes)
            else [0] * len(hashes)
        )
        return {
            "count": len(hashes),
            "hashes": hashes,
            "lengths": lengths,
        }
    entries = values if isinstance(values, (list, tuple)) else []
    fingerprints = [fingerprint(item) for item in entries if isinstance(item, str)]
    return {
        "count": len(fingerprints),
        "hashes": [item["hash"] for item in fingerprints],
        "lengths": [item["length"] for item in fingerprints],
    }


def _observation_query(record: Mapping[str, Any], query: str | None) -> dict[str, Any] | None:
    if isinstance(query, str) and query.strip():
        return query_fingerprint(query)
    existing = record.get("query")
    if isinstance(existing, str):
        return query_fingerprint(existing)
    if isinstance(existing, Mapping) and isinstance(existing.get("hash"), str):
        return {
            "alg": "sha256",
            "hash": existing["hash"],
            "length": int(existing.get("length") or 0),
            "utf8_bytes": int(existing.get("utf8_bytes") or 0),
        }
    # Legacy analyze_query output always starts its terms list with the full query.
    terms = record.get("terms")
    if isinstance(terms, (list, tuple)) and terms and isinstance(terms[0], str):
        return query_fingerprint(terms[0])
    return None


def sanitize_query_observation(
    record: Mapping[str, Any] | None,
    *,
    query: str | None = None,
) -> dict[str, Any]:
    """Project one query-opt observation into the sanitized v2 shape (idempotent).

    The returned record keeps query_id / mode / observed_at (and any future
    additive non-sensitive field) while elements, rewrites and terms become
    hash/length/count metadata only.
    """

    source: dict[str, Any] = dict(record or {}) if isinstance(record, Mapping) else {}
    elements = source.get("elements")
    sanitized_elements: dict[str, Any] = {}
    if isinstance(elements, Mapping):
        for label, value in elements.items():
            sanitized_elements[str(label)] = _element_entry(value)

    result: dict[str, Any] = {
        "schema_version": OBSERVATION_SCHEMA_VERSION,
        "query_id": source.get("query_id"),
        "mode": source.get("mode"),
        "observed_at": source.get("observed_at"),
        "query": _observation_query(source, query),
        "elements": sanitized_elements,
        "rewrites": _hash_series(source.get("rewrites"), rewrite_fingerprint),
        "terms": _hash_series(source.get("terms"), observation_term_fingerprint),
    }
    for key, value in source.items():
        if key in _SENSITIVE_OBSERVATION_KEYS or key == "schema_version":
            continue
        result[key] = value
    return result


def _checkpoint_truncate(connection: sqlite3.Connection) -> bool:
    row = connection.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
    if row is None:
        return True
    try:
        busy = int(row[0])
    except (TypeError, ValueError):
        return True
    return busy == 0


def _marker_present(connection: sqlite3.Connection) -> bool:
    table = connection.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?",
        (PRIVACY_META_TABLE,),
    ).fetchone()
    if table is None:
        return False
    try:
        row = connection.execute(
            f"SELECT value FROM {PRIVACY_META_TABLE} WHERE key = ?",
            (QUERY_PAYLOAD_SCHEMA_KEY,),
        ).fetchone()
    except sqlite3.Error:
        return False
    return row is not None and str(row["value"]) == str(ACTION_PAYLOAD_SCHEMA)


def _set_marker(connection: sqlite3.Connection) -> None:
    connection.execute("BEGIN IMMEDIATE")
    try:
        connection.execute(
            f"CREATE TABLE IF NOT EXISTS {PRIVACY_META_TABLE} ("
            "key TEXT PRIMARY KEY, value TEXT NOT NULL)"
        )
        connection.execute(
            f"INSERT OR REPLACE INTO {PRIVACY_META_TABLE}(key, value) VALUES (?, ?)",
            (QUERY_PAYLOAD_SCHEMA_KEY, str(ACTION_PAYLOAD_SCHEMA)),
        )
        connection.execute("COMMIT")
    except Exception:
        connection.execute("ROLLBACK")
        raise


def _migrate_cache(
    cache_path: Path,
    *,
    now_ts: float | None,
    on_legacy_action: Callable[[dict[str, Any]], None] | None,
    busy_timeout_ms: int,
) -> dict[str, Any]:
    result: dict[str, Any] = {
        "present": False,
        "migrated_actions": 0,
        "unreadable_actions": 0,
        "vacuumed": False,
        "already_clean": False,
        "error": None,
    }
    if not cache_path.is_file():
        return result
    result["present"] = True
    connection: sqlite3.Connection | None = None
    try:
        connection = sqlite3.connect(
            str(cache_path),
            timeout=max(float(busy_timeout_ms), 0.0) / 1000.0,
            isolation_level=None,
        )
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA busy_timeout = %d" % int(busy_timeout_ms))
        has_actions = connection.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'query_actions'"
        ).fetchone()
        if has_actions is None:
            return result
        rows = connection.execute(
            "SELECT query_id, scene_id, session_id, expires_at, payload FROM query_actions"
        ).fetchall()
        updates: list[tuple[str, str]] = []
        for row in rows:
            raw_payload = row["payload"]
            try:
                payload = (
                    json.loads(raw_payload)
                    if isinstance(raw_payload, (str, bytes))
                    else None
                )
            except (TypeError, ValueError):
                payload = None
            if not isinstance(payload, dict):
                result["unreadable_actions"] += 1
                updates.append(
                    (
                        json.dumps(
                            {
                                "payload_schema": ACTION_PAYLOAD_SCHEMA,
                                "payload_unreadable": True,
                            },
                            ensure_ascii=False,
                            sort_keys=True,
                        ),
                        str(row["query_id"]),
                    )
                )
                continue
            if not is_legacy_action_payload(payload):
                continue
            if (
                on_legacy_action is not None
                and now_ts is not None
                and float(row["expires_at"]) > now_ts
            ):
                query_text = payload.get("query_text")
                terms_raw = payload.get("query_terms")
                terms = (
                    tuple(item for item in terms_raw if isinstance(item, str))
                    if isinstance(terms_raw, (list, tuple))
                    else ()
                )
                if isinstance(query_text, str) and query_text.strip():
                    try:
                        on_legacy_action(
                            {
                                "query_id": str(row["query_id"]),
                                "scene_id": row["scene_id"],
                                "session_id": row["session_id"],
                                "expires_at": float(row["expires_at"]),
                                "query": query_text,
                                "terms": terms,
                            }
                        )
                    except Exception:  # noqa: BLE001 - context adoption is best effort
                        pass
            updates.append(
                (
                    json.dumps(
                        sanitize_action_payload(payload),
                        ensure_ascii=False,
                        sort_keys=True,
                    ),
                    str(row["query_id"]),
                )
            )

        marker_present = _marker_present(connection)
        needs_scrub = bool(updates)
        if updates:
            connection.execute("PRAGMA secure_delete = ON")
            connection.execute("BEGIN IMMEDIATE")
            try:
                connection.executemany(
                    "UPDATE query_actions SET payload = ? WHERE query_id = ?",
                    updates,
                )
                connection.execute("COMMIT")
            except Exception:
                connection.execute("ROLLBACK")
                raise
            result["migrated_actions"] = len(updates)

        if needs_scrub or not marker_present:
            if not _checkpoint_truncate(connection):
                raise _MigrationIncomplete("wal_checkpoint_busy")
            connection.execute("VACUUM")
            if not _checkpoint_truncate(connection):
                raise _MigrationIncomplete("wal_checkpoint_busy")
            _set_marker(connection)
            result["vacuumed"] = True
        result["already_clean"] = not needs_scrub and marker_present
    except _MigrationIncomplete as exc:
        result["error"] = str(exc)
    except sqlite3.Error as exc:
        result["error"] = type(exc).__name__
    finally:
        if connection is not None:
            connection.close()
    return result


def _migrate_observation_log(log_path: Path) -> dict[str, Any]:
    result: dict[str, Any] = {
        "present": False,
        "migrated_lines": 0,
        "dropped_lines": 0,
        "rewritten": False,
        "already_clean": False,
        "error": None,
    }
    if not log_path.is_file():
        return result
    result["present"] = True
    temp_name: str | None = None
    try:
        raw_bytes = log_path.read_bytes()
        text = raw_bytes.decode("utf-8-sig", errors="replace")
        changed = False
        migrated = 0
        dropped = 0
        output_lines: list[str] = []
        for line in text.splitlines():
            if not line.strip():
                continue
            try:
                record = json.loads(line)
            except (TypeError, ValueError):
                dropped += 1
                changed = True
                continue
            if not isinstance(record, dict):
                dropped += 1
                changed = True
                continue
            sanitized = sanitize_query_observation(record)
            if sanitized != record:
                migrated += 1
                changed = True
            output_lines.append(
                json.dumps(sanitized, ensure_ascii=False, sort_keys=True)
            )
        result["migrated_lines"] = migrated
        result["dropped_lines"] = dropped
        if changed:
            content = ("\n".join(output_lines) + ("\n" if output_lines else "")).encode(
                "utf-8"
            )
            descriptor, temp_name = tempfile.mkstemp(
                prefix=log_path.name + ".", suffix=".tmp", dir=str(log_path.parent)
            )
            with os.fdopen(descriptor, "wb") as handle:
                handle.write(content)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temp_name, log_path)
            temp_name = None
            result["rewritten"] = True
            result["already_clean"] = False
        else:
            result["already_clean"] = True
    except OSError as exc:
        result["error"] = type(exc).__name__
    finally:
        if temp_name is not None:
            try:
                os.unlink(temp_name)
            except OSError:
                pass
    return result


def migrate_query_privacy_artifacts(
    *,
    cache_path: str | Path,
    log_path: str | Path | None = None,
    now_ts: float | None = None,
    on_legacy_action: Callable[[dict[str, Any]], None] | None = None,
    busy_timeout_ms: int = 5000,
) -> dict[str, Any]:
    """Idempotently rewrite legacy query artifacts into sanitized v2 form.

    Only ``retrieval_cache.sqlite3`` (``query_actions.payload``) and the derived
    ``query-opt-observations.jsonl`` are touched.  SQLite is scrubbed with
    ``secure_delete`` + WAL truncation + ``VACUUM`` so the main file and WAL no
    longer contain legacy raw query bytes.  A completion marker is written only
    after a successful scrub; an interrupted scrub is retried on the next open.
    """

    cache_result = _migrate_cache(
        Path(cache_path),
        now_ts=now_ts,
        on_legacy_action=on_legacy_action,
        busy_timeout_ms=busy_timeout_ms,
    )
    observations_result: dict[str, Any] = {
        "present": False,
        "migrated_lines": 0,
        "dropped_lines": 0,
        "rewritten": False,
        "already_clean": False,
        "error": None,
    }
    if log_path is not None:
        observations_result = _migrate_observation_log(Path(log_path))
    return {
        "cache": cache_result,
        "observations": observations_result,
        "complete": cache_result["error"] is None
        and observations_result["error"] is None,
    }


def migrate_query_privacy_for_engine(
    engine: Any,
    *,
    now_ts: float | None = None,
    on_legacy_action: Callable[[dict[str, Any]], None] | None = None,
) -> dict[str, Any]:
    """Engine-level helper used by RetrievalService at first open."""

    bank_dir = getattr(engine, "bank_dir", None)
    if bank_dir is None:
        return {
            "cache": {"present": False, "error": None},
            "observations": {"present": False, "error": None},
            "complete": True,
        }
    logs_dir = getattr(engine, "logs_dir", None)
    log_path = (
        Path(logs_dir) / "query-opt-observations.jsonl" if logs_dir is not None else None
    )
    limits = getattr(engine, "storage_limits", None)
    busy_timeout_ms = int(getattr(limits, "busy_timeout_ms", 5000) or 5000)
    return migrate_query_privacy_artifacts(
        cache_path=Path(bank_dir) / CACHE_FILE_NAME,
        log_path=log_path,
        now_ts=now_ts,
        on_legacy_action=on_legacy_action,
        busy_timeout_ms=busy_timeout_ms,
    )
