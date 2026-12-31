"""RetrievalService: V1 keyword+semantic search, two tiers, drill-down and feedback."""

from __future__ import annotations

import secrets
import sqlite3
from typing import Any, Mapping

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
from .cache import CACHE_FILE_NAME, DerivedCache
from .embeddings import EmbeddingRuntime
from .errors import RetrievalError
from .feedback import FeedbackProcessor
from .models import FullTierLinkRequest
from .reference import ReferenceChain
from .search import (
    ANCHOR_PREFIX,
    eligible_nodes,
    keyword_candidates,
    pending_node_documents,
    pending_reference_documents,
    semantic_candidates,
    store_node_vectors,
    store_reference_vectors,
    sync_fts_index,
)
from .settings import RetrievalSettings
from .text import (
    build_simple_tier,
    canonical_pointer,
    extract_terms,
    plan_reference_slice,
)

_FIELD_ORDER = ("title", "body", "reference_text")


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
        self._observations: dict[str, int] = {
            "degraded_queries": 0,
            "semantic_queries": 0,
            "backfill_failures": 0,
            "p_link_failures": 0,
            "feedback_failures": 0,
        }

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
    ) -> dict[str, Any]:
        query_id = "qid_" + secrets.token_hex(16)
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
            )
        except RetrievalError as exc:
            exc.details.setdefault("query_id", query_id)
            raise
        if feedback is not None:
            envelope["feedback_receipt"] = self._safe_feedback(feedback)
        return envelope

    def _execute_query(
        self,
        query_id: str,
        scene_id: str,
        query: str,
        effective_top: int,
        session_id: str | None,
        *,
        include_superseded: bool = False,
        scene_scope: tuple[str, ...] | None = None,
    ) -> dict[str, Any]:
        settings = self._settings
        modes_requested = (
            ["keyword", "semantic"] if settings.semantic_enabled else ["keyword"]
        )
        degraded = False
        degraded_reason: str | None = None
        semantic_vector: list[float] | None = None
        if settings.semantic_enabled:
            semantic_vector, degraded_reason = self._embeddings.query_vector(query)
            if semantic_vector is None:
                degraded = True
                degraded_reason = degraded_reason or "embedding_not_ready"
                self._observations["degraded_queries"] += 1
            else:
                self._observations["semantic_queries"] += 1
        modes_used = ["keyword", "semantic"] if semantic_vector is not None else ["keyword"]
        now_dt = self._clock.now()
        now_iso = now_dt.isoformat()
        nodes = self._list_active_nodes(include_superseded=include_superseded)
        eligible = {node.id: node for node in eligible_nodes(nodes, settings)}
        connection = self._open_cache()
        try:
            self._sync_derived(connection, nodes, now_iso)
            keyword_hits = keyword_candidates(connection, query, settings)
            semantic_hits = []
            if semantic_vector is not None:
                self._backfill(connection, nodes, now_iso)
                semantic_hits = semantic_candidates(connection, semantic_vector, settings)
            max_raw = max((hit.raw_score for hit in keyword_hits), default=0.0)
            merged: dict[str, dict[str, Any]] = {}
            for hit in keyword_hits:
                node = eligible.get(hit.node_id)
                if node is None:
                    continue
                normalized = hit.raw_score / max_raw if max_raw > 0.0 else 1.0
                merged[hit.node_id] = {
                    "node": node,
                    "keyword_norm": normalized,
                    "similarity": None,
                    "channels": ["keyword"],
                    "sources": set(hit.hit_sources),
                }
            for hit in semantic_hits:
                node = eligible.get(hit.node_id)
                if node is None:
                    continue
                entry = merged.get(hit.node_id)
                if entry is None:
                    entry = {
                        "node": node,
                        "keyword_norm": 0.0,
                        "similarity": None,
                        "channels": [],
                        "sources": set(),
                    }
                    merged[hit.node_id] = entry
                entry["similarity"] = hit.similarity
                entry["channels"].append("semantic")
                entry["sources"].add("title")
                if node.body:
                    entry["sources"].add("body")
                if node.reference_text:
                    entry["sources"].add("reference_text")
            for node_id_key, entry in list(merged.items()):
                node = entry["node"]
                if (
                    scene_scope is not None
                    and node.scene_id is not None
                    and node.scene_id not in scene_scope
                ):
                    merged.pop(node_id_key, None)
                    continue
                score = 0.0
                if "keyword" in entry["channels"]:
                    score += settings.keyword_weight * entry["keyword_norm"]
                if "semantic" in entry["channels"]:
                    score += settings.semantic_weight * float(entry["similarity"])
                if (
                    settings.cross_scene_weight_factor is not None
                    and node.scene_id is not None
                    and node.scene_id != scene_id
                ):
                    score *= settings.cross_scene_weight_factor
                entry["score"] = score
                entry["channels"] = [
                    channel
                    for channel in ("keyword", "semantic")
                    if channel in entry["channels"]
                ]
                entry["sources"] = [
                    field for field in _FIELD_ORDER if field in entry["sources"]
                ]
            ordered = sorted(
                merged.items(),
                key=lambda item: (-float(item[1]["score"]), item[0]),
            )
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
                matches.append(
                    {
                        "node_id": node.id,
                        "title": node.title,
                        "score": entry["score"],
                        "hit_channels": entry["channels"],
                        "hit_sources": entry["sources"],
                        "reference_pointers": [
                            dict(pointer) for pointer in node.reference_pointers
                        ],
                        "simple_tier": simple_tier,
                        "has_body": bool(node.body),
                        "has_reference_text": node.reference_text is not None,
                    }
                )
                match_meta[node.id] = {
                    "score": entry["score"],
                    "hit_channels": list(entry["channels"]),
                    "hit_sources": list(entry["sources"]),
                }
            empty = not matches
            envelope: dict[str, Any] = {
                "query_id": query_id,
                "scene_id": scene_id,
                "empty": empty,
                "retrieval": {
                    "modes_requested": modes_requested,
                    "modes_used": modes_used,
                    "degraded": degraded,
                    "degraded_from": ["semantic"] if degraded else [],
                    "degraded_reason_code": degraded_reason,
                    "top_k": effective_top,
                    "result_top_k": effective_top,
                    "candidate_top_k": settings.candidate_top_k,
                },
                "matches": matches,
                "pending_related": 0,
            }
            if scene_scope is not None:
                envelope["scene_ids"] = list(scene_scope)
            if empty:
                envelope["message"] = "未找到匹配记忆"
                envelope["message_code"] = "no_matching_memory"
            exposure_ids = [item["node_id"] for item in matches][
                : settings.exposure_max_ids
            ]
            action = QueryAction(
                query_id=query_id,
                scene_id=scene_id,
                session_id=session_id,
                created_at=now_dt.timestamp(),
                expires_at=now_dt.timestamp() + settings.action_window_seconds,
                payload={
                    "modes_requested": modes_requested,
                    "modes_used": modes_used,
                    "degraded": degraded,
                    "degraded_from": ["semantic"] if degraded else [],
                    "degraded_reason_code": degraded_reason,
                    "top_k": effective_top,
                    "matches": match_meta,
                    "exposure_ids": exposure_ids,
                    "query_terms": list(extract_terms(query)),
                    "p_link_requested": [],
                },
            )
            with connection:
                insert_action(connection, action)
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
            if (
                node is None
                or node.status != "active"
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
            if (
                action is not None
                and in_exposure
                and node.reference_text is not None
                and self._link_port is not None
            ):
                requested = list(action.payload.get("p_link_requested") or [])
                if node_id not in requested:
                    try:
                        self._link_port.request_p_link(
                            FullTierLinkRequest(
                                query_id=action.query_id,
                                scene_id=action.scene_id,
                                source_text_node_id=node.id,
                                keyword_terms=action.query_terms(),
                            )
                        )
                        action.payload["p_link_requested"] = [*requested, node_id]
                        assert connection is not None
                        with connection:
                            update_action_payload(connection, action)
                    except Exception:  # noqa: BLE001 - P-link failure never blocks full tier
                        self._observations["p_link_failures"] += 1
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
            if action is not None:
                meta = action.match_meta(node_id)
                if meta is not None:
                    response["score"] = meta.get("score")
                    response["hit_channels"] = list(meta.get("hit_channels") or [])
                    response["hit_sources"] = list(meta.get("hit_sources") or [])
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
