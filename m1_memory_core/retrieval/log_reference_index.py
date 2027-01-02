"""Derived original-log index for DSH-accessible host text (5696/5697, T-1833).

The index is a disposable derived cache next to the retrieval cache.  It stores
ONLY stable pointers (host/session/turn/offset/sha256 + extra keys), hashed
keyword tokens, vectors and timestamps.  Original text is never written to the
index (nor to the main bank database) and can always be re-derived from the
host reader; hash mismatches are rejected fail-closed.

Schema v2 (v5.1.2 L-A)
----------------------
* ``log_index_meta`` carries ``schema_version=2`` and a random opaque
  ``index_instance_id`` (fresh on every create/rebuild) so callers can detect
  that the disposable cache was recreated and must reconcile from scratch.
* ``log_segments`` gains ``host/session_id/turn_id`` (derived from the pointer)
  for turn replacement and purge.  There is still NO text/content/body column.
* ``log_turns`` stores the sorted ``ref_ids`` set per ``(host, session, turn)``
  so an unchanged turn can be skipped and a changed turn can be replaced as a
  whole (old segments/terms removed, new ones inserted) in one transaction.
* A v1 file is detected on open, moved aside to ``<name>.v1.bak`` (never
  physically deleted) and rebuilt from scratch; no migration SQL touches the
  main memory bank.
"""

from __future__ import annotations

import json
import math
import re
import secrets
import sqlite3
import unicodedata
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable, Mapping, Sequence

from ..storage import canonical_json, sha256_hex
from .embeddings import cosine_similarity
from .errors import RetrievalError
from .text import build_original_index_ref, validate_pointer

LOG_INDEX_FILE_NAME = "original_log_index.sqlite3"
LOG_INDEX_SCHEMA_VERSION = 2

_ASCII_WORD_RE = re.compile(r"[A-Za-z0-9_]{2,}")
_CJK_RUN_RE = re.compile(r"[\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff]+")

_SCHEMA = (
    """
    CREATE TABLE IF NOT EXISTS log_index_meta (
        key TEXT PRIMARY KEY,
        value TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS log_segments (
        ref_id TEXT PRIMARY KEY CHECK (length(ref_id) > 0),
        pointer TEXT NOT NULL CHECK (json_valid(pointer) AND json_type(pointer) = 'object'),
        host TEXT NOT NULL,
        session_id TEXT NOT NULL,
        turn_id TEXT NOT NULL,
        scene_id TEXT,
        ts REAL,
        source TEXT NOT NULL DEFAULT 'dsh',
        sha256 TEXT NOT NULL CHECK (length(sha256) = 64),
        char_len INTEGER NOT NULL CHECK (char_len >= 0),
        model_id TEXT,
        model_revision TEXT,
        model_precision TEXT,
        dim INTEGER,
        vector TEXT CHECK (vector IS NULL OR (json_valid(vector) AND json_type(vector) = 'array')),
        updated_at TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS log_terms (
        ref_id TEXT NOT NULL,
        term_hash TEXT NOT NULL CHECK (length(term_hash) = 64),
        PRIMARY KEY (ref_id, term_hash)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS log_turns (
        host TEXT NOT NULL,
        session_id TEXT NOT NULL,
        turn_id TEXT NOT NULL,
        scene_id TEXT,
        ref_ids TEXT NOT NULL CHECK (json_valid(ref_ids) AND json_type(ref_ids) = 'array'),
        updated_at TEXT NOT NULL,
        PRIMARY KEY (host, session_id, turn_id)
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_log_segments_scene_ts ON log_segments (scene_id, ts)",
    "CREATE INDEX IF NOT EXISTS idx_log_terms_hash ON log_terms (term_hash)",
    "CREATE INDEX IF NOT EXISTS idx_log_segments_session ON log_segments (host, session_id, turn_id)",
)

_SEGMENT_COLUMNS = {
    "ref_id",
    "pointer",
    "host",
    "session_id",
    "turn_id",
    "scene_id",
    "ts",
    "source",
    "sha256",
    "char_len",
    "model_id",
    "model_revision",
    "model_precision",
    "dim",
    "vector",
    "updated_at",
}
_TURN_COLUMNS = {"host", "session_id", "turn_id", "scene_id", "ref_ids", "updated_at"}


def _normalize_text(text: str) -> str:
    return unicodedata.normalize("NFKC", text).casefold()


def keyword_tokens(text: str, *, for_query: bool = False) -> list[str]:
    """Deterministic stdlib keyword tokens (no external dictionary, no stemming).

    ASCII word runs of length >= 2 are emitted as-is.  Document-side CJK runs
    emit single characters plus adjacent bigrams (so single-character queries
    still match); query-side CJK runs (len >= 2) emit only adjacent bigrams,
    avoiding unigram noise and requiring every query token to be present.
    Tokens are only ever persisted as sha256 hashes by the index.
    """

    if not isinstance(text, str) or not text:
        return []
    normalized = _normalize_text(text)
    ordered: list[str] = []
    seen: set[str] = set()

    def add(token: str) -> None:
        if token and token not in seen:
            seen.add(token)
            ordered.append(token)

    for token in _ASCII_WORD_RE.findall(normalized):
        add(token)
    for run in _CJK_RUN_RE.findall(normalized):
        if not for_query:
            for char in run:
                add(char)
        if for_query and len(run) == 1:
            add(run)
        for index in range(len(run) - 1):
            add(run[index : index + 2])
    return ordered


def keyword_token_hashes(text: str, *, for_query: bool = False) -> list[str]:
    """Hashes of :func:`keyword_tokens` (the only keyword form the index stores)."""

    return [sha256_hex(token) for token in keyword_tokens(text, for_query=for_query)]


def parse_timestamp(value: Any) -> float | None:
    """Parse epoch seconds or an ISO-8601 string into epoch seconds."""

    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        number = float(value)
        return number if math.isfinite(number) else None
    if isinstance(value, str) and value.strip():
        raw = value.strip()
        try:
            return float(raw)
        except ValueError:
            pass
        try:
            parsed = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        except ValueError:
            return None
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return parsed.timestamp()
    return None


def pointer_timestamp(pointer: Mapping[str, Any]) -> float | None:
    """Best-effort timestamp carried as an extensible pointer field."""

    for key in ("ts", "timestamp", "recorded_at", "created_at", "time"):
        if key in pointer:
            parsed = parse_timestamp(pointer.get(key))
            if parsed is not None:
                return parsed
    return None


def make_log_pointer(
    fragment: str,
    *,
    host: str = "dsh",
    session: str,
    turn: str,
    start: int = 0,
    extra: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Build a stable pointer for one host-accessible fragment (extra keys kept)."""

    if not isinstance(fragment, str) or not fragment:
        raise RetrievalError("reference_pointer_invalid", "fragment must be a non-empty string")
    if isinstance(start, bool) or not isinstance(start, int) or start < 0:
        raise RetrievalError("reference_pointer_invalid", "pointer.offset.start must be an integer >= 0")
    pointer: dict[str, Any] = {
        "host": host,
        "session": session,
        "turn": turn,
        "offset": {"start": start, "end": start + len(fragment)},
        "sha256": sha256_hex(fragment),
    }
    for key, value in dict(extra or {}).items():
        if key not in pointer:
            pointer[key] = value
    return validate_pointer(pointer)


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _row_to_entry(row: sqlite3.Row) -> dict[str, Any]:
    vector_raw = row["vector"]
    vector = None
    if isinstance(vector_raw, str):
        try:
            parsed = json.loads(vector_raw)
        except (TypeError, ValueError):
            parsed = None
        if isinstance(parsed, list):
            vector = [float(item) for item in parsed]
    try:
        pointer = json.loads(row["pointer"])
    except (TypeError, ValueError):
        pointer = {}
    return {
        "ref_id": row["ref_id"],
        "pointer": pointer,
        "host": row["host"],
        "session_id": row["session_id"],
        "turn_id": row["turn_id"],
        "scene_id": row["scene_id"],
        "ts": row["ts"],
        "source": row["source"],
        "sha256": row["sha256"],
        "char_len": row["char_len"],
        "model_id": row["model_id"],
        "model_revision": row["model_revision"],
        "model_precision": row["model_precision"],
        "dim": row["dim"],
        "vector": vector,
        "updated_at": row["updated_at"],
    }


def _validate_meta_key(value: Any, field: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise RetrievalError("invalid_argument", f"{field} must be a non-empty string", {"field": field})
    return value


class LogReferenceIndex:
    """SQLite derived index (hashed terms + vectors + stable pointers; no raw text)."""

    def __init__(self, path: str | Path, *, busy_timeout_ms: int = 5000) -> None:
        self._path = Path(path)
        self._busy_timeout_ms = int(busy_timeout_ms)

    @property
    def path(self) -> Path:
        return self._path

    @property
    def schema_version(self) -> int:
        return LOG_INDEX_SCHEMA_VERSION

    def _open_raw(self) -> sqlite3.Connection:
        connection = sqlite3.connect(str(self._path), isolation_level=None)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA busy_timeout = %d" % self._busy_timeout_ms)
        return connection

    @staticmethod
    def _inspect(connection: sqlite3.Connection) -> tuple[bool, str]:
        """Return (is_v2_compatible, observed_version_label)."""

        tables = {
            str(row[0])
            for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table'"
            ).fetchall()
        }
        if not tables:
            return False, "0"
        version = None
        if "log_index_meta" in tables:
            row = connection.execute(
                "SELECT value FROM log_index_meta WHERE key = 'schema_version'"
            ).fetchone()
            if row is not None:
                version = str(row[0])
        label = version or "1"
        if version != str(LOG_INDEX_SCHEMA_VERSION):
            return False, label
        if not {"log_index_meta", "log_segments", "log_terms", "log_turns"}.issubset(tables):
            return False, label
        segment_columns = {
            str(row[1]) for row in connection.execute("PRAGMA table_info(log_segments)").fetchall()
        }
        turn_columns = {
            str(row[1]) for row in connection.execute("PRAGMA table_info(log_turns)").fetchall()
        }
        if not _SEGMENT_COLUMNS.issubset(segment_columns) or not _TURN_COLUMNS.issubset(turn_columns):
            return False, label
        instance = connection.execute(
            "SELECT value FROM log_index_meta WHERE key = 'index_instance_id'"
        ).fetchone()
        if instance is None or not str(instance[0]).strip():
            return False, label
        return True, label

    def _archive_stale(self, label: str) -> None:
        """Move an incompatible disposable cache aside (never physically delete)."""

        safe = re.sub(r"[^0-9A-Za-z_.-]", "", label or "1") or "1"
        candidate = self._path.with_name(f"{self._path.name}.v{safe}.bak")
        suffix = 1
        while candidate.exists():
            candidate = self._path.with_name(f"{self._path.name}.v{safe}.bak.{suffix}")
            suffix += 1
        self._path.rename(candidate)

    def connect(self) -> sqlite3.Connection:
        try:
            self._path.parent.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            raise sqlite3.OperationalError("derived log index directory is unavailable") from exc
        fresh = not self._path.exists()
        if not fresh:
            connection = self._open_raw()
            try:
                compatible, label = self._inspect(connection)
            except Exception:
                connection.close()
                raise
            if compatible:
                return connection
            connection.close()
            self._archive_stale(label)
        connection = self._open_raw()
        try:
            for statement in _SCHEMA:
                connection.execute(statement)
            connection.execute("BEGIN IMMEDIATE")
            try:
                connection.execute(
                    "INSERT OR IGNORE INTO log_index_meta(key, value) VALUES ('schema_version', ?)",
                    (str(LOG_INDEX_SCHEMA_VERSION),),
                )
                if (
                    connection.execute(
                        "SELECT 1 FROM log_index_meta WHERE key = 'index_instance_id'"
                    ).fetchone()
                    is None
                ):
                    connection.execute(
                        "INSERT INTO log_index_meta(key, value) VALUES ('index_instance_id', ?)",
                        (secrets.token_hex(16),),
                    )
                connection.execute(
                    "INSERT OR REPLACE INTO log_index_meta(key, value) VALUES ('updated_at', ?)",
                    (_now_iso(),),
                )
                connection.execute("COMMIT")
            except Exception:
                connection.execute("ROLLBACK")
                raise
            return connection
        except Exception:
            connection.close()
            raise

    @staticmethod
    def _meta(connection: sqlite3.Connection, key: str) -> str | None:
        row = connection.execute(
            "SELECT value FROM log_index_meta WHERE key = ?", (key,)
        ).fetchone()
        return None if row is None else str(row[0])

    @staticmethod
    def _touch(connection: sqlite3.Connection, moment: str) -> None:
        connection.execute(
            "INSERT OR REPLACE INTO log_index_meta(key, value) VALUES ('updated_at', ?)",
            (moment,),
        )

    @property
    def instance_id(self) -> str:
        connection = self.connect()
        try:
            value = self._meta(connection, "index_instance_id")
            if not value:
                raise sqlite3.OperationalError("derived log index has no instance id")
            return value
        finally:
            connection.close()

    def peek_stats(self) -> dict[str, Any]:
        """Read-only stats that never create or migrate the index file."""

        result: dict[str, Any] = {
            "schema_version": LOG_INDEX_SCHEMA_VERSION,
            "instance_id": None,
            "segments": 0,
            "sessions": 0,
            "turns": 0,
        }
        if not self._path.exists():
            return result
        uri = self._path.resolve().as_uri() + "?mode=ro"
        connection = sqlite3.connect(uri, uri=True)
        try:
            tables = {
                str(row[0])
                for row in connection.execute(
                    "SELECT name FROM sqlite_master WHERE type = 'table'"
                ).fetchall()
            }
            if "log_index_meta" in tables:
                row = connection.execute(
                    "SELECT value FROM log_index_meta WHERE key = 'schema_version'"
                ).fetchone()
                if row is not None:
                    try:
                        result["schema_version"] = int(str(row[0]))
                    except ValueError:
                        pass
                instance = connection.execute(
                    "SELECT value FROM log_index_meta WHERE key = 'index_instance_id'"
                ).fetchone()
                if instance is not None and str(instance[0]).strip():
                    result["instance_id"] = str(instance[0])
            segment_columns: set[str] = set()
            if "log_segments" in tables:
                segment_columns = {
                    str(row[1])
                    for row in connection.execute("PRAGMA table_info(log_segments)").fetchall()
                }
                result["segments"] = int(
                    connection.execute("SELECT COUNT(*) FROM log_segments").fetchone()[0]
                )
                if {"host", "session_id"}.issubset(segment_columns):
                    result["sessions"] = int(
                        connection.execute(
                            "SELECT COUNT(*) FROM ("
                            "SELECT host, session_id FROM log_segments GROUP BY host, session_id)"
                        ).fetchone()[0]
                    )
            if "log_turns" in tables:
                result["turns"] = int(
                    connection.execute("SELECT COUNT(*) FROM log_turns").fetchone()[0]
                )
                sessions = int(
                    connection.execute(
                        "SELECT COUNT(*) FROM ("
                        "SELECT host, session_id FROM log_turns GROUP BY host, session_id)"
                    ).fetchone()[0]
                )
                result["sessions"] = max(int(result["sessions"]), sessions)
        except sqlite3.OperationalError as exc:
            if "no such table" not in str(exc).lower():
                raise
        finally:
            connection.close()
        return result

    # ------------------------------------------------------------------ writes
    def _row_payload(
        self,
        row: Mapping[str, Any],
        *,
        default_scene: str | None,
        default_ts: float | None,
        default_source: str,
        moment: str,
    ) -> dict[str, Any]:
        validated = validate_pointer(row.get("pointer"))
        ref_id = build_original_index_ref(validated)
        span = validated["offset"]["end"] - validated["offset"]["start"]
        char_len = row.get("char_len", span)
        if isinstance(char_len, bool) or not isinstance(char_len, int) or char_len != span:
            raise RetrievalError(
                "reference_pointer_out_of_range",
                "indexed char_len does not match the pointer offset span",
                {"pointer_id": ref_id},
            )
        sha256 = str(row.get("sha256") or validated["sha256"])
        if sha256 != validated["sha256"]:
            raise RetrievalError(
                "reference_hash_mismatch",
                "indexed sha256 does not match the pointer sha256",
                {"pointer_id": ref_id},
            )
        text = row.get("text")
        term_hashes = row.get("term_hashes")
        if term_hashes is None:
            if isinstance(text, str):
                if len(text) != span:
                    raise RetrievalError(
                        "reference_pointer_out_of_range",
                        "text length does not match the pointer offset span",
                    )
                if sha256_hex(text) != validated["sha256"]:
                    raise RetrievalError(
                        "reference_hash_mismatch",
                        "text sha256 does not match the pointer sha256",
                    )
                term_hashes = sorted(set(keyword_token_hashes(text)))
            else:
                term_hashes = []
        if not isinstance(term_hashes, (list, tuple)):
            raise RetrievalError("invalid_argument", "term_hashes must be a list")
        scene_id = row.get("scene_id", default_scene)
        if isinstance(scene_id, str) and not scene_id.strip():
            scene_id = None
        row_ts = row.get("ts", default_ts)
        vector_raw = row.get("vector")
        vector_json = None
        if vector_raw is not None:
            values = [float(item) for item in vector_raw]
            if values:
                vector_json = canonical_json(values)
        meta = dict(row.get("model_meta") or {})
        dim = meta.get("dim")
        source = str(row.get("source") or default_source)
        return {
            "ref_id": ref_id,
            "pointer": validated,
            "pointer_json": canonical_json(validated),
            "scene_id": scene_id,
            "ts": row_ts,
            "source": source,
            "sha256": validated["sha256"],
            "char_len": span,
            "model_id": meta.get("model_id"),
            "model_revision": meta.get("model_revision"),
            "model_precision": meta.get("model_precision"),
            "dim": dim if isinstance(dim, int) and not isinstance(dim, bool) else None,
            "vector_json": vector_json,
            "term_hashes": [str(item) for item in term_hashes],
            "updated_at": moment,
        }

    def upsert(
        self,
        pointer: Mapping[str, Any],
        text: str,
        *,
        scene_id: str | None = None,
        ts: float | None = None,
        source: str = "dsh",
        vector: Sequence[float] | None = None,
        model_meta: Mapping[str, Any] | None = None,
        now_iso: str | None = None,
    ) -> dict[str, Any]:
        validated = validate_pointer(pointer)
        if not isinstance(text, str):
            raise RetrievalError("reference_readback_failed", "indexed text must be a string")
        span = validated["offset"]["end"] - validated["offset"]["start"]
        if len(text) != span:
            raise RetrievalError(
                "reference_pointer_out_of_range",
                "text length does not match the pointer offset span",
            )
        if sha256_hex(text) != validated["sha256"]:
            raise RetrievalError(
                "reference_hash_mismatch",
                "text sha256 does not match the pointer sha256",
            )
        if isinstance(scene_id, str) and not scene_id.strip():
            scene_id = None
        ref_id = build_original_index_ref(validated)
        moment = now_iso or _now_iso()
        hashes = sorted(set(keyword_token_hashes(text)))
        meta = dict(model_meta or {})
        dim = meta.get("dim")
        vector_json = None
        if vector is not None:
            values = [float(item) for item in vector]
            if values:
                vector_json = canonical_json(values)
            else:
                vector_json = None
        host = validated["host"]
        session = validated["session"]
        turn = validated["turn"]
        connection = self.connect()
        try:
            connection.execute("BEGIN IMMEDIATE")
            try:
                existing = connection.execute(
                    "SELECT host, session_id, turn_id FROM log_segments WHERE ref_id = ?",
                    (ref_id,),
                ).fetchone()
                if existing is not None and (
                    str(existing["host"]),
                    str(existing["session_id"]),
                    str(existing["turn_id"]),
                ) != (host, session, turn):
                    raise RetrievalError(
                        "log_reference_conflict",
                        "ref_id already belongs to another turn; refusing to overwrite",
                        {"ref_id": ref_id},
                    )
                connection.execute(
                    "INSERT INTO log_segments(ref_id, pointer, host, session_id, turn_id, scene_id, ts, source, "
                    "sha256, char_len, model_id, model_revision, model_precision, dim, vector, updated_at) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
                    "ON CONFLICT(ref_id) DO UPDATE SET pointer = excluded.pointer, "
                    "host = excluded.host, session_id = excluded.session_id, turn_id = excluded.turn_id, "
                    "scene_id = excluded.scene_id, ts = excluded.ts, source = excluded.source, "
                    "sha256 = excluded.sha256, char_len = excluded.char_len, "
                    "model_id = excluded.model_id, model_revision = excluded.model_revision, "
                    "model_precision = excluded.model_precision, dim = excluded.dim, "
                    "vector = excluded.vector, updated_at = excluded.updated_at",
                    (
                        ref_id,
                        canonical_json(validated),
                        host,
                        session,
                        turn,
                        scene_id,
                        ts,
                        source,
                        validated["sha256"],
                        len(text),
                        meta.get("model_id"),
                        meta.get("model_revision"),
                        meta.get("model_precision"),
                        dim if isinstance(dim, int) and not isinstance(dim, bool) else None,
                        vector_json,
                        moment,
                    ),
                )
                connection.execute("DELETE FROM log_terms WHERE ref_id = ?", (ref_id,))
                connection.executemany(
                    "INSERT OR IGNORE INTO log_terms(ref_id, term_hash) VALUES (?, ?)",
                    [(ref_id, digest) for digest in hashes],
                )
                self._refresh_turn_row(connection, host, session, turn, scene_id, moment)
                self._touch(connection, moment)
                connection.execute("COMMIT")
            except Exception:
                connection.execute("ROLLBACK")
                raise
        finally:
            connection.close()
        return {
            "ref_id": ref_id,
            "scene_id": scene_id,
            "ts": ts,
            "term_count": len(hashes),
            "has_vector": vector_json is not None,
            "char_len": len(text),
            "pointer": validated,
        }

    @staticmethod
    def _refresh_turn_row(
        connection: sqlite3.Connection,
        host: str,
        session: str,
        turn: str,
        scene_id: str | None,
        moment: str,
    ) -> list[str]:
        rows = connection.execute(
            "SELECT ref_id FROM log_segments WHERE host = ? AND session_id = ? AND turn_id = ? "
            "ORDER BY ref_id",
            (host, session, turn),
        ).fetchall()
        ref_ids = [str(row[0]) for row in rows]
        if ref_ids:
            connection.execute(
                "INSERT INTO log_turns(host, session_id, turn_id, scene_id, ref_ids, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?) "
                "ON CONFLICT(host, session_id, turn_id) DO UPDATE SET scene_id = excluded.scene_id, "
                "ref_ids = excluded.ref_ids, updated_at = excluded.updated_at",
                (host, session, turn, scene_id, canonical_json(ref_ids), moment),
            )
        else:
            connection.execute(
                "DELETE FROM log_turns WHERE host = ? AND session_id = ? AND turn_id = ?",
                (host, session, turn),
            )
        return ref_ids

    def replace_turn(
        self,
        host: str,
        session: str,
        turn: str,
        *,
        scene_id: str | None = None,
        rows: Iterable[Mapping[str, Any]] = (),
        ts: float | None = None,
        source: str = "dsh",
        now_iso: str | None = None,
    ) -> dict[str, Any]:
        """Replace one whole turn in a single SQLite transaction.

        ``rows`` carry already-derived data (pointer + optional ``term_hashes``,
        ``vector``, ``model_meta``); raw text is accepted only as a convenience
        for direct index tests and is never persisted.  Old segments/terms of
        the turn are removed even when the new pointer list is empty or some
        pointers failed verification upstream.  A ref_id that already belongs
        to another turn is never overwritten and is reported in ``failed``.
        """

        _validate_meta_key(host, "host")
        _validate_meta_key(session, "session")
        _validate_meta_key(turn, "turn")
        moment = now_iso or _now_iso()
        payload: list[dict[str, Any]] = []
        seen: set[str] = set()
        for row in rows:
            if not isinstance(row, Mapping):
                raise RetrievalError("invalid_argument", "replace_turn rows must be objects")
            item = self._row_payload(
                row,
                default_scene=scene_id,
                default_ts=ts,
                default_source=source,
                moment=moment,
            )
            validated = item["pointer"]
            if (
                validated["host"] != host
                or validated["session"] != session
                or validated["turn"] != turn
            ):
                raise RetrievalError(
                    "reference_pointer_invalid",
                    "pointer host/session/turn must match replace_turn arguments",
                    {"pointer_id": item["ref_id"]},
                )
            if item["ref_id"] in seen:
                continue
            seen.add(item["ref_id"])
            payload.append(item)

        connection = self.connect()
        failed: list[dict[str, Any]] = []
        try:
            connection.execute("BEGIN IMMEDIATE")
            try:
                old_rows = connection.execute(
                    "SELECT ref_id FROM log_segments WHERE host = ? AND session_id = ? AND turn_id = ?",
                    (host, session, turn),
                ).fetchall()
                removed = len(old_rows)
                accepted: list[dict[str, Any]] = []
                for item in payload:
                    existing = connection.execute(
                        "SELECT host, session_id, turn_id FROM log_segments WHERE ref_id = ?",
                        (item["ref_id"],),
                    ).fetchone()
                    if existing is not None and (
                        str(existing["host"]),
                        str(existing["session_id"]),
                        str(existing["turn_id"]),
                    ) != (host, session, turn):
                        failed.append(
                            {"ref_id": item["ref_id"], "code": "log_reference_conflict"}
                        )
                        continue
                    accepted.append(item)
                connection.execute(
                    "DELETE FROM log_terms WHERE ref_id IN ("
                    "SELECT ref_id FROM log_segments WHERE host = ? AND session_id = ? AND turn_id = ?)",
                    (host, session, turn),
                )
                connection.execute(
                    "DELETE FROM log_segments WHERE host = ? AND session_id = ? AND turn_id = ?",
                    (host, session, turn),
                )
                term_total = 0
                for item in accepted:
                    connection.execute(
                        "INSERT INTO log_segments(ref_id, pointer, host, session_id, turn_id, scene_id, ts, "
                        "source, sha256, char_len, model_id, model_revision, model_precision, dim, vector, "
                        "updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                        (
                            item["ref_id"],
                            item["pointer_json"],
                            host,
                            session,
                            turn,
                            item["scene_id"],
                            item["ts"],
                            item["source"],
                            item["sha256"],
                            item["char_len"],
                            item["model_id"],
                            item["model_revision"],
                            item["model_precision"],
                            item["dim"],
                            item["vector_json"],
                            item["updated_at"],
                        ),
                    )
                    hashes = item["term_hashes"]
                    connection.executemany(
                        "INSERT OR IGNORE INTO log_terms(ref_id, term_hash) VALUES (?, ?)",
                        [(item["ref_id"], digest) for digest in hashes],
                    )
                    term_total += len(set(hashes))
                ref_ids = sorted(item["ref_id"] for item in accepted)
                connection.execute(
                    "INSERT INTO log_turns(host, session_id, turn_id, scene_id, ref_ids, updated_at) "
                    "VALUES (?, ?, ?, ?, ?, ?) "
                    "ON CONFLICT(host, session_id, turn_id) DO UPDATE SET scene_id = excluded.scene_id, "
                    "ref_ids = excluded.ref_ids, updated_at = excluded.updated_at",
                    (host, session, turn, scene_id, canonical_json(ref_ids), moment),
                )
                self._touch(connection, moment)
                instance = self._meta(connection, "index_instance_id")
                connection.execute("COMMIT")
            except Exception:
                connection.execute("ROLLBACK")
                raise
        finally:
            connection.close()
        return {
            "host": host,
            "session": session,
            "turn": turn,
            "scene_id": scene_id,
            "ref_ids": ref_ids,
            "segments": len(accepted),
            "removed": removed,
            "terms": term_total,
            "failed": failed,
            "updated_at": moment,
            "instance_id": instance,
        }

    def replace_all(
        self,
        entries: Iterable[Mapping[str, Any]],
        *,
        read_text: Any,
        embedder: Any | None = None,
        model_meta: Mapping[str, Any] | None = None,
        now_iso: str | None = None,
    ) -> dict[str, Any]:
        """Rebuild the derived index from pointers (cache is disposable).

        Rebuilding rotates ``index_instance_id`` so callers reconcile from
        scratch; entries whose host readback fails are reported, never faked.
        """

        moment = now_iso or _now_iso()
        new_instance = secrets.token_hex(16)
        connection = self.connect()
        try:
            connection.execute("BEGIN IMMEDIATE")
            try:
                connection.execute("DELETE FROM log_terms")
                connection.execute("DELETE FROM log_segments")
                connection.execute("DELETE FROM log_turns")
                connection.execute(
                    "INSERT OR REPLACE INTO log_index_meta(key, value) VALUES ('index_instance_id', ?)",
                    (new_instance,),
                )
                self._touch(connection, moment)
                connection.execute("COMMIT")
            except Exception:
                connection.execute("ROLLBACK")
                raise
        finally:
            connection.close()
        indexed = 0
        failed: list[dict[str, Any]] = []
        for entry in entries:
            pointer = entry.get("pointer")
            try:
                validated = validate_pointer(pointer)
                text = read_text(validated)
                if not isinstance(text, str):
                    raise RetrievalError(
                        "reference_readback_failed", "host original reader returned a non-text value"
                    )
                if len(text) != validated["offset"]["end"] - validated["offset"]["start"]:
                    raise RetrievalError(
                        "reference_pointer_out_of_range",
                        "host slice length does not match the pointer offset span",
                    )
                if sha256_hex(text) != validated["sha256"]:
                    raise RetrievalError(
                        "reference_hash_mismatch",
                        "host slice sha256 does not match the pointer sha256",
                    )
                vector = None
                if callable(getattr(embedder, "embed_documents", None)):
                    try:
                        vectors = embedder.embed_documents([text])
                        if isinstance(vectors, list) and len(vectors) == 1:
                            vector = vectors[0]
                    except Exception:  # noqa: BLE001 - embedding must only degrade
                        vector = None
                self.upsert(
                    validated,
                    text,
                    scene_id=entry.get("scene_id"),
                    ts=entry.get("ts"),
                    source=str(entry.get("source") or "dsh"),
                    vector=vector,
                    model_meta=model_meta,
                    now_iso=moment,
                )
                indexed += 1
            except Exception as exc:  # noqa: BLE001 - each invalid pointer is reported, never faked
                failed.append(
                    {
                        "pointer": pointer if isinstance(pointer, Mapping) else None,
                        "code": getattr(exc, "code", type(exc).__name__),
                    }
                )
        return {
            "indexed": indexed,
            "failed": failed,
            "count": self.count(),
            "instance_id": new_instance,
        }

    def delete_session(self, host: str, session: str) -> dict[str, int]:
        """Purge derived rows of one (host, session); idempotent, derived-only."""

        _validate_meta_key(host, "host")
        _validate_meta_key(session, "session")
        empty = {"removed_segments": 0, "removed_turns": 0, "removed_terms": 0}
        if not self._path.exists():
            return empty
        connection = self.connect()
        try:
            connection.execute("BEGIN IMMEDIATE")
            try:
                terms = connection.execute(
                    "DELETE FROM log_terms WHERE ref_id IN ("
                    "SELECT ref_id FROM log_segments WHERE host = ? AND session_id = ?)",
                    (host, session),
                ).rowcount
                segments = connection.execute(
                    "DELETE FROM log_segments WHERE host = ? AND session_id = ?",
                    (host, session),
                ).rowcount
                turns = connection.execute(
                    "DELETE FROM log_turns WHERE host = ? AND session_id = ?",
                    (host, session),
                ).rowcount
                if terms or segments or turns:
                    self._touch(connection, _now_iso())
                connection.execute("COMMIT")
            except Exception:
                connection.execute("ROLLBACK")
                raise
        finally:
            connection.close()
        return {
            "removed_segments": int(segments),
            "removed_turns": int(turns),
            "removed_terms": int(terms),
        }

    def clear(self) -> None:
        connection = self.connect()
        try:
            connection.execute("BEGIN IMMEDIATE")
            try:
                connection.execute("DELETE FROM log_terms")
                connection.execute("DELETE FROM log_segments")
                connection.execute("DELETE FROM log_turns")
                self._touch(connection, _now_iso())
                connection.execute("COMMIT")
            except Exception:
                connection.execute("ROLLBACK")
                raise
        finally:
            connection.close()

    # ------------------------------------------------------------------ reads
    def get(self, ref_id: str) -> dict[str, Any] | None:
        connection = self.connect()
        try:
            row = connection.execute(
                "SELECT * FROM log_segments WHERE ref_id = ?", (ref_id,)
            ).fetchone()
        finally:
            connection.close()
        return _row_to_entry(row) if row is not None else None

    def count(self, *, scene_ids: Sequence[str] | None = None) -> int:
        connection = self.connect()
        try:
            if scene_ids:
                placeholders = ",".join("?" for _ in scene_ids)
                row = connection.execute(
                    f"SELECT COUNT(*) AS n FROM log_segments WHERE scene_id IN ({placeholders})",
                    tuple(scene_ids),
                ).fetchone()
            else:
                row = connection.execute("SELECT COUNT(*) AS n FROM log_segments").fetchone()
            return int(row["n"])
        finally:
            connection.close()

    def list_entries(
        self, *, scene_ids: Sequence[str] | None = None
    ) -> list[dict[str, Any]]:
        connection = self.connect()
        try:
            if scene_ids:
                placeholders = ",".join("?" for _ in scene_ids)
                rows = connection.execute(
                    f"SELECT * FROM log_segments WHERE scene_id IN ({placeholders}) "
                    "ORDER BY ref_id",
                    tuple(scene_ids),
                ).fetchall()
            else:
                rows = connection.execute(
                    "SELECT * FROM log_segments ORDER BY ref_id"
                ).fetchall()
        finally:
            connection.close()
        return [_row_to_entry(row) for row in rows]

    def get_turn(self, host: str, session: str, turn: str) -> dict[str, Any] | None:
        """Return the recorded ref_ids set for one turn (or None)."""

        if not self._path.exists():
            return None
        connection = self.connect()
        try:
            row = connection.execute(
                "SELECT * FROM log_turns WHERE host = ? AND session_id = ? AND turn_id = ?",
                (host, session, turn),
            ).fetchone()
        finally:
            connection.close()
        if row is None:
            return None
        try:
            ref_ids = json.loads(row["ref_ids"])
        except (TypeError, ValueError):
            ref_ids = []
        if not isinstance(ref_ids, list):
            ref_ids = []
        return {
            "host": row["host"],
            "session": row["session_id"],
            "turn": row["turn_id"],
            "scene_id": row["scene_id"],
            "ref_ids": [str(item) for item in ref_ids],
            "updated_at": row["updated_at"],
        }

    def list_sessions(self, *, host: str | None = None) -> list[dict[str, Any]]:
        """Summarise derived sessions (no raw text) for reconcile diagnostics."""

        if not self._path.exists():
            return []
        connection = self.connect()
        try:
            where = " WHERE host = ?" if host is not None else ""
            params: tuple[Any, ...] = (host,) if host is not None else ()
            sessions: dict[tuple[str, str], dict[str, Any]] = {}
            for row in connection.execute(
                "SELECT host, session_id, COUNT(*) AS n FROM log_segments"
                + where
                + " GROUP BY host, session_id",
                params,
            ).fetchall():
                key = (str(row["host"]), str(row["session_id"]))
                sessions.setdefault(
                    key,
                    {
                        "host": key[0],
                        "session": key[1],
                        "segments": 0,
                        "turns": 0,
                        "terms": 0,
                        "scene_ids": [],
                    },
                )
                sessions[key]["segments"] = int(row["n"])
            for row in connection.execute(
                "SELECT host, session_id, COUNT(*) AS n FROM log_turns"
                + where
                + " GROUP BY host, session_id",
                params,
            ).fetchall():
                key = (str(row["host"]), str(row["session_id"]))
                sessions.setdefault(
                    key,
                    {
                        "host": key[0],
                        "session": key[1],
                        "segments": 0,
                        "turns": 0,
                        "terms": 0,
                        "scene_ids": [],
                    },
                )
                sessions[key]["turns"] = int(row["n"])
            for row in connection.execute(
                "SELECT s.host AS host, s.session_id AS session_id, COUNT(*) AS n "
                "FROM log_terms t JOIN log_segments s ON s.ref_id = t.ref_id"
                + (" WHERE s.host = ?" if host is not None else "")
                + " GROUP BY s.host, s.session_id",
                params,
            ).fetchall():
                key = (str(row["host"]), str(row["session_id"]))
                if key in sessions:
                    sessions[key]["terms"] = int(row["n"])
            for row in connection.execute(
                "SELECT host, session_id, scene_id FROM log_segments"
                + where
                + " GROUP BY host, session_id, scene_id",
                params,
            ).fetchall():
                key = (str(row["host"]), str(row["session_id"]))
                scene = row["scene_id"]
                if key in sessions and isinstance(scene, str):
                    sessions[key]["scene_ids"].append(scene)
        finally:
            connection.close()
        result = []
        for key in sorted(sessions):
            item = sessions[key]
            item["scene_ids"] = sorted(set(item["scene_ids"]))
            result.append(item)
        return result

    @staticmethod
    def _scene_clause(scene_ids: Sequence[str] | None) -> tuple[str, tuple[Any, ...]]:
        if not scene_ids:
            return "", ()
        placeholders = ",".join("?" for _ in scene_ids)
        return f" AND s.scene_id IN ({placeholders})", tuple(scene_ids)

    def search_keyword(
        self,
        query: str,
        *,
        scene_ids: Sequence[str] | None = None,
        min_score: float = 0.0,
        limit: int | None = None,
    ) -> list[dict[str, Any]]:
        hashes = sorted(set(keyword_token_hashes(query, for_query=True)))
        if not hashes:
            return []
        scene_clause, scene_params = self._scene_clause(scene_ids)
        placeholders = ",".join("?" for _ in hashes)
        connection = self.connect()
        try:
            rows = connection.execute(
                "SELECT t.ref_id AS ref_id, COUNT(*) AS matched, s.ts AS ts "
                "FROM log_terms t JOIN log_segments s ON s.ref_id = t.ref_id "
                f"WHERE t.term_hash IN ({placeholders}){scene_clause} "
                "GROUP BY t.ref_id HAVING COUNT(*) = ?",
                (*hashes, *scene_params, len(hashes)),
            ).fetchall()
        finally:
            connection.close()
        results: list[dict[str, Any]] = []
        for row in rows:
            score = float(row["matched"]) / float(len(hashes))
            if score < min_score:
                continue
            results.append(
                {
                    "ref_id": row["ref_id"],
                    "keyword_score": min(1.0, score),
                    "matched_terms": int(row["matched"]),
                    "ts": row["ts"],
                }
            )
        results.sort(
            key=lambda item: (
                -float(item["keyword_score"]),
                -(float(item["ts"]) if item["ts"] is not None else float("-inf")),
                str(item["ref_id"]),
            )
        )
        if limit is not None:
            results = results[: int(limit)]
        return results

    def search_semantic(
        self,
        query_vector: Sequence[float],
        *,
        scene_ids: Sequence[str] | None = None,
        min_similarity: float = 0.0,
        limit: int | None = None,
    ) -> list[dict[str, Any]]:
        entries = self.list_entries(scene_ids=scene_ids)
        results: list[dict[str, Any]] = []
        for entry in entries:
            vector = entry.get("vector")
            if not isinstance(vector, list):
                continue
            similarity = cosine_similarity(query_vector, vector)
            if similarity is None or similarity < min_similarity:
                continue
            results.append(
                {
                    "ref_id": entry["ref_id"],
                    "semantic_score": float(similarity),
                    "ts": entry["ts"],
                }
            )
        results.sort(
            key=lambda item: (
                -float(item["semantic_score"]),
                -(float(item["ts"]) if item["ts"] is not None else float("-inf")),
                str(item["ref_id"]),
            )
        )
        if limit is not None:
            results = results[: int(limit)]
        return results

    def search_time(
        self,
        *,
        scene_ids: Sequence[str] | None = None,
        after: float | None = None,
        before: float | None = None,
        window_days: int | None = None,
        now_ts: float | None = None,
        decay_per_day: float | None = None,
        limit: int | None = None,
    ) -> list[dict[str, Any]]:
        entries = self.list_entries(scene_ids=scene_ids)
        results: list[dict[str, Any]] = []
        for entry in entries:
            ts = entry.get("ts")
            if ts is None:
                continue
            ts_value = float(ts)
            if after is not None and ts_value < float(after):
                continue
            if before is not None and ts_value > float(before):
                continue
            if (
                window_days is not None
                and now_ts is not None
                and ts_value < float(now_ts) - float(window_days) * 86400.0
            ):
                continue
            recency = 1.0
            if (
                decay_per_day is not None
                and now_ts is not None
                and ts_value <= float(now_ts)
            ):
                age_days = int((float(now_ts) - ts_value) // 86400.0)
                recency = max(0.0, 1.0 - float(decay_per_day) * float(age_days))
            results.append(
                {
                    "ref_id": entry["ref_id"],
                    "time_score": recency,
                    "ts": ts_value,
                }
            )
        results.sort(
            key=lambda item: (
                -float(item["ts"]),
                str(item["ref_id"]),
            )
        )
        if limit is not None:
            results = results[: int(limit)]
        return results


__all__ = [
    "LOG_INDEX_FILE_NAME",
    "LOG_INDEX_SCHEMA_VERSION",
    "LogReferenceIndex",
    "keyword_token_hashes",
    "keyword_tokens",
    "make_log_pointer",
    "parse_timestamp",
    "pointer_timestamp",
]
