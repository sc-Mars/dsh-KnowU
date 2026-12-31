"""Derived original-log index for DSH-accessible host text (5696/5697, T-1833).

The index is a disposable derived cache next to the retrieval cache.  It stores
ONLY stable pointers (host/session/turn/offset/sha256 + extra keys), hashed
keyword tokens, vectors and timestamps.  Original text is never written to the
index (nor to the main bank database) and can always be re-derived from the
host reader; hash mismatches are rejected fail-closed.
"""

from __future__ import annotations

import json
import math
import re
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
LOG_INDEX_SCHEMA_VERSION = 1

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
    "CREATE INDEX IF NOT EXISTS idx_log_segments_scene_ts ON log_segments (scene_id, ts)",
    "CREATE INDEX IF NOT EXISTS idx_log_terms_hash ON log_terms (term_hash)",
)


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


class LogReferenceIndex:
    """SQLite derived index (hashed terms + vectors + stable pointers; no raw text)."""

    def __init__(self, path: str | Path, *, busy_timeout_ms: int = 5000) -> None:
        self._path = Path(path)
        self._busy_timeout_ms = int(busy_timeout_ms)

    @property
    def path(self) -> Path:
        return self._path

    def connect(self) -> sqlite3.Connection:
        try:
            self._path.parent.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            raise sqlite3.OperationalError("derived log index directory is unavailable") from exc
        connection = sqlite3.connect(str(self._path))
        try:
            connection.row_factory = sqlite3.Row
            connection.execute("PRAGMA busy_timeout = %d" % self._busy_timeout_ms)
            for statement in _SCHEMA:
                connection.execute(statement)
            connection.execute(
                "INSERT OR IGNORE INTO log_index_meta(key, value) VALUES ('schema_version', ?)",
                (str(LOG_INDEX_SCHEMA_VERSION),),
            )
            connection.commit()
            return connection
        except Exception:
            connection.close()
            raise

    # ------------------------------------------------------------------ writes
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
        connection = self.connect()
        try:
            with connection:
                connection.execute(
                    "INSERT INTO log_segments(ref_id, pointer, scene_id, ts, source, sha256, char_len, "
                    "model_id, model_revision, model_precision, dim, vector, updated_at) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
                    "ON CONFLICT(ref_id) DO UPDATE SET pointer = excluded.pointer, "
                    "scene_id = excluded.scene_id, ts = excluded.ts, source = excluded.source, "
                    "sha256 = excluded.sha256, char_len = excluded.char_len, "
                    "model_id = excluded.model_id, model_revision = excluded.model_revision, "
                    "model_precision = excluded.model_precision, dim = excluded.dim, "
                    "vector = excluded.vector, updated_at = excluded.updated_at",
                    (
                        ref_id,
                        canonical_json(validated),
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
        except sqlite3.Error:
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

    def replace_all(
        self,
        entries: Iterable[Mapping[str, Any]],
        *,
        read_text: Any,
        embedder: Any | None = None,
        model_meta: Mapping[str, Any] | None = None,
        now_iso: str | None = None,
    ) -> dict[str, Any]:
        """Rebuild the derived index from pointers (cache is disposable)."""

        moment = now_iso or _now_iso()
        indexed = 0
        failed: list[dict[str, Any]] = []
        connection = self.connect()
        try:
            with connection:
                connection.execute("DELETE FROM log_terms")
                connection.execute("DELETE FROM log_segments")
        finally:
            connection.close()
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
                    vectors = embedder.embed_documents([text])
                    if isinstance(vectors, list) and len(vectors) == 1:
                        vector = vectors[0]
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
        return {"indexed": indexed, "failed": failed, "count": self.count()}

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

    def clear(self) -> None:
        connection = self.connect()
        try:
            with connection:
                connection.execute("DELETE FROM log_terms")
                connection.execute("DELETE FROM log_segments")
        finally:
            connection.close()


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
