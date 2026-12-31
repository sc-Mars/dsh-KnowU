"""Multi-route seed gathering for v5.1 related expansion (T-1832, KU-PRD-C-5698).

Three recall routes run in parallel, each with its own deadline:

* ``keyword`` - FTS/BM25 (``search.keyword.timeout_ms``),
* ``semantic`` - query vector + vector index (``search.semantic.query_timeout_ms``),
* ``alias`` - normalized title equality (shares the keyword/alias timeout key,
  as described by the registry text of ``search.keyword.timeout_ms``).

Every route is fail-isolated: a timeout, an unavailable model or an exception
only marks that route degraded/empty; the other routes are returned normally.
Hits are merged per node id keeping **all** route sources.  Per-route and final
candidate limits come from the injected :class:`SeedSettings`
(``search.keyword.enabled`` / ``search.semantic.enabled`` /
``search.keyword.timeout_ms`` / ``search.semantic.query_timeout_ms`` /
``search.candidate.top_k``) - no default policy value lives in this module.

Threading model: one short-lived daemon ``threading.Thread`` per active route
per call (at most three per call), no thread pool/executor and no third-party
dependency.  Completed workers are joined; a worker that overran its deadline
is daemon-only and terminates when its injected callback returns.  Late
results after a timeout are discarded.

The module is a pure orchestration layer: :func:`gather_seeds` accepts
injected route callables, and :class:`SeedCollector` wires the existing
retrieval helpers (FTS/vector/alias) for callers that own an engine.  Nothing
here writes storage or edges.
"""

from __future__ import annotations

import math
import queue
import sqlite3
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping, Sequence

from ..storage import SystemClock
from .cache import CACHE_FILE_NAME, DerivedCache
from .embeddings import EmbeddingRuntime
from .search import (
    alias_keyword_hits,
    eligible_nodes,
    keyword_candidates,
    semantic_candidates,
)
from .settings import RetrievalSettings

ROUTE_NAMES: tuple[str, ...] = ("keyword", "semantic", "alias")
ROUTE_THREAD_PREFIX = "knowu-seed-"
# Hard safety bound for overrun workers.  Python cannot kill a thread, so a
# callback that never returns keeps its daemon worker alive; capping the total
# number of outstanding workers stops a hostile/broken callback from growing
# threads without bound across queries.  It is an operational guard, not a
# retrieval policy tunable (all retrieval tunables live in SeedSettings).
ROUTE_WORKER_LIMIT = 12
_ROUTE_WORKER_LOCK = threading.Lock()
_outstanding_route_workers = 0


def outstanding_route_workers() -> int:
    """Diagnostic: number of seed route workers still alive in this process."""

    with _ROUTE_WORKER_LOCK:
        return _outstanding_route_workers


def _acquire_route_slot() -> bool:
    global _outstanding_route_workers
    with _ROUTE_WORKER_LOCK:
        if _outstanding_route_workers >= ROUTE_WORKER_LIMIT:
            return False
        _outstanding_route_workers += 1
        return True


def _release_route_slot() -> None:
    global _outstanding_route_workers
    with _ROUTE_WORKER_LOCK:
        _outstanding_route_workers = max(0, _outstanding_route_workers - 1)
_FIELD_ORDER = ("title", "body", "reference_text")


def _require_bool(name: str, value: Any) -> bool:
    if not isinstance(value, bool):
        raise ValueError(f"{name} must be a boolean")
    return value


def _require_positive_int(name: str, value: Any) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise ValueError(f"{name} must be an integer >= 1")
    return value


@dataclass(frozen=True)
class SeedSettings:
    """Seed gathering policy injected from the single ParameterStore source."""

    keyword_enabled: bool
    semantic_enabled: bool
    keyword_timeout_ms: int
    semantic_timeout_ms: int
    candidate_top_k: int

    def __post_init__(self) -> None:
        _require_bool("keyword_enabled", self.keyword_enabled)
        _require_bool("semantic_enabled", self.semantic_enabled)
        _require_positive_int("keyword_timeout_ms", self.keyword_timeout_ms)
        _require_positive_int("semantic_timeout_ms", self.semantic_timeout_ms)
        _require_positive_int("candidate_top_k", self.candidate_top_k)


def seed_settings_from_retrieval_settings(settings: RetrievalSettings) -> SeedSettings:
    """Project the T-1831 injected settings onto the seed policy (no new source)."""

    return SeedSettings(
        keyword_enabled=settings.keyword_enabled,
        semantic_enabled=settings.semantic_enabled,
        keyword_timeout_ms=settings.keyword_timeout_ms,
        semantic_timeout_ms=settings.query_timeout_ms,
        candidate_top_k=settings.candidate_top_k,
    )


def _param_bool(parameters: Any, key: str) -> bool:
    getter = getattr(parameters, "get_bool", None)
    value = getter(key) if callable(getter) else parameters.get(key)
    if not isinstance(value, bool):
        raise ValueError(f"{key} must be a boolean")
    return value


def _param_int(parameters: Any, key: str) -> int:
    getter = getattr(parameters, "get_int", None)
    value = getter(key) if callable(getter) else parameters.get(key)
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"{key} must be an integer")
    return value


def seed_settings_from_parameters(parameters: Any) -> SeedSettings:
    """Read the seed keys from a ParameterStore-like object (duck typed)."""

    return SeedSettings(
        keyword_enabled=_param_bool(parameters, "search.keyword.enabled"),
        semantic_enabled=_param_bool(parameters, "search.semantic.enabled"),
        keyword_timeout_ms=_param_int(parameters, "search.keyword.timeout_ms"),
        semantic_timeout_ms=_param_int(parameters, "search.semantic.query_timeout_ms"),
        candidate_top_k=_param_int(parameters, "search.candidate.top_k"),
    )


@dataclass(frozen=True)
class SeedHit:
    """One route hit; ``sources`` are field-level sources (title/body/...)."""

    node_id: str
    score: float
    sources: tuple[str, ...] = ()


class SeedRouteUnavailable(RuntimeError):
    """Raised by a route when its capability is unavailable (e.g. no model)."""

    def __init__(self, reason: str) -> None:
        super().__init__(str(reason))
        self.reason = str(reason)


def _coerce_hit(item: Any) -> tuple[str, float, tuple[str, ...]] | None:
    node_id: Any = None
    raw: Any = None
    fields: Any = ()
    if isinstance(item, SeedHit):
        node_id, raw, fields = item.node_id, item.score, item.sources
    elif isinstance(item, Mapping):
        node_id = item.get("node_id")
        if node_id is None:
            node_id = item.get("id")
        for key in ("raw_score", "score", "similarity", "weight"):
            if key in item and item[key] is not None:
                raw = item[key]
                break
        for key in ("hit_sources", "fields", "sources"):
            if key in item and item[key] is not None:
                fields = item[key]
                break
    elif isinstance(item, (tuple, list)):
        if len(item) >= 2:
            node_id, raw = item[0], item[1]
            if len(item) >= 3:
                fields = item[2]
    else:
        node_id = getattr(item, "node_id", None)
        if node_id is None:
            node_id = getattr(item, "id", None)
        for attr in ("raw_score", "score", "similarity", "weight"):
            value = getattr(item, attr, None)
            if value is not None:
                raw = value
                break
        for attr in ("hit_sources", "fields", "sources"):
            value = getattr(item, attr, None)
            if value is not None:
                fields = value
                break
    if not isinstance(node_id, str) or not node_id:
        return None
    if isinstance(raw, bool) or not isinstance(raw, (int, float)):
        return None
    number = float(raw)
    if not math.isfinite(number) or number < 0.0:
        return None
    if isinstance(fields, str):
        field_items = (fields,)
    else:
        try:
            field_items = tuple(fields or ())
        except TypeError:
            field_items = ()
    normalized_fields: list[str] = []
    for field in field_items:
        if isinstance(field, str) and field and field not in normalized_fields:
            normalized_fields.append(field)
    return node_id, number, tuple(normalized_fields)


def _ordered_fields(fields: Iterable[str]) -> list[str]:
    present = set(fields)
    ordered = [name for name in _FIELD_ORDER if name in present]
    ordered.extend(sorted(name for name in present if name not in _FIELD_ORDER))
    return ordered


def _normalize_route(
    name: str, payload: Any, top_k: int
) -> tuple[list[dict[str, Any]], bool]:
    """Normalize one route's raw hits, dedupe by node and truncate to top_k."""

    if payload is None:
        return [], False
    if isinstance(payload, (str, bytes, Mapping)):
        raise TypeError(f"{name} route must return an iterable of hits")
    try:
        items = list(payload)
    except TypeError as exc:
        raise TypeError(f"{name} route must return an iterable of hits") from exc
    by_node: dict[str, dict[str, Any]] = {}
    for item in items:
        coerced = _coerce_hit(item)
        if coerced is None:
            continue
        node_id, raw, fields = coerced
        entry = by_node.get(node_id)
        if entry is None:
            by_node[node_id] = {"raw": raw, "fields": set(fields)}
        else:
            if raw > entry["raw"]:
                entry["raw"] = raw
            entry["fields"].update(fields)
    max_raw = max((entry["raw"] for entry in by_node.values()), default=0.0)
    rows: list[dict[str, Any]] = []
    for node_id, entry in by_node.items():
        raw = float(entry["raw"])
        if name == "semantic":
            score = min(1.0, max(0.0, raw))
        elif name == "alias":
            # Exact normalized title equality; the hit carries no BM25 score.
            score = 1.0
        else:
            score = raw / max_raw if max_raw > 0.0 else 1.0
        rows.append(
            {
                "node_id": node_id,
                "score": float(score),
                "fields": _ordered_fields(entry["fields"]),
            }
        )
    rows.sort(key=lambda row: (-row["score"], row["node_id"]))
    return rows[:top_k], len(rows) > top_k


def _run_route_jobs(
    jobs: Sequence[tuple[str, Callable[[], Any], int]],
    clock: Callable[[], float],
) -> dict[str, dict[str, Any]]:
    """Run route jobs in parallel with an independent deadline per route."""

    results: dict[str, dict[str, Any]] = {}
    pending: dict[str, dict[str, Any]] = {}
    threads: dict[str, threading.Thread] = {}
    completed: queue.Queue[tuple[str, bool, Any]] = queue.Queue()
    for name, function, timeout_ms in jobs:
        started = clock()
        pending[name] = {
            "start": started,
            "deadline": started + float(timeout_ms) / 1000.0,
            "timeout_ms": int(timeout_ms),
        }

        def worker(
            route: str = name, func: Callable[[], Any] = function
        ) -> None:
            try:
                completed.put((route, True, func()))
            except BaseException as exc:  # noqa: BLE001 - isolate every route
                completed.put((route, False, exc))
            finally:
                _release_route_slot()

        thread = threading.Thread(
            target=worker, name=f"{ROUTE_THREAD_PREFIX}{name}", daemon=True
        )
        threads[name] = thread
        try:
            thread.start()
        except Exception as exc:  # noqa: BLE001 - failed spawn isolates one route
            _release_route_slot()
            pending.pop(name, None)
            results[name] = {
                "status": "error",
                "ok": False,
                "payload": None,
                "error": f"thread_start_failed: {type(exc).__name__}",
                "elapsed_ms": 0.0,
            }

    while pending:
        now = clock()
        expired = [
            name for name, info in pending.items() if now >= info["deadline"]
        ]
        for name in expired:
            info = pending.pop(name)
            results[name] = {
                "status": "timeout",
                "ok": False,
                "payload": None,
                "error": f"route exceeded {info['timeout_ms']} ms",
                "elapsed_ms": round(max(0.0, (now - info["start"]) * 1000.0), 3),
            }
        if not pending:
            break
        wait_seconds = min(
            info["deadline"] for info in pending.values()
        ) - now
        try:
            name, ok, payload = completed.get(timeout=max(0.0, wait_seconds))
        except queue.Empty:
            continue
        info = pending.pop(name, None)
        if info is None:
            # The route already timed out; discard the late result.
            continue
        elapsed = max(0.0, (clock() - info["start"]) * 1000.0)
        results[name] = {
            "status": "ok" if ok else "error",
            "ok": bool(ok),
            "payload": payload,
            "error": None
            if ok
            else f"{type(payload).__name__}: {str(payload)[:200]}",
            "elapsed_ms": round(elapsed, 3),
        }

    for thread in threads.values():
        if not thread.is_alive():
            thread.join(timeout=0.0)
    return results


def gather_seeds(
    query: str,
    *,
    settings: SeedSettings,
    keyword: Callable[[str], Any] | None = None,
    semantic: Callable[[str], Any] | None = None,
    alias: Callable[[str], Any] | None = None,
    clock: Callable[[], float] | None = None,
) -> dict[str, Any]:
    """Gather seeds from the keyword/semantic/alias routes in parallel.

    Args:
        query: trusted query text passed verbatim to every route callback.
        settings: externally injected :class:`SeedSettings` (no defaults here).
        keyword / semantic / alias: route callbacks returning an iterable of
            :class:`SeedHit`, hit-like objects, mappings or ``(id, score)``
            tuples.  Each callback runs in its own daemon thread.
        clock: injectable monotonic seconds clock (defaults to ``time.monotonic``).

    Returns a detached summary::

        {
          "query": str,
          "seeds": [{"node_id", "score", "sources", "fields", "route_scores"}],
          "seed_scores": {node_id: score},
          "degraded": bool,
          "degraded_routes": [route, ...],
          "routes": {route: {"enabled", "status", "degraded", "count",
                             "elapsed_ms", "error", "truncated"}},
          "top_k": int,
          "truncated": bool,
          "total_candidates_before_truncate": int,
          "elapsed_ms": float,
        }

    ``status`` is one of ``ok`` / ``timeout`` / ``error`` / ``unavailable`` /
    ``disabled``.  Only enabled routes with a callable are executed.  A node
    reached by several routes appears once; ``sources`` keeps every route name
    in ``ROUTE_NAMES`` order and ``fields`` every field-level source.
    """

    if not isinstance(settings, SeedSettings):
        raise TypeError("settings must be a SeedSettings")
    if not isinstance(query, str):
        raise ValueError("query must be a string")
    tick = clock or time.monotonic
    started = tick()
    callback_specs: dict[str, tuple[bool, Callable[[str], Any] | None, int]] = {
        "keyword": (settings.keyword_enabled, keyword, settings.keyword_timeout_ms),
        "semantic": (settings.semantic_enabled, semantic, settings.semantic_timeout_ms),
        "alias": (settings.keyword_enabled, alias, settings.keyword_timeout_ms),
    }
    routes: dict[str, dict[str, Any]] = {}
    jobs: list[tuple[str, Callable[[], Any], int]] = []
    for route_name in ROUTE_NAMES:
        enabled, callback, timeout_ms = callback_specs[route_name]
        routes[route_name] = {
            "enabled": bool(enabled),
            "status": "disabled",
            "degraded": False,
            "count": 0,
            "elapsed_ms": 0.0,
            "error": None,
            "truncated": False,
        }
        if not enabled:
            continue
        if not callable(callback):
            routes[route_name]["status"] = "unavailable"
            routes[route_name]["degraded"] = True
            routes[route_name]["error"] = "route callback unavailable"
            continue
        if not _acquire_route_slot():
            routes[route_name]["status"] = "unavailable"
            routes[route_name]["degraded"] = True
            routes[route_name]["error"] = "route_worker_limit"
            continue
        jobs.append(
            (
                route_name,
                lambda text=query, func=callback: func(text),
                timeout_ms,
            )
        )

    raw = _run_route_jobs(jobs, tick)
    merged: dict[str, dict[str, Any]] = {}
    any_route_truncated = False
    for route_name in ROUTE_NAMES:
        route = routes[route_name]
        result = raw.get(route_name)
        if result is None:
            continue
        route["elapsed_ms"] = result["elapsed_ms"]
        if not result["ok"]:
            route["status"] = result["status"]
            payload = result["payload"]
            if isinstance(payload, SeedRouteUnavailable):
                route["status"] = "unavailable"
                route["error"] = payload.reason
            else:
                route["error"] = result["error"]
            route["degraded"] = True
            continue
        try:
            rows, truncated = _normalize_route(
                route_name, result["payload"], settings.candidate_top_k
            )
        except Exception as exc:  # noqa: BLE001 - malformed route output degrades only itself
            route["status"] = "error"
            route["degraded"] = True
            route["error"] = f"{type(exc).__name__}: {str(exc)[:200]}"
            continue
        route["status"] = "ok"
        route["count"] = len(rows)
        route["truncated"] = truncated
        any_route_truncated = any_route_truncated or truncated
        for row in rows:
            node_id = row["node_id"]
            entry = merged.get(node_id)
            if entry is None:
                entry = {
                    "score": 0.0,
                    "sources": set(),
                    "fields": set(),
                    "route_scores": {},
                }
                merged[node_id] = entry
            entry["sources"].add(route_name)
            entry["fields"].update(row["fields"])
            entry["route_scores"][route_name] = row["score"]
            if row["score"] > entry["score"]:
                entry["score"] = row["score"]

    ordered = sorted(
        merged.items(), key=lambda pair: (-pair[1]["score"], pair[0])
    )
    total_before = len(ordered)
    kept = ordered[: settings.candidate_top_k]
    final_truncated = total_before > len(kept)
    seeds: list[dict[str, Any]] = []
    for node_id, entry in kept:
        sources = [name for name in ROUTE_NAMES if name in entry["sources"]]
        route_scores = {
            name: float(entry["route_scores"][name])
            for name in ROUTE_NAMES
            if name in entry["route_scores"]
        }
        seeds.append(
            {
                "node_id": node_id,
                "score": float(entry["score"]),
                "sources": sources,
                "fields": _ordered_fields(entry["fields"]),
                "route_scores": route_scores,
            }
        )
    degraded_routes = [
        name for name in ROUTE_NAMES if routes[name]["degraded"]
    ]
    elapsed = max(0.0, (tick() - started) * 1000.0)
    return {
        "query": query,
        "seeds": seeds,
        "seed_scores": {item["node_id"]: item["score"] for item in seeds},
        "degraded": bool(degraded_routes),
        "degraded_routes": degraded_routes,
        "routes": routes,
        "top_k": int(settings.candidate_top_k),
        "truncated": bool(any_route_truncated or final_truncated),
        "total_candidates_before_truncate": int(total_before),
        "elapsed_ms": round(elapsed, 3),
    }


class SeedCollector:
    """Wire the existing retrieval helpers into :func:`gather_seeds`.

    The collector is read-only over the memory store: keyword/semantic routes
    read the rebuilt derived cache (``retrieval_cache.sqlite3``) and the alias
    route reads active node titles.  No edges, channels or node rows are
    written.  Callers that have an engine and a T-1831 ``RetrievalSettings``
    can call :meth:`gather` directly; a semantic route without an embedder
    degrades to ``unavailable`` while keyword/alias still return normally.
    """

    def __init__(
        self,
        engine: Any,
        settings: RetrievalSettings,
        *,
        embedder: Any | None = None,
        clock: Any | None = None,
        cache_path: str | Path | None = None,
    ) -> None:
        self._engine = engine
        self._settings = settings
        self._clock = clock or SystemClock()
        self._embeddings = EmbeddingRuntime(settings, embedder, self._clock)
        limits = getattr(engine, "storage_limits", None)
        self._busy_timeout_ms = int(getattr(limits, "busy_timeout_ms", 5000))
        if cache_path is not None:
            self._cache_path = Path(cache_path)
        else:
            bank_dir = getattr(engine, "bank_dir", None)
            self._cache_path = (
                Path(bank_dir) / CACHE_FILE_NAME if bank_dir is not None else None
            )

    def _connect(self) -> sqlite3.Connection:
        if self._cache_path is None:
            raise SeedRouteUnavailable("retrieval_cache_unavailable")
        return DerivedCache(self._cache_path, self._busy_timeout_ms).connect()

    def keyword(self, query: str) -> list[Any]:
        connection = self._connect()
        try:
            return keyword_candidates(
                connection,
                query,
                self._settings,
                limit=self._settings.candidate_top_k,
            )
        finally:
            connection.close()

    def alias(self, query: str) -> list[Any]:
        nodes = self._engine.nodes.list(status="active")
        return alias_keyword_hits(
            eligible_nodes(nodes, self._settings), query
        )

    def semantic(self, query: str) -> list[Any]:
        vector, reason = self._embeddings.query_vector(query)
        if vector is None:
            raise SeedRouteUnavailable(reason or "embedding_not_ready")
        connection = self._connect()
        try:
            return semantic_candidates(connection, vector, self._settings)
        finally:
            connection.close()

    def seed_settings(self) -> SeedSettings:
        return seed_settings_from_retrieval_settings(self._settings)

    def gather(self, query: str, *, clock: Callable[[], float] | None = None) -> dict[str, Any]:
        return gather_seeds(
            query,
            settings=self.seed_settings(),
            keyword=self.keyword,
            semantic=self.semantic,
            alias=self.alias,
            clock=clock,
        )


__all__ = [
    "ROUTE_NAMES",
    "ROUTE_THREAD_PREFIX",
    "ROUTE_WORKER_LIMIT",
    "SeedCollector",
    "SeedHit",
    "SeedRouteUnavailable",
    "SeedSettings",
    "gather_seeds",
    "outstanding_route_workers",
    "seed_settings_from_parameters",
    "seed_settings_from_retrieval_settings",
]
