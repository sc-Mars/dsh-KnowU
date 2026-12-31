"""Double-layer ``log_search``: consolidated memory layer + original log layer.

Implements KU-PRD-C-5696 / 5697 for T-1833:

* memory layer reuses :class:`RetrievalService` in ``read_only=True`` mode (no
  query_id issued, no query action/exposure/T10 writeback/P link);
* log layer searches the derived :class:`LogReferenceIndex` (hashed keyword
  tokens + vectors + pointers, never a full original copy) and verifies every
  returned fragment through the injected host reader before exposing text;
* ``capture.log_layer`` is read hot from the injected parameter source and is
  fail-closed (missing source / false -> ``log_layer_disabled``);
* only DSH is a supported host (other hosts degrade with ``host_not_supported``).

The default ``log_layer`` switch is false: the service still works and returns
memory results with explicit ``degraded_reasons=["log_layer_disabled"]``.
"""

from __future__ import annotations

import sqlite3
from datetime import timezone
from pathlib import Path
from typing import Any, Mapping, Sequence

from ..storage import SystemClock
from .defaults import FailClosedHostOriginalReader
from .embeddings import EmbeddingRuntime
from .errors import RetrievalError
from .log_reference_index import (
    LOG_INDEX_FILE_NAME,
    LogReferenceIndex,
    make_log_pointer,
    parse_timestamp,
    pointer_timestamp,
)
from .reference import OriginalChainLinker, verify_pointer_readback
from .settings import RetrievalSettings
from .text import (
    build_original_index_ref,
    canonical_pointer,
    render_preview,
    validate_pointer,
)

LOG_SOURCE_LAYERS = ("all", "memory", "log")
LOG_MODES = ("keyword", "semantic", "time")
SUPPORTED_HOSTS = ("dsh",)
LOG_LAYER_DISABLED = "log_layer_disabled"
HOST_READER_UNAVAILABLE = "host_reader_unavailable"
HOST_NOT_SUPPORTED = "host_not_supported"
READBACK_FAILED = "readback_failed"
LOG_INDEX_UNAVAILABLE = "log_index_unavailable"


class LogSearchService:
    """Two-layer search over memory nodes and host-accessible original logs."""

    def __init__(
        self,
        engine: Any,
        settings: RetrievalSettings,
        retrieval: Any,
        *,
        host_reader: Any | None = None,
        embedder: Any | None = None,
        parameter_source: Any | None = None,
        clock: Any | None = None,
        host: str = "dsh",
        index_path: str | Path | None = None,
        index: LogReferenceIndex | None = None,
        terms_port: Any | None = None,
        p_link_port: Any | None = None,
        actor: Any | None = None,
    ) -> None:
        self._engine = engine
        self._settings = settings
        self._retrieval = retrieval
        self._host_reader = host_reader
        self._parameters = parameter_source
        self._clock = clock or SystemClock()
        self._host = host
        self._embeddings = EmbeddingRuntime(settings, embedder, self._clock)
        path = Path(index_path) if index_path is not None else Path(engine.bank_dir) / LOG_INDEX_FILE_NAME
        busy_timeout = 5000
        limits = getattr(engine, "storage_limits", None)
        if limits is not None and getattr(limits, "busy_timeout_ms", None):
            busy_timeout = int(limits.busy_timeout_ms)
        self._index = index or LogReferenceIndex(path, busy_timeout_ms=busy_timeout)
        # Public hook for T-1834/original-fragment drill integrations (read-only here:
        # LogSearchService never invokes the linker; drill + P timing is separate).
        self.linker = OriginalChainLinker(
            engine,
            terms_port=terms_port,
            p_link_port=p_link_port,
            actor=actor,
        )
        self._observations = {
            "memory_queries": 0,
            "log_queries": 0,
            "readback_failures": 0,
            "log_index_entries": 0,
        }

    # ------------------------------------------------------------------ properties / gates
    @property
    def index(self) -> LogReferenceIndex:
        return self._index

    @property
    def settings(self) -> RetrievalSettings:
        return self._settings

    @property
    def host(self) -> str:
        return self._host

    def observations(self) -> dict[str, Any]:
        summary = dict(self._observations)
        try:
            summary["log_index_entries"] = self._index.count()
        except sqlite3.Error:
            pass
        return summary

    def _capture_enabled(self) -> bool:
        source = self._parameters
        if source is None:
            return False
        getter = getattr(source, "get_bool", None)
        if not callable(getter):
            return False
        try:
            return bool(getter("capture.log_layer"))
        except Exception:  # noqa: BLE001 - fail closed on parameter read errors
            return False

    def _host_ready(self) -> bool:
        return self._host_reader is not None and not isinstance(
            self._host_reader, FailClosedHostOriginalReader
        )

    def log_layer_status(self) -> dict[str, Any]:
        """Current (hot) log-layer availability and the first degraded reason code."""

        enabled = self._capture_enabled()
        supported = self._host in SUPPORTED_HOSTS
        ready = self._host_ready()
        reason: str | None = None
        if not enabled:
            reason = LOG_LAYER_DISABLED
        elif not supported:
            reason = HOST_NOT_SUPPORTED
        elif not ready:
            reason = HOST_READER_UNAVAILABLE
        return {
            "enabled": enabled,
            "host": self._host,
            "host_supported": supported,
            "host_reader_ready": ready,
            "available": reason is None,
            "reason": reason,
        }

    def _require_log_layer(self) -> dict[str, Any]:
        status = self.log_layer_status()
        reason = status["reason"]
        if reason == LOG_LAYER_DISABLED:
            raise RetrievalError(
                "E_LOG_LAYER_DISABLED",
                "capture.log_layer is disabled; host originals are not indexed or returned",
                {"parameter": "capture.log_layer"},
            )
        if reason == HOST_NOT_SUPPORTED:
            raise RetrievalError(
                "host_not_supported",
                "encrypted/unsupported host cannot expose accessible originals",
                {"host": self._host},
            )
        if reason == HOST_READER_UNAVAILABLE:
            raise RetrievalError(
                "reference_host_unavailable",
                "host original reader is not available",
                {"host": self._host},
            )
        return status

    def _embedding_ready(self) -> bool:
        if not self._settings.semantic_enabled:
            return False
        try:
            return self._embeddings.status().state == "ready"
        except Exception:  # noqa: BLE001 - embeddings must only degrade
            return False

    def _model_meta(self) -> dict[str, Any]:
        return {
            "model_id": self._settings.model_id,
            "model_revision": self._settings.model_revision,
            "model_precision": self._settings.model_precision,
            "dim": self._settings.model_dim,
        }

    # ------------------------------------------------------------------ index ingestion
    def index_pointer(
        self,
        pointer: Mapping[str, Any],
        *,
        scene_id: str | None = None,
        ts: float | None = None,
        source: str = "dsh",
        recorded_at: str | None = None,
    ) -> dict[str, Any]:
        """Read one host slice by pointer, verify sha256, then index only derived data."""

        self._require_log_layer()
        validated = validate_pointer(pointer)
        try:
            verified = verify_pointer_readback(
                validated, self._host_reader, timeout_ms=self._settings.host_timeout_ms
            )
        except RetrievalError as exc:
            raise RetrievalError(
                exc.code,
                exc.message,
                {"pointer_id": build_original_index_ref(validated), **dict(exc.details)},
            ) from exc
        text = verified["text"]
        effective_ts = ts if ts is not None else pointer_timestamp(validated)
        if effective_ts is None and recorded_at is not None:
            effective_ts = parse_timestamp(recorded_at)
        vector = None
        if self._embedding_ready():
            vectors = self._embeddings.embed_documents([text])
            if vectors:
                vector = vectors[0]
        return self._index.upsert(
            validated,
            text,
            scene_id=scene_id,
            ts=effective_ts,
            source=source,
            vector=vector,
            model_meta=self._model_meta(),
        )

    def index_text(
        self,
        fragment: str,
        *,
        session: str,
        turn: str,
        host: str | None = None,
        start: int = 0,
        scene_id: str | None = None,
        ts: float | None = None,
        source: str = "dsh",
        extra: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Convenience: build a stable pointer for a host fragment and index it."""

        pointer = make_log_pointer(
            fragment,
            host=host or self._host,
            session=session,
            turn=turn,
            start=start,
            extra=extra,
        )
        return self.index_pointer(
            pointer, scene_id=scene_id, ts=ts, source=source
        )

    def index_pointers(
        self,
        pointers: Sequence[Mapping[str, Any]],
        *,
        scene_id: str | None = None,
        ts: float | None = None,
    ) -> dict[str, Any]:
        self._require_log_layer()
        indexed: list[dict[str, Any]] = []
        failed: list[dict[str, Any]] = []
        for pointer in pointers:
            try:
                indexed.append(
                    self.index_pointer(pointer, scene_id=scene_id, ts=ts)
                )
            except RetrievalError as exc:
                failed.append(
                    {
                        "pointer": dict(pointer) if isinstance(pointer, Mapping) else None,
                        "code": exc.code,
                    }
                )
        return {"indexed": indexed, "failed": failed, "count": self._index.count()}

    def rebuild(
        self,
        pointers: Sequence[Mapping[str, Any]] | None = None,
        *,
        scene_id: str | None = None,
        ts: float | None = None,
    ) -> dict[str, Any]:
        """Rebuild the disposable derived index from pointers + host readback."""

        self._require_log_layer()
        if pointers is None:
            entries = [
                {
                    "pointer": entry["pointer"],
                    "scene_id": entry.get("scene_id"),
                    "ts": entry.get("ts"),
                    "source": entry.get("source") or self._host,
                }
                for entry in self._index.list_entries()
            ]
        else:
            entries = [
                {
                    "pointer": dict(pointer),
                    "scene_id": scene_id,
                    "ts": ts if ts is not None else pointer_timestamp(pointer),
                    "source": self._host,
                }
                for pointer in pointers
                if isinstance(pointer, Mapping)
            ]
        timeout_ms = self._settings.host_timeout_ms
        reader = self._host_reader

        def read_text(pointer: Mapping[str, Any]) -> str:
            return verify_pointer_readback(
                pointer, reader, timeout_ms=timeout_ms
            )["text"]

        result = self._index.replace_all(
            entries,
            read_text=read_text,
            embedder=self._embeddings if self._embedding_ready() else None,
            model_meta=self._model_meta(),
        )
        return result

    # ------------------------------------------------------------------ log-layer search
    def _time_score(
        self, ts: float | None, *, now_ts: float, decay_per_day: float
    ) -> float:
        if ts is None:
            return 0.0
        if ts > now_ts:
            return 0.0
        age_days = int((now_ts - ts) // 86400.0)
        return max(0.0, 1.0 - decay_per_day * float(age_days))

    def _search_log(
        self,
        query: str,
        *,
        scene_ids: Sequence[str],
        modes: Sequence[str] | None,
        after: float | None,
        before: float | None,
        top_k: int,
    ) -> tuple[list[dict[str, Any]], list[str], list[str]]:
        settings = self._settings
        requested = [mode for mode in (modes if modes is not None else LOG_MODES)]
        for mode in requested:
            if mode not in LOG_MODES:
                raise RetrievalError(
                    "invalid_argument",
                    "modes must contain only keyword/semantic/time",
                    {"field": "modes", "value": mode},
                )
        explicit = modes is not None
        now_dt = self._clock.now()
        if now_dt.tzinfo is None:
            now_dt = now_dt.replace(tzinfo=timezone.utc)
        now_ts = now_dt.timestamp()

        keyword_allowed = "keyword" in requested and settings.keyword_enabled
        semantic_allowed = "semantic" in requested
        time_allowed = "time" in requested and settings.time_enabled
        semantic_ready = semantic_allowed and self._embedding_ready()
        semantic_vector = None
        semantic_reason = None
        if semantic_ready:
            semantic_vector, semantic_reason = self._embeddings.query_vector(query)

        keyword_scores: dict[str, float] = {}
        semantic_scores: dict[str, float] = {}
        time_scores: dict[str, float] = {}
        if keyword_allowed:
            for hit in self._index.search_keyword(query, scene_ids=scene_ids, limit=None):
                keyword_scores[str(hit["ref_id"])] = float(hit["keyword_score"])
        if semantic_vector is not None:
            for hit in self._index.search_semantic(
                semantic_vector,
                scene_ids=scene_ids,
                min_similarity=settings.min_similarity,
            ):
                semantic_scores[str(hit["ref_id"])] = float(hit["semantic_score"])
        time_is_candidate_source = time_allowed and (
            explicit or after is not None or before is not None
        )
        if time_is_candidate_source:
            for hit in self._index.search_time(
                scene_ids=scene_ids,
                after=after,
                before=before,
                decay_per_day=(
                    settings.time_decay_per_day
                    if explicit
                    else None
                ),
                now_ts=now_ts if explicit else None,
            ):
                time_scores[str(hit["ref_id"])] = float(hit["time_score"])

        candidate_ids: list[str] = []
        for source in (keyword_scores, semantic_scores, time_scores):
            for ref_id in source:
                if ref_id not in candidate_ids:
                    candidate_ids.append(ref_id)
        entries = {entry["ref_id"]: entry for entry in self._index.list_entries(scene_ids=scene_ids)}
        scored: list[dict[str, Any]] = []
        modes_used: list[str] = []
        if keyword_scores:
            modes_used.append("keyword")
        if semantic_scores:
            modes_used.append("semantic")
        if time_scores:
            modes_used.append("time")
        for ref_id in candidate_ids:
            entry = entries.get(ref_id)
            if entry is None:
                continue
            ts_value = entry.get("ts")
            if after is not None and (ts_value is None or float(ts_value) < float(after)):
                continue
            if before is not None and (ts_value is None or float(ts_value) > float(before)):
                continue
            score = 0.0
            if keyword_allowed:
                score += settings.keyword_weight * keyword_scores.get(ref_id, 0.0)
            if semantic_ready:
                score += settings.semantic_weight * max(0.0, semantic_scores.get(ref_id, 0.0))
            if time_allowed:
                if explicit:
                    score += settings.time_weight * time_scores.get(ref_id, 0.0)
                elif ref_id in keyword_scores or ref_id in semantic_scores:
                    recency = self._time_score(
                        float(ts_value) if ts_value is not None else None,
                        now_ts=now_ts,
                        decay_per_day=settings.time_decay_per_day,
                    )
                    score += settings.time_weight * recency
            if score <= 0.0:
                continue
            scored.append(
                {
                    "ref_id": ref_id,
                    "entry": entry,
                    "score": float(score),
                    "score_components": {
                        "keyword": float(keyword_scores.get(ref_id, 0.0)),
                        "semantic": float(semantic_scores.get(ref_id, 0.0)),
                        "time": float(
                            time_scores.get(
                                ref_id,
                                self._time_score(
                                    float(ts_value) if ts_value is not None else None,
                                    now_ts=now_ts,
                                    decay_per_day=settings.time_decay_per_day,
                                ),
                            )
                        ),
                    },
                }
            )
        scored.sort(
            key=lambda item: (
                -float(item["score"]),
                -(
                    float(item["entry"]["ts"])
                    if item["entry"].get("ts") is not None
                    else float("-inf")
                ),
                str(item["ref_id"]),
            )
        )
        reasons: list[str] = []
        if semantic_allowed and not semantic_ready:
            reasons.append("log_semantic_unavailable")
        elif semantic_reason is not None:
            reasons.append("log_semantic_unavailable")
        return scored[:top_k], modes_used, reasons

    # ------------------------------------------------------------------ query
    def query(
        self,
        scene_id: Any,
        query: Any,
        *,
        source_layer: str = "all",
        top_k: Any = None,
        include_content: bool = False,
        modes: Sequence[str] | None = None,
        after: float | str | None = None,
        before: float | str | None = None,
        scene_scope: Sequence[str] | None = None,
    ) -> dict[str, Any]:
        if not isinstance(scene_id, str) or not scene_id.strip():
            raise RetrievalError("invalid_argument", "scene_id is required")
        if not isinstance(query, str) or not query.strip():
            raise RetrievalError("invalid_query", "query must be a non-empty string")
        if source_layer not in LOG_SOURCE_LAYERS:
            raise RetrievalError(
                "invalid_argument",
                "source_layer must be one of all/memory/log",
                {"field": "source_layer"},
            )
        settings = self._settings
        if top_k is None:
            effective_top = settings.result_top_k
        elif isinstance(top_k, bool) or not isinstance(top_k, int) or top_k < 1:
            raise RetrievalError("invalid_argument", "top_k must be an integer >= 1", {"field": "top_k"})
        elif top_k > settings.max_result_top_k:
            raise RetrievalError(
                "invalid_argument",
                "top_k exceeds search.result.max_top_k",
                {"field": "top_k", "max_top_k": settings.max_result_top_k},
            )
        else:
            effective_top = top_k
        after_ts = parse_timestamp(after)
        before_ts = parse_timestamp(before)

        scope = list(scene_scope) if scene_scope is not None else None
        memory_env: dict[str, Any] | None = None
        memory_items: list[dict[str, Any]] = []
        memory_node_ref_ids: set[str] = set()
        degraded_reasons: list[str] = []
        if source_layer in ("all", "memory"):
            self._observations["memory_queries"] += 1
            memory_env = self._retrieval.query(
                scene_id,
                query,
                top_k=effective_top,
                scene_scope=scope,
                read_only=True,
            )
            if not isinstance(memory_env, Mapping):
                raise RetrievalError("retrieval_unavailable", "memory retrieval returned no envelope")
            for match in memory_env.get("matches") or []:
                if not isinstance(match, Mapping):
                    continue
                node_id = match.get("node_id")
                if not isinstance(node_id, str) or not node_id:
                    continue
                try:
                    node = self._engine.nodes.get(node_id)
                except Exception:  # noqa: BLE001 - read-only lookup must not crash
                    node = None
                if node is not None:
                    memory_node_ref_ids.update(str(ref) for ref in node.original_index_refs)
                    for raw_pointer in node.reference_pointers:
                        try:
                            memory_node_ref_ids.add(
                                build_original_index_ref(canonical_pointer(raw_pointer))
                            )
                        except RetrievalError:
                            continue
                preview = ""
                simple = match.get("simple_tier")
                if isinstance(simple, Mapping):
                    preview = str(simple.get("preview") or "")
                item: dict[str, Any] = {
                    "source_layer": "memory",
                    "score": float(match.get("score") or 0.0),
                    "node_id": node_id,
                    "title": str(match.get("title") or ""),
                    "snippet": preview,
                    "hit_channels": list(match.get("hit_channels") or []),
                    "modes_used": list(
                        (memory_env.get("retrieval") or {}).get("modes_used") or []
                    ),
                }
                pointers = match.get("reference_pointers")
                if isinstance(pointers, (list, tuple)) and pointers:
                    item["reference_pointers"] = [
                        dict(pointer) for pointer in pointers if isinstance(pointer, Mapping)
                    ]
                if include_content:
                    item["content"] = node.body if node is not None else ""
                memory_items.append(item)
            # Memory-layer degradation stays in the nested ``retrieval`` metadata
            # (mirrors query_memory); top-level degraded/degraded_reasons report
            # the log-layer availability contract from B.3.2 only.

        log_items: list[dict[str, Any]] = []
        deduped_log_hits = 0
        log_status = self.log_layer_status()
        log_modes_used: list[str] = []
        if source_layer in ("all", "log"):
            log_reason = log_status.get("reason")
            if log_reason:
                degraded_reasons.append(str(log_reason))
            else:
                self._observations["log_queries"] += 1
                route = ((memory_env or {}).get("retrieval") or {}).get("scene_routing") or {}
                fused = route.get("fused_scene_ids") if isinstance(route, Mapping) else None
                scene_ids = [str(item) for item in fused] if fused else list(scope or [scene_id])
                try:
                    hits, log_modes_used, log_reasons = self._search_log(
                        query,
                        scene_ids=scene_ids,
                        modes=modes,
                        after=after_ts,
                        before=before_ts,
                        top_k=effective_top,
                    )
                    for reason in log_reasons:
                        if reason not in degraded_reasons:
                            degraded_reasons.append(reason)
                except sqlite3.Error:
                    hits = []
                    degraded_reasons.append(LOG_INDEX_UNAVAILABLE)
                for hit in hits:
                    entry = hit["entry"]
                    pointer_raw = entry.get("pointer")
                    ref_id = str(entry.get("ref_id"))
                    item = {
                        "source_layer": "log",
                        "score": float(hit["score"]),
                        "ref_id": ref_id,
                        "reference_pointers": [],
                        "score_components": dict(hit.get("score_components") or {}),
                    }
                    if entry.get("ts") is not None:
                        item["ts"] = entry.get("ts")
                    if isinstance(entry.get("scene_id"), str):
                        item["scene_id"] = entry.get("scene_id")
                    try:
                        pointer = validate_pointer(pointer_raw)
                    except RetrievalError as exc:
                        item.update(
                            {
                                "readback_status": "invalid",
                                "reason": exc.code,
                            }
                        )
                        log_items.append(item)
                        self._observations["readback_failures"] += 1
                        continue
                    item["reference_pointers"] = [dict(pointer)]
                    if ref_id in memory_node_ref_ids:
                        deduped_log_hits += 1
                        continue
                    try:
                        verified = verify_pointer_readback(
                            pointer,
                            self._host_reader,
                            timeout_ms=settings.host_timeout_ms,
                        )
                    except RetrievalError as exc:
                        self._observations["readback_failures"] += 1
                        item.update(
                            {
                                "readback_status": (
                                    "unavailable"
                                    if exc.code == "reference_host_unavailable"
                                    else "failed"
                                ),
                                "reason": exc.code,
                            }
                        )
                        log_items.append(item)
                        if READBACK_FAILED not in degraded_reasons:
                            degraded_reasons.append(READBACK_FAILED)
                        continue
                    text = verified["text"]
                    item["readback_status"] = "verified"
                    item["snippet"] = render_preview(
                        text, settings.snippet_head_chars, settings.snippet_tail_chars
                    )
                    if include_content:
                        item["content"] = text
                    log_items.append(item)

        combined = [*memory_items, *log_items]
        combined.sort(
            key=lambda item: (
                -float(item.get("score") or 0.0),
                0 if item.get("source_layer") == "memory" else 1,
                str(item.get("node_id") or item.get("ref_id") or ""),
            )
        )
        results = combined[:effective_top]
        memory_count = sum(1 for item in results if item.get("source_layer") == "memory")
        log_count = sum(1 for item in results if item.get("source_layer") == "log")
        # stable, deduplicated degraded reasons
        ordered_reasons: list[str] = []
        for reason in degraded_reasons:
            if reason not in ordered_reasons:
                ordered_reasons.append(reason)
        retrieval_meta: dict[str, Any] = {}
        if memory_env is not None:
            retrieval_meta.update(dict(memory_env.get("retrieval") or {}))
        retrieval_meta.update(
            {
                "source_layer_requested": source_layer,
                "read_only": True,
                "query_id_issued": False,
                "log_layer": {
                    "enabled": bool(log_status.get("enabled")),
                    "available": bool(log_status.get("available")),
                    "host": log_status.get("host"),
                    "modes_used": list(log_modes_used),
                    "deduped_log_hits": deduped_log_hits,
                },
            }
        )
        empty = not results
        scene_ids_out = (
            list(memory_env.get("scene_ids"))
            if memory_env is not None and isinstance(memory_env.get("scene_ids"), (list, tuple))
            else list(scope or [scene_id])
        )
        return {
            "ok": True,
            "results": results,
            "memory_count": memory_count,
            "log_count": log_count,
            "degraded": bool(ordered_reasons),
            "degraded_reasons": ordered_reasons,
            "empty": empty,
            "message_code": "no_matching_log_or_memory" if empty else None,
            "scene_ids": scene_ids_out,
            "retrieval": retrieval_meta,
        }

    # ------------------------------------------------------------------ drill by id / pointer
    def drill(
        self,
        ref_id: str | None = None,
        *,
        pointer: Mapping[str, Any] | None = None,
        include_content: bool = True,
        scene_id: str | None = None,
    ) -> dict[str, Any]:
        """Full-tier drill by log ref id (or explicit pointer); verifies readback.

        Read-only: never links P; ``deposited_node_ids`` reports existing A
        candidates for a separate T-1834 drill hook.
        """

        self._require_log_layer()
        entry: dict[str, Any] | None = None
        if ref_id is not None:
            if not isinstance(ref_id, str) or not ref_id.strip():
                raise RetrievalError("invalid_argument", "ref_id must be a non-empty string")
            entry = self._index.get(ref_id)
            if entry is None:
                raise RetrievalError(
                    "log_reference_not_found",
                    "original log fragment is not in the derived index",
                    {"ref_id": ref_id},
                )
            if scene_id is not None and entry.get("scene_id") not in (None, scene_id):
                raise RetrievalError(
                    "log_reference_not_found",
                    "original log fragment belongs to another scene",
                    {"ref_id": ref_id},
                )
            validated = validate_pointer(entry["pointer"])
            effective_ref = str(entry["ref_id"])
        elif pointer is not None:
            validated = validate_pointer(pointer)
            effective_ref = build_original_index_ref(validated)
            entry = self._index.get(effective_ref)
        else:
            raise RetrievalError("invalid_argument", "ref_id or pointer is required")
        try:
            verified = verify_pointer_readback(
                validated, self._host_reader, timeout_ms=self._settings.host_timeout_ms
            )
        except RetrievalError as exc:
            self._observations["readback_failures"] += 1
            raise
        text = verified["text"]
        settings = self._settings
        deposited = self.linker.deposited_nodes_for_pointer(validated)
        response: dict[str, Any] = {
            "ok": True,
            "source_layer": "log",
            "ref_id": effective_ref,
            "retrieval_tier": "full",
            "reference_pointers": [dict(validated)],
            "readback_status": "verified",
            "snippet": render_preview(
                text, settings.snippet_head_chars, settings.snippet_tail_chars
            ),
            "deposited_node_ids": deposited,
        }
        if include_content:
            response["content"] = text
        if entry is not None:
            if entry.get("ts") is not None:
                response["ts"] = entry.get("ts")
            if isinstance(entry.get("scene_id"), str):
                response["scene_id"] = entry.get("scene_id")
        return response


__all__ = [
    "HOST_NOT_SUPPORTED",
    "HOST_READER_UNAVAILABLE",
    "LOG_LAYER_DISABLED",
    "LOG_MODES",
    "LOG_SOURCE_LAYERS",
    "LogSearchService",
    "READBACK_FAILED",
    "SUPPORTED_HOSTS",
]
