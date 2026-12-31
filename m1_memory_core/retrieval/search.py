"""Keyword (FTS5/BM25) and semantic (vector) candidate generation over the derived cache."""

from __future__ import annotations

import json
import sqlite3
import unicodedata
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable, Sequence

from ..storage import canonical_json, sha256_hex
from .embeddings import cosine_similarity
from .errors import RetrievalError
from .settings import RetrievalSettings
from .text import (
    build_match_expr,
    build_original_index_ref,
    fts_column,
    segment_text,
    validate_pointer,
)

ANCHOR_PREFIX = "anchor:v1:"
_FIELDS = ("title", "body", "reference_text")


@dataclass(frozen=True)
class KeywordHit:
    node_id: str
    raw_score: float
    hit_sources: tuple[str, ...]


@dataclass(frozen=True)
class SemanticHit:
    node_id: str
    similarity: float


def eligible_nodes(nodes: Iterable[Any], settings: RetrievalSettings) -> list[Any]:
    result: list[Any] = []
    for node in nodes:
        if node.status != "active":
            continue
        if settings.anchor_exclusion_enabled and node.id.startswith(ANCHOR_PREFIX):
            continue
        result.append(node)
    return result


def _content_hash(node: Any) -> str:
    return sha256_hex(
        canonical_json(
            {"title": node.title, "body": node.body, "reference_text": node.reference_text}
        )
    )


def node_document_text(node: Any) -> str:
    parts = [node.title]
    if node.body:
        parts.append(node.body)
    if node.reference_text:
        parts.append(node.reference_text)
    return "\n".join(parts)


def model_row_matches(row: sqlite3.Row, settings: RetrievalSettings) -> bool:
    return (
        row["model_id"] == settings.model_id
        and row["revision"] == settings.model_revision
        and row["precision"] == settings.model_precision
        and row["dim"] == settings.model_dim
    )


def sync_fts_index(
    conn: sqlite3.Connection,
    nodes: Sequence[Any],
    settings: RetrievalSettings,
    batch_size: int | None = None,
) -> None:
    """Bring the derived FTS table in line with the eligible active nodes."""

    active = {node.id: node for node in eligible_nodes(nodes, settings)}
    existing = {
        row["node_id"]: row["content_hash"]
        for row in conn.execute("SELECT node_id, content_hash FROM doc_state")
    }
    ordered = list(active.values())
    step = batch_size if batch_size and batch_size > 0 else len(ordered)
    if step < 1:
        step = len(ordered) + 1
    for start in range(0, len(ordered), step):
        for node in ordered[start : start + step]:
            digest = _content_hash(node)
            if existing.get(node.id) == digest:
                continue
            conn.execute("DELETE FROM doc_fts WHERE node_id = ?", (node.id,))
            conn.execute(
                "INSERT INTO doc_fts(node_id, scene_id, title_idx, body_idx, ref_idx) VALUES (?, ?, ?, ?, ?)",
                (
                    node.id,
                    node.scene_id,
                    segment_text(node.title),
                    segment_text(node.body),
                    segment_text(node.reference_text or ""),
                ),
            )
            conn.execute(
                "INSERT INTO doc_state(node_id, content_hash) VALUES (?, ?) "
                "ON CONFLICT(node_id) DO UPDATE SET content_hash = excluded.content_hash",
                (node.id, digest),
            )
    for node_id in existing:
        if node_id in active:
            continue
        conn.execute("DELETE FROM doc_fts WHERE node_id = ?", (node_id,))
        conn.execute("DELETE FROM doc_state WHERE node_id = ?", (node_id,))


def keyword_candidates(
    conn: sqlite3.Connection,
    query: str,
    settings: RetrievalSettings,
    *,
    limit: int | None = None,
) -> list[KeywordHit]:
    if limit is None:
        resolved_limit = settings.candidate_top_k
    elif isinstance(limit, bool) or not isinstance(limit, int) or limit < 1:
        raise ValueError("limit must be a positive integer")
    else:
        resolved_limit = limit
    expr = build_match_expr(query)
    if not expr:
        return []
    scores: dict[str, float] = {}
    sources: dict[str, set[str]] = {}
    for field in _FIELDS:
        match = f"{fts_column(field)} : ({expr})"
        try:
            rows = conn.execute(
                "SELECT node_id, bm25(doc_fts) AS rank FROM doc_fts "
                "WHERE doc_fts MATCH ? ORDER BY rank LIMIT ?",
                (match, resolved_limit),
            ).fetchall()
        except sqlite3.Error as exc:
            raise RetrievalError(
                "retrieval_unavailable",
                "keyword index is unavailable",
                {"engine_code": type(exc).__name__},
            ) from exc
        for row in rows:
            node_id = str(row["node_id"])
            raw = -float(row["rank"])
            if raw < 0.0:
                raw = 0.0
            scores[node_id] = scores.get(node_id, 0.0) + raw
            sources.setdefault(node_id, set()).add(field)
    ordered = sorted(scores.items(), key=lambda item: (-item[1], item[0]))
    hits: list[KeywordHit] = []
    for node_id, raw_score in ordered[:resolved_limit]:
        hit_sources = tuple(field for field in _FIELDS if field in sources[node_id])
        hits.append(KeywordHit(node_id=node_id, raw_score=raw_score, hit_sources=hit_sources))
    return hits


def normalize_alias_text(text: str) -> str:
    """NFKC + case-fold + strip punctuation/space for the title-alias route."""

    if not isinstance(text, str):
        return ""
    normalized = unicodedata.normalize("NFKC", text).casefold()
    return "".join(
        ch
        for ch in normalized
        if not ch.isspace() and not unicodedata.category(ch).startswith(("P", "S"))
    )


def alias_keyword_hits(
    nodes: Iterable[Any], query: str
) -> list[KeywordHit]:
    """Title alias route: normalized title equality with a query clause/phrase.

    This complements FTS token matching (e.g. punctuation/full-width/case
    differences) without any external dictionary.  ``raw_score`` is left at
    0.0; callers fold alias-only hits into the keyword channel with the best
    available FTS score.
    """

    if not isinstance(query, str) or not query.strip():
        return []
    full = normalize_alias_text(query)
    # Full normalized query equality only: splitting on whitespace here would
    # make every word of a multi-word query an exact title alias and bypass the
    # FTS AND semantics of the keyword route.
    candidates: set[str] = {full} if full else set()
    if not candidates:
        return []
    hits: list[KeywordHit] = []
    for node in nodes:
        if getattr(node, "status", None) != "active":
            continue
        if normalize_alias_text(getattr(node, "title", "")) in candidates:
            hits.append(KeywordHit(node_id=node.id, raw_score=0.0, hit_sources=("title",)))
    hits.sort(key=lambda hit: hit.node_id)
    return hits


def semantic_candidates(
    conn: sqlite3.Connection,
    query_vector: Sequence[float],
    settings: RetrievalSettings,
) -> list[SemanticHit]:
    try:
        rows = conn.execute(
            "SELECT node_id, vector FROM node_vectors "
            "WHERE model_id = ? AND revision = ? AND precision = ? AND dim = ?",
            (
                settings.model_id,
                settings.model_revision,
                settings.model_precision,
                settings.model_dim,
            ),
        ).fetchall()
    except sqlite3.Error as exc:
        raise RetrievalError(
            "retrieval_unavailable",
            "vector index is unavailable",
            {"engine_code": type(exc).__name__},
        ) from exc
    hits: list[SemanticHit] = []
    for row in rows:
        try:
            stored = json.loads(row["vector"])
        except (TypeError, ValueError):
            continue
        similarity = cosine_similarity(list(query_vector), list(stored))
        if similarity is None or similarity < settings.min_similarity:
            continue
        hits.append(SemanticHit(node_id=str(row["node_id"]), similarity=similarity))
    hits.sort(key=lambda hit: (-hit.similarity, hit.node_id))
    return hits[: settings.candidate_top_k]


def pending_node_documents(
    conn: sqlite3.Connection, nodes: Sequence[Any], settings: RetrievalSettings
) -> list[tuple[str, str, str]]:
    """(node_id, document_text, source_hash) for nodes missing a current-model vector."""

    rows = {
        row["node_id"]: row
        for row in conn.execute("SELECT * FROM node_vectors").fetchall()
    }
    pending: list[tuple[str, str, str]] = []
    for node in eligible_nodes(nodes, settings):
        text = node_document_text(node)
        digest = sha256_hex(text)
        row = rows.get(node.id)
        if (
            row is not None
            and row["source_hash"] == digest
            and model_row_matches(row, settings)
        ):
            continue
        pending.append((node.id, text, digest))
    return pending


def store_node_vectors(
    conn: sqlite3.Connection,
    items: Sequence[tuple[str, str, Sequence[float]]],
    settings: RetrievalSettings,
    now_iso: str,
) -> None:
    for node_id, source_hash, vector in items:
        conn.execute(
            "INSERT INTO node_vectors(node_id, model_id, revision, precision, dim, source_hash, vector, updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?) "
            "ON CONFLICT(node_id) DO UPDATE SET model_id = excluded.model_id, revision = excluded.revision, "
            "precision = excluded.precision, dim = excluded.dim, source_hash = excluded.source_hash, "
            "vector = excluded.vector, updated_at = excluded.updated_at",
            (
                node_id,
                settings.model_id,
                settings.model_revision,
                settings.model_precision,
                settings.model_dim,
                source_hash,
                json.dumps(list(vector), ensure_ascii=False),
                now_iso,
            ),
        )


def pending_reference_documents(
    conn: sqlite3.Connection, nodes: Sequence[Any], settings: RetrievalSettings
) -> list[tuple[str, str, str, str]]:
    """(node_id, ref_id, reference_text, archive_sha256) for reference entries lacking vectors."""

    pending: list[tuple[str, str, str, str]] = []
    for node in eligible_nodes(nodes, settings):
        if not node.reference_text:
            continue
        archive_sha = sha256_hex(node.reference_text)
        for raw_pointer in node.reference_pointers:
            try:
                pointer = validate_pointer(raw_pointer)
                ref_id = build_original_index_ref(pointer)
            except RetrievalError:
                continue
            row = conn.execute(
                "SELECT * FROM reference_index WHERE node_id = ? AND id = ?",
                (node.id, ref_id),
            ).fetchone()
            if (
                row is not None
                and row["ref_sha256"] == archive_sha
                and row["vector"]
                and model_row_matches(row, settings)
            ):
                continue
            pending.append((node.id, ref_id, node.reference_text, archive_sha))
    return pending


def store_reference_vectors(
    conn: sqlite3.Connection,
    items: Sequence[tuple[str, str, str, Sequence[float]]],
    settings: RetrievalSettings,
    now_iso: str,
) -> None:
    for node_id, ref_id, archive_sha, vector in items:
        conn.execute(
            "UPDATE reference_index SET ref_sha256 = ?, model_id = ?, revision = ?, precision = ?, "
            "dim = ?, vector = ?, updated_at = ? WHERE node_id = ? AND id = ?",
            (
                archive_sha,
                settings.model_id,
                settings.model_revision,
                settings.model_precision,
                settings.model_dim,
                json.dumps(list(vector), ensure_ascii=False),
                now_iso,
                node_id,
                ref_id,
            ),
        )


# ---------------------------------------------------------------------------
# v5.1 time-mode helpers: read-only temporal metadata + recency scoring
# ---------------------------------------------------------------------------
_TEMPORAL_COLUMN_SQL = "SELECT id, valid_from, valid_until FROM nodes WHERE id IN ({})"


def parse_iso_timestamp(value: Any) -> datetime | None:
    if not isinstance(value, str) or not value.strip():
        return None
    text = value.strip()
    if text.endswith("Z") or text.endswith("z"):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _read_sidecar_temporal(sidecar_path: Any) -> dict[str, tuple[str | None, str | None]]:
    result: dict[str, tuple[str | None, str | None]] = {}
    if sidecar_path is None:
        return result
    path = Path(sidecar_path)
    try:
        if not path.is_file():
            return result
        data = path.read_bytes()
    except OSError:
        return result
    versions: dict[str, int] = {}
    for raw_line in data.splitlines(keepends=True):
        if not raw_line.endswith(b"\n"):
            continue
        try:
            payload = json.loads(raw_line.decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            continue
        if not isinstance(payload, dict):
            continue
        object_id = payload.get("object_id")
        if not isinstance(object_id, str) or not object_id:
            continue
        try:
            version = int(payload.get("meta_version", 0))
        except (TypeError, ValueError):
            version = 0
        if object_id in versions and version < versions[object_id]:
            continue
        versions[object_id] = version
        valid_from = payload.get("valid_from")
        valid_until = payload.get("valid_until")
        result[object_id] = (
            valid_from if isinstance(valid_from, str) else None,
            valid_until if isinstance(valid_until, str) else None,
        )
    return result


def load_node_temporal_fields(
    db_path: Any,
    sidecar_path: Any,
    node_ids: Sequence[str],
) -> dict[str, tuple[str | None, str | None]]:
    """Batch-read ``nodes.valid_from/valid_until`` (DB first, sidecar fallback).

    ``NodeRecord`` does not expose the 0003 additive columns yet; this helper
    reads them read-only in one query and falls back to the append-only
    ``node_meta.jsonl`` sidecar for nodes whose columns are NULL.  No storage
    writes happen here.
    """

    ids = [identifier for identifier in dict.fromkeys(node_ids) if isinstance(identifier, str)]
    result: dict[str, tuple[str | None, str | None]] = {}
    db_values: dict[str, tuple[str | None, str | None]] = {}
    if ids and db_path is not None:
        try:
            uri_path = Path(db_path).resolve().as_posix()
            conn = sqlite3.connect(f"file:{uri_path}?mode=ro", uri=True, timeout=5.0)
            try:
                for start in range(0, len(ids), 900):
                    chunk = ids[start : start + 900]
                    placeholders = ",".join("?" for _ in chunk)
                    rows = conn.execute(
                        _TEMPORAL_COLUMN_SQL.format(placeholders), chunk
                    ).fetchall()
                    for row in rows:
                        db_values[str(row[0])] = (
                            row[1] if isinstance(row[1], str) else None,
                            row[2] if isinstance(row[2], str) else None,
                        )
            finally:
                conn.close()
        except (sqlite3.Error, OSError):
            db_values = {}
    missing: list[str] = []
    for identifier in ids:
        valid_from, valid_until = db_values.get(identifier, (None, None))
        if valid_from is not None or valid_until is not None:
            result[identifier] = (valid_from, valid_until)
        else:
            missing.append(identifier)
    if missing:
        sidecar = _read_sidecar_temporal(sidecar_path)
        for identifier in missing:
            values = sidecar.get(identifier)
            if values is not None and (values[0] is not None or values[1] is not None):
                result[identifier] = values
    return result


def node_time_recency(
    node: Any,
    temporal: dict[str, tuple[str | None, str | None]],
    now: datetime,
    *,
    window_days: int,
    decay_per_day: float,
) -> tuple[float, bool]:
    """Return ``(recency, has_explicit_temporal_fields)`` for one node.

    ``valid_from`` (or ``created_at`` when absent/unparseable) anchors the age;
    ``valid_until`` in the past marks the node expired.  Nodes outside
    ``window_days`` or not yet valid have recency 0.  Recency is 1.0 for a
    fresh node and decays linearly by ``decay_per_day`` per day.  Time only
    affects ranking; it never mutates U/A/P or forgetting state.
    """

    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    else:
        now = now.astimezone(timezone.utc)
    valid_from_raw, valid_until_raw = temporal.get(
        getattr(node, "id", ""), (None, None)
    )
    explicit = valid_from_raw is not None or valid_until_raw is not None
    anchor = parse_iso_timestamp(valid_from_raw)
    if anchor is None:
        anchor = parse_iso_timestamp(getattr(node, "created_at", None))
    if anchor is None:
        return 1.0, explicit
    valid_until = parse_iso_timestamp(valid_until_raw)
    if valid_until is not None and valid_until < now:
        return 0.0, explicit
    if anchor > now:
        return 0.0, explicit
    age_days = (now - anchor).total_seconds() / 86400.0
    if age_days > float(window_days):
        return 0.0, explicit
    # Whole elapsed days: sub-day jitter never reorders otherwise equal hits.
    whole_days = int(age_days)
    recency = 1.0 - float(decay_per_day) * float(whole_days)
    if recency < 0.0:
        recency = 0.0
    if recency > 1.0:
        recency = 1.0
    return recency, explicit
