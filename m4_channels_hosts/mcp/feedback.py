"""Controlled feedback pipeline: exposure attribution, rate limit, idempotency, ledger.

v5.1 (T-1829): T1–T7 tiers via the M2 FeedbackPolicyService (persistent ledger-first
idempotency), durable exposure registry (append-only JSONL + startup replay), bounded
engine retries, structured receipts, and a post-commit JSONL ledger mirror (never the
idempotency/replay truth source; mirror failures are observable warnings only).
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Mapping

from m2_memory_policy.write import FeedbackTierError, resolve_feedback_tier
from m4_channels_hosts.runtime import ParameterReader

from .errors import ToolError
from .facade import MemoryEnginePort

_ID_LIST_FIELDS = ("used", "unused", "rejected")


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def default_ledger_path(data_root: str | Path) -> Path:
    return Path(data_root) / "feedback" / "ledger.jsonl"


@dataclass
class ExposureRecord:
    query_id: str
    scene_id: str
    session_id: str
    created_at: float
    expires_at: float
    exposed_ids: list[str] = field(default_factory=list)
    pending_ids: list[str] = field(default_factory=list)
    received_ids: set[str] = field(default_factory=set)

    def pending(self) -> list[str]:
        return [node_id for node_id in self.pending_ids if node_id not in self.received_ids]


class ExposureRegistry:
    """In-memory exposure sets bound by scene + query_id/rcpt + server session.

    Persisted as an append-only JSONL (``data_root/feedback/exposures.jsonl``) with fsync:
    lines record register/read/received events; startup replays them and prunes expired
    entries by ``feedback.exposure.window_seconds``. The JSONL is the durable exposure
    log used for attribution across restarts (feedback_events remains the feedback truth).
    """

    def __init__(
        self,
        params: ParameterReader,
        *,
        clock: Callable[[], float] = time.time,
        storage_path: str | Path | None = None,
    ) -> None:
        self._params = params
        self._clock = clock
        self._records: dict[str, ExposureRecord] = {}
        self._aliases: dict[str, str] = {}
        self._lock = threading.RLock()
        self._storage_path: Path | None = Path(storage_path) if storage_path is not None else None
        self._persist_lock = threading.Lock()
        if self._storage_path is not None:
            self._load_persisted()

    def _window_seconds(self) -> int:
        return self._params.get_int("feedback.exposure.window_seconds")

    def _max_ids(self) -> int:
        return self._params.get_int("feedback.exposure.max_ids")

    @property
    def storage_path(self) -> Path | None:
        return self._storage_path

    def bind_storage(self, path: str | Path) -> None:
        """Bind durable storage (called by FeedbackService from the ledger path)."""

        candidate = Path(path)
        with self._lock:
            if self._storage_path == candidate:
                return
            self._storage_path = candidate
            self._load_persisted()

    def _load_persisted(self) -> None:
        path = self._storage_path
        if path is None or not path.is_file():
            return
        now = self._clock()
        with self._lock:
            self._records.clear()
            self._aliases.clear()
            with open(path, "r", encoding="utf-8") as handle:
                for line in handle:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        entry = json.loads(line)
                    except ValueError:
                        continue
                    kind = entry.get("type")
                    if kind == "register":
                        query_id = entry.get("query_id")
                        if not isinstance(query_id, str) or not query_id:
                            continue
                        expires_at = float(entry.get("expires_at") or 0.0)
                        if expires_at <= now:
                            continue
                        record = ExposureRecord(
                            query_id=query_id,
                            scene_id=str(entry.get("scene_id") or ""),
                            session_id=str(entry.get("session_id") or ""),
                            created_at=float(entry.get("created_at") or now),
                            expires_at=expires_at,
                            exposed_ids=list(entry.get("exposed_ids") or [])[: self._max_ids()],
                        )
                        existing = self._records.get(query_id)
                        if (
                            existing is not None
                            and existing.scene_id == record.scene_id
                            and existing.session_id == record.session_id
                        ):
                            merged = list(existing.exposed_ids)
                            for node_id in record.exposed_ids:
                                if node_id not in merged:
                                    merged.append(node_id)
                            existing.exposed_ids = merged[: self._max_ids()]
                            existing.expires_at = expires_at
                        else:
                            self._records[query_id] = record
                        receipt = entry.get("receipt")
                        if isinstance(receipt, str) and receipt:
                            self._aliases[receipt] = query_id
                    elif kind == "read":
                        record = self._records.get(str(entry.get("query_id") or ""))
                        node_id = entry.get("node_id")
                        if record is not None and isinstance(node_id, str) and node_id in record.exposed_ids:
                            if node_id not in record.pending_ids:
                                record.pending_ids.append(node_id)
                    elif kind == "received":
                        record = self._records.get(str(entry.get("query_id") or ""))
                        if record is not None:
                            for node_id in entry.get("node_ids") or []:
                                if isinstance(node_id, str):
                                    record.received_ids.add(node_id)
            self._prune(now)

    def _append_persisted(self, entry: Mapping[str, Any]) -> None:
        path = self._storage_path
        if path is None:
            return
        line = json.dumps(dict(entry), ensure_ascii=False, sort_keys=True) + "\n"
        with self._persist_lock:
            path.parent.mkdir(parents=True, exist_ok=True)
            with open(path, "a", encoding="utf-8", newline="\n") as handle:
                handle.write(line)
                handle.flush()
                os.fsync(handle.fileno())

    def _prune(self, now: float) -> None:
        expired = [key for key, record in self._records.items() if record.expires_at <= now]
        for key in expired:
            self._records.pop(key, None)
            for alias, target in list(self._aliases.items()):
                if target == key:
                    self._aliases.pop(alias, None)

    def register(
        self,
        *,
        query_id: str,
        scene_id: str,
        session_id: str,
        node_ids: list[str] | tuple[str, ...],
        receipt: str | None = None,
    ) -> ExposureRecord:
        now = self._clock()
        with self._lock:
            self._prune(now)
            deduped: list[str] = []
            seen: set[str] = set()
            for node_id in node_ids:
                if not isinstance(node_id, str) or not node_id or node_id in seen:
                    continue
                seen.add(node_id)
                deduped.append(node_id)
            record = ExposureRecord(
                query_id=query_id,
                scene_id=scene_id,
                session_id=session_id,
                created_at=now,
                expires_at=now + self._window_seconds(),
                exposed_ids=deduped[: self._max_ids()],
            )
            existing = self._records.get(query_id)
            if existing is not None and existing.scene_id == scene_id and existing.session_id == session_id:
                merged = list(existing.exposed_ids)
                for node_id in record.exposed_ids:
                    if node_id not in merged:
                        merged.append(node_id)
                existing.exposed_ids = merged[: self._max_ids()]
                existing.expires_at = record.expires_at
                record = existing
            else:
                self._records[query_id] = record
            if receipt:
                self._aliases[str(receipt)] = query_id
            self._append_persisted(
                {
                    "type": "register",
                    "query_id": record.query_id,
                    "scene_id": record.scene_id,
                    "session_id": record.session_id,
                    "created_at": record.created_at,
                    "expires_at": record.expires_at,
                    "exposed_ids": list(record.exposed_ids),
                    "receipt": str(receipt) if receipt else None,
                    "at": utc_now_iso(),
                }
            )
            return record

    def add_alias(self, receipt: str, query_id: str) -> None:
        with self._lock:
            self._aliases[str(receipt)] = query_id
            self._append_persisted(
                {
                    "type": "register",
                    "query_id": query_id,
                    "scene_id": (self._records.get(query_id).scene_id if query_id in self._records else ""),
                    "session_id": (self._records.get(query_id).session_id if query_id in self._records else ""),
                    "created_at": (self._records.get(query_id).created_at if query_id in self._records else self._clock()),
                    "expires_at": (self._records.get(query_id).expires_at if query_id in self._records else self._clock()),
                    "exposed_ids": (list(self._records.get(query_id).exposed_ids) if query_id in self._records else []),
                    "receipt": str(receipt),
                    "at": utc_now_iso(),
                }
            )

    def resolve(self, receipt: str) -> ExposureRecord | None:
        with self._lock:
            self._prune(self._clock())
            record = self._records.get(receipt)
            if record is not None:
                return record
            target = self._aliases.get(receipt)
            if target is None:
                return None
            return self._records.get(target)

    def note_read(self, query_id: str, node_id: str, *, scene_id: str, session_id: str) -> ExposureRecord | None:
        """Register pending feedback when a full-content read is attributed to a query_id."""

        with self._lock:
            record = self._records.get(query_id)
            if record is None:
                return None
            if record.scene_id != scene_id or record.session_id != session_id:
                return None
            if node_id not in record.exposed_ids:
                return None
            if node_id not in record.pending_ids:
                record.pending_ids.append(node_id)
                self._append_persisted(
                    {"type": "read", "query_id": query_id, "node_id": node_id, "at": utc_now_iso()}
                )
            return record

    def mark_received(self, query_id: str, node_ids: list[str]) -> None:
        with self._lock:
            record = self._records.get(query_id)
            if record is None:
                return
            new_ids = [node_id for node_id in node_ids if node_id not in record.received_ids]
            record.received_ids.update(node_ids)
            if new_ids:
                self._append_persisted(
                    {"type": "received", "query_id": query_id, "node_ids": new_ids, "at": utc_now_iso()}
                )

    def pending_feedback_payload(self, record: ExposureRecord) -> dict[str, Any]:
        pending = record.pending()
        hint_max = self._params.get_int("search.feedback.hint_max_pending")
        shown = pending[:hint_max]
        payload: dict[str, Any] = {
            "count": len(pending),
            "shown_ids": shown,
            "hint_max_pending": hint_max,
            "shown_ids_truncated": len(pending) > len(shown),
            "feedback_hint": {
                "tool": "memory_feedback",
                "required": ["query_id", "used|unused|rejected"],
                "text": (
                    f"有 {len(pending)} 条节点内容待反馈：请调用 memory_feedback"
                    "（query_id、used/unused/rejected；场景由系统从调用上下文识别），或在下次检索时捎带 feedback；不反馈不影响后续查询。"
                ),
            },
        }
        return payload


class FeedbackLedger:
    """Append-only feedback evidence mirror (JSONL, fsync per record, thread serialized)."""

    def __init__(self, path: str | Path) -> None:
        self._path = Path(path)
        self._lock = threading.Lock()

    @property
    def path(self) -> Path:
        return self._path

    def append(self, entry: Mapping[str, Any]) -> None:
        line = json.dumps(dict(entry), ensure_ascii=False, sort_keys=True) + "\n"
        with self._lock:
            self._path.parent.mkdir(parents=True, exist_ok=True)
            with open(self._path, "a", encoding="utf-8", newline="\n") as handle:
                handle.write(line)
                handle.flush()
                os.fsync(handle.fileno())


def _as_int(value: Any, fallback: int) -> int:
    if isinstance(value, bool):
        return fallback
    if isinstance(value, int):
        return value
    try:
        return int(value)
    except (TypeError, ValueError):
        return fallback


def _normalize_ids(value: Any) -> list[str]:
    if value is None:
        return []
    if not isinstance(value, (list, tuple)):
        raise ToolError("invalid_argument", "used/unused/rejected 必须是节点 id 字符串数组")
    result: list[str] = []
    for item in value:
        if not isinstance(item, str) or not item.strip():
            raise ToolError("invalid_argument", "used/unused/rejected 的每一项必须是非空节点 id 字符串")
        result.append(item)
    return result


class FeedbackService:
    """Single pipeline shared by MCP memory_feedback and internal HTTP feedback record."""

    def __init__(
        self,
        *,
        params: ParameterReader,
        facade: MemoryEnginePort,
        exposures: ExposureRegistry,
        ledger: FeedbackLedger,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self._params = params
        self._facade = facade
        self._exposures = exposures
        self._ledger = ledger
        self._clock = clock
        self._rate: dict[tuple[str, str], list[float]] = {}
        self._idempotency: dict[str, tuple[dict[str, Any], float]] = {}
        self._lock = threading.RLock()
        self._mirror_failures = 0
        self._requests = 0
        self._replays = 0
        try:
            self._exposures.bind_storage(Path(self._ledger.path).parent / "exposures.jsonl")
        except AttributeError:  # pragma: no cover - alternate exposure double
            pass

    # ------------------------------------------------------------------ observability
    def stats(self) -> dict[str, Any]:
        return {
            "requests": self._requests,
            "idempotent_replays": self._replays,
            "ledger_mirror_failures": self._mirror_failures,
        }

    # ------------------------------------------------------------------ prechecks
    @staticmethod
    def _has_a_evidence(arguments: Mapping[str, Any]) -> bool:
        raw = arguments.get("evidence")
        if isinstance(raw, str) and raw.strip():
            return True
        if isinstance(raw, (list, tuple)):
            for item in raw:
                if not isinstance(item, Mapping):
                    continue
                kind = item.get("kind")
                if kind == "observation" and isinstance(item.get("note"), str) and item["note"].strip():
                    return True
                if kind == "event" and isinstance(item.get("event_id"), str) and item["event_id"].strip():
                    return True
                if kind == "citation" and isinstance(item.get("source_ref"), Mapping) and item["source_ref"]:
                    return True
        return False

    def precheck(self, arguments: Mapping[str, Any]) -> None:
        """Structured pre-schema checks so feedback-specific error codes stay stable."""

        scene = arguments.get("scene_id")
        if not isinstance(scene, str) or not scene.strip():
            raise ToolError("feedback_scene_required", "场景未解析（非空 scene_id），用于反馈场景归因绑定")
        if not arguments.get("rcpt") and not arguments.get("query_id"):
            raise ToolError("invalid_argument", "rcpt 或 query_id 至少给一个（旧客户端可只传 rcpt）")
        max_ids = self._params.get_int("feedback.max_ids_per_request")
        union: list[str] = []
        for field_name in _ID_LIST_FIELDS:
            values = _normalize_ids(arguments.get(field_name))
            if len(values) > max_ids:
                raise ToolError(
                    "feedback_ids_too_many",
                    f"{field_name} 数组元素个数超过上限 {max_ids}",
                    details={"field": field_name, "max_ids": max_ids, "actual": len(values)},
                )
            union.extend(values)
        if not union:
            raise ToolError("feedback_ids_required", "used/unused/rejected 至少提供一个节点 id")
        try:
            resolved = resolve_feedback_tier(
                effect=arguments.get("effect"),
                tier=arguments.get("tier"),
                tier_direction=arguments.get("tier_direction"),
            )
        except FeedbackTierError as exc:
            raise ToolError("invalid_argument", exc.message, details=dict(exc.details)) from exc
        if resolved["tier"] in ("T3", "T4") and not self._has_a_evidence(arguments):
            raise ToolError(
                "invalid_argument",
                "A 通道反馈必须携带有效 evidence（reason 不能替代证据）",
                details={
                    "channel": "A",
                    "tier": resolved["tier"],
                    "engine_code": "E_CHANNEL_EVIDENCE_REQUIRED",
                },
            )

    # ------------------------------------------------------------------ process
    def process(self, arguments: Mapping[str, Any], *, session_id: str) -> dict[str, Any]:
        self.precheck(arguments)
        scene = str(arguments["scene_id"]).strip()
        rcpt = arguments.get("rcpt") or None
        query_id = arguments.get("query_id") or None
        record = self._resolve_record(query_id, rcpt)
        if record is None:
            raise ToolError(
                "feedback_unattributed",
                "rcpt/query_id 无法解析到本会话有效期内签发的曝光记录（伪造、过期或不属于当前服务端会话）",
            )
        if record.scene_id != scene:
            raise ToolError(
                "feedback_receipt_mismatch",
                "scene_id 与曝光记录绑定的场景不一致",
                details={"expected_scene_id": record.scene_id},
            )
        if record.session_id != session_id:
            raise ToolError(
                "feedback_unattributed",
                "回执不属于当前服务端会话上下文，不能用于归因",
            )
        used = _normalize_ids(arguments.get("used"))
        unused = _normalize_ids(arguments.get("unused"))
        rejected = _normalize_ids(arguments.get("rejected"))
        exposed = set(record.exposed_ids)
        skipped: list[dict[str, str]] = []
        seen_skipped: set[str] = set()
        for values in (used, unused, rejected):
            for node_id in values:
                if node_id not in exposed and node_id not in seen_skipped:
                    seen_skipped.add(node_id)
                    skipped.append({"card_id": node_id, "reason": "not_recently_exposed"})
        rejected_eff = _dedupe([node_id for node_id in rejected if node_id in exposed])
        used_eff = _dedupe([node_id for node_id in used if node_id in exposed and node_id not in rejected_eff])
        unused_eff = _dedupe(
            [
                node_id
                for node_id in unused
                if node_id in exposed and node_id not in rejected_eff and node_id not in used_eff
            ]
        )
        attributed = rejected_eff + used_eff + unused_eff
        if not attributed:
            raise ToolError(
                "feedback_unattributed",
                "所有节点 id 都不在本会话近期曝光集合内，未记录任何反馈",
                details={"skipped": skipped},
            )
        resolved = resolve_feedback_tier(
            effect=arguments.get("effect"),
            tier=arguments.get("tier"),
            tier_direction=arguments.get("tier_direction"),
        )
        effect_effective = resolved["effect"]
        tier = resolved["tier"]
        evidence = str(arguments.get("evidence") or "")
        confidence = arguments.get("confidence")
        reason = str(arguments.get("reason") or "")
        idempotency_key = arguments.get("idempotency_key") or None
        key = self._idempotency_key(
            session_id=session_id,
            scene=scene,
            receipt=record.query_id,
            used=used,
            unused=unused,
            rejected=rejected,
            effect=effect_effective,
            tier=tier,
            tier_direction=resolved["tier_direction"],
            evidence=evidence,
            explicit_key=str(idempotency_key) if idempotency_key else None,
        )
        now = self._clock()
        window = self._params.get_int("feedback.idempotency_window_seconds")
        write_service = getattr(self._facade, "write_service", None)
        actor = getattr(self._facade, "actor", None)
        using_real = (
            callable(getattr(write_service, "apply_feedback", None))
            and callable(getattr(write_service, "peek_feedback_duplicate", None))
            and actor is not None
        )
        event: dict[str, Any] = {
            "scene_id": scene,
            "query_id": record.query_id,
            "rcpt": str(rcpt) if rcpt else None,
            "session_id": record.session_id,
            "used": used_eff,
            "unused": unused_eff,
            "rejected": rejected_eff,
            "effect": arguments.get("effect"),
            "tier": arguments.get("tier"),
            "tier_direction": arguments.get("tier_direction"),
            "evidence": evidence,
            "confidence": confidence,
            "reason": reason,
            "idempotency_key": str(idempotency_key) if idempotency_key else None,
            "exposed_ids": list(record.exposed_ids),
        }
        if not using_real:
            event["feedback_event_id"] = "fb_" + hashlib.sha256(f"{key}:{int(now // max(1, window))}".encode()).hexdigest()[:32]
            if event.get("effect") in (None, ""):
                event["effect"] = effect_effective
        with self._lock:
            if not using_real:
                self._prune_idempotency(now)
                existing = self._idempotency.get(key)
                if existing is not None:
                    replay = dict(existing[0])
                    replay["idempotent_replay"] = True
                    replay["duplicate"] = 1
                    self._replays += 1
                    return replay
                retry_after_s = self._rate_limit_retry_after(session_id, scene, now)
                if retry_after_s is not None:
                    raise ToolError(
                        "feedback_rate_limited",
                        f"反馈请求超过限速窗口，请在 {retry_after_s} 秒后重试",
                        details={"retry_after_s": retry_after_s},
                    )
            else:
                peek = write_service.peek_feedback_duplicate(event)
                if peek is None:
                    retry_after_s = self._rate_limit_retry_after(session_id, scene, now)
                    if retry_after_s is not None:
                        raise ToolError(
                            "feedback_rate_limited",
                            f"反馈请求超过限速窗口，请在 {retry_after_s} 秒后重试",
                            details={"retry_after_s": retry_after_s},
                        )
        raw = self._record_with_retry(event, using_real=using_real, write_service=write_service, actor=actor)
        if not isinstance(raw, Mapping):
            raise ToolError("feedback_failed", "引擎反馈结果不是对象", details={"stage": "record_feedback"})
        if "ok" in raw and not raw.get("ok"):
            code = str(raw.get("error_code") or "feedback_failed")
            raise ToolError(code, str(raw.get("message") or "引擎拒绝了本次反馈"), details={"stage": "record_feedback"})
        recorded = raw.get("recorded")
        if not isinstance(recorded, Mapping):
            recorded = {
                "used": len(used_eff),
                "partial": 0,
                "unused": len(unused_eff),
                "rejected": len(rejected_eff),
            }
        skipped_out = list(skipped)
        engine_skipped = raw.get("skipped")
        if isinstance(engine_skipped, list):
            known = {(item.get("card_id"), item.get("reason")) for item in skipped_out if isinstance(item, Mapping)}
            for item in engine_skipped:
                if isinstance(item, Mapping) and (item.get("card_id"), item.get("reason")) not in known:
                    skipped_out.append(dict(item))
        is_replay = bool(raw.get("idempotent_replay"))
        raw_applied = raw.get("applied_edges")
        if not isinstance(raw_applied, list):
            actions = raw.get("actions")
            raw_applied = list(actions) if isinstance(actions, list) else []
        applied_edges = [dict(item) for item in raw_applied if isinstance(item, Mapping)]
        candidate_ids = raw.get("supersede_candidate_node_ids")
        if not isinstance(candidate_ids, list):
            candidate_ids = [*used_eff, *rejected_eff] if tier == "T1" else []
        correction_required = raw.get("correction_required")
        if not isinstance(correction_required, bool):
            correction_required = tier == "T1" and bool(candidate_ids)
        ledger_event_id = raw.get("ledger_event_id") or raw.get("feedback_event_id") or event.get("feedback_event_id")
        if not ledger_event_id:
            ledger_event_id = "fb_" + hashlib.sha256(f"{key}:{int(now // max(1, window))}".encode()).hexdigest()[:32]
        warnings: list[str] = []
        raw_warnings = raw.get("warnings")
        if isinstance(raw_warnings, list):
            warnings.extend(str(item) for item in raw_warnings)
        coverage = {
            "exposed_count": len(record.exposed_ids),
            "attributed_count": len(attributed),
            "ratio": (len(attributed) / len(record.exposed_ids)) if record.exposed_ids else 0.0,
        }
        result: dict[str, Any] = {
            "ok": True,
            "recorded": dict(recorded),
            "skipped": skipped_out,
            "nodes_touched": _as_int(raw.get("nodes_touched"), len(attributed)),
            "edges_strengthened": _as_int(raw.get("edges_strengthened"), 0),
            "edges_weakened": _as_int(raw.get("edges_weakened"), 0),
            "strengthened": _as_int(raw.get("edges_strengthened"), 0),
            "weakened": _as_int(raw.get("edges_weakened"), 0),
            "written": not (is_replay or bool(raw.get("duplicate"))),
            "reason": reason or None,
            "observe_only": False,
            "error_code": raw.get("error_code"),
            "duplicate": 1 if (is_replay or raw.get("duplicate")) else 0,
            "idempotent_replay": is_replay,
            "tier": str(raw.get("tier") or tier),
            "effect": effect_effective,
            "direction": raw.get("direction") if raw.get("direction") is not None else resolved["direction"],
            "tier_direction": resolved["tier_direction"],
            "ledger_event_id": ledger_event_id,
            "applied_edges": applied_edges,
            "correction_required": correction_required,
            "supersede_candidate_node_ids": [str(item) for item in candidate_ids],
            "warnings": warnings,
            "coverage": coverage,
        }
        if isinstance(raw.get("attribution"), Mapping):
            result["attribution"] = dict(raw["attribution"])
        if isinstance(raw.get("forgetting"), Mapping):
            result["forgetting"] = dict(raw["forgetting"])
        # Additive receipt-only observability (response inline; never mirrored to the ledger).
        if isinstance(raw.get("channel_deltas"), list):
            result["channel_deltas"] = [
                dict(item) for item in raw["channel_deltas"] if isinstance(item, Mapping)
            ]
        if isinstance(raw.get("not_effective_reasons"), Mapping):
            result["not_effective_reasons"] = {
                str(key): list(value) if isinstance(value, (list, tuple)) else []
                for key, value in raw["not_effective_reasons"].items()
            }
        if not result["idempotent_replay"] and not raw.get("duplicate"):
            ledger_entry: dict[str, Any] = {
                "feedback_event_id": ledger_event_id,
                "ledger_event_id": ledger_event_id,
                "recorded_at": utc_now_iso(),
                "session_id": record.session_id,
                "scene_id": scene,
                "query_id": record.query_id,
                "rcpt": event["rcpt"],
                "used": used_eff,
                "unused": unused_eff,
                "rejected": rejected_eff,
                "exposed_ids": list(record.exposed_ids),
                "skipped": skipped_out,
                "effect": effect_effective,
                "tier": tier,
                "tier_direction": resolved["tier_direction"],
                "applied_edges": applied_edges,
                "correction_required": correction_required,
                "supersede_candidate_node_ids": [str(item) for item in candidate_ids],
                "evidence": evidence,
                "confidence": confidence,
                "reason": reason,
                "idempotency_key": key,
            }
            try:
                self._ledger.append(ledger_entry)
            except OSError:
                self._mirror_failures += 1
                warnings.append("ledger_mirror_failed")
                result["warnings"] = warnings
        with self._lock:
            now2 = self._clock()
            if not using_real:
                self._idempotency[key] = (dict(result), now2 + window)
            if not result["idempotent_replay"]:
                rate_key = (session_id, scene)
                timestamps = self._rate.get(rate_key, [])
                timestamps.append(now2)
                self._rate[rate_key] = timestamps
            self._requests += 1
            if result["idempotent_replay"]:
                self._replays += 1
        if not result["idempotent_replay"]:
            self._exposures.mark_received(record.query_id, attributed)
        return result

    def _record_with_retry(
        self,
        event: Mapping[str, Any],
        *,
        using_real: bool,
        write_service: Any,
        actor: Any,
    ) -> Mapping[str, Any]:
        try:
            retry_max = int(self._params.get_int("prompt.feedback.retry_max"))
        except Exception:  # noqa: BLE001 - a broken parameter source must not loop
            retry_max = 0
        attempts = 1 + max(0, retry_max)
        last_exc: Exception | None = None
        for _attempt in range(attempts):
            try:
                if using_real:
                    raw = write_service.apply_feedback(event, actor=actor)
                else:
                    raw = self._facade.record_feedback(event)
                return raw
            except Exception as exc:  # noqa: BLE001 - engine failures become structured tool errors
                last_exc = exc
                if getattr(exc, "code", None) in ("E_CHANNEL_EVIDENCE_REQUIRED", "E_FEEDBACK_EVENT_INVALID"):
                    break
                continue
        if isinstance(last_exc, ToolError):
            raise last_exc
        engine_code = getattr(last_exc, "code", None)
        if engine_code in ("E_CHANNEL_EVIDENCE_REQUIRED", "E_FEEDBACK_EVENT_INVALID"):
            raise ToolError(
                "invalid_argument",
                str(last_exc),
                details={"stage": "record_feedback", "engine_code": engine_code, "attempts": attempts},
            ) from last_exc
        if isinstance(engine_code, str) and engine_code:
            raise ToolError(
                "feedback_failed",
                f"引擎记录反馈失败（{engine_code}）",
                details={"stage": "record_feedback", "engine_code": engine_code, "attempts": attempts},
            ) from last_exc
        raise ToolError(
            "feedback_failed",
            f"引擎记录反馈失败：{type(last_exc).__name__}",
            details={"stage": "record_feedback", "attempts": attempts},
        ) from last_exc

    # ------------------------------------------------------------------ helpers
    def _resolve_record(self, query_id: Any, rcpt: Any) -> ExposureRecord | None:
        if isinstance(query_id, str) and query_id:
            record = self._exposures.resolve(query_id)
            if record is not None:
                return record
        if isinstance(rcpt, str) and rcpt:
            return self._exposures.resolve(rcpt)
        return None

    def _idempotency_key(
        self,
        *,
        session_id: str,
        scene: str,
        receipt: str,
        used: list[str],
        unused: list[str],
        rejected: list[str],
        effect: str,
        tier: str | None = None,
        tier_direction: str | None = None,
        evidence: str,
        explicit_key: str | None,
    ) -> str:
        if explicit_key:
            material: Any = ["key", session_id, scene, explicit_key]
        else:
            material = [
                "derived",
                session_id,
                scene,
                receipt,
                sorted(used),
                sorted(unused),
                sorted(rejected),
                tier,
                effect,
                tier_direction,
                evidence,
            ]
        canonical = json.dumps(material, ensure_ascii=False, separators=(",", ":"), sort_keys=True)
        return hashlib.sha256(canonical.encode("utf-8")).hexdigest()

    def _prune_idempotency(self, now: float) -> None:
        expired = [key for key, (_result, expires_at) in self._idempotency.items() if expires_at <= now]
        for key in expired:
            self._idempotency.pop(key, None)

    def _rate_limit_retry_after(self, session_id: str, scene: str, now: float) -> int | None:
        window = self._params.get_int("feedback.rate_limit.window_seconds")
        maximum = self._params.get_int("feedback.rate_limit.max_requests")
        rate_key = (session_id, scene)
        timestamps = [stamp for stamp in self._rate.get(rate_key, []) if now - stamp < window]
        self._rate[rate_key] = timestamps
        if len(timestamps) < maximum:
            return None
        oldest = min(timestamps)
        retry_after = window - (now - oldest)
        return max(1, int(math.ceil(retry_after)))


def _dedupe(values: list[str]) -> list[str]:
    result: list[str] = []
    seen: set[str] = set()
    for value in values:
        if value not in seen:
            seen.add(value)
            result.append(value)
    return result
