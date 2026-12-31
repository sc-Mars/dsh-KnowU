"""Keyword (FTS5/BM25) and semantic (vector) candidate generation over the derived cache."""

from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass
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
    conn: sqlite3.Connection, query: str, settings: RetrievalSettings
) -> list[KeywordHit]:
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
                (match, settings.candidate_top_k),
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
    for node_id, raw_score in ordered[: settings.candidate_top_k]:
        hit_sources = tuple(field for field in _FIELDS if field in sources[node_id])
        hits.append(KeywordHit(node_id=node_id, raw_score=raw_score, hit_sources=hit_sources))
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
