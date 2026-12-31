"""Persistent consolidation pipeline: queue, extractor, write gate, channel edges (5713).

The queue is the 0005 ``consolidation_jobs`` table (DB durable; no in-memory task
list).  Jobs are only processed through explicit calls (``consolidate`` /
``run_pending`` / ``on_exit``); no daemon or background thread is started.

Pipeline for one job:

1. extract independent conclusions from the stored turns (max ``max_extract``);
2. create each conclusion as a node ONLY through the M2 write gate
   (``WritePolicyService.save``): source refs + evidence mandatory, duplicate
   titles go through the standard gate (exact duplicate is reused, never
   re-created);
3. connect related edges with P or A only.  P is capped at <= 0.3, A requires
   explicit evidence; U is NEVER fabricated by consolidation;
4. store the job result/status in the queue row.

Idempotency is layered: the enqueue idempotency key dedupes the same batch in
the dedupe window, the write gate reuses an exact duplicate node on rerun, and
each edge delta carries a deterministic ``signal_id`` in its evidence so the
same job/session never accumulates the same channel twice.
"""

from __future__ import annotations

import json
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Callable, Mapping, Sequence

from m1_memory_core.storage import (
    Actor,
    ConsolidationCompleteOp,
    ConsolidationEnqueueOp,
    canonical_json,
    parse_rfc3339_utc,
    sha256_hex,
)

from ..write.errors import PolicyError

E_CONSOLIDATION_DISABLED = "E_CONSOLIDATION_DISABLED"
E_CONSOLIDATION_JOB_INVALID = "E_CONSOLIDATION_JOB_INVALID"

_MARKER_RE = re.compile(r"^\s*(?:[-*•]\s*)?(结论|事实|决定|偏好|要点)\s*[：:]\s*(.+?)\s*$")
_DEFAULT_HOST = "knowu"
_P_LIMIT = 0.3
_SOURCE_REF_KINDS = ("pointer", "uri", "event")
_EVIDENCE_KINDS = ("reference_text", "observation", "citation", "event")
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")


def _non_empty_str(value: Any) -> bool:
    return isinstance(value, str) and bool(value.strip())


def _valid_source_ref(item: Any) -> bool:
    if not isinstance(item, Mapping):
        return False
    kind = item.get("kind")
    if kind not in _SOURCE_REF_KINDS:
        return False
    if kind == "pointer":
        if not all(_non_empty_str(item.get(key)) for key in ("host", "session", "turn")):
            return False
        offset = item.get("offset")
        if not isinstance(offset, Mapping):
            return False
        start, end = offset.get("start"), offset.get("end")
        if (
            isinstance(start, bool)
            or not isinstance(start, int)
            or start < 0
            or isinstance(end, bool)
            or not isinstance(end, int)
            or end <= start
        ):
            return False
        digest = item.get("sha256")
        return isinstance(digest, str) and bool(_SHA256_RE.match(digest))
    if kind == "uri":
        return _non_empty_str(item.get("uri"))
    return _non_empty_str(item.get("event_id"))


def _valid_evidence_item(item: Any) -> bool:
    if not isinstance(item, Mapping):
        return False
    kind = item.get("kind")
    if kind not in _EVIDENCE_KINDS:
        return False
    if kind == "reference_text":
        return True
    if kind == "observation":
        note = item.get("note")
        return _non_empty_str(note) and len(note.strip()) <= 2000
    if kind == "citation":
        return _valid_source_ref(item.get("source_ref"))
    return _non_empty_str(item.get("event_id"))


def _read_raw(source: Any, key: str) -> Any:
    getter = getattr(source, "get", None)
    if not callable(getter):
        raise TypeError("parameter source must provide get(key)")
    return getter(key)


def _read_bool(source: Any, key: str) -> bool:
    getter = getattr(source, "get_bool", None)
    value = getter(key) if callable(getter) else _read_raw(source, key)
    if not isinstance(value, bool):
        raise PolicyError("E_PARAM_INVALID_VALUE", f"{key} must be a boolean", details={"key": key})
    return value


def _read_int(source: Any, key: str) -> int:
    getter = getattr(source, "get_int", None)
    value = getter(key) if callable(getter) else _read_raw(source, key)
    if isinstance(value, bool) or not isinstance(value, int):
        raise PolicyError("E_PARAM_INVALID_VALUE", f"{key} must be an integer", details={"key": key})
    return value


def _parse_ts(value: str) -> datetime:
    text = str(value)
    try:
        if text.endswith("Z"):
            text = text[:-1] + "+00:00"
        moment = datetime.fromisoformat(text)
    except ValueError:
        moment = parse_rfc3339_utc(str(value))
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return moment.astimezone(timezone.utc)


def _empty_result() -> dict[str, Any]:
    return {
        "extracted": 0,
        "extracted_dropped": 0,
        "created": 0,
        "merged": 0,
        "skipped": 0,
        "edges_created": 0,
        "edges_applied": 0,
        "edges_skipped": 0,
        "node_ids": [],
        "channels": {"P": 0, "A": 0, "U": 0},
        "warnings": [],
        "errors": [],
    }


def _merge_result(into: dict[str, Any], part: Mapping[str, Any]) -> None:
    for key in ("extracted", "extracted_dropped", "created", "merged", "skipped", "edges_created", "edges_applied", "edges_skipped"):
        into[key] = int(into.get(key, 0)) + int(part.get(key, 0))
    into.setdefault("node_ids", []).extend(list(part.get("node_ids") or []))
    channels = into.setdefault("channels", {"P": 0, "A": 0, "U": 0})
    for channel, count in (part.get("channels") or {}).items():
        channels[channel] = int(channels.get(channel, 0)) + int(count)
    into.setdefault("warnings", []).extend(list(part.get("warnings") or []))
    into.setdefault("errors", []).extend(list(part.get("errors") or []))


@dataclass(frozen=True)
class ConsolidationSettings:
    """Effective hot-reloadable consolidation parameters (single source: registry)."""

    enabled: bool
    on_exit_enabled: bool
    batch_size: int
    max_extract: int
    max_concurrency: int
    timeout_ms: int
    dedupe_window_seconds: int


class _JobTimeout(Exception):
    """Internal signal: the job exceeded consolidate.timeout_ms."""


def _run_with_timeout(fn: Callable[[], Any], timeout_s: float) -> Any:
    """Run ``fn`` on a daemon thread and enforce a hard join deadline."""

    if timeout_s <= 0:
        raise _JobTimeout("consolidation timeout")
    box: dict[str, Any] = {}

    def runner() -> None:
        try:
            box["value"] = fn()
        except BaseException as exc:  # noqa: BLE001 - re-raised on the caller thread
            box["error"] = exc

    thread = threading.Thread(target=runner, name="knowu-consolidate-extract", daemon=True)
    thread.start()
    thread.join(timeout_s)
    if thread.is_alive():
        raise _JobTimeout("consolidation timeout")
    if "error" in box:
        raise box["error"]
    return box.get("value")


class StructuredConclusionExtractor:
    """Deterministic zero-LLM extractor for conclusion-forming turns.

    Only explicit conclusions become node bodies:

    * structured ``turn["conclusions"]`` / ``turn["facts"]`` entries
      (string, or ``{title?, body|statement|text, links?, quote?}``);
    * explicit marker lines ``结论：...`` / ``事实：...`` / ``决定：...`` /
      ``偏好：...`` / ``要点：...``.  ``标题｜正文`` (or ``|``) can separate the
      title from the body explicitly.

    Ordinary chat text is never elevated to a node body: it can only serve as
    the raw reference fragment (``reference_text``) behind a source pointer.
    Two or more extracted conclusions in one job receive a same-session
    co-extraction P link (never U, never A without evidence).
    """

    def _derive_title(self, statement: str) -> str:
        title = statement if len(statement) <= 24 else statement[:24].rstrip() + "…"
        if title == statement:
            title = title + "（要点）"
        return title[:32]

    def _entry(
        self,
        *,
        title: Any,
        body: Any,
        links: Any,
        fragment: str | None,
        turn_index: int,
        turn: Mapping[str, Any],
        previous_index: int | None,
        start: int | None = None,
        end: int | None = None,
    ) -> dict[str, Any] | None:
        body_text = body.strip() if isinstance(body, str) else ""
        if not body_text:
            return None
        title_text = title.strip() if isinstance(title, str) else ""
        if not title_text:
            title_text = self._derive_title(body_text)
        if title_text == body_text:
            title_text = self._derive_title(body_text)
        text = str(turn.get("text") or "")
        if fragment is None:
            fragment = text
        if start is None:
            start = text.find(fragment) if fragment and fragment in text else 0
        if end is None:
            end = start + len(fragment) if fragment else len(text)
        if not fragment:
            return None
        if links is None:
            links = (
                [{"target_index": previous_index, "channel": "P"}]
                if previous_index is not None
                else []
            )
        return {
            "title": title_text[:64],
            "body": body_text,
            "links": list(links) if isinstance(links, (list, tuple)) else [],
            "fragment": fragment,
            "start": max(0, int(start)),
            "end": max(0, int(end)),
            "turn_index": turn_index,
            "turn_id": turn.get("turn_id", turn_index),
            "host": turn.get("host") or _DEFAULT_HOST,
        }

    def extract(
        self,
        turns: Sequence[Mapping[str, Any]],
        *,
        max_extract: int,
        scene_id: str | None = None,
        session_id: str | None = None,
    ) -> list[dict[str, Any]]:
        results: list[dict[str, Any]] = []
        for index, turn in enumerate(turns):
            if not isinstance(turn, Mapping):
                continue
            text = str(turn.get("text") or "")
            structured: list[Any] = []
            for key in ("conclusions", "facts"):
                value = turn.get(key)
                if isinstance(value, (list, tuple)):
                    structured.extend(value)
            for item in structured:
                if len(results) >= max_extract:
                    return results
                previous = len(results) - 1 if results else None
                if isinstance(item, Mapping):
                    body = item.get("body") or item.get("statement") or item.get("text")
                    title = item.get("title")
                    fragment = item.get("quote") or item.get("fragment")
                    links = item.get("links")
                    if links is None and previous is not None:
                        links = [{"target_index": previous, "channel": "P"}]
                    entry = self._entry(
                        title=title,
                        body=body,
                        links=links,
                        fragment=fragment if isinstance(fragment, str) and fragment else None,
                        turn_index=index,
                        turn=turn,
                        previous_index=previous,
                    )
                else:
                    body = item if isinstance(item, str) else ""
                    entry = self._entry(
                        title=None,
                        body=body,
                        links=[{"target_index": previous, "channel": "P"}] if previous is not None else [],
                        fragment=None,
                        turn_index=index,
                        turn=turn,
                        previous_index=previous,
                    )
                if entry is not None:
                    results.append(entry)
            offset = 0
            for line in text.splitlines(keepends=True):
                if len(results) >= max_extract:
                    return results
                raw_line = line.rstrip("\r\n")
                match = _MARKER_RE.match(raw_line)
                if match is not None:
                    previous = len(results) - 1 if results else None
                    content = match.group(2).strip()
                    title: Any = None
                    body = content
                    for separator in ("｜", "|"):
                        if separator in content:
                            head, tail = content.split(separator, 1)
                            if head.strip() and tail.strip():
                                title = head.strip()
                                body = tail.strip()
                            break
                    entry = self._entry(
                        title=title,
                        body=body,
                        links=[{"target_index": previous, "channel": "P"}] if previous is not None else [],
                        fragment=raw_line,
                        turn_index=index,
                        turn=turn,
                        previous_index=previous,
                        start=offset,
                        end=offset + len(raw_line),
                    )
                    if entry is not None:
                        results.append(entry)
                offset += len(line)
        return results[:max_extract]


class ConsolidationService:
    """Durable queue + idempotent post-write consolidation (M2 policy)."""

    def __init__(
        self,
        engine: Any,
        parameter_source: Any,
        *,
        write_service: Any | None = None,
        extractor: Any | None = None,
        clock: Any | None = None,
        max_attempts: int = 3,
    ) -> None:
        self._engine = engine
        self._parameters = parameter_source
        if write_service is None:
            from ..write.service import WritePolicyService

            write_service = WritePolicyService(engine, parameter_source)
        self._write = write_service
        self._extractor = extractor or StructuredConclusionExtractor()
        self._clock = clock
        self._max_attempts = max(1, int(max_attempts))
        self._lock = threading.RLock()
        self._node_lock = threading.RLock()

    # ------------------------------------------------------------------ props
    @property
    def engine(self) -> Any:
        return self._engine

    @property
    def write_service(self) -> Any:
        return self._write

    @property
    def extractor(self) -> Any:
        return self._extractor

    # ------------------------------------------------------------------ params
    def load_settings(self) -> ConsolidationSettings:
        settings = ConsolidationSettings(
            enabled=_read_bool(self._parameters, "consolidate.enabled"),
            on_exit_enabled=_read_bool(self._parameters, "consolidate.on_exit_enabled"),
            batch_size=_read_int(self._parameters, "consolidate.batch_size"),
            max_extract=_read_int(self._parameters, "consolidate.max_extract"),
            max_concurrency=_read_int(self._parameters, "consolidate.max_concurrency"),
            timeout_ms=_read_int(self._parameters, "consolidate.timeout_ms"),
            dedupe_window_seconds=_read_int(self._parameters, "consolidate.dedupe_window_seconds"),
        )
        if settings.batch_size < 1 or settings.max_extract < 1 or settings.max_concurrency < 1:
            raise PolicyError(
                "E_PARAM_INVALID_VALUE",
                "consolidation batch/extract/concurrency must be >= 1",
            )
        if settings.timeout_ms < 1 or settings.dedupe_window_seconds < 1:
            raise PolicyError(
                "E_PARAM_INVALID_VALUE",
                "consolidation timeout/dedupe window must be >= 1",
            )
        return settings

    def _params(self) -> Any:
        from ..write.params import resolve_policy_params

        return resolve_policy_params(self._parameters)

    # ------------------------------------------------------------------ time
    def _now_rfc3339(self) -> str:
        clock = self._clock
        if clock is None:
            return str(self._engine.now_rfc3339())
        value = clock() if callable(clock) else clock
        if isinstance(value, datetime):
            moment = value if value.tzinfo is not None else value.replace(tzinfo=timezone.utc)
            return moment.astimezone(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")
        if hasattr(value, "isoformat"):
            return str(value.isoformat())
        return str(value)

    # ------------------------------------------------------------------ context
    def _ctx(self, operation_id: str, actor: Actor) -> Any:
        return self._engine.issue_context(operation_id=operation_id, actor=actor)

    @staticmethod
    def _require_actor(actor: Any) -> Actor:
        if actor is None:
            return Actor("program", "program:consolidation")
        if not isinstance(actor, Actor):
            raise PolicyError(E_CONSOLIDATION_JOB_INVALID, "actor must be an Actor", details={"field": "actor"})
        return actor

    # ------------------------------------------------------------------ reads
    def get_job(self, job_id: str) -> dict[str, Any] | None:
        return self._engine.consolidation_jobs.get(job_id)

    def stats(self) -> dict[str, int]:
        return self._engine.consolidation_jobs.stats()

    def pending_count(self, scene_id: str | None = None) -> int:
        return self._engine.consolidation_jobs.pending_count(scene_id=scene_id)

    # ------------------------------------------------------------------ queue
    def _idempotency_key(
        self,
        scene_id: str,
        session_id: str,
        turns: Sequence[Mapping[str, Any]],
        settings: ConsolidationSettings,
        now_text: str,
    ) -> str:
        now_dt = _parse_ts(now_text)
        bucket = int(now_dt.timestamp() // settings.dedupe_window_seconds)
        material = canonical_json(
            {
                "scene_id": scene_id,
                "session_id": session_id,
                "turns": json.loads(json.dumps(list(turns), ensure_ascii=False, sort_keys=True, default=str)),
                "bucket": bucket,
            }
        )
        return sha256_hex(material)

    def _validate_enqueue(
        self,
        turns: Sequence[Mapping[str, Any]],
        session_id: Any,
        scene_id: Any,
    ) -> list[dict[str, Any]]:
        if not isinstance(session_id, str) or not session_id.strip():
            raise PolicyError(
                E_CONSOLIDATION_JOB_INVALID,
                "consolidate requires a non-empty session_id",
                details={"field": "session_id"},
            )
        if not isinstance(scene_id, str) or not scene_id.strip():
            raise PolicyError(
                E_CONSOLIDATION_JOB_INVALID,
                "consolidate requires a non-empty scene_id",
                details={"field": "scene_id"},
            )
        if isinstance(turns, (str, bytes)) or not isinstance(turns, Sequence):
            raise PolicyError(
                E_CONSOLIDATION_JOB_INVALID,
                "turns must be an array",
                details={"field": "turns"},
            )
        normalized: list[dict[str, Any]] = []
        for index, turn in enumerate(turns):
            if not isinstance(turn, Mapping):
                raise PolicyError(
                    E_CONSOLIDATION_JOB_INVALID,
                    "each turn must be an object",
                    details={"field": f"turns[{index}]"},
                )
            text = turn.get("text")
            if not isinstance(text, str):
                raise PolicyError(
                    E_CONSOLIDATION_JOB_INVALID,
                    "each turn requires a string text",
                    details={"field": f"turns[{index}].text"},
                )
            try:
                normalized.append(json.loads(json.dumps(dict(turn), ensure_ascii=False, default=str)))
            except (TypeError, ValueError) as exc:
                raise PolicyError(
                    E_CONSOLIDATION_JOB_INVALID,
                    "turns must be JSON-serialisable",
                    details={"field": f"turns[{index}]"},
                ) from exc
        return normalized

    def enqueue(
        self,
        *,
        turns: Sequence[Mapping[str, Any]],
        session_id: str,
        scene_id: str,
        session_end: bool = False,
        actor: Actor | None = None,
        available_at: str | None = None,
    ) -> dict[str, Any]:
        """Persist one job (no processing); empty turns never enqueue."""

        actor = self._require_actor(actor)
        settings = self.load_settings()
        if not settings.enabled:
            raise PolicyError(
                E_CONSOLIDATION_DISABLED,
                "consolidate.enabled=false; the job was not enqueued",
                details={"enabled": False},
            )
        if not isinstance(turns, Sequence) or isinstance(turns, (str, bytes)) or len(turns) < 1:
            return {
                "triggered": False,
                "job_id": None,
                "status": "skipped",
                "pending": self.pending_count(),
                "deduplicated": False,
                "created": 0,
                "merged": 0,
                "reason": "empty_turns",
                "session_end": bool(session_end),
            }
        normalized = self._validate_enqueue(turns, session_id, scene_id)
        now_text = self._now_rfc3339()
        key = self._idempotency_key(scene_id, session_id, normalized, settings, now_text)
        job_id = self._engine.id_factory.new("consolidation")
        op_id = self._engine.id_factory.new("op")
        outcome = self._engine.submit(
            ConsolidationEnqueueOp(
                job_id=job_id,
                idempotency_key=key,
                scene_id=scene_id,
                session_id=session_id,
                turns=normalized,
                available_at=available_at,
            ),
            self._ctx(op_id, actor),
        ).first
        job = outcome["job"]
        return {
            "triggered": True,
            "job_id": job["job_id"],
            "status": job["status"],
            "pending": self.pending_count(),
            "deduplicated": bool(outcome["deduplicated"]),
            "idempotency_key": job["idempotency_key"],
            "created": 0,
            "merged": 0,
            "session_end": bool(session_end),
            "operation_id": op_id,
        }

    def consolidate(
        self,
        *,
        turns: Sequence[Mapping[str, Any]],
        session_id: str,
        scene_id: str,
        session_end: bool = False,
        actor: Actor | None = None,
        process: bool = True,
    ) -> dict[str, Any]:
        """Tool entry: enqueue then (by default) process this job durably."""

        settings = self.load_settings()
        if not settings.enabled:
            return {
                "triggered": False,
                "job_id": None,
                "status": "disabled",
                "pending": self.pending_count(),
                "deduplicated": False,
                "created": 0,
                "merged": 0,
                "error_code": E_CONSOLIDATION_DISABLED,
                "error": {
                    "code": E_CONSOLIDATION_DISABLED,
                    "message": "consolidate.enabled=false; the job was not enqueued",
                    "details": {"enabled": False},
                },
            }
        receipt = self.enqueue(
            turns=turns,
            session_id=session_id,
            scene_id=scene_id,
            session_end=session_end,
            actor=actor,
        )
        if not receipt.get("triggered") or not process:
            return receipt
        drive = self._drive_job(receipt["job_id"])
        job = drive.get("job") or self.get_job(receipt["job_id"])
        result = (job or {}).get("result") or {}
        processed_here = bool(drive.get("processed"))
        receipt.update(
            {
                "status": (job or {}).get("status", receipt["status"]),
                "pending": self.pending_count(),
                "created": int(result.get("created", 0)) if processed_here else 0,
                "merged": int(result.get("merged", 0)) if processed_here else 0,
                "processed": processed_here,
                "attempts": (job or {}).get("attempts"),
                "result": result or None,
                "error": (job or {}).get("error"),
            }
        )
        if drive.get("error"):
            receipt["error"] = drive["error"]
        return receipt

    # ------------------------------------------------------------------ processing
    def _requeue_stale_running(
        self,
        settings: ConsolidationSettings,
        now_text: str,
        *,
        stale_after_ms: int | None = None,
    ) -> int:
        actor = self._require_actor(None)
        now_dt = _parse_ts(now_text)
        threshold_ms = (
            int(stale_after_ms)
            if stale_after_ms is not None
            else max(settings.timeout_ms * 2, 5000)
        )
        requeued = 0
        for job in self._engine.consolidation_jobs.list(status="running"):
            age_ms = max(0.0, (now_dt - _parse_ts(job["updated_at"])).total_seconds() * 1000.0)
            if age_ms < threshold_ms:
                continue
            op_id = self._engine.id_factory.new("op")
            outcome = self._engine.submit(
                ConsolidationCompleteOp(
                    job_id=job["job_id"],
                    status="pending",
                    expected_from=("running",),
                    error=job.get("error") or "requeued_after_restart",
                ),
                self._ctx(op_id, actor),
            ).first
            if outcome.get("updated"):
                requeued += 1
        return requeued

    def recover_stale_running(self, *, stale_after_ms: int | None = 0) -> int:
        """Requeue running jobs left by a crashed process (explicit maintenance call)."""

        settings = self.load_settings()
        return self._requeue_stale_running(
            settings,
            self._now_rfc3339(),
            stale_after_ms=stale_after_ms,
        )

    def _extract(self, job: Mapping[str, Any], settings: ConsolidationSettings, deadline: float) -> list[Any]:
        turns = list(job.get("turns") or [])
        remaining = deadline - time.monotonic()
        extractor = self._extractor
        if hasattr(extractor, "extract") and callable(extractor.extract):
            raw = _run_with_timeout(
                lambda: extractor.extract(
                    turns,
                    max_extract=settings.max_extract,
                    scene_id=job["scene_id"],
                    session_id=job["session_id"],
                ),
                remaining,
            )
        elif callable(extractor):
            raw = _run_with_timeout(
                lambda: extractor(turns, max_extract=settings.max_extract),
                remaining,
            )
        else:
            raise PolicyError(E_CONSOLIDATION_JOB_INVALID, "extractor must be callable or provide extract()")
        if raw is None:
            return []
        if isinstance(raw, (str, bytes)) or not isinstance(raw, Sequence):
            raise PolicyError(E_CONSOLIDATION_JOB_INVALID, "extractor must return a sequence of conclusions")
        return list(raw)

    def _normalize_items(
        self,
        job: Mapping[str, Any],
        raw_items: Sequence[Any],
        settings: ConsolidationSettings,
    ) -> tuple[list[dict[str, Any]], int, list[dict[str, Any]]]:
        turns = list(job.get("turns") or [])
        limit = self._engine.node_limits.reference_text_max_chars
        items: list[dict[str, Any]] = []
        warnings: list[dict[str, Any]] = []
        dropped = max(0, len(raw_items) - settings.max_extract)
        for index, raw in enumerate(raw_items[: settings.max_extract]):
            if not isinstance(raw, Mapping):
                dropped += 1
                warnings.append({"index": index, "reason": "not_an_object"})
                continue
            title = raw.get("title")
            body = raw.get("body")
            if body is None:
                body = raw.get("statement") or raw.get("text")
            if not isinstance(body, str) or not body.strip():
                dropped += 1
                warnings.append({"index": index, "reason": "empty_body"})
                continue
            body_text = body.strip()
            if not isinstance(title, str) or not title.strip():
                title_text = body_text if len(body_text) <= 24 else body_text[:24].rstrip() + "…"
                if title_text == body_text:
                    title_text = title_text + "（要点）"
            else:
                title_text = title.strip()
            if title_text == body_text:
                title_text = title_text + "（要点）"
            turn_index = raw.get("turn_index")
            if not isinstance(turn_index, int) or isinstance(turn_index, bool) or not (0 <= turn_index < len(turns)):
                turn_id = raw.get("turn_id")
                found = None
                if turn_id is not None:
                    for idx, turn in enumerate(turns):
                        if str(turn.get("turn_id", idx)) == str(turn_id):
                            found = idx
                            break
                if found is None:
                    dropped += 1
                    warnings.append({"index": index, "reason": "turn_not_found"})
                    continue
                turn_index = found
            turn = turns[turn_index]
            text = str(turn.get("text") or "")
            if not text:
                dropped += 1
                warnings.append({"index": index, "reason": "empty_source_turn"})
                continue
            fragment = raw.get("fragment")
            if not isinstance(fragment, str) or not fragment or fragment not in text:
                fragment = "quote" if isinstance(raw.get("quote"), str) and raw["quote"] in text else None
                if fragment == "quote":
                    fragment = raw["quote"]
                else:
                    fragment = text
            start = raw.get("start")
            end = raw.get("end")
            found = text.find(fragment)
            if found < 0:
                # Fragment is not a verbatim substring: fall back to the full turn.
                fragment = text
                found = 0
            if (
                not isinstance(start, int)
                or isinstance(start, bool)
                or start < 0
                or start != found
            ):
                start = found
            if (
                not isinstance(end, int)
                or isinstance(end, bool)
                or end <= start
                or end != start + len(fragment)
                or end > len(text)
            ):
                end = start + len(fragment)
            effective = fragment[:limit]
            start = min(start, max(0, len(text) - 1))
            end = start + len(effective)
            turn_id = raw.get("turn_id", turn.get("turn_id", turn_index))
            host = raw.get("host") or turn.get("host") or _DEFAULT_HOST
            pointer = {
                "kind": "pointer",
                "host": str(host),
                "session": str(job["session_id"]),
                "turn": str(turn_id),
                "offset": {"start": int(start), "end": int(end)},
                "sha256": sha256_hex(effective),
            }
            evidence = [{"kind": "citation", "source_ref": pointer}]
            links = raw.get("links")
            if links is None:
                links = (
                    [{"target_index": index - 1, "channel": "P"}] if index > 0 else []
                )
            if not isinstance(links, (list, tuple)):
                links = []
            items.append(
                {
                    "index": index,
                    "title": title_text[:64],
                    "body": body_text,
                    "type": raw.get("type") if isinstance(raw.get("type"), str) else None,
                    "source_kind": raw.get("source_kind") if isinstance(raw.get("source_kind"), str) and raw.get("source_kind") else "consolidation",
                    "pointer": pointer,
                    "reference_text": effective if effective.strip() and effective.strip() != body_text else None,
                    "source_refs": [pointer],
                    "evidence": evidence,
                    "links": list(links),
                }
            )
        return items, dropped, warnings

    def _build_node_request(self, job: Mapping[str, Any], item: Mapping[str, Any]) -> dict[str, Any]:
        request: dict[str, Any] = {
            "id": self._engine.id_factory.new("node"),
            "scene_id": job["scene_id"],
            "title": item["title"],
            "body": item["body"],
            "type": item.get("type"),
            "source_kind": item["source_kind"],
            "source_refs": list(item["source_refs"]),
            "evidence": list(item["evidence"]),
        }
        if item.get("reference_text"):
            request["reference_text"] = item["reference_text"]
            request["reference_pointers"] = [dict(item["pointer"])]
        return request

    def _apply_links(
        self,
        job: Mapping[str, Any],
        resolved: list[dict[str, Any]],
        items: list[dict[str, Any]],
        actor: Actor,
        deadline: float,
        summary: dict[str, Any],
    ) -> None:
        params = self._params()
        scene_id = job["scene_id"]
        session_id = job["session_id"]
        index_to_node: dict[int, str] = {}
        for entry in resolved:
            if entry.get("node_id"):
                index_to_node[int(entry["index"])] = entry["node_id"]
        for entry in resolved:
            source_id = entry.get("node_id")
            item = entry["item"]
            if not source_id:
                continue
            for link in item.get("links") or []:
                if time.monotonic() >= deadline:
                    raise _JobTimeout("consolidation timeout")
                if not isinstance(link, Mapping):
                    summary["edges_skipped"] += 1
                    continue
                channel = link.get("channel")
                if channel == "U":
                    summary["edges_skipped"] += 1
                    summary["warnings"].append(
                        {"candidate": item["title"], "reason": "u_channel_not_allowed_for_consolidation"}
                    )
                    continue
                if channel not in ("P", "A"):
                    summary["edges_skipped"] += 1
                    continue
                target_id: str | None = None
                if isinstance(link.get("target_index"), int) and not isinstance(link.get("target_index"), bool):
                    target_id = index_to_node.get(int(link["target_index"]))
                elif isinstance(link.get("target_node_id"), str) and link["target_node_id"]:
                    target_row = self._engine.nodes.get(link["target_node_id"])
                    if target_row is not None and target_row.status == "active":
                        target_id = link["target_node_id"]
                if not target_id or target_id == source_id:
                    summary["edges_skipped"] += 1
                    continue
                link_evidence: list[dict[str, Any]] = []
                if channel == "A":
                    raw_evidence = link.get("evidence")
                    if (
                        isinstance(raw_evidence, (str, bytes))
                        or not isinstance(raw_evidence, Sequence)
                        or len(raw_evidence) < 1
                        or any(not isinstance(raw_item, Mapping) for raw_item in raw_evidence)
                    ):
                        summary["edges_skipped"] += 1
                        summary["warnings"].append(
                            {"edge": [source_id, target_id], "reason": "a_channel_requires_explicit_evidence"}
                        )
                        continue
                    link_evidence = [dict(raw_item) for raw_item in raw_evidence]
                    if not link_evidence:
                        summary["edges_skipped"] += 1
                        summary["warnings"].append(
                            {"edge": [source_id, target_id], "reason": "invalid_evidence"}
                        )
                        continue
                else:
                    link_evidence = []
                ordered = sorted([source_id, target_id])
                signal_id = sha256_hex(
                    canonical_json(
                        {
                            "kind": "consolidation",
                            "channel": channel,
                            "scene_id": scene_id,
                            "session_id": session_id,
                            "src_id": ordered[0],
                            "dst_id": ordered[1],
                        }
                    )
                )
                marker = {
                    "kind": "citation",
                    "source_ref": dict(item["pointer"]),
                    "signal_id": signal_id,
                }
                evidence_items = [marker] + link_evidence
                validated_evidence = [dict(entry) for entry in evidence_items]
                if not all(_valid_evidence_item(entry) for entry in validated_evidence):
                    summary["edges_skipped"] += 1
                    summary["warnings"].append(
                        {"edge": [source_id, target_id], "reason": "invalid_evidence"}
                    )
                    continue
                with self._node_lock:
                    edge = self._engine.edges.get_related_between(source_id, target_id)
                    current = 0.0
                    if edge is not None:
                        if edge.status != "active":
                            summary["edges_skipped"] += 1
                            summary["warnings"].append(
                                {"edge_id": edge.id, "reason": "edge_not_active"}
                            )
                            continue
                        events = self._engine.ledger.read_events(edge.id)
                        seen = False
                        for event in events:
                            for ev in event.evidence:
                                if isinstance(ev, Mapping) and ev.get("signal_id") == signal_id:
                                    seen = True
                                    break
                            if seen:
                                break
                        if seen:
                            summary["edges_skipped"] += 1
                            summary["warnings"].append(
                                {"edge_id": edge.id, "reason": "duplicate_signal"}
                            )
                            continue
                        snapshot = self._engine.edges.get_snapshot(edge.id, self._engine.edge_params)
                        if snapshot is not None:
                            current = {"U": snapshot.u, "A": snapshot.a, "P": snapshot.p}[channel]
                    cap = params.channel_cap(channel)
                    if channel == "P":
                        cap = min(cap, _P_LIMIT)
                    remaining = cap - current
                    if remaining <= 1e-9:
                        summary["edges_skipped"] += 1
                        summary["warnings"].append(
                            {"edge": [source_id, target_id], "channel": channel, "reason": "channel_cap_reached"}
                        )
                        continue
                    magnitude = min(params.channel_step(channel), remaining)
                    if magnitude <= 0:
                        summary["edges_skipped"] += 1
                        continue
                    op_id = self._engine.id_factory.new("op")
                    ctx = self._ctx(op_id, actor)
                    created_edge = False
                    if edge is None:
                        edge = self._engine.edges.get_or_create_related(source_id, target_id, actor, ctx)
                        created_edge = True
                    try:
                        self._engine.edges.append_related_delta(
                            edge.id,
                            channel,
                            "+",
                            magnitude,
                            validated_evidence,
                            actor,
                            self._engine.edge_params,
                            self._ctx(self._engine.id_factory.new("op"), actor),
                        )
                    except Exception as exc:  # noqa: BLE001 - one bad link must not lose the job
                        summary["edges_skipped"] += 1
                        summary["warnings"].append(
                            {
                                "edge_id": edge.id,
                                "channel": channel,
                                "reason": "edge_write_failed",
                                "code": str(getattr(exc, "code", type(exc).__name__)),
                            }
                        )
                        continue
                    if created_edge:
                        summary["edges_created"] += 1
                    summary["edges_applied"] += 1
                    summary["channels"][channel] = int(summary["channels"].get(channel, 0)) + 1

    def _execute_job(
        self,
        job: Mapping[str, Any],
        settings: ConsolidationSettings,
        actor: Actor,
        deadline: float,
    ) -> dict[str, Any]:
        raw_items = self._extract(job, settings, deadline)
        items, dropped, warnings = self._normalize_items(job, raw_items, settings)
        summary = _empty_result()
        summary["extracted"] = len(items)
        summary["extracted_dropped"] = dropped
        summary["warnings"].extend(warnings)
        resolved: list[dict[str, Any]] = []
        for item in items:
            if time.monotonic() >= deadline:
                raise _JobTimeout("consolidation timeout")
            request = self._build_node_request(job, item)
            with self._node_lock:
                receipt = self._write.save(
                    request,
                    actor=actor,
                    operation_id=self._engine.id_factory.new("op"),
                )
            if receipt.get("decision") == "blocked":
                error = receipt.get("error") or {}
                details = error.get("details") or {}
                reason_code = details.get("reason_code")
                if reason_code == "exact_duplicate":
                    existing_id = receipt.get("existing_node_id") or details.get("existing_node_id")
                    if isinstance(existing_id, str) and existing_id:
                        resolved.append({"index": item["index"], "item": item, "node_id": existing_id})
                        summary["merged"] += 1
                        summary["node_ids"].append(existing_id)
                        continue
                summary["skipped"] += 1
                summary["errors"].append(
                    {
                        "index": item["index"],
                        "title": item["title"],
                        "stage": receipt.get("stage_reached"),
                        "reason_code": reason_code,
                        "rule_id": details.get("rule_id"),
                    }
                )
                continue
            node_id = receipt.get("node_id")
            if not isinstance(node_id, str) or not node_id:
                summary["skipped"] += 1
                summary["errors"].append({"index": item["index"], "title": item["title"], "reason_code": "no_node_id"})
                continue
            resolved.append({"index": item["index"], "item": item, "node_id": node_id})
            summary["created"] += 1
            summary["node_ids"].append(node_id)
        self._apply_links(job, resolved, items, actor, deadline, summary)
        summary["job_id"] = job["job_id"]
        summary["status"] = "done"
        return summary

    def _complete(self, job_id: str, **kwargs: Any) -> dict[str, Any]:
        actor = self._require_actor(None)
        op_id = self._engine.id_factory.new("op")
        return self._engine.submit(
            ConsolidationCompleteOp(job_id=job_id, **kwargs),
            self._ctx(op_id, actor),
        ).first

    def _drive_job(self, job_id: str) -> dict[str, Any]:
        """Claim + process + complete one job, retrying transient failures."""

        settings = self.load_settings()
        if not settings.enabled:
            return {"processed": False, "job": self.get_job(job_id), "error": None, "status": "disabled"}
        actor = self._require_actor(None)
        last_error: str | None = None
        for _ in range(self._max_attempts):
            claim = self._complete(job_id, status="running", expected_from=("pending",))
            if not claim.get("updated"):
                return {
                    "processed": False,
                    "job": claim.get("job") or self.get_job(job_id),
                    "error": None,
                    "status": "not_pending",
                }
            job = claim["job"]
            deadline = time.monotonic() + settings.timeout_ms / 1000.0
            try:
                summary = self._execute_job(job, settings, actor, deadline)
            except _JobTimeout as exc:
                last_error = "consolidation_timeout"
                done = self._complete(job_id, status="failed", expected_from=("running",), error=last_error)
                return {"processed": True, "job": done.get("job"), "error": last_error, "status": "failed"}
            except Exception as exc:  # noqa: BLE001 - transient extraction/write failure
                code = getattr(exc, "code", None)
                last_error = f"{code}: {exc}" if code else f"{type(exc).__name__}: {exc}"
                if int(job.get("attempts", 0)) < self._max_attempts:
                    retried = self._complete(
                        job_id,
                        status="pending",
                        expected_from=("running",),
                        error=last_error,
                    )
                    if not retried.get("updated"):
                        return {"processed": True, "job": retried.get("job"), "error": last_error, "status": "retry_conflict"}
                    continue
                failed = self._complete(job_id, status="failed", expected_from=("running",), error=last_error)
                return {"processed": True, "job": failed.get("job"), "error": last_error, "status": "failed"}
            done = self._complete(job_id, status="done", expected_from=("running",), result=summary)
            if not done.get("updated"):
                return {
                    "processed": True,
                    "job": done.get("job") or self.get_job(job_id),
                    "error": None,
                    "status": "complete_conflict",
                    "result": summary,
                }
            return {"processed": True, "job": done["job"], "error": None, "status": "done", "result": summary}
        return {"processed": True, "job": self.get_job(job_id), "error": last_error, "status": "failed"}

    def run_pending(
        self,
        *,
        limit: int | None = None,
        scene_id: str | None = None,
        session_id: str | None = None,
    ) -> dict[str, Any]:
        """Claim and process up to ``consolidate.batch_size`` due jobs."""

        settings = self.load_settings()
        if not settings.enabled:
            return {
                "processed": 0,
                "done": 0,
                "failed": 0,
                "created": 0,
                "merged": 0,
                "pending": self.pending_count(scene_id),
                "results": [],
                "disabled": True,
                "error_code": E_CONSOLIDATION_DISABLED,
            }
        now_text = self._now_rfc3339()
        requeued = self._requeue_stale_running(settings, now_text)
        batch_limit = settings.batch_size if limit is None else max(1, min(int(limit), settings.batch_size))
        due = self._engine.consolidation_jobs.list(
            status="pending",
            scene_id=scene_id,
            session_id=session_id,
            available_before=now_text,
            limit=batch_limit,
        )
        job_ids = [job["job_id"] for job in due]

        def run_one(job_id: str) -> dict[str, Any]:
            return self._drive_job(job_id)

        if settings.max_concurrency > 1 and len(job_ids) > 1:
            with ThreadPoolExecutor(max_workers=min(settings.max_concurrency, len(job_ids))) as pool:
                drives = list(pool.map(run_one, job_ids))
        else:
            drives = [run_one(job_id) for job_id in job_ids]
        aggregate = _empty_result()
        results: list[dict[str, Any]] = []
        done = failed = 0
        processed = 0
        for drive in drives:
            job = drive.get("job") or {}
            result = drive.get("result") or (job.get("result") if isinstance(job.get("result"), Mapping) else {}) or {}
            if drive.get("processed"):
                processed += 1
            status = job.get("status") or drive.get("status")
            if status == "done":
                done += 1
            elif status == "failed":
                failed += 1
            if drive.get("processed"):
                _merge_result(aggregate, result)
            results.append(
                {
                    "job_id": job.get("job_id"),
                    "status": status,
                    "processed": bool(drive.get("processed")),
                    "attempts": job.get("attempts"),
                    "error": job.get("error") or drive.get("error"),
                    "created": int(result.get("created", 0)) if drive.get("processed") else 0,
                    "merged": int(result.get("merged", 0)) if drive.get("processed") else 0,
                }
            )
        return {
            "processed": processed,
            "done": done,
            "failed": failed,
            "created": aggregate["created"],
            "merged": aggregate["merged"],
            "pending": self.pending_count(scene_id),
            "requeued_stale": requeued,
            "results": results,
            "summary": aggregate,
            "batch_size": batch_limit,
            "max_concurrency": settings.max_concurrency,
        }

    def rerun(self, job_id: str) -> dict[str, Any]:
        """Explicitly requeue a finished/failed job; node/edge idempotency still applies."""

        settings = self.load_settings()
        if not settings.enabled:
            raise PolicyError(E_CONSOLIDATION_DISABLED, "consolidate.enabled=false", details={"enabled": False})
        job = self.get_job(job_id)
        if job is None:
            raise PolicyError(E_CONSOLIDATION_JOB_INVALID, "consolidation job not found", details={"job_id": job_id})
        if job["status"] in ("done", "failed", "skipped"):
            self._complete(job_id, status="pending", expected_from=(job["status"],), error=job.get("error"))
        drive = self._drive_job(job_id)
        job = drive.get("job") or self.get_job(job_id)
        result = (job or {}).get("result") or {}
        return {
            "job_id": job_id,
            "status": (job or {}).get("status"),
            "processed": bool(drive.get("processed")),
            "created": int(result.get("created", 0)) if drive.get("processed") else 0,
            "merged": int(result.get("merged", 0)) if drive.get("processed") else 0,
            "pending": self.pending_count(),
            "error": (job or {}).get("error") or drive.get("error"),
            "result": result or None,
        }

    def on_exit(self) -> dict[str, Any]:
        """Shutdown/exit hook: drain when enabled; remaining jobs stay pending in DB."""

        settings = self.load_settings()
        pending = self.pending_count()
        if not settings.enabled:
            return {
                "ran": False,
                "reason": "disabled",
                "on_exit_enabled": settings.on_exit_enabled,
                "processed": 0,
                "done": 0,
                "failed": 0,
                "pending": pending,
                "persisted": True,
            }
        if not settings.on_exit_enabled:
            return {
                "ran": False,
                "reason": "on_exit_disabled",
                "on_exit_enabled": False,
                "processed": 0,
                "done": 0,
                "failed": 0,
                "pending": pending,
                "persisted": True,
            }
        outcome = self.run_pending(limit=settings.batch_size)
        outcome.update(
            {
                "ran": True,
                "on_exit_enabled": True,
                "persisted": True,
                "remaining_pending": outcome.get("pending", self.pending_count()),
            }
        )
        return outcome

    # Convenience alias for composition shutdown hooks.
    drain_on_exit = on_exit


__all__ = [
    "ConsolidationService",
    "ConsolidationSettings",
    "E_CONSOLIDATION_DISABLED",
    "E_CONSOLIDATION_JOB_INVALID",
    "StructuredConclusionExtractor",
]
