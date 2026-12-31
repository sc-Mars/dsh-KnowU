"""Controlled feedback pipeline: exposure attribution, rate limit, idempotency, ledger."""

from __future__ import annotations

import hashlib
import json
import math
import os
import threading
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Mapping

from m4_channels_hosts.runtime import ParameterReader

from .errors import ToolError
from .facade import MemoryEnginePort

_EFFECT_VALUES = ("helped", "referenced", "irrelevant", "wrong")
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
    """In-memory exposure sets bound by scene + query_id/rcpt + server session."""

    def __init__(self, params: ParameterReader, *, clock: Callable[[], float] = time.monotonic) -> None:
        self._params = params
        self._clock = clock
        self._records: dict[str, ExposureRecord] = {}
        self._aliases: dict[str, str] = {}
        self._lock = threading.RLock()

    def _window_seconds(self) -> int:
        return self._params.get_int("feedback.exposure.window_seconds")

    def _max_ids(self) -> int:
        return self._params.get_int("feedback.exposure.max_ids")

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
            return record

    def add_alias(self, receipt: str, query_id: str) -> None:
        with self._lock:
            self._aliases[str(receipt)] = query_id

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
            return record

    def mark_received(self, query_id: str, node_ids: list[str]) -> None:
        with self._lock:
            record = self._records.get(query_id)
            if record is None:
                return
            record.received_ids.update(node_ids)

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
    """Append-only feedback evidence ledger (JSONL, fsync per record, thread serialized)."""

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
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._params = params
        self._facade = facade
        self._exposures = exposures
        self._ledger = ledger
        self._clock = clock
        self._rate: dict[tuple[str, str], list[float]] = {}
        self._idempotency: dict[str, tuple[dict[str, Any], float]] = {}
        self._lock = threading.RLock()

    # ------------------------------------------------------------------ prechecks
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
        effect = arguments.get("effect", "helped")
        if effect not in _EFFECT_VALUES:
            raise ToolError("invalid_argument", f"effect 必须是 {list(_EFFECT_VALUES)} 之一")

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
        effect = str(arguments.get("effect") or "helped")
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
            effect=effect,
            evidence=evidence,
            explicit_key=str(idempotency_key) if idempotency_key else None,
        )
        with self._lock:
            now = self._clock()
            self._prune_idempotency(now)
            existing = self._idempotency.get(key)
            if existing is not None:
                replay = dict(existing[0])
                replay["idempotent_replay"] = True
                return replay
            retry_after_s = self._rate_limit_retry_after(session_id, scene, now)
            if retry_after_s is not None:
                raise ToolError(
                    "feedback_rate_limited",
                    f"反馈请求超过限速窗口，请在 {retry_after_s} 秒后重试",
                    details={"retry_after_s": retry_after_s},
                )
        event: dict[str, Any] = {
            "feedback_event_id": uuid.uuid4().hex,
            "scene_id": scene,
            "query_id": record.query_id,
            "rcpt": str(rcpt) if rcpt else None,
            "session_id": record.session_id,
            "used": used_eff,
            "unused": unused_eff,
            "rejected": rejected_eff,
            "effect": effect,
            "evidence": evidence,
            "confidence": confidence,
            "reason": reason,
            "recorded_at": utc_now_iso(),
        }
        try:
            raw = self._facade.record_feedback(event)
        except ToolError:
            raise
        except Exception as exc:  # noqa: BLE001 - engine failures become structured tool errors
            engine_code = getattr(exc, "code", None)
            if isinstance(engine_code, str) and engine_code:
                raise ToolError(
                    "feedback_failed",
                    f"引擎记录反馈失败（{engine_code}）",
                    details={"stage": "record_feedback", "engine_code": engine_code},
                ) from exc
            raise ToolError(
                "feedback_failed",
                f"引擎记录反馈失败：{type(exc).__name__}",
                details={"stage": "record_feedback"},
            ) from exc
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
        result: dict[str, Any] = {
            "ok": True,
            "recorded": dict(recorded),
            "skipped": skipped_out,
            "nodes_touched": _as_int(raw.get("nodes_touched"), len(attributed)),
            "edges_strengthened": _as_int(raw.get("edges_strengthened"), 0),
            "edges_weakened": _as_int(raw.get("edges_weakened"), 0),
            "observe_only": bool(raw.get("observe_only")),
            "error_code": raw.get("error_code"),
            "duplicate": _as_int(raw.get("duplicate"), 0),
            "idempotent_replay": False,
        }
        ledger_entry: dict[str, Any] = {
            "feedback_event_id": event["feedback_event_id"],
            "recorded_at": event["recorded_at"],
            "session_id": record.session_id,
            "scene_id": scene,
            "query_id": record.query_id,
            "rcpt": event["rcpt"],
            "used": used_eff,
            "unused": unused_eff,
            "rejected": rejected_eff,
            "skipped": skipped_out,
            "effect": effect,
            "evidence": evidence,
            "confidence": confidence,
            "reason": reason,
            "idempotency_key": key,
        }
        try:
            self._ledger.append(ledger_entry)
        except OSError as exc:
            raise ToolError(
                "feedback_failed",
                "反馈已提交引擎，但追加证据账本失败；请检查数据目录写权限",
                details={"stage": "ledger_append", "reason": type(exc).__name__},
            ) from exc
        with self._lock:
            now = self._clock()
            window = self._params.get_int("feedback.idempotency_window_seconds")
            self._idempotency[key] = (dict(result), now + window)
            rate_key = (session_id, scene)
            timestamps = self._rate.get(rate_key, [])
            timestamps.append(now)
            self._rate[rate_key] = timestamps
        self._exposures.mark_received(record.query_id, attributed)
        return result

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
                effect,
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
