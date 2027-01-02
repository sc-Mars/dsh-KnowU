"""Double-layer ``log_search``: consolidated memory layer + original log layer.

Implements KU-PRD-C-5696 / 5697 (T-1833) and the v5.1.2 DSH original-log layer
engine side (KU-PRD-C-6010 / 6011 / 6012, T-1855):

* memory layer reuses :class:`RetrievalService` in ``read_only=True`` mode (no
  query_id issued, no query action/exposure/T10 writeback/P link);
* log layer searches the derived :class:`LogReferenceIndex` (hashed keyword
  tokens + vectors + pointers, never a full original copy) and verifies every
  returned fragment through the injected host reader before exposing text;
* the runtime gate is the DSH plugin's double-ended capture state
  (``originals.enabled + generation``) obtained through the same injected host
  reader (``capture_state()``) or an injected ``gate_provider``.  The legacy
  ``capture.log_layer`` parameter is no longer a runtime authority; it is only
  a migration input for the plugin settings switch.  Missing gate state is
  fail-closed (``host_reader_unavailable`` / ``capture_state_missing``);
* only DSH is a supported host (other hosts degrade with ``host_not_supported``).
"""

from __future__ import annotations

import json
import math
import os
import re
import secrets
import sqlite3
import unicodedata
from datetime import timezone
from pathlib import Path
from typing import Any, Mapping, Sequence

from ..storage import Actor, SystemClock, sha256_hex
from .defaults import FailClosedHostOriginalReader
from .embeddings import EmbeddingRuntime
from .errors import RetrievalError
from .log_reference_index import (
    LOG_INDEX_FILE_NAME,
    LOG_INDEX_SCHEMA_VERSION,
    LogReferenceIndex,
    keyword_token_hashes,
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
LOG_LAYER_GATE_CHANGED = "log_layer_gate_changed"
HOST_READER_UNAVAILABLE = "host_reader_unavailable"
HOST_NOT_SUPPORTED = "host_not_supported"
READBACK_FAILED = "readback_failed"
LOG_INDEX_UNAVAILABLE = "log_index_unavailable"
SCENE_UNRESOLVED = "scene_unresolved"
SOURCE_LAYER_LABELS = {"memory": "记忆层", "log": "原文层"}

# Hard protocol limits (design §8.2 / §4.5) — must never be silently relaxed.
SYNC_MAX_TURNS = 16
SYNC_MAX_POINTERS = 128
SYNC_MAX_BODY_BYTES = 256 * 1024
MAX_POINTER_CODEPOINTS = 8192

_TURN_ID_RE = re.compile(r"^(0|[1-9][0-9]*)$")


def fingerprint_parameters_path(path: str | Path) -> str:
    """Canonical path fingerprint used to confirm the engine's parameters file.

    Normalisation: NFC → ``normcase`` → ``realpath(abspath(expanduser()))`` and
    backslashes folded to ``/``; the fingerprint is the sha256 of the UTF-8
    canonical string.  Paths are never returned to callers; only boolean
    comparison results leave the engine.
    """

    raw = os.path.expanduser(str(path))
    resolved = os.path.realpath(os.path.abspath(raw))
    canonical = unicodedata.normalize("NFC", os.path.normcase(resolved)).replace("\\", "/")
    return sha256_hex(canonical)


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
        gate_provider: Any | None = None,
    ) -> None:
        self._engine = engine
        self._settings = settings
        self._retrieval = retrieval
        self._host_reader = host_reader
        self._parameters = parameter_source
        self._gate_provider = gate_provider
        self._clock = clock or SystemClock()
        self._host = host
        self._actor = actor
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
            if self._index.path.exists():
                stats = self._index.peek_stats()
                summary["log_index_entries"] = int(stats.get("segments") or 0)
        except sqlite3.Error:
            pass
        return summary

    # ------------------------------------------------------------------ gate (double-ended)
    @staticmethod
    def _unavailable_gate(code: str = "capture_state_missing") -> dict[str, Any]:
        return {
            "available": False,
            "enabled": False,
            "generation": None,
            "cause": None,
            "error_code": str(code or "capture_state_missing"),
        }

    @classmethod
    def _normalize_gate(cls, raw: Any) -> dict[str, Any]:
        """Normalise the plugin capture state into one shape (fail-closed)."""

        if raw is None:
            return cls._unavailable_gate()
        if isinstance(raw, Mapping):
            if raw.get("available") is False or raw.get("ok") is False:
                code = raw.get("reason") or raw.get("code") or raw.get("error_code")
                return cls._unavailable_gate(str(code or "capture_state_missing"))
            source: Any = raw
            nested = raw.get("originals")
            if isinstance(nested, Mapping):
                source = nested
            enabled = source.get("enabled")
            generation = source.get("generation")
            cause = source.get("cause")
        else:
            if getattr(raw, "available", True) is False:
                code = getattr(raw, "reason", None) or getattr(raw, "code", None)
                return cls._unavailable_gate(str(code or "capture_state_missing"))
            enabled = getattr(raw, "enabled", None)
            generation = getattr(raw, "generation", None)
            cause = getattr(raw, "cause", None)
        if not isinstance(enabled, bool):
            return cls._unavailable_gate()
        if isinstance(generation, bool) or not isinstance(generation, int) or generation < 0:
            if enabled:
                # An enabled gate without a valid generation cannot be double-checked.
                return cls._unavailable_gate()
            generation = None
        if not isinstance(cause, str) or not cause.strip():
            cause = None
        return {
            "available": True,
            "enabled": enabled,
            "generation": generation,
            "cause": cause,
            "error_code": None,
        }

    def _read_gate(self) -> dict[str, Any]:
        try:
            if self._gate_provider is not None:
                raw = self._gate_provider() if callable(self._gate_provider) else self._gate_provider
            else:
                capture = getattr(self._host_reader, "capture_state", None)
                if not callable(capture):
                    return self._unavailable_gate()
                raw = capture()
        except Exception as exc:  # noqa: BLE001 - gate read failures degrade explicitly
            code = getattr(exc, "code", None) or "host_reader_unavailable"
            return self._unavailable_gate(str(code))
        return self._normalize_gate(raw)

    def _host_ready(self) -> bool:
        return self._host_reader is not None and not isinstance(
            self._host_reader, FailClosedHostOriginalReader
        )

    def log_layer_status(self) -> dict[str, Any]:
        """Current (hot) log-layer availability, gate reason and disabled cause."""

        supported = self._host in SUPPORTED_HOSTS
        ready = self._host_ready()
        gate = self._read_gate()
        reason: str | None = None
        disabled_cause: str | None = None
        if not supported:
            reason = HOST_NOT_SUPPORTED
        elif not gate["available"]:
            reason = HOST_READER_UNAVAILABLE
            disabled_cause = gate.get("error_code") or "capture_state_missing"
        elif not ready:
            reason = HOST_READER_UNAVAILABLE
        elif not gate["enabled"]:
            reason = LOG_LAYER_DISABLED
            disabled_cause = gate.get("cause") or "disabled"
        enabled = bool(supported and ready and gate["available"] and gate["enabled"])
        return {
            "enabled": enabled,
            "host": self._host,
            "host_supported": supported,
            "host_reader_ready": ready,
            "available": reason is None,
            "reason": reason,
            "disabled_cause": disabled_cause,
            "generation": gate.get("generation"),
        }

    def _require_log_layer(self) -> dict[str, Any]:
        status = self.log_layer_status()
        reason = status["reason"]
        if reason is None:
            return status
        details = {
            "host": self._host,
            "disabled_cause": status.get("disabled_cause"),
            "generation": status.get("generation"),
        }
        if reason == LOG_LAYER_DISABLED:
            raise RetrievalError(
                LOG_LAYER_DISABLED,
                "DSH 原文日志层已关闭（设置开关/迁移闭闸）；不采集、不索引、不返回原文层",
                details,
            )
        if reason == HOST_NOT_SUPPORTED:
            raise RetrievalError(
                HOST_NOT_SUPPORTED,
                "encrypted/unsupported host cannot expose accessible originals",
                details,
            )
        raise RetrievalError(
            HOST_READER_UNAVAILABLE,
            "host original reader or capture gate state is unavailable",
            details,
        )

    def _assert_gate(self, expected_generation: Any) -> dict[str, Any]:
        """Re-read the gate before a write; reject disabled/changed generations."""

        status = self.log_layer_status()
        reason = status["reason"]
        if reason == LOG_LAYER_DISABLED:
            raise RetrievalError(
                LOG_LAYER_DISABLED,
                "DSH 原文日志层在提交前已关闭；本次不写入索引",
                {"disabled_cause": status.get("disabled_cause")},
            )
        if reason is not None:
            code = HOST_NOT_SUPPORTED if reason == HOST_NOT_SUPPORTED else HOST_READER_UNAVAILABLE
            raise RetrievalError(
                code,
                "host original log layer is unavailable before commit; nothing was written",
                {"disabled_cause": status.get("disabled_cause")},
            )
        if status.get("generation") != expected_generation:
            raise RetrievalError(
                LOG_LAYER_GATE_CHANGED,
                "capture generation changed before commit; nothing was written",
                {
                    "expected_generation": expected_generation,
                    "generation": status.get("generation"),
                },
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

    # ------------------------------------------------------------------ scene resolution
    def _ensure_scene_id(self, cwd: Any) -> str:
        """Resolve (and if needed bind) a real workspace directory to its scene.

        Never guesses a default scene: an empty/non-existent/unresolvable cwd is
        ``scene_unresolved`` and writes nothing.
        """

        if not isinstance(cwd, str) or not cwd.strip():
            raise RetrievalError("invalid_argument", "cwd is required", {"field": "cwd"})
        scenes = getattr(self._engine, "scenes", None)
        if scenes is None:
            raise RetrievalError(
                SCENE_UNRESOLVED,
                "scene registry is unavailable; scene not resolved",
                {"field": "cwd"},
            )
        try:
            candidate = Path(cwd.strip())
            if not candidate.exists() or not candidate.is_dir():
                raise RetrievalError(
                    SCENE_UNRESOLVED,
                    "cwd is not a real directory; scene not resolved",
                    {"field": "cwd"},
                )
            existing = scenes.get_by_workspace_path(cwd)
        except RetrievalError:
            raise
        except (OSError, ValueError) as exc:
            raise RetrievalError(
                SCENE_UNRESOLVED,
                "cwd cannot be normalised to a workspace scene",
                {"field": "cwd"},
            ) from exc
        if existing is not None:
            return str(existing.scene_id)
        actor = self._actor or Actor("program", "v512:log-engine")
        try:
            ctx = self._engine.issue_context(
                operation_id="op:log-sync-scene:" + secrets.token_hex(8), actor=actor
            )
            record = scenes.bind_workspace(cwd, ctx)
            return str(record.scene_id)
        except Exception as exc:  # noqa: BLE001 - never guess a scene on failure
            raise RetrievalError(
                SCENE_UNRESOLVED,
                "scene could not be ensured for cwd; nothing indexed",
                {"field": "cwd", "reason": getattr(exc, "code", type(exc).__name__)},
            ) from exc

    # ------------------------------------------------------------------ index ingestion (legacy test/compat paths)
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

        status = self._require_log_layer()
        generation = status.get("generation")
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
        # Double-ended gate: the generation captured before readback must still hold.
        self._assert_gate(generation)
        text = verified["text"]
        effective_ts = ts if ts is not None else pointer_timestamp(validated)
        if effective_ts is None and recorded_at is not None:
            effective_ts = parse_timestamp(recorded_at)
        vector = None
        if self._embedding_ready():
            try:
                vectors = self._embeddings.embed_documents([text])
                if isinstance(vectors, list) and vectors:
                    vector = vectors[0]
            except Exception:  # noqa: BLE001 - embedding must only degrade
                vector = None
        self._assert_gate(generation)
        return self._index.upsert(
            validated,
            text,
            scene_id=scene_id,
            ts=effective_ts,
            source=source,
            vector=vector,
            model_meta=self._model_meta() if vector is not None else None,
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

    # ------------------------------------------------------------------ sync / purge / status (v5.1.2)
    def _validate_sync_request(
        self,
        host: str,
        session: Any,
        cwd: Any,
        turns: Any,
        generation: Any,
    ) -> list[dict[str, Any]]:
        """Step 1 of the fixed order: parameters / limits, zero side effects."""

        if host not in SUPPORTED_HOSTS:
            raise RetrievalError(
                HOST_NOT_SUPPORTED,
                "only the dsh host is supported for original log indexing",
                {"host": host},
            )
        if not isinstance(session, str) or not session.strip():
            raise RetrievalError(
                "invalid_argument", "session must be a non-empty string", {"field": "session"}
            )
        if not isinstance(cwd, str) or not cwd.strip():
            raise RetrievalError(
                "invalid_argument", "cwd must be a non-empty string", {"field": "cwd"}
            )
        if isinstance(generation, bool) or not isinstance(generation, int) or generation < 0:
            raise RetrievalError(
                "invalid_argument",
                "generation must be an integer >= 0",
                {"field": "generation"},
            )
        if not isinstance(turns, (list, tuple)) or not turns:
            raise RetrievalError(
                "invalid_argument",
                "turns must be a non-empty list",
                {"field": "turns"},
            )
        if len(turns) > SYNC_MAX_TURNS:
            raise RetrievalError(
                "invalid_argument",
                f"turns exceeds the hard limit of {SYNC_MAX_TURNS} per sync",
                {"field": "turns", "max_turns": SYNC_MAX_TURNS},
            )
        try:
            estimated = json.dumps(
                {
                    "schema_version": 1,
                    "host": host,
                    "generation": generation,
                    "session": session,
                    "cwd": cwd,
                    "turns": list(turns),
                },
                ensure_ascii=False,
                separators=(",", ":"),
                default=str,
            ).encode("utf-8")
        except (TypeError, ValueError) as exc:
            raise RetrievalError(
                "invalid_argument", "sync request is not JSON-serialisable", {"field": "turns"}
            ) from exc
        if len(estimated) > SYNC_MAX_BODY_BYTES:
            raise RetrievalError(
                "invalid_argument",
                "sync request exceeds the hard body limit of 256 KiB",
                {"field": "turns", "max_body_bytes": SYNC_MAX_BODY_BYTES},
            )
        total_pointers = 0
        normalized: list[dict[str, Any]] = []
        seen_turns: set[str] = set()
        for raw_turn in turns:
            if not isinstance(raw_turn, Mapping):
                raise RetrievalError(
                    "invalid_argument", "each turn must be an object", {"field": "turns"}
                )
            turn_id = raw_turn.get("turn")
            if not isinstance(turn_id, str) or not _TURN_ID_RE.match(turn_id):
                raise RetrievalError(
                    "invalid_argument",
                    "turn must be a canonical decimal string",
                    {"field": "turn"},
                )
            if turn_id in seen_turns:
                raise RetrievalError(
                    "invalid_argument",
                    "duplicate turn in one sync request",
                    {"field": "turns", "turn": turn_id},
                )
            seen_turns.add(turn_id)
            ts_raw = raw_turn.get("ts")
            ts_value: float | None = None
            if ts_raw is not None:
                if (
                    isinstance(ts_raw, bool)
                    or not isinstance(ts_raw, (int, float))
                    or not math.isfinite(float(ts_raw))
                ):
                    raise RetrievalError(
                        "invalid_argument",
                        "turn.ts must be a finite epoch-seconds number",
                        {"field": "ts", "turn": turn_id},
                    )
                ts_value = float(ts_raw)
            raw_pointers = raw_turn.get("pointers")
            if not isinstance(raw_pointers, (list, tuple)):
                raise RetrievalError(
                    "invalid_argument",
                    "turn.pointers must be a list",
                    {"field": "pointers", "turn": turn_id},
                )
            total_pointers += len(raw_pointers)
            if total_pointers > SYNC_MAX_POINTERS:
                raise RetrievalError(
                    "invalid_argument",
                    f"pointers exceed the hard limit of {SYNC_MAX_POINTERS} per sync",
                    {"field": "pointers", "max_pointers": SYNC_MAX_POINTERS},
                )
            pointers: list[dict[str, Any]] = []
            seen_refs: set[str] = set()
            for raw_pointer in raw_pointers:
                validated = validate_pointer(raw_pointer)
                if validated["host"] not in SUPPORTED_HOSTS:
                    raise RetrievalError(
                        HOST_NOT_SUPPORTED,
                        "only the dsh host is supported for original log pointers",
                        {"host": validated["host"]},
                    )
                ref_id = build_original_index_ref(validated)
                if (
                    validated["host"] != host
                    or validated["session"] != session
                    or validated["turn"] != turn_id
                ):
                    raise RetrievalError(
                        "invalid_argument",
                        "pointer host/session/turn must match the sync request",
                        {"field": "pointers", "pointer_id": ref_id},
                    )
                span = validated["offset"]["end"] - validated["offset"]["start"]
                if span > MAX_POINTER_CODEPOINTS:
                    raise RetrievalError(
                        "reference_pointer_out_of_range",
                        f"pointer span exceeds {MAX_POINTER_CODEPOINTS} code points",
                        {"pointer_id": ref_id, "max_codepoints": MAX_POINTER_CODEPOINTS},
                    )
                if ref_id in seen_refs:
                    # Duplicate pointer in one request: index once (idempotent).
                    continue
                seen_refs.add(ref_id)
                pointers.append(validated)
            normalized.append(
                {
                    "turn": turn_id,
                    "ts": ts_value,
                    "pointers": pointers,
                    "ref_ids": sorted(seen_refs),
                }
            )
        return normalized

    def sync_turns(
        self,
        session: Any,
        cwd: Any,
        turns: Any,
        generation: Any,
        *,
        host: str | None = None,
    ) -> dict[str, Any]:
        """Synchronise whole turns from the DSH plugin into the derived index.

        Fixed order: parameters/limits → gate + generation → ensure_scene →
        unchanged check → per-pointer host readback (code-point span + UTF-8
        SHA-256) → gate/generation re-check → in-memory tokens/vectors → gate
        re-check → single-transaction whole-turn replacement.  Failed or
        vanished old pointers are removed; no raw text is persisted.
        """

        effective_host = host if host is not None else self._host
        # (1) parameters / size — no side effects, no host/gate reads.
        normalized = self._validate_sync_request(
            effective_host, session, cwd, turns, generation
        )
        # (2) gate + generation.
        status = self._require_log_layer()
        if status.get("generation") != generation:
            raise RetrievalError(
                LOG_LAYER_GATE_CHANGED,
                "capture generation does not match the sync request; nothing was written",
                {
                    "expected_generation": generation,
                    "generation": status.get("generation"),
                },
            )
        # (3) ensure_scene — fail closed, never guess a default scene.
        scene_id = self._ensure_scene_id(cwd)
        results: list[dict[str, Any]] = []
        for turn in normalized:
            turn_id = turn["turn"]
            # (4) unchanged: same ref_id set and same scene → skip readback/embed.
            try:
                stored = self._index.get_turn(effective_host, session, turn_id)
            except sqlite3.Error as exc:
                raise RetrievalError(
                    LOG_INDEX_UNAVAILABLE,
                    "derived log index is unavailable",
                    {"turn": turn_id},
                ) from exc
            if (
                stored is not None
                and stored.get("scene_id") == scene_id
                and sorted(str(item) for item in (stored.get("ref_ids") or []))
                == turn["ref_ids"]
            ):
                results.append(
                    {
                        "turn": turn_id,
                        "status": "unchanged",
                        "indexed": 0,
                        "unchanged": True,
                        "removed": 0,
                        "failed": [],
                    }
                )
                continue
            # (5) per-pointer host readback with code-point span + UTF-8 sha256.
            prepared: list[dict[str, Any]] = []
            failed: list[dict[str, Any]] = []
            for pointer in turn["pointers"]:
                ref_id = build_original_index_ref(pointer)
                try:
                    verified = verify_pointer_readback(
                        pointer,
                        self._host_reader,
                        timeout_ms=self._settings.host_timeout_ms,
                    )
                except RetrievalError as exc:
                    failed.append({"ref_id": ref_id, "code": exc.code})
                    continue
                except Exception as exc:  # noqa: BLE001 - structured per-pointer failure
                    failed.append(
                        {
                            "ref_id": ref_id,
                            "code": getattr(exc, "code", None) or "reference_readback_failed",
                        }
                    )
                    continue
                prepared.append(
                    {"pointer": pointer, "text": verified["text"], "ref_id": ref_id}
                )
            # (6) gate/generation re-check before any token/vector work.
            self._assert_gate(generation)
            # (7) in-memory token hashes + vectors (embedding failure only degrades).
            embedding_ready = self._embedding_ready()
            model_meta = self._model_meta()
            rows: list[dict[str, Any]] = []
            for item in prepared:
                text = item["text"]
                term_hashes = sorted(set(keyword_token_hashes(text)))
                vector = None
                if embedding_ready:
                    try:
                        vectors = self._embeddings.embed_documents([text])
                        if isinstance(vectors, list) and vectors:
                            vector = vectors[0]
                    except Exception:  # noqa: BLE001 - keyword indexing continues
                        vector = None
                pointer = item["pointer"]
                row_ts = turn["ts"] if turn["ts"] is not None else pointer_timestamp(pointer)
                rows.append(
                    {
                        "pointer": pointer,
                        "scene_id": scene_id,
                        "ts": row_ts,
                        "source": effective_host,
                        "term_hashes": term_hashes,
                        "vector": vector,
                        "model_meta": model_meta if vector is not None else None,
                    }
                )
            # gate/generation re-check immediately before the write transaction.
            self._assert_gate(generation)
            # (8) single transaction whole-turn replacement.
            try:
                outcome = self._index.replace_turn(
                    effective_host,
                    session,
                    turn_id,
                    scene_id=scene_id,
                    rows=rows,
                    ts=turn["ts"],
                    source=effective_host,
                )
            except sqlite3.Error as exc:
                raise RetrievalError(
                    LOG_INDEX_UNAVAILABLE,
                    "derived log index is unavailable or not writable",
                    {"turn": turn_id},
                ) from exc
            failed.extend(outcome.get("failed") or [])
            results.append(
                {
                    "turn": turn_id,
                    "status": "indexed",
                    "indexed": int(outcome["segments"]),
                    "unchanged": False,
                    "removed": int(outcome["removed"]),
                    "failed": failed,
                }
            )
        return {
            "ok": True,
            "host": effective_host,
            "session": session,
            "scene_id": scene_id,
            "generation": generation,
            "turns": results,
        }

    def purge_session(self, session: Any, *, host: str | None = None) -> dict[str, Any]:
        """Delete derived rows of one session; gate/generation independent, idempotent."""

        effective_host = host if host is not None else self._host
        if effective_host not in SUPPORTED_HOSTS:
            raise RetrievalError(
                HOST_NOT_SUPPORTED,
                "only the dsh host is supported for original log purge",
                {"host": effective_host},
            )
        if not isinstance(session, str) or not session.strip():
            raise RetrievalError(
                "invalid_argument", "session must be a non-empty string", {"field": "session"}
            )
        try:
            removed = self._index.delete_session(effective_host, session)
        except sqlite3.Error as exc:
            raise RetrievalError(
                LOG_INDEX_UNAVAILABLE,
                "derived log index is unavailable",
            ) from exc
        return {
            "ok": True,
            "host": effective_host,
            "session": session,
            "removed_segments": int(removed["removed_segments"]),
            "removed_turns": int(removed["removed_turns"]),
            "removed_terms": int(removed["removed_terms"]),
        }

    def status(
        self, *, candidate_parameters_fingerprint: str | None = None
    ) -> dict[str, Any]:
        """Log-layer/gate/index status for the internal status route (no raw text)."""

        log_status = self.log_layer_status()
        try:
            stats = self._index.peek_stats()
            if stats.get("instance_id") is None and log_status.get("enabled"):
                # The disposable index was deleted/rebuilt.  While the gate is
                # open, materialise a fresh empty index so the plugin receives a
                # NEW instance id and reconciles from scratch (never a stale
                # skip).  When the gate is closed we never create/write here.
                connection = self._index.connect()
                connection.close()
                stats = self._index.peek_stats()
        except sqlite3.Error as exc:
            raise RetrievalError(
                LOG_INDEX_UNAVAILABLE,
                "derived log index is unreadable",
            ) from exc
        response: dict[str, Any] = {
            "enabled": bool(log_status.get("enabled")),
            "available": bool(log_status.get("available")),
            "reason": log_status.get("reason"),
            "disabled_cause": log_status.get("disabled_cause"),
            "generation": log_status.get("generation"),
            "host": self._host,
            "host_supported": bool(log_status.get("host_supported")),
            "host_reader_ready": bool(log_status.get("host_reader_ready")),
            "index": {
                "schema_version": int(stats.get("schema_version") or LOG_INDEX_SCHEMA_VERSION),
                "instance_id": stats.get("instance_id"),
                "path_kind": "bank_derived",
                "segments": int(stats.get("segments") or 0),
                "sessions": int(stats.get("sessions") or 0),
                "turns": int(stats.get("turns") or 0),
            },
        }
        if candidate_parameters_fingerprint is not None:
            confirmed = False
            candidate = candidate_parameters_fingerprint
            if isinstance(candidate, str) and candidate.strip():
                source_path = (
                    getattr(self._parameters, "source_path", None)
                    if self._parameters is not None
                    else None
                )
                if isinstance(source_path, str) and source_path.strip():
                    try:
                        confirmed = (
                            fingerprint_parameters_path(source_path)
                            == candidate.strip().lower()
                        )
                    except OSError:
                        confirmed = False
            response["legacy_source"] = {"parameters_file_confirmed": bool(confirmed)}
        return response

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

        # Read-only query must not create an index file when none exists yet.
        index_present = self._index.path.exists()
        keyword_scores: dict[str, float] = {}
        semantic_scores: dict[str, float] = {}
        time_scores: dict[str, float] = {}
        if keyword_allowed and index_present:
            for hit in self._index.search_keyword(query, scene_ids=scene_ids, limit=None):
                keyword_scores[str(hit["ref_id"])] = float(hit["keyword_score"])
        if semantic_vector is not None and index_present:
            for hit in self._index.search_semantic(
                semantic_vector,
                scene_ids=scene_ids,
                min_similarity=settings.min_similarity,
            ):
                semantic_scores[str(hit["ref_id"])] = float(hit["semantic_score"])
        time_is_candidate_source = time_allowed and (
            explicit or after is not None or before is not None
        )
        if time_is_candidate_source and index_present:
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
        entries = (
            {entry["ref_id"]: entry for entry in self._index.list_entries(scene_ids=scene_ids)}
            if index_present
            else {}
        )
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
                    "source_layer_label": SOURCE_LAYER_LABELS["memory"],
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
                        "source_layer_label": SOURCE_LAYER_LABELS["log"],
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
                    "reason": log_status.get("reason"),
                    "disabled_cause": log_status.get("disabled_cause"),
                    "source_layer_label": SOURCE_LAYER_LABELS["log"],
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
        except RetrievalError:
            self._observations["readback_failures"] += 1
            raise
        text = verified["text"]
        settings = self._settings
        deposited = self.linker.deposited_nodes_for_pointer(validated)
        response: dict[str, Any] = {
            "ok": True,
            "source_layer": "log",
            "source_layer_label": SOURCE_LAYER_LABELS["log"],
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
    "LOG_LAYER_GATE_CHANGED",
    "LOG_MODES",
    "LOG_SOURCE_LAYERS",
    "LogSearchService",
    "MAX_POINTER_CODEPOINTS",
    "READBACK_FAILED",
    "SCENE_UNRESOLVED",
    "SOURCE_LAYER_LABELS",
    "SUPPORTED_HOSTS",
    "SYNC_MAX_BODY_BYTES",
    "SYNC_MAX_POINTERS",
    "SYNC_MAX_TURNS",
    "fingerprint_parameters_path",
]
