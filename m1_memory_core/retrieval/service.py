"""RetrievalService: V1 keyword+semantic search, two tiers, drill-down and feedback."""

from __future__ import annotations

import json
import secrets
import sqlite3
import threading
from collections import OrderedDict
from datetime import timezone
from pathlib import Path
from typing import Any, Mapping, Sequence

from ..storage import SystemClock
from .actions import (
    QueryAction,
    build_pending_envelope,
    insert_action,
    load_action,
    pending_count,
    pending_node_ids,
    register_exposure_receipt,
    register_pending,
    update_action_payload,
)
from .cache import (
    ACTION_PAYLOAD_SCHEMA,
    CACHE_FILE_NAME,
    DerivedCache,
    migrate_query_privacy_for_engine,
    query_fingerprint,
    sanitize_query_observation,
    term_fingerprint,
)
from .embeddings import EmbeddingRuntime
from .errors import RetrievalError
from .expansion import (
    is_anchor_node,
    normalize_expansion_result,
    split_recall_and_graph,
)
from .feedback import FeedbackProcessor
from .models import FullTierLinkRequest
from .query_opt import analyze_query, rrf_fuse
from .reference import ReferenceChain
from .routing import (
    node_scene_weight,
    policy_from_settings,
    resolve_fused_scenes,
    routing_metadata,
    scene_allowed,
)
from .search import (
    ANCHOR_PREFIX,
    KeywordHit,
    alias_keyword_hits,
    eligible_nodes,
    keyword_candidates,
    load_node_temporal_fields,
    node_time_recency,
    pending_node_documents,
    pending_reference_documents,
    semantic_candidates,
    store_node_vectors,
    store_reference_vectors,
    sync_fts_index,
)
from .settings import RetrievalSettings
from .structural import StructuralQueryService, StructuralSettings
from .supersede_chain import supersede_chain
from .text import (
    build_simple_tier,
    canonical_pointer,
    extract_terms,
    plan_reference_slice,
)

_FIELD_ORDER = ("title", "body", "reference_text")
_CHANNEL_ORDER = ("keyword", "semantic", "structural", "related", "supersede")
_MODE_ORDER = ("keyword", "semantic", "time", "structural", "related", "supersede")
_QUERY_OPT_LOG_NAME = "query-opt-observations.jsonl"
# Process-local query text is only kept for same-process full-tier drill
# side effects (T10 term writeback and P-link).  It is bounded by the action
# expiry (TTL) and by this LRU capacity, never serialized.
_QUERY_CONTEXT_MAX = 256

# v5.1.2 KU-PRD-C-6030: the M1 layer must not import M2 (foundation import
# direction; ``m2_memory_policy.terms.shell`` is not a public M1 entry), so the
# frozen ``term_shell`` predicate is mirrored here.  The canonical definition
# lives in ``m2_memory_policy.terms.shell.is_term_shell``; keep this an exact
# mirror (active + non-anchor + source_kind == "retrieval_event" + empty body
# after normalization) and check consistency in
# tests/m1_memory_core/test_termshell_order.py.
_TERM_SHELL_SOURCE_KIND = "retrieval_event"
_ANCHOR_ID_PREFIX = "anchor:v1:"
_FIELD_MISSING = object()


def _node_field(node: Any, key: str, default: Any = None) -> Any:
    if isinstance(node, Mapping):
        return node.get(key, default)
    return getattr(node, key, default)


def _is_term_shell_node(node: Any) -> bool:
    """Exact M1 mirror of ``m2_memory_policy.terms.shell.is_term_shell``.

    v5.1.2 E2a (T-1866): used only to place vocabulary shells after
    substantive cards; it never excludes a shell from the result set.
    """

    if node is None:
        return False
    node_id = _node_field(node, "id", _FIELD_MISSING)
    if node_id is _FIELD_MISSING:
        node_id = _node_field(node, "card_id", None)
    if isinstance(node_id, str) and node_id.startswith(_ANCHOR_ID_PREFIX):
        return False
    status = _node_field(node, "status", "active")
    if not isinstance(status, str) or status.strip().lower() != "active":
        return False
    source_kind = _node_field(node, "source_kind", "")
    if str(source_kind or "").strip().lower() != _TERM_SHELL_SOURCE_KIND:
        return False
    body = _node_field(node, "body", "")
    text = "" if body is None else str(body)
    return not text.strip()


def _order_substantive_before_shells(
    ordered: Sequence[tuple[str, Mapping[str, Any]]],
) -> list[tuple[str, Mapping[str, Any]]]:
    """Stable in-memory content-tier partition (substantive 0, term_shell 1).

    One pass over the already-sorted candidates, preserving the incoming
    ``(-score, node_id)`` order inside each tier.  Only the loaded candidate
    node fields are inspected: no score changes, no channel truncation changes
    and no extra DB reads.  Must run before ``ordered[:effective_top]`` so a
    shell can never displace a substantive card at any top_k.
    """

    substantive: list[tuple[str, Mapping[str, Any]]] = []
    shells: list[tuple[str, Mapping[str, Any]]] = []
    for item in ordered:
        entry = item[1]
        node = entry.get("node") if isinstance(entry, Mapping) else None
        if _is_term_shell_node(node):
            shells.append(item)
        else:
            substantive.append(item)
    return substantive + shells


class RetrievalService:
    def __init__(
        self,
        engine: Any,
        settings: RetrievalSettings,
        *,
        embedder: Any | None = None,
        host_reader: Any | None = None,
        feedback_port: Any | None = None,
        link_port: Any | None = None,
        clock: Any | None = None,
        related_port: Any | None = None,
        terms_port: Any | None = None,
        seed_port: Any | None = None,
        p_link_port: Any | None = None,
    ) -> None:
        self._engine = engine
        self._settings = settings
        self._clock = clock or SystemClock()
        self._cache = DerivedCache(
            engine.bank_dir / CACHE_FILE_NAME,
            engine.storage_limits.busy_timeout_ms,
        )
        self._embeddings = EmbeddingRuntime(settings, embedder, self._clock)
        self._reference = ReferenceChain(
            engine, settings, self._cache, host_reader, self._clock
        )
        self._feedback = FeedbackProcessor(
            self._cache, settings, self._clock, feedback_port
        )
        self._link_port = link_port
        self._related_port = related_port
        self._terms_port = terms_port
        self._seed_port = seed_port
        self._p_link_port = p_link_port
        self._structural = StructuralQueryService(
            engine,
            StructuralSettings(
                enabled=settings.structural_enabled,
                max_depth=settings.structural_max_depth,
                max_display_paths=settings.structural_max_display_paths,
                up_weight=settings.structural_up_weight,
                down_weight=settings.structural_down_weight,
            ),
        )
        self._query_opt_records: list[dict[str, Any]] = []
        self._query_contexts: OrderedDict[str, dict[str, Any]] = OrderedDict()
        self._query_context_lock = threading.Lock()
        self._query_context_limit = _QUERY_CONTEXT_MAX
        self._observations: dict[str, int] = {
            "degraded_queries": 0,
            "semantic_queries": 0,
            "backfill_failures": 0,
            "p_link_failures": 0,
            "feedback_failures": 0,
            "query_opt_shadow_queries": 0,
            "query_opt_active_queries": 0,
            "query_opt_log_failures": 0,
            "term_writeback_failures": 0,
            "strongest_path_p_link_failures": 0,
            "p_link_context_unavailable": 0,
            "term_writeback_context_unavailable": 0,
            "query_privacy_migration_failures": 0,
            "query_privacy_migrated_actions": 0,
            "query_privacy_migrated_observations": 0,
        }
        self._run_query_privacy_migration()

    # ------------------------------------------------------------------ diagnostics
    @property
    def cache_path(self) -> Any:
        return self._cache.path

    @property
    def settings(self) -> RetrievalSettings:
        return self._settings

    def observations(self) -> dict[str, Any]:
        summary: dict[str, Any] = dict(self._observations)
        summary["embedding_circuit_failures"] = self._embeddings.failures
        return summary

    def query_opt_observations(self) -> list[dict[str, Any]]:
        """Return the bounded in-memory query-opt shadow/active telemetry."""

        return [dict(item) for item in self._query_opt_records]

    # ------------------------------------------------------------------ internals
    def _now_ts(self) -> float:
        return self._clock.now().timestamp()

    def _open_cache(self) -> sqlite3.Connection:
        try:
            return self._cache.connect()
        except (sqlite3.Error, OSError) as exc:
            raise RetrievalError(
                "retrieval_unavailable",
                "derived retrieval index is unavailable",
                {"engine_code": type(exc).__name__},
            ) from exc

    # ------------------------------------------------------------------ query privacy
    def _run_query_privacy_migration(self) -> None:
        """Scrub legacy raw query artifacts once per first open (idempotent)."""

        try:
            summary = migrate_query_privacy_for_engine(
                self._engine,
                now_ts=self._now_ts(),
                on_legacy_action=self._adopt_legacy_query_context,
            )
        except Exception:  # noqa: BLE001 - migration failure never blocks startup
            self._observations["query_privacy_migration_failures"] += 1
            return
        cache_summary = summary.get("cache") or {}
        observation_summary = summary.get("observations") or {}
        migrated_actions = cache_summary.get("migrated_actions")
        if isinstance(migrated_actions, int) and migrated_actions > 0:
            self._observations["query_privacy_migrated_actions"] += migrated_actions
        migrated_lines = observation_summary.get("migrated_lines")
        if isinstance(migrated_lines, int) and migrated_lines > 0:
            self._observations["query_privacy_migrated_observations"] += migrated_lines
        if not summary.get("complete", False):
            self._observations["query_privacy_migration_failures"] += 1

    def _adopt_legacy_query_context(self, context: Mapping[str, Any]) -> None:
        query_id = context.get("query_id")
        query = context.get("query")
        if not isinstance(query_id, str) or not isinstance(query, str) or not query.strip():
            return
        self._remember_query_context(
            query_id,
            query,
            context.get("scene_id"),
            context.get("session_id"),
            float(context.get("expires_at") or 0.0),
        )

    def _prune_query_contexts_locked(self, now_ts: float) -> None:
        expired = [
            key
            for key, context in self._query_contexts.items()
            if float(context.get("expires_at") or 0.0) <= now_ts
        ]
        for key in expired:
            self._query_contexts.pop(key, None)

    def _remember_query_context(
        self,
        query_id: str,
        query: str,
        scene_id: Any,
        session_id: Any,
        expires_at: float,
    ) -> None:
        if not isinstance(query_id, str) or not query_id.strip():
            return
        now_ts = self._now_ts()
        if expires_at <= now_ts:
            return
        terms = tuple(extract_terms(query))
        with self._query_context_lock:
            self._prune_query_contexts_locked(now_ts)
            self._query_contexts.pop(query_id, None)
            self._query_contexts[query_id] = {
                "query": query,
                "terms": terms,
                "scene_id": scene_id,
                "session_id": session_id,
                "expires_at": float(expires_at),
            }
            limit = max(1, int(self._query_context_limit))
            while len(self._query_contexts) > limit:
                self._query_contexts.popitem(last=False)

    def _query_context(self, query_id: Any) -> dict[str, Any] | None:
        if not isinstance(query_id, str) or not query_id.strip():
            return None
        now_ts = self._now_ts()
        with self._query_context_lock:
            self._prune_query_contexts_locked(now_ts)
            context = self._query_contexts.get(query_id)
            if context is None:
                return None
            self._query_contexts.move_to_end(query_id)
            return dict(context)

    def _list_active_nodes(self, *, include_superseded: bool = False) -> list[Any]:
        try:
            nodes = list(self._engine.nodes.list(status="active"))
            if not include_superseded:
                superseded = {
                    edge.src_id
                    for edge in self._engine.edges.list(
                        edge_type="supersede", status="active"
                    )
                }
                nodes = [node for node in nodes if node.id not in superseded]
            return nodes
        except Exception as exc:  # noqa: BLE001 - store failure maps to retrieval_unavailable
            raise RetrievalError(
                "retrieval_unavailable",
                "memory store is unavailable",
                {"engine_code": type(exc).__name__},
            ) from exc

    def _sync_derived(
        self,
        connection: sqlite3.Connection,
        nodes: list[Any],
        now_iso: str,
        batch_size: int | None = None,
    ) -> None:
        try:
            with connection:
                sync_fts_index(connection, nodes, self._settings, batch_size=batch_size)
                self._reference.sync_index(
                    connection, nodes, now_iso, batch_size=batch_size
                )
        except RetrievalError:
            raise
        except (sqlite3.Error, OSError) as exc:
            raise RetrievalError(
                "retrieval_unavailable",
                "derived retrieval index is unavailable",
                {"engine_code": type(exc).__name__},
            ) from exc

    def _resolve_top_k(self, top_k: Any, query_id: str) -> int:
        if top_k is None:
            return self._settings.result_top_k
        if isinstance(top_k, bool) or not isinstance(top_k, int) or top_k < 1:
            raise RetrievalError(
                "invalid_argument",
                "top_k must be a positive integer",
                {"parameter": "top_k", "query_id": query_id},
            )
        if top_k > self._settings.max_result_top_k:
            raise RetrievalError(
                "invalid_argument",
                "top_k exceeds the configured safety limit",
                {
                    "parameter": "top_k",
                    "max_top_k": self._settings.max_result_top_k,
                    "query_id": query_id,
                },
            )
        return top_k

    def _backfill(self, connection: sqlite3.Connection, nodes: list[Any], now_iso: str) -> None:
        try:
            pending_nodes = pending_node_documents(connection, nodes, self._settings)
            pending_refs = pending_reference_documents(connection, nodes, self._settings)
            if not pending_nodes and not pending_refs:
                return
            budget = self._settings.backfill_batch_size
            chunk_size = self._settings.embed_batch_size
            node_batch = pending_nodes[:budget]
            node_items: list[tuple[str, str, list[float]]] = []
            for start in range(0, len(node_batch), chunk_size):
                chunk = node_batch[start : start + chunk_size]
                vectors = self._embeddings.embed_documents([item[1] for item in chunk])
                if vectors is None:
                    self._observations["backfill_failures"] += 1
                    break
                for (node_id, _text, digest), vector in zip(chunk, vectors):
                    node_items.append((node_id, digest, vector))
            remaining = budget - len(node_batch)
            ref_batch = pending_refs[:remaining] if remaining > 0 else []
            ref_items: list[tuple[str, str, str, list[float]]] = []
            for start in range(0, len(ref_batch), chunk_size):
                chunk = ref_batch[start : start + chunk_size]
                vectors = self._embeddings.embed_documents([item[2] for item in chunk])
                if vectors is None:
                    self._observations["backfill_failures"] += 1
                    break
                for (node_id, ref_id, _text, archive_sha), vector in zip(chunk, vectors):
                    ref_items.append((node_id, ref_id, archive_sha, vector))
            if node_items or ref_items:
                with connection:
                    store_node_vectors(connection, node_items, self._settings, now_iso)
                    store_reference_vectors(connection, ref_items, self._settings, now_iso)
        except Exception:  # noqa: BLE001 - vector backfill is best effort, never blocks queries
            self._observations["backfill_failures"] += 1

    # ------------------------------------------------------------------ query
    def query(
        self,
        scene_id: Any,
        query: Any,
        *,
        top_k: Any = None,
        include_superseded: Any = False,
        feedback: Any = None,
        session_id: Any = None,
        scene_scope: Any = None,
        read_only: bool = False,
    ) -> dict[str, Any]:
        # v5.1 T-1833 additive: read_only=True is the zero-side-effect audit mode used
        # by log_search (no query_id issued, no action, no T10 writeback, no P links).
        query_id = None if read_only else "qid_" + secrets.token_hex(16)
        try:
            if not isinstance(scene_id, str) or not scene_id.strip():
                raise RetrievalError("invalid_argument", "scene_id is required")
            if session_id is not None and (
                not isinstance(session_id, str) or not session_id.strip()
            ):
                raise RetrievalError("invalid_argument", "session_id must be a non-empty string")
            try:
                scene = self._engine.scenes.get(scene_id)
            except Exception as exc:  # noqa: BLE001
                raise RetrievalError(
                    "retrieval_unavailable",
                    "memory store is unavailable",
                    {"engine_code": type(exc).__name__},
                ) from exc
            if scene is None:
                raise RetrievalError(
                    "scene_not_found", "scene does not exist", {"scene_id": scene_id}
                )
            if not isinstance(query, str) or not query.strip():
                raise RetrievalError("invalid_query", "query must be a non-empty string")
            scope_ids: tuple[str, ...] | None = None
            if scene_scope is not None:
                if not isinstance(scene_scope, (list, tuple, set, frozenset)):
                    raise RetrievalError("invalid_argument", "scene_scope must be an array of scene ids")
                normalized_scope: list[str] = []
                for item in scene_scope:
                    if not isinstance(item, str) or not item.strip():
                        raise RetrievalError("invalid_argument", "scene_scope items must be non-empty strings")
                    if item.strip() not in normalized_scope:
                        normalized_scope.append(item.strip())
                if not normalized_scope:
                    raise RetrievalError("invalid_argument", "scene_scope must not be empty")
                scope_ids = tuple(normalized_scope)
            effective_top = self._resolve_top_k(top_k, query_id)
            include_old = bool(include_superseded)
            envelope = self._execute_query(
                query_id,
                scene_id,
                query,
                effective_top,
                session_id,
                include_superseded=include_old,
                scene_scope=scope_ids,
                read_only=bool(read_only),
            )
        except RetrievalError as exc:
            if query_id is not None:
                exc.details.setdefault("query_id", query_id)
            raise
        if feedback is not None:
            envelope["feedback_receipt"] = self._safe_feedback(feedback)
        return envelope

    def _keyword_hits_for_term(
        self,
        connection: sqlite3.Connection,
        term: str,
        eligible: Mapping[str, Any],
        settings: RetrievalSettings,
        limit: int,
    ) -> list[KeywordHit]:
        hits = keyword_candidates(connection, term, settings, limit=limit)
        by_id: dict[str, KeywordHit] = {hit.node_id: hit for hit in hits}
        max_raw = max((hit.raw_score for hit in hits), default=0.0)
        for alias_hit in alias_keyword_hits(eligible.values(), term):
            existing = by_id.get(alias_hit.node_id)
            if existing is not None:
                sources = tuple(
                    dict.fromkeys([*existing.hit_sources, *alias_hit.hit_sources])
                )
                by_id[alias_hit.node_id] = KeywordHit(
                    node_id=existing.node_id,
                    raw_score=existing.raw_score,
                    hit_sources=sources,
                )
            else:
                # Alias-only hits carry the best FTS score (or 1.0 when FTS had none)
                # so title alias equality is not drowned by BM25 scale differences.
                by_id[alias_hit.node_id] = KeywordHit(
                    node_id=alias_hit.node_id,
                    raw_score=max_raw if max_raw > 0.0 else 1.0,
                    hit_sources=alias_hit.hit_sources,
                )
        merged = sorted(by_id.values(), key=lambda hit: (-hit.raw_score, hit.node_id))
        return merged[:limit]

    def _multi_term_keyword_hits(
        self,
        connection: sqlite3.Connection,
        terms: Sequence[str],
        eligible: Mapping[str, Any],
        settings: RetrievalSettings,
    ) -> list[KeywordHit]:
        ranked_lists: list[list[str]] = []
        sources_map: dict[str, set[str]] = {}
        limit = settings.query_opt_per_term_top_k
        for term in terms:
            term_hits = self._keyword_hits_for_term(connection, term, eligible, settings, limit)
            ranked_lists.append([hit.node_id for hit in term_hits[:limit]])
            for hit in term_hits:
                sources_map.setdefault(hit.node_id, set()).update(hit.hit_sources)
        fused = rrf_fuse(ranked_lists, k=settings.rrf_k)
        fused = fused[: settings.candidate_top_k]
        if not fused:
            return []
        top_score = fused[0][1]
        result: list[KeywordHit] = []
        for node_id, score in fused:
            normalized = score / top_score if top_score > 0.0 else 0.0
            sources = tuple(
                field for field in _FIELD_ORDER if field in sources_map.get(node_id, set())
            )
            result.append(
                KeywordHit(node_id=node_id, raw_score=normalized, hit_sources=sources)
            )
        return result

    def _record_query_opt(
        self,
        query_id: str | None,
        analysis: Mapping[str, Any],
        *,
        mode: str,
        query: str,
    ) -> None:
        record = sanitize_query_observation(
            {
                "query_id": query_id,
                "mode": mode,
                "observed_at": self._clock.now().isoformat(),
                "elements": dict(analysis.get("elements") or {}),
                "rewrites": list(analysis.get("rewrites") or []),
                "terms": list(analysis.get("terms") or []),
            },
            query=query,
        )
        self._query_opt_records.append(record)
        if len(self._query_opt_records) > 200:
            del self._query_opt_records[:-200]
        if mode == "shadow":
            self._observations["query_opt_shadow_queries"] += 1
        else:
            self._observations["query_opt_active_queries"] += 1
        try:
            logs_dir = getattr(self._engine, "logs_dir", None)
            if logs_dir is not None:
                path = Path(logs_dir) / _QUERY_OPT_LOG_NAME
                with path.open("a", encoding="utf-8") as handle:
                    handle.write(
                        json.dumps(record, ensure_ascii=False, sort_keys=True) + "\n"
                    )
        except Exception:  # noqa: BLE001 - telemetry must never break retrieval
            self._observations["query_opt_log_failures"] += 1

    def _execute_query(
        self,
        query_id: str | None,
        scene_id: str,
        query: str,
        effective_top: int,
        session_id: str | None,
        *,
        include_superseded: bool = False,
        scene_scope: tuple[str, ...] | None = None,
        read_only: bool = False,
    ) -> dict[str, Any]:
        settings = self._settings
        now_dt = self._clock.now()
        if now_dt.tzinfo is None:
            now_dt_utc = now_dt.replace(tzinfo=timezone.utc)
        else:
            now_dt_utc = now_dt.astimezone(timezone.utc)
        now_iso = now_dt.isoformat()

        modes_requested: list[str] = []
        if settings.keyword_enabled:
            modes_requested.append("keyword")
        if settings.semantic_enabled:
            modes_requested.append("semantic")

        degraded = False
        degraded_reason: str | None = None
        semantic_vector: list[float] | None = None
        seed_port = self._seed_port
        if seed_port is None and settings.semantic_enabled:
            semantic_vector, degraded_reason = self._embeddings.query_vector(query)
            if semantic_vector is None:
                degraded = True
                degraded_reason = degraded_reason or "embedding_not_ready"
                self._observations["degraded_queries"] += 1
            else:
                self._observations["semantic_queries"] += 1

        route_policy = policy_from_settings(settings)
        fused_scene_ids = resolve_fused_scenes(scene_id, scene_scope, route_policy)
        nodes = self._list_active_nodes(
            include_superseded=bool(include_superseded)
            or settings.supersede_search_enabled
        )
        eligible = {node.id: node for node in eligible_nodes(nodes, settings)}
        connection = self._open_cache()
        try:
            self._sync_derived(connection, nodes, now_iso)

            # v5.1 multi-route seeds (T-1832): keyword / semantic / alias run in
            # parallel with per-route deadlines when a seed port is injected.
            seed_bundle: dict[str, Any] | None = None
            seed_degraded_routes: list[str] = []
            if seed_port is not None:
                if settings.semantic_enabled:
                    try:
                        self._backfill(connection, nodes, now_iso)
                    except Exception:  # noqa: BLE001 - backfill failures only degrade semantic
                        pass
                try:
                    gather_fn = getattr(seed_port, "gather", None)
                    if callable(gather_fn):
                        raw_bundle = gather_fn(query)
                    elif callable(seed_port):
                        raw_bundle = seed_port(query)
                    else:
                        raw_bundle = None
                    if isinstance(raw_bundle, Mapping):
                        seed_bundle = dict(raw_bundle)
                except Exception:  # noqa: BLE001 - seed faults degrade to legacy routes
                    seed_bundle = None
                if seed_bundle is not None:
                    routes = seed_bundle.get("routes")
                    sem_route = routes.get("semantic") if isinstance(routes, Mapping) else None
                    if (
                        settings.semantic_enabled
                        and isinstance(sem_route, Mapping)
                        and sem_route.get("degraded")
                        and not degraded
                    ):
                        degraded = True
                        degraded_reason = str(sem_route.get("error") or "semantic_route_unavailable")
                        self._observations["degraded_queries"] += 1
                    seed_degraded_routes = [
                        str(name)
                        for name in (seed_bundle.get("degraded_routes") or ())
                        if isinstance(name, str)
                    ]

            analysis: dict[str, Any] | None = None
            if settings.query_opt_enabled or settings.query_opt_observe:
                try:
                    analysis = analyze_query(
                        query,
                        extract_enabled=settings.query_opt_extract_enabled,
                        task_fields=settings.query_opt_task_fields,
                        max_rewrites=settings.query_opt_max_rewrites,
                        max_terms=settings.query_opt_max_terms,
                    )
                except Exception:  # noqa: BLE001 - optimization never breaks recall
                    analysis = None

            keyword_hits: list[KeywordHit] = []
            rrf_applied = False
            if settings.keyword_enabled:
                if settings.query_opt_enabled:
                    terms = list(analysis["terms"]) if analysis else [query]
                    keyword_hits = self._multi_term_keyword_hits(
                        connection, terms, eligible, settings
                    )
                    rrf_applied = True
                elif seed_bundle is None:
                    keyword_hits = self._keyword_hits_for_term(
                        connection,
                        query,
                        eligible,
                        settings,
                        settings.candidate_top_k,
                    )

            if analysis is not None and settings.query_opt_observe and not read_only:
                self._record_query_opt(
                    query_id,
                    analysis,
                    mode="active" if settings.query_opt_enabled else "shadow",
                    query=query,
                )

            semantic_hits = []
            if semantic_vector is not None:
                self._backfill(connection, nodes, now_iso)
                semantic_hits = semantic_candidates(connection, semantic_vector, settings)

            candidates: dict[str, dict[str, Any]] = {}

            def ensure_entry(
                node_id: str, node: Any | None = None
            ) -> dict[str, Any] | None:
                entry = candidates.get(node_id)
                if entry is not None:
                    return entry
                record = node if node is not None else eligible.get(node_id)
                if record is None:
                    return None
                if not scene_allowed(record.scene_id, fused_scene_ids):
                    return None
                entry = {
                    "node": record,
                    "keyword_norm": 0.0,
                    "similarity": None,
                    "structural_score": 0.0,
                    "structural_paths": [],
                    "related_score": 0.0,
                    "channels": [],
                    "sources": set(),
                    "supersede": None,
                    "chain_core": None,
                    "time_recency": 1.0,
                    "time_contribution": 0.0,
                }
                candidates[node_id] = entry
                return entry

            def add_channel(entry: dict[str, Any], channel: str) -> None:
                if channel not in entry["channels"]:
                    entry["channels"].append(channel)

            seed_modes: set[str] = set()
            if seed_bundle is not None:
                for seed in seed_bundle.get("seeds") or ():
                    if not isinstance(seed, Mapping):
                        continue
                    seed_node_id = seed.get("node_id")
                    if not isinstance(seed_node_id, str):
                        continue
                    seed_node = eligible.get(seed_node_id)
                    if seed_node is None:
                        continue
                    entry = ensure_entry(seed_node_id, seed_node)
                    if entry is None:
                        continue
                    raw_fields = seed.get("fields")
                    if isinstance(raw_fields, (list, tuple)):
                        entry["sources"].update(
                            field
                            for field in raw_fields
                            if isinstance(field, str) and field in _FIELD_ORDER
                        )
                    route_scores = seed.get("route_scores")
                    route_scores = route_scores if isinstance(route_scores, Mapping) else {}
                    keyword_score = route_scores.get("keyword")
                    if isinstance(keyword_score, (int, float)) and not isinstance(keyword_score, bool):
                        entry["keyword_norm"] = max(
                            entry["keyword_norm"], min(1.0, max(0.0, float(keyword_score)))
                        )
                        add_channel(entry, "keyword")
                        seed_modes.add("keyword")
                    alias_score = route_scores.get("alias")
                    if isinstance(alias_score, (int, float)) and not isinstance(alias_score, bool):
                        entry["keyword_norm"] = max(
                            entry["keyword_norm"], min(1.0, max(0.0, float(alias_score)))
                        )
                        entry["sources"].add("title")
                        add_channel(entry, "keyword")
                        seed_modes.add("alias")
                    semantic_score = route_scores.get("semantic")
                    if isinstance(semantic_score, (int, float)) and not isinstance(semantic_score, bool):
                        value = min(1.0, max(0.0, float(semantic_score)))
                        if entry["similarity"] is None or value > entry["similarity"]:
                            entry["similarity"] = value
                        add_channel(entry, "semantic")
                        seed_modes.add("semantic")

            max_raw = max((hit.raw_score for hit in keyword_hits), default=0.0)
            for hit in keyword_hits:
                node = eligible.get(hit.node_id)
                if node is None:
                    continue
                entry = ensure_entry(hit.node_id, node)
                if entry is None:
                    continue
                normalized = hit.raw_score / max_raw if max_raw > 0.0 else 1.0
                if normalized > entry["keyword_norm"]:
                    entry["keyword_norm"] = normalized
                add_channel(entry, "keyword")
                entry["sources"].update(hit.hit_sources)
            for hit in semantic_hits:
                node = eligible.get(hit.node_id)
                if node is None:
                    continue
                entry = ensure_entry(hit.node_id, node)
                if entry is None:
                    continue
                entry["similarity"] = hit.similarity
                add_channel(entry, "semantic")
                entry["sources"].add("title")
                if node.body:
                    entry["sources"].add("body")
                if node.reference_text:
                    entry["sources"].add("reference_text")

            def core_score(entry: Mapping[str, Any]) -> float:
                if entry.get("chain_core") is not None:
                    return float(entry["chain_core"])
                total = settings.keyword_weight * float(entry["keyword_norm"])
                if entry["similarity"] is not None:
                    total += settings.semantic_weight * float(entry["similarity"])
                total += settings.structural_weight * float(entry["structural_score"])
                total += float(entry["related_score"])
                return total

            # ---------- structural mode: structural edges only, up + down
            structural_used = False
            structural_degraded = False
            if settings.structural_enabled and candidates:
                seed_totals = {
                    node_id: core_score(entry) for node_id, entry in candidates.items()
                }
                max_seed = max(seed_totals.values(), default=0.0)
                seed_scores = {
                    node_id: (value / max_seed if max_seed > 0.0 else 0.0)
                    for node_id, value in seed_totals.items()
                }
                seed_order = sorted(
                    candidates,
                    key=lambda node_id: (-seed_scores.get(node_id, 0.0), node_id),
                )[: settings.candidate_top_k]
                for seed_id in seed_order:
                    for direction in ("up", "down"):
                        result = self._structural.query(
                            seed_id,
                            direction,
                            depth=None,
                            seed_scores=seed_scores,
                        )
                        if not isinstance(result, Mapping):
                            continue
                        if result.get("degraded"):
                            structural_degraded = True
                        for item in result.get("results") or ():
                            if not isinstance(item, Mapping):
                                continue
                            target_id = item.get("node_id")
                            if not isinstance(target_id, str):
                                continue
                            target_node = eligible.get(target_id)
                            if target_node is None:
                                # Anchor content may be excluded from recall while
                                # still having served as traversal intermediary.
                                continue
                            entry = ensure_entry(target_id, target_node)
                            if entry is None:
                                continue
                            score = float(item.get("score") or 0.0)
                            if score > entry["structural_score"]:
                                entry["structural_score"] = score
                            add_channel(entry, "structural")
                            entry["structural_paths"].append(
                                {
                                    "seed_node_id": seed_id,
                                    "direction": direction,
                                    "hop_count": int(item.get("hop_count") or 0),
                                    "coefficient": float(item.get("coefficient") or 0.0),
                                    "score": score,
                                    "node_ids": list(item.get("node_ids") or []),
                                    "edge_ids": list(item.get("edge_ids") or []),
                                    "chain": [
                                        dict(chain_item)
                                        for chain_item in item.get("chain") or []
                                    ],
                                    "chain_titles": list(item.get("chain_titles") or []),
                                    "relation_explanation": item.get(
                                        "relation_explanation"
                                    ),
                                }
                            )
                            structural_used = True
                for entry in candidates.values():
                    paths = entry.get("structural_paths") or []
                    if len(paths) > 1:
                        paths.sort(
                            key=lambda path: (
                                -float(path.get("score") or 0.0),
                                int(path.get("hop_count") or 0),
                                str(path.get("seed_node_id") or ""),
                                str(path.get("direction") or ""),
                            )
                        )
                        del paths[settings.structural_max_display_paths :]

            # ---------- related expansion port (T-1832 plugs in here)
            related_meta: dict[str, Any] | None = None
            related_used = False
            related_graph_nodes: list[Any] = []
            if self._related_port is not None and candidates:
                _recall_nodes, related_graph_nodes = split_recall_and_graph(
                    nodes, anchor_exclusion_enabled=settings.anchor_exclusion_enabled
                )
                seed_map = {
                    node_id: core_score(entry)
                    for node_id, entry in candidates.items()
                }
                try:
                    propagate = getattr(self._related_port, "propagate", None)
                    if callable(propagate):
                        raw_result = propagate(
                            query=query,
                            seeds=seed_map,
                            graph_nodes=related_graph_nodes,
                            anchor_exclusion_enabled=settings.anchor_exclusion_enabled,
                            query_id=query_id,
                        )
                    elif callable(self._related_port):
                        raw_result = self._related_port(
                            query=query,
                            seeds=seed_map,
                            graph_nodes=related_graph_nodes,
                            anchor_exclusion_enabled=settings.anchor_exclusion_enabled,
                            query_id=query_id,
                        )
                    else:
                        raw_result = None
                except Exception:  # noqa: BLE001 - expansion degrades, never breaks recall
                    raw_result = {"degraded": True}
                related_meta = normalize_expansion_result(raw_result)
                for candidate in related_meta["candidates"]:
                    node = eligible.get(candidate["node_id"])
                    if node is None:
                        continue
                    entry = ensure_entry(candidate["node_id"], node)
                    if entry is None:
                        continue
                    if candidate["score"] > entry["related_score"]:
                        entry["related_score"] = float(candidate["score"])
                    add_channel(entry, "related")
                    entry["sources"].update(candidate.get("sources") or ())
                    related_used = True

            # ---------- time mode: ranking only, never U/A/P or forgetting
            temporal: dict[str, tuple[str | None, str | None]] = {}
            if settings.time_enabled and candidates:
                try:
                    temporal = load_node_temporal_fields(
                        getattr(self._engine, "db_path", None),
                        getattr(
                            getattr(self._engine, "sidecar_files", None),
                            "node_meta_path",
                            None,
                        ),
                        list(candidates),
                    )
                except Exception:  # noqa: BLE001 - time mode degrades safely
                    temporal = {}

            explicit_time_any = False
            base_without_time: dict[str, float] = {}
            with_time: dict[str, float] = {}
            for node_id, entry in candidates.items():
                recency = 1.0
                if settings.time_enabled:
                    recency, explicit = node_time_recency(
                        entry["node"],
                        temporal,
                        now_dt_utc,
                        window_days=settings.time_window_days,
                        decay_per_day=settings.time_decay_per_day,
                    )
                    if explicit:
                        explicit_time_any = True
                entry["time_recency"] = recency
                entry["time_contribution"] = (
                    settings.time_weight * (recency - 1.0)
                    if settings.time_enabled
                    else 0.0
                )
                base = core_score(entry)
                base_without_time[node_id] = base
                with_time[node_id] = base + float(entry["time_contribution"])

            time_used = False
            if settings.time_enabled and settings.time_weight > 0.0 and candidates:
                any_time_effect = any(
                    abs(float(entry.get("time_contribution") or 0.0)) > 1e-15
                    for entry in candidates.values()
                )
                if explicit_time_any or any_time_effect:
                    time_used = True
                else:
                    order_without = sorted(
                        base_without_time,
                        key=lambda node_id: (-base_without_time[node_id], node_id),
                    )
                    order_with = sorted(
                        with_time, key=lambda node_id: (-with_time[node_id], node_id)
                    )
                    time_used = order_without != order_with

            # ---------- supersede chain search (storage direction old -> new)
            supersede_used = False
            supersede_truncated = False
            if settings.supersede_search_enabled and candidates:
                seed_order = sorted(
                    candidates,
                    key=lambda node_id: (
                        -with_time.get(node_id, core_score(candidates[node_id])),
                        node_id,
                    ),
                )[: settings.candidate_top_k]
                chain_collected: dict[str, dict[str, Any]] = {}
                for seed_id in seed_order:
                    try:
                        chain = supersede_chain(
                            self._engine,
                            seed_id,
                            "both",
                            settings.supersede_search_max_hops,
                        )
                    except Exception:  # noqa: BLE001 - chain read degrades safely
                        continue
                    if chain.get("truncated"):
                        supersede_truncated = True
                    seed_core = with_time.get(seed_id, core_score(candidates[seed_id]))
                    for target_id in chain.get("ordered") or ():
                        info = chain.get("nodes", {}).get(target_id)
                        if not isinstance(info, Mapping):
                            continue
                        hops = int(info.get("hop") or 0)
                        if hops < 1:
                            continue
                        candidate_score = float(seed_core) / (1.0 + float(hops))
                        existing = chain_collected.get(target_id)
                        if (
                            existing is None
                            or hops < existing["hops"]
                            or (
                                hops == existing["hops"]
                                and candidate_score > existing["score"]
                            )
                        ):
                            chain_collected[target_id] = {
                                "hops": hops,
                                "path": list(info.get("path") or [seed_id, target_id]),
                                "score": candidate_score,
                                "seed_node_id": seed_id,
                            }
                for target_id in sorted(
                    chain_collected,
                    key=lambda node_id: (chain_collected[node_id]["hops"], node_id),
                ):
                    chain_info = chain_collected[target_id]
                    try:
                        node = self._engine.nodes.get(target_id)
                    except Exception:  # noqa: BLE001
                        node = None
                    if node is None:
                        continue
                    if settings.anchor_exclusion_enabled and is_anchor_node(node):
                        continue
                    if not scene_allowed(
                        getattr(node, "scene_id", None), fused_scene_ids
                    ):
                        continue
                    entry = candidates.get(target_id)
                    if entry is None:
                        entry = {
                            "node": node,
                            "keyword_norm": 0.0,
                            "similarity": None,
                            "structural_score": 0.0,
                            "structural_paths": [],
                            "related_score": 0.0,
                            "channels": [],
                            "sources": set(),
                            "supersede": None,
                            "chain_core": float(chain_info["score"]),
                            "time_recency": 1.0,
                            "time_contribution": 0.0,
                        }
                        candidates[target_id] = entry
                    add_channel(entry, "supersede")
                    if (
                        entry.get("supersede") is None
                        or chain_info["hops"] < entry["supersede"]["hops"]
                    ):
                        entry["supersede"] = chain_info
                    supersede_used = True

            used_modes = set()
            if settings.keyword_enabled:
                used_modes.add("keyword")
            if semantic_vector is not None or (
                settings.semantic_enabled and "semantic" in seed_modes
            ):
                used_modes.add("semantic")
            if time_used:
                used_modes.add("time")
            if structural_used:
                used_modes.add("structural")
            if related_used:
                used_modes.add("related")
            if supersede_used:
                used_modes.add("supersede")
            modes_used = [mode for mode in _MODE_ORDER if mode in used_modes]

            for entry in candidates.values():
                base_core = core_score(entry)
                time_contribution = float(entry.get("time_contribution") or 0.0)
                fusion_score = base_core + time_contribution
                routing_factor = node_scene_weight(
                    getattr(entry["node"], "scene_id", None),
                    scene_id,
                    fused_scene_ids,
                    route_policy,
                )
                entry["routing_factor"] = routing_factor
                entry["score"] = fusion_score * routing_factor
                is_chain_only = entry.get("chain_core") is not None
                entry["components"] = {
                    "keyword": (
                        0.0
                        if is_chain_only
                        else settings.keyword_weight * float(entry["keyword_norm"])
                    ),
                    "semantic": (
                        0.0
                        if is_chain_only or entry["similarity"] is None
                        else settings.semantic_weight * float(entry["similarity"])
                    ),
                    "time": time_contribution,
                    "structural": (
                        0.0
                        if is_chain_only
                        else settings.structural_weight
                        * float(entry["structural_score"])
                    ),
                    "related": 0.0 if is_chain_only else float(entry["related_score"]),
                    "fusion": entry["score"],
                }
                entry["channels"] = [
                    channel
                    for channel in _CHANNEL_ORDER
                    if channel in entry["channels"]
                ]
                entry["sources"] = [
                    field for field in _FIELD_ORDER if field in entry["sources"]
                ]

            ordered = sorted(
                candidates.items(),
                key=lambda item: (-float(item[1]["score"]), item[0]),
            )
            # v5.1.2 KU-PRD-C-6030: stable content-tier partition (substantive
            # first, term_shell last; original order kept inside each tier) on
            # the already-loaded candidate nodes, BEFORE the top_k slice below.
            ordered = _order_substantive_before_shells(ordered)
            matches: list[dict[str, Any]] = []
            match_meta: dict[str, dict[str, Any]] = {}
            for node_id, entry in ordered[:effective_top]:
                node = entry["node"]
                if node.reference_text:
                    source_field, source_text = "reference_text", node.reference_text
                elif node.body:
                    source_field, source_text = "body", node.body
                else:
                    source_field, source_text = "title", node.title
                simple_tier = build_simple_tier(
                    text=source_text,
                    source_field=source_field,
                    channels=entry["channels"],
                    head=settings.snippet_head_chars,
                    tail=settings.snippet_tail_chars,
                )
                match_item: dict[str, Any] = {
                    "node_id": node.id,
                    "title": node.title,
                    "score": entry["score"],
                    "hit_channels": list(entry["channels"]),
                    "hit_sources": list(entry["sources"]),
                    "reference_pointers": [
                        dict(pointer) for pointer in node.reference_pointers
                    ],
                    "simple_tier": simple_tier,
                    "has_body": bool(node.body),
                    "has_reference_text": node.reference_text is not None,
                    "source_layer": "memory",
                    "score_components": dict(entry["components"]),
                }
                meta: dict[str, Any] = {
                    "score": entry["score"],
                    "hit_channels": list(entry["channels"]),
                    "hit_sources": list(entry["sources"]),
                    "score_components": dict(entry["components"]),
                }
                if entry.get("structural_paths"):
                    match_item["structural_paths"] = [
                        dict(path) for path in entry["structural_paths"]
                    ]
                    meta["structural_paths"] = [
                        dict(path) for path in entry["structural_paths"]
                    ]
                if settings.supersede_search_enabled:
                    supersede_info = entry.get("supersede")
                    hops = (
                        int(supersede_info["hops"])
                        if isinstance(supersede_info, Mapping)
                        else 0
                    )
                    path = (
                        list(supersede_info["path"])
                        if isinstance(supersede_info, Mapping)
                        else [node.id]
                    )
                    match_item["supersede_hops"] = hops
                    match_item["supersede_path"] = path
                    meta["supersede_hops"] = hops
                    meta["supersede_path"] = list(path)
                matches.append(match_item)
                match_meta[node.id] = meta

            empty = not matches
            term_writeback = None
            if not empty and self._terms_port is not None and not read_only:
                term_writeback = self._safe_term_writeback(
                    query_id=query_id,
                    scene_id=scene_id,
                    query=query,
                    result_node_ids=[item["node_id"] for item in matches],
                    round_kind="first",
                    session_id=session_id,
                )
            seed_routing_meta: dict[str, Any] | None = None
            if seed_bundle is not None:
                routes_meta: dict[str, Any] = {}
                raw_routes = seed_bundle.get("routes")
                if isinstance(raw_routes, Mapping):
                    for route_name, route_info in raw_routes.items():
                        if isinstance(route_info, Mapping):
                            routes_meta[str(route_name)] = {
                                "enabled": bool(route_info.get("enabled")),
                                "status": route_info.get("status"),
                                "count": int(route_info.get("count") or 0),
                                "degraded": bool(route_info.get("degraded")),
                            }
                seed_routing_meta = {
                    "routes": routes_meta,
                    "degraded_routes": list(seed_degraded_routes),
                    "truncated": bool(seed_bundle.get("truncated")),
                    "total_candidates_before_truncate": int(
                        seed_bundle.get("total_candidates_before_truncate") or 0
                    ),
                }
            envelope: dict[str, Any] = {
                "query_id": query_id,
                "scene_id": scene_id,
                "empty": empty,
                "retrieval": {
                    "modes_requested": modes_requested,
                    "modes_used": modes_used,
                    "degraded": degraded,
                    "degraded_level": (
                        related_meta.get("degraded_level", "L0")
                        if related_meta is not None
                        else "L0"
                    ),
                    "degraded_from": (
                        (["semantic"] if degraded else [])
                        + (["structural"] if structural_degraded else [])
                        + [
                            route_name
                            for route_name in seed_degraded_routes
                            if route_name != "semantic"
                        ]
                    ),
                    "degraded_reason_code": degraded_reason,
                    "top_k": effective_top,
                    "result_top_k": effective_top,
                    "candidate_top_k": settings.candidate_top_k,
                    "supersede_search_enabled": settings.supersede_search_enabled,
                    "scene_routing": routing_metadata(
                        route_policy, scene_id, fused_scene_ids, scene_scope
                    ),
                    "query_opt": {
                        "enabled": settings.query_opt_enabled,
                        "observe": settings.query_opt_observe,
                        "rrf_applied": rrf_applied,
                    },
                },
                "matches": matches,
                "pending_related": 0,
            }
            if seed_routing_meta is not None:
                envelope["retrieval"]["seed_routing"] = seed_routing_meta
            if term_writeback is not None:
                envelope["retrieval"]["term_writeback"] = term_writeback
            if related_meta is not None and related_meta.get("assoc") is not None:
                envelope["retrieval"]["assoc"] = dict(related_meta["assoc"])
            if settings.supersede_search_enabled:
                envelope["retrieval"]["truncated"] = supersede_truncated
                envelope["retrieval"]["supersede_max_hops"] = (
                    settings.supersede_search_max_hops
                )
            if scene_scope is not None:
                envelope["scene_ids"] = (
                    list(fused_scene_ids)
                    if fused_scene_ids is not None
                    else list(scene_scope)
                )
            strongest_paths = []
            if isinstance(related_meta, Mapping):
                strongest_paths = [
                    path
                    for path in (related_meta.get("strongest_paths") or ())
                    if isinstance(path, (Mapping, list, tuple))
                ]
            strongest_path_links: dict[str, Any] | None = None
            if (
                not read_only
                and self._p_link_port is not None
                and strongest_paths
                and isinstance(term_writeback, Mapping)
            ):
                term_node_ids = [
                    term
                    for term in (term_writeback.get("node_ids") or ())
                    if isinstance(term, str) and term
                ]
                if term_node_ids:
                    try:
                        hook = getattr(self._p_link_port, "apply_strongest_paths", None)
                        receipt: Any = None
                        if callable(hook):
                            receipt = hook(
                                query_id=query_id,
                                paths=strongest_paths,
                                query_term_node_ids=term_node_ids,
                                result_node_ids=[item["node_id"] for item in matches],
                            )
                        elif callable(self._p_link_port):
                            receipt = self._p_link_port(
                                query_id=query_id,
                                paths=strongest_paths,
                                query_term_node_ids=term_node_ids,
                                result_node_ids=[item["node_id"] for item in matches],
                            )
                        if isinstance(receipt, Mapping):
                            strongest_path_links = {
                                "links_created": int(receipt.get("links_created") or 0),
                                "links_strengthened": int(receipt.get("links_strengthened") or 0),
                                "source": receipt.get("source"),
                            }
                    except Exception:  # noqa: BLE001 - P link failures never fail retrieval
                        self._observations["strongest_path_p_link_failures"] += 1
                        strongest_path_links = {
                            "error": True,
                            "reason": "strongest_path_p_links_failed",
                        }
            if strongest_path_links is not None:
                envelope["retrieval"]["strongest_path_links"] = strongest_path_links
            if empty:
                envelope["message"] = "未找到匹配记忆"
                envelope["message_code"] = "no_matching_memory"
            if not read_only:
                exposure_ids = [item["node_id"] for item in matches][
                    : settings.exposure_max_ids
                ]
                query_terms = list(extract_terms(query))
                action = QueryAction(
                    query_id=query_id,
                    scene_id=scene_id,
                    session_id=session_id,
                    created_at=now_dt.timestamp(),
                    expires_at=now_dt.timestamp() + settings.action_window_seconds,
                    payload={
                        "payload_schema": ACTION_PAYLOAD_SCHEMA,
                        "query_fingerprint": query_fingerprint(query),
                        "query_terms_count": len(query_terms),
                        "query_terms_fingerprints": [
                            term_fingerprint(term) for term in query_terms
                        ],
                        "modes_requested": modes_requested,
                        "modes_used": modes_used,
                        "degraded": degraded,
                        "degraded_level": envelope["retrieval"]["degraded_level"],
                        "degraded_from": envelope["retrieval"]["degraded_from"],
                        "degraded_reason_code": degraded_reason,
                        "top_k": effective_top,
                        "matches": match_meta,
                        "exposure_ids": exposure_ids,
                        "p_link_requested": [],
                    },
                )
                with connection:
                    insert_action(connection, action)
                self._remember_query_context(
                    query_id,
                    query,
                    scene_id,
                    session_id,
                    action.expires_at,
                )
            return envelope
        except RetrievalError:
            raise
        except (sqlite3.Error, OSError) as exc:
            raise RetrievalError(
                "retrieval_unavailable",
                "derived retrieval index is unavailable",
                {"engine_code": type(exc).__name__},
            ) from exc
        finally:
            connection.close()

    def _safe_feedback(self, feedback: Any) -> dict[str, Any]:
        try:
            receipt = self._feedback.process(feedback)
            if not receipt.get("ok"):
                self._observations["feedback_failures"] += 1
            return receipt
        except RetrievalError as exc:
            self._observations["feedback_failures"] += 1
            error_code = exc.code
            error_details = dict(exc.details)
        except Exception:  # noqa: BLE001 - piggyback feedback never fails retrieval
            self._observations["feedback_failures"] += 1
            error_code = "feedback_failed"
            error_details = {}
        pending_value = 0
        if isinstance(feedback, Mapping) and isinstance(feedback.get("query_id"), str):
            try:
                connection = self._cache.connect()
                try:
                    action = load_action(connection, feedback["query_id"])
                    if action is not None:
                        pending_value = pending_count(
                            connection,
                            action.query_id,
                            self._now_ts(),
                            self._settings.pending_window_seconds,
                        )
                finally:
                    connection.close()
            except Exception:  # noqa: BLE001
                pending_value = 0
        receipt = {
            "ok": False,
            "applied": False,
            "recorded": {"used": 0, "unused": 0, "rejected": 0},
            "skipped": list(error_details.get("skipped") or []),
            "nodes_touched": 0,
            "edges_strengthened": 0,
            "edges_weakened": 0,
            "observe_only": False,
            "error_code": error_code,
            "duplicate": False,
            "idempotent_replay": False,
            "pending_feedback": {"count": pending_value},
        }
        if error_details:
            receipt["details"] = error_details
        return receipt

    def _safe_term_writeback(
        self,
        *,
        query_id: str,
        scene_id: str | None,
        query: str,
        result_node_ids: Sequence[str],
        round_kind: str,
        session_id: str | None = None,
    ) -> dict[str, Any]:
        """T10 additive hook: term write-back failure never fails retrieval."""

        request = {
            "query_id": query_id,
            "scene_id": scene_id,
            "query": query,
            "result_node_ids": list(result_node_ids),
            "round_kind": round_kind,
            "query_round_id": f"{query_id}:{round_kind}",
            "session_id": session_id,
        }
        try:
            callback = getattr(self._terms_port, "request_writeback", None)
            if not callable(callback):
                raise TypeError("terms_port must provide request_writeback(request)")
            receipt = callback(request)
            if isinstance(receipt, Mapping):
                return dict(receipt)
            return {"enabled": True, "result": receipt}
        except Exception as exc:  # noqa: BLE001 - piggyback write-back never fails retrieval
            self._observations["term_writeback_failures"] += 1
            return {
                "enabled": True,
                "skipped": True,
                "reason": "term_writeback_failed",
                "error": {
                    "code": getattr(exc, "code", "term_writeback_failed"),
                    "type": type(exc).__name__,
                    "message": str(exc)[:200],
                },
            }

    # ------------------------------------------------------------------ drill-down / detail
    def read_node(
        self,
        node_id: Any,
        *,
        query_id: Any = None,
        scene_id: Any = None,
        pointer: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        if not isinstance(node_id, str) or not node_id.strip():
            raise RetrievalError("node_id_required", "node_id is required")
        connection: sqlite3.Connection | None = None
        try:
            action: QueryAction | None = None
            if query_id is not None:
                if not isinstance(query_id, str) or not query_id.strip():
                    raise RetrievalError("query_id_required", "query_id must be a non-empty string")
                connection = self._open_cache()
                action = load_action(connection, query_id)
                if action is None:
                    raise RetrievalError(
                        "query_id_not_found", "query_id is unknown", {"query_id": query_id}
                    )
                if self._now_ts() >= action.expires_at:
                    raise RetrievalError(
                        "query_id_expired", "query_id is expired", {"query_id": query_id}
                    )
                if scene_id is not None and scene_id != action.scene_id:
                    raise RetrievalError(
                        "feedback_receipt_mismatch",
                        "scene_id does not match the retrieval action",
                        {"query_id": query_id},
                    )
            try:
                node = self._engine.nodes.get(node_id)
            except Exception as exc:  # noqa: BLE001 - store failure maps to retrieval_unavailable
                raise RetrievalError(
                    "retrieval_unavailable",
                    "memory store is unavailable",
                    {"engine_code": type(exc).__name__},
                ) from exc
            exposed_archived = (
                node is not None
                and node.status == "archived"
                and self._settings.supersede_search_enabled
                and action is not None
                and action.match_meta(node_id) is not None
            )
            if (
                node is None
                or (node.status != "active" and not exposed_archived)
                or (
                    self._settings.anchor_exclusion_enabled
                    and node.id.startswith(ANCHOR_PREFIX)
                )
            ):
                raise RetrievalError(
                    "node_not_found",
                    "node does not exist, is archived, or is excluded",
                    {"node_id": node_id},
                )
            reference_result: dict[str, Any] | None = None
            if node.reference_text is not None:
                reference_result = self._reference.verify_and_read(node_id, pointer=pointer)
            elif pointer is not None:
                raise RetrievalError(
                    "reference_not_attached", "node has no reference_text", {"node_id": node_id}
                )
            now_ts = self._now_ts()
            in_exposure = action is not None and node_id in action.exposure_ids()
            pending_rows: list[str] = []
            if action is not None:
                assert connection is not None
                with connection:
                    if in_exposure:
                        register_pending(connection, action.query_id, node_id, now_ts)
                        if (
                            node_id not in action.exposure_ids()
                            and len(action.exposure_ids())
                            < self._settings.exposure_max_ids
                        ):
                            action.payload["exposure_ids"] = [
                                *action.exposure_ids(),
                                node_id,
                            ]
                            update_action_payload(connection, action)
                pending_rows = pending_node_ids(
                    connection,
                    action.query_id,
                    now_ts,
                    self._settings.pending_window_seconds,
                )
            pending_envelope = build_pending_envelope(
                pending_rows, self._settings.hint_max_pending
            )
            background = (
                self._reference.build_background(reference_result["pointer"])
                if reference_result is not None
                else None
            )
            p_link_degraded: dict[str, Any] | None = None
            if (
                action is not None
                and in_exposure
                and node.reference_text is not None
                and self._link_port is not None
            ):
                requested = list(action.payload.get("p_link_requested") or [])
                if node_id not in requested:
                    context = self._query_context(action.query_id)
                    if context is None:
                        self._observations["p_link_context_unavailable"] += 1
                        p_link_degraded = {
                            "enabled": True,
                            "skipped": True,
                            "reason": "query_context_unavailable",
                        }
                    else:
                        try:
                            self._link_port.request_p_link(
                                FullTierLinkRequest(
                                    query_id=action.query_id,
                                    scene_id=action.scene_id,
                                    source_text_node_id=node.id,
                                    keyword_terms=tuple(context.get("terms") or ()),
                                )
                            )
                            action.payload["p_link_requested"] = [*requested, node_id]
                            assert connection is not None
                            with connection:
                                update_action_payload(connection, action)
                        except Exception:  # noqa: BLE001 - P-link failure never blocks full tier
                            self._observations["p_link_failures"] += 1
            term_writeback = None
            if action is not None and in_exposure and self._terms_port is not None:
                context = self._query_context(action.query_id)
                if context is None:
                    self._observations["term_writeback_context_unavailable"] += 1
                    term_writeback = {
                        "enabled": True,
                        "skipped": True,
                        "reason": "query_context_unavailable",
                    }
                else:
                    term_writeback = self._safe_term_writeback(
                        query_id=action.query_id,
                        scene_id=action.scene_id,
                        query=str(context.get("query") or ""),
                        result_node_ids=[node.id],
                        round_kind="full",
                        session_id=action.session_id,
                    )
            content: dict[str, Any] = {
                "body": node.body,
                "reference_text": (
                    reference_result["reference_text"]
                    if reference_result is not None
                    else None
                ),
                "reference_pointers": (
                    [canonical_pointer(item) for item in node.reference_pointers]
                    if node.reference_text is not None
                    else []
                ),
                "original_index_refs": list(node.original_index_refs),
            }
            response: dict[str, Any] = {
                "query_id": action.query_id if action is not None else None,
                "node_id": node.id,
                "retrieval_tier": "full",
                "revision": node.revision,
                "title": node.title,
                "content": content,
                "user_original_dialogue_background": background,
                "pending_feedback": pending_envelope,
            }
            if term_writeback is not None:
                response["term_writeback"] = term_writeback
            if p_link_degraded is not None:
                response["p_link"] = p_link_degraded
            if action is not None:
                meta = action.match_meta(node_id)
                if meta is not None:
                    response["score"] = meta.get("score")
                    response["hit_channels"] = list(meta.get("hit_channels") or [])
                    response["hit_sources"] = list(meta.get("hit_sources") or [])
                    if isinstance(meta.get("score_components"), Mapping):
                        response["score_components"] = dict(meta["score_components"])
                    if isinstance(meta.get("structural_paths"), list):
                        response["structural_paths"] = [
                            dict(item)
                            for item in meta["structural_paths"]
                            if isinstance(item, Mapping)
                        ]
                    if "supersede_hops" in meta:
                        response["supersede_hops"] = meta.get("supersede_hops")
                        response["supersede_path"] = list(
                            meta.get("supersede_path") or []
                        )
            return response
        finally:
            if connection is not None:
                connection.close()

    # ------------------------------------------------------------------ reference API
    def attach_reference_text(
        self,
        node_id: str,
        text: str,
        pointers: Any,
        expected_revision: int,
        ctx: Any,
    ) -> Any:
        return self._reference.attach(node_id, text, pointers, expected_revision, ctx)

    def verify_and_read(
        self,
        node_id: str,
        pointer: Mapping[str, Any] | None = None,
        expected_revision: int | None = None,
    ) -> dict[str, Any]:
        return self._reference.verify_and_read(
            node_id, pointer=pointer, expected_revision=expected_revision
        )

    def plan_reference_slice(
        self,
        host_text: str,
        *,
        start: int = 0,
        max_chars: int | None = None,
        prefer_natural_boundary: bool | None = None,
    ) -> dict[str, Any]:
        return plan_reference_slice(
            host_text,
            start=start,
            max_chars=(
                self._settings.reference_slice_max_chars
                if max_chars is None
                else max_chars
            ),
            prefer_natural_boundary=(
                self._settings.prefer_natural_boundary
                if prefer_natural_boundary is None
                else prefer_natural_boundary
            ),
        )

    # ------------------------------------------------------------------ index rebuild
    def rebuild_indexes(self, *, include_vectors: bool = False) -> dict[str, int]:
        nodes = self._list_active_nodes()
        connection = self._open_cache()
        try:
            try:
                with connection:
                    connection.execute("DELETE FROM doc_fts")
                    connection.execute("DELETE FROM doc_state")
                    connection.execute("DELETE FROM reference_index")
                    if include_vectors:
                        connection.execute("DELETE FROM node_vectors")
            except sqlite3.Error as exc:
                raise RetrievalError(
                    "retrieval_unavailable",
                    "derived retrieval index is unavailable",
                    {"engine_code": type(exc).__name__},
                ) from exc
            self._sync_derived(
                connection,
                nodes,
                self._clock.now().isoformat(),
                batch_size=self._settings.rebuild_batch_size,
            )
            fts_rows = int(
                connection.execute("SELECT COUNT(*) FROM doc_state").fetchone()[0]
            )
            reference_rows = int(
                connection.execute("SELECT COUNT(*) FROM reference_index").fetchone()[0]
            )
            return {"fts_rows": fts_rows, "reference_rows": reference_rows}
        finally:
            connection.close()

    # ------------------------------------------------------------------ feedback APIs
    def submit_feedback(
        self,
        request: Mapping[str, Any],
        *,
        server_session_id: str | None = None,
    ) -> dict[str, Any]:
        return self._feedback.process(request, server_session_id=server_session_id)

    def register_receipt(self, rcpt: str, query_id: str) -> dict[str, Any]:
        if not isinstance(rcpt, str) or not rcpt.strip():
            raise RetrievalError("invalid_argument", "rcpt must be a non-empty string")
        if not isinstance(query_id, str) or not query_id.strip():
            raise RetrievalError("query_id_required", "query_id must be a non-empty string")
        connection = self._open_cache()
        try:
            action = load_action(connection, query_id)
            if action is None:
                raise RetrievalError(
                    "query_id_not_found", "query_id is unknown", {"query_id": query_id}
                )
            if self._now_ts() >= action.expires_at:
                raise RetrievalError(
                    "query_id_expired", "query_id is expired", {"query_id": query_id}
                )
            with connection:
                register_exposure_receipt(connection, rcpt=rcpt, action=action)
            return {
                "rcpt": rcpt,
                "query_id": action.query_id,
                "scene_id": action.scene_id,
                "expires_at": action.expires_at,
            }
        finally:
            connection.close()

    def get_pending_feedback(
        self,
        *,
        query_id: str | None = None,
        scene_id: str | None = None,
        session_id: str | None = None,
    ) -> dict[str, Any]:
        if not self._settings.counter_query_enabled:
            raise RetrievalError(
                "forbidden",
                "pending feedback counter query is disabled",
                {"parameter": "search.feedback.counter_query_enabled"},
            )
        now_ts = self._now_ts()
        connection = self._open_cache()
        try:
            if query_id is not None:
                action = load_action(connection, query_id)
                if action is None:
                    raise RetrievalError(
                        "query_id_not_found", "query_id is unknown", {"query_id": query_id}
                    )
                if now_ts >= action.expires_at:
                    raise RetrievalError(
                        "query_id_expired", "query_id is expired", {"query_id": query_id}
                    )
                if scene_id is not None and scene_id != action.scene_id:
                    raise RetrievalError(
                        "feedback_receipt_mismatch",
                        "scene_id does not match the retrieval action",
                        {"query_id": query_id},
                    )
                if (
                    session_id is not None
                    and action.session_id
                    and session_id != action.session_id
                ):
                    rows: list[str] = []
                else:
                    rows = pending_node_ids(
                        connection,
                        action.query_id,
                        now_ts,
                        self._settings.pending_window_seconds,
                    )
                envelope = build_pending_envelope(
                    rows, self._settings.hint_max_pending
                )
                envelope["query_id"] = action.query_id
                envelope["scene_id"] = action.scene_id
                return envelope
            if scene_id is None:
                raise RetrievalError(
                    "invalid_argument", "query_id or scene_id is required"
                )
            action_rows = connection.execute(
                "SELECT query_id, session_id, expires_at FROM query_actions WHERE scene_id = ?",
                (scene_id,),
            ).fetchall()
            ordered: list[str] = []
            seen: set[str] = set()
            for row in action_rows:
                if float(row["expires_at"]) <= now_ts:
                    continue
                if (
                    session_id is not None
                    and row["session_id"] is not None
                    and row["session_id"] != session_id
                ):
                    continue
                for node_id in pending_node_ids(
                    connection,
                    str(row["query_id"]),
                    now_ts,
                    self._settings.pending_window_seconds,
                ):
                    if node_id not in seen:
                        seen.add(node_id)
                        ordered.append(node_id)
            envelope = build_pending_envelope(
                ordered, self._settings.hint_max_pending
            )
            envelope["scene_id"] = scene_id
            envelope["session_id"] = session_id
            return envelope
        finally:
            connection.close()
