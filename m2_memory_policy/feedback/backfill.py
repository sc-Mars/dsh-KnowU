"""History weak-U backfill service (5736): provenance filter, batch manifest, exact rollback.

Only the U channel is backfilled, always tagged provenance=history_backfill, capped by
``edge.history_u_cap`` (<= 0.5 by default; hot configurable). Filters (source switch /
source kinds / doc sets / time range / limit) are pure inclusion filters, not decay.
Each applied batch writes per-edge feedback_events batch rows + one node_relation_ops
(action='history_backfill') record in a single transaction, and a manifest + rollback
jsonl under the bank reports directory. Rollback restores exactly the pre-batch U values.
"""

from __future__ import annotations

import hashlib
import json
import os
import threading
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence

from m1_memory_core.storage import (
    Actor,
    FeedbackApplyOp,
    FeedbackDeltaSpec,
    FeedbackLedgerStore,
    MemoryEngine,
    RelationOpAppendOp,
    StorageError,
)

from .policy import FEEDBACK_EVENT_INVALID_CODE, feedback_evidence_items

PROVENANCE = "history_backfill"
PLAN_CONFLICT_CODE = "E_BACKFILL_PLAN_CONFLICT"
BATCH_NOT_FOUND_CODE = "E_BACKFILL_BATCH_NOT_FOUND"
CONFIRMATION_REQUIRED_CODE = "E_BACKFILL_CONFIRMATION_REQUIRED"


def _policy_error(code: str, message: str, details: dict[str, Any] | None = None) -> Exception:
    from ..write.errors import PolicyError

    return PolicyError(code, message, details=details or {})


def _canonical(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _iso_to_epoch(value: str) -> float:
    text = value.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    return datetime.fromisoformat(text).timestamp()


class HistoryBackfillService:
    """Preview → apply → rollback for weak historical U priors."""

    def __init__(
        self,
        engine: MemoryEngine,
        parameter_source: Any,
        *,
        clock: Callable[[], float] | None = None,
        preview_ttl_seconds: float = 900.0,
    ) -> None:
        self._engine = engine
        self._parameters = parameter_source
        self._ledger: FeedbackLedgerStore = getattr(engine, "feedback", None) or FeedbackLedgerStore(engine)
        self._clock = clock or time.time
        self._preview_ttl = float(preview_ttl_seconds)
        self._previews: dict[str, dict[str, Any]] = {}
        self._lock = threading.RLock()

    # ------------------------------------------------------------------ parameters
    def _int(self, key: str) -> int:
        getter = getattr(self._parameters, "get_int", None)
        if callable(getter):
            return int(getter(key))
        value = self._parameters.get(key)
        if isinstance(value, bool) or not isinstance(value, int):
            raise TypeError(f"{key} must be an integer")
        return int(value)

    def _num(self, key: str) -> float:
        value = self._parameters.get(key)
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise TypeError(f"{key} must be a number")
        return float(value)

    def _policy_params(self) -> Any:
        from ..write.params import resolve_policy_params

        return resolve_policy_params(self._parameters)

    def backfill_params_snapshot(self, target_u: float) -> dict[str, Any]:
        p = self._policy_params()
        return {
            "edge.history_u_cap": p.history_u_cap,
            "edge.channel_cap.u": p.cap_u,
            "edge.w_cap": p.w_cap,
            "edge.w_cap_ratio": p.w_cap_ratio,
            "edge.channel_cap.a": p.cap_a,
            "edge.channel_cap.p": p.cap_p,
            "edge.channel_step.p": p.step_p,
            "feedback.tier.t1.magnitude": p.tier_t1,
            "feedback.tier.t2.magnitude": p.tier_t2,
            "feedback.tier.t3.magnitude": p.tier_t3,
            "feedback.tier.t4.magnitude": p.tier_t4,
            "feedback.max_edges_per_update": p.max_edges_per_update,
            "feedback.attribution.path_decay": p.attribution_path_decay,
            "feedback.attribution.max_hops": p.attribution_max_hops,
            "edge.evo_consecutive_n": p.evo_consecutive_n,
            "edge.evo_weaken_step": p.evo_weaken_step,
            "evo_enabled": bool(p.evo_enabled),
            "target_u": target_u,
            "provenance": PROVENANCE,
        }

    # ------------------------------------------------------------------ filters / plan
    def _normalize_filters(self, filters: Mapping[str, Any] | None) -> dict[str, Any]:
        raw = dict(filters or {})
        allowed = {
            "enabled",
            "source_kinds",
            "source_kind",
            "doc_sets",
            "doc_set",
            "time_from",
            "time_to",
            "limit",
            "target_u",
            "edge_ids",
        }
        unknown = sorted(set(raw) - allowed)
        if unknown:
            raise _policy_error(
                FEEDBACK_EVENT_INVALID_CODE,
                "history_backfill filters 含未知键",
                {"unknown": unknown, "allowed": sorted(allowed)},
            )
        enabled = raw.get("enabled", True)
        if not isinstance(enabled, bool):
            raise _policy_error(FEEDBACK_EVENT_INVALID_CODE, "filters.enabled 必须是布尔值")
        source_kinds = raw.get("source_kinds")
        if source_kinds is None and raw.get("source_kind") is not None:
            source_kinds = [raw.get("source_kind")]
        if source_kinds is not None:
            if not isinstance(source_kinds, (list, tuple)) or not all(isinstance(item, str) and item for item in source_kinds):
                raise _policy_error(FEEDBACK_EVENT_INVALID_CODE, "filters.source_kinds 必须是字符串数组")
            source_kinds = list(source_kinds)
        doc_sets = raw.get("doc_sets")
        if doc_sets is None and raw.get("doc_set") is not None:
            doc_sets = [raw.get("doc_set")]
        if doc_sets is not None:
            if not isinstance(doc_sets, (list, tuple)) or not all(isinstance(item, str) and item for item in doc_sets):
                raise _policy_error(FEEDBACK_EVENT_INVALID_CODE, "filters.doc_sets 必须是字符串数组")
            doc_sets = list(doc_sets)
        time_from = raw.get("time_from")
        time_to = raw.get("time_to")
        for name, value in (("time_from", time_from), ("time_to", time_to)):
            if value is not None:
                if not isinstance(value, str) or not value.strip():
                    raise _policy_error(FEEDBACK_EVENT_INVALID_CODE, f"filters.{name} 必须是 ISO 时间字符串")
                try:
                    _iso_to_epoch(value)
                except ValueError as exc:
                    raise _policy_error(FEEDBACK_EVENT_INVALID_CODE, f"filters.{name} 时间格式非法") from exc
        if time_from and time_to and _iso_to_epoch(time_from) > _iso_to_epoch(time_to):
            raise _policy_error(FEEDBACK_EVENT_INVALID_CODE, "filters.time_from 晚于 time_to")
        limit = raw.get("limit")
        if limit is not None and (isinstance(limit, bool) or not isinstance(limit, int) or limit < 1):
            raise _policy_error(FEEDBACK_EVENT_INVALID_CODE, "filters.limit 必须是正整数")
        target_u = raw.get("target_u")
        if target_u is not None and (
            isinstance(target_u, bool) or not isinstance(target_u, (int, float)) or not (0 <= float(target_u) <= 1)
        ):
            raise _policy_error(FEEDBACK_EVENT_INVALID_CODE, "filters.target_u 必须在 [0, 1]")
        edge_ids = raw.get("edge_ids")
        if edge_ids is not None and (
            not isinstance(edge_ids, (list, tuple)) or not all(isinstance(item, str) and item for item in edge_ids)
        ):
            raise _policy_error(FEEDBACK_EVENT_INVALID_CODE, "filters.edge_ids 必须是字符串数组")
        return {
            "enabled": enabled,
            "source_kinds": source_kinds,
            "doc_sets": doc_sets,
            "time_from": time_from,
            "time_to": time_to,
            "limit": limit,
            "target_u": None if target_u is None else float(target_u),
            "edge_ids": None if edge_ids is None else list(edge_ids),
        }

    @staticmethod
    def _doc_set_match(node: Any, prefixes: Sequence[str]) -> bool:
        for ref in getattr(node, "source_refs", ()) or ():
            if not isinstance(ref, Mapping):
                continue
            candidates: list[str] = []
            for key in ("doc_set", "doc", "dataset", "uri", "source"):
                value = ref.get(key)
                if isinstance(value, str):
                    candidates.append(value)
            if ref.get("kind") == "doc_set":
                for key in ("id", "name"):
                    value = ref.get(key)
                    if isinstance(value, str):
                        candidates.append(value)
            for candidate in candidates:
                for prefix in prefixes:
                    if candidate == prefix or candidate.startswith(prefix):
                        return True
        return False

    def _candidate_edges(
        self, filters: Mapping[str, Any], target_u: float
    ) -> tuple[list[dict[str, Any]], list[dict[str, Any]], int]:
        p = self._policy_params()
        cap = float(p.history_u_cap)
        cap_u = float(p.cap_u)
        effective_target = min(float(target_u), cap, cap_u)
        eligible: list[dict[str, Any]] = []
        skipped: list[dict[str, Any]] = []
        considered = 0
        edge_filter = set(filters["edge_ids"]) if filters.get("edge_ids") else None
        time_from = filters.get("time_from")
        time_to = filters.get("time_to")
        time_from_epoch = _iso_to_epoch(time_from) if time_from else None
        time_to_epoch = _iso_to_epoch(time_to) if time_to else None
        source_kinds = filters.get("source_kinds")
        doc_sets = filters.get("doc_sets")
        for edge in self._engine.edges.list(edge_type="related", status="active"):
            considered += 1
            if edge_filter is not None and edge.id not in edge_filter:
                continue
            snapshot = self._engine.edges.get_snapshot(edge.id, self._engine.edge_params)
            if snapshot is None:
                continue
            if source_kinds or doc_sets:
                endpoints = [self._engine.nodes.get(edge.src_id), self._engine.nodes.get(edge.dst_id)]
                endpoints = [node for node in endpoints if node is not None]
                if source_kinds and not any(node.source_kind in source_kinds for node in endpoints):
                    continue
                if doc_sets and not any(self._doc_set_match(node, doc_sets) for node in endpoints):
                    continue
            if time_from_epoch is not None or time_to_epoch is not None:
                try:
                    created = _iso_to_epoch(edge.created_at)
                except ValueError:
                    continue
                if time_from_epoch is not None and created < time_from_epoch:
                    continue
                if time_to_epoch is not None and created > time_to_epoch:
                    continue
            before_u = float(snapshot.u)
            if before_u >= effective_target - 1e-12:
                skipped.append(
                    {
                        "edge_id": edge.id,
                        "reason": "already_at_or_above_target",
                        "current_u": before_u,
                        "target_u": effective_target,
                    }
                )
                continue
            delta = round(effective_target - before_u, 10)
            after_u = round(before_u + delta, 10)
            if after_u > cap_u + 1e-9:
                skipped.append({"edge_id": edge.id, "reason": "channel_cap_exceeded", "current_u": before_u})
                continue
            if delta <= 0:
                skipped.append({"edge_id": edge.id, "reason": "zero_delta", "current_u": before_u})
                continue
            eligible.append(
                {
                    "edge_id": edge.id,
                    "src_id": edge.src_id,
                    "dst_id": edge.dst_id,
                    "before_u": round(before_u, 10),
                    "after_u": after_u,
                    "delta": delta,
                    "target_u": effective_target,
                }
            )
        eligible.sort(key=lambda item: item["edge_id"])
        limit = filters.get("limit")
        max_batch = int(self._int("maintenance.batch_max_nodes"))
        effective_limit = max_batch if limit is None else min(int(limit), max_batch)
        if len(eligible) > effective_limit:
            for item in eligible[effective_limit:]:
                skipped.append({"edge_id": item["edge_id"], "reason": "batch_limit", "current_u": item["before_u"]})
            eligible = eligible[:effective_limit]
        return eligible, skipped, considered

    def plan(self, filters: Mapping[str, Any] | None = None) -> dict[str, Any]:
        normalized = self._normalize_filters(filters)
        p = self._policy_params()
        cap = float(p.history_u_cap)
        cap_u = float(p.cap_u)
        requested_target = normalized.get("target_u")
        target_u = min(cap, cap_u) if requested_target is None else float(requested_target)
        target_u = min(target_u, cap, cap_u)
        if not normalized["enabled"] or target_u <= 0:
            eligible: list[dict[str, Any]] = []
            skipped: list[dict[str, Any]] = []
            considered = 0
        else:
            eligible, skipped, considered = self._candidate_edges(normalized, target_u)
        clean_filters = {key: value for key, value in normalized.items() if value is not None and key != "target_u"}
        return {
            "filters": clean_filters,
            "target_u": target_u,
            "history_u_cap": cap,
            "channel_cap_u": cap_u,
            "eligible": eligible,
            "skipped": skipped,
            "edges_considered": considered,
            "batch_max_nodes": int(self._int("maintenance.batch_max_nodes")),
        }

    @staticmethod
    def _plan_digest(plan: Mapping[str, Any]) -> str:
        material = {
            "target_u": plan["target_u"],
            "eligible": [
                [item["edge_id"], item["before_u"], item["after_u"], item["delta"]] for item in plan["eligible"]
            ],
            "filters": plan["filters"],
        }
        return _sha256(_canonical(material))

    # ------------------------------------------------------------------ preview
    def preview(self, filters: Mapping[str, Any] | None = None, *, actor: Actor | None = None) -> dict[str, Any]:
        plan = self.plan(filters)
        batch_id = f"hbfill_{int(self._clock() * 1000)}_{uuid.uuid4().hex[:8]}"
        preview_id = f"hbp_{uuid.uuid4().hex}"
        digest = self._plan_digest(plan)
        now = self._clock()
        with self._lock:
            self._prune_previews(now)
            self._previews[preview_id] = {
                "batch_id": batch_id,
                "plan_digest": digest,
                "filters": dict(filters or {}),
                "created_at": now,
                "expires_at": now + self._preview_ttl,
                "used": False,
            }
        return {
            "ok": True,
            "status": "preview",
            "preview_id": preview_id,
            "confirm_token": f"{preview_id}.{digest[:16]}",
            "expires_at": now + self._preview_ttl,
            "batch_id": batch_id,
            "plan_digest": digest,
            "preview": plan,
            "warnings": [],
            "skipped": list(plan["skipped"]),
        }

    def _prune_previews(self, now: float) -> None:
        for key in [key for key, value in self._previews.items() if value["expires_at"] <= now and not value["used"]]:
            self._previews.pop(key, None)

    def _resolve_preview(self, *, preview_id: str | None, confirm_token: str | None) -> dict[str, Any] | None:
        if not preview_id and not confirm_token:
            return None
        if confirm_token:
            if not isinstance(confirm_token, str) or "." not in confirm_token:
                raise _policy_error(CONFIRMATION_REQUIRED_CODE, "history_backfill confirm_token 非法")
            preview_id, _ = confirm_token.split(".", 1)
        preview = self._previews.get(str(preview_id))
        if preview is None:
            raise _policy_error(CONFIRMATION_REQUIRED_CODE, "history_backfill preview 不存在或已过期，请重新 preview")
        now = self._clock()
        if preview["used"] or preview["expires_at"] <= now:
            raise _policy_error(CONFIRMATION_REQUIRED_CODE, "history_backfill confirm_token 已使用或已过期")
        if confirm_token and confirm_token != f"{preview_id}.{preview['plan_digest'][:16]}":
            raise _policy_error(CONFIRMATION_REQUIRED_CODE, "history_backfill confirm_token 与 preview 不匹配")
        return preview

    # ------------------------------------------------------------------ apply
    def apply(
        self,
        filters: Mapping[str, Any] | None = None,
        *,
        actor: Actor | None = None,
        confirm: Any = False,
        preview_id: str | None = None,
        confirm_token: str | None = None,
        batch_id: str | None = None,
    ) -> dict[str, Any]:
        if confirm is not True:
            raise _policy_error(
                CONFIRMATION_REQUIRED_CODE,
                "history_backfill 批回填必须显式确认（confirm=true + preview 签发的一次性 token）",
            )
        actor = actor or Actor("agent", "agent:history-backfill")
        # Idempotent retry with the same (possibly already-consumed) preview token: if the
        # batch was already applied, return the first receipt instead of an error.
        candidate_preview_id = preview_id
        if not candidate_preview_id and isinstance(confirm_token, str) and "." in confirm_token:
            candidate_preview_id = confirm_token.split(".", 1)[0]
        if candidate_preview_id:
            existing_preview = self._previews.get(str(candidate_preview_id))
            if existing_preview is not None:
                existing_batch = self._existing_batch(existing_preview["batch_id"])
                if existing_batch is not None:
                    return self._batch_receipt(existing_batch, status="already_applied", warnings=["idempotent_replay"])
        if not preview_id and not confirm_token:
            raise _policy_error(
                CONFIRMATION_REQUIRED_CODE,
                "history_backfill apply 必须携带 preview 签发的一次性 confirm_token/preview_id",
            )
        with self._lock:
            preview = self._resolve_preview(preview_id=preview_id, confirm_token=confirm_token)
        plan = self.plan(filters if filters is not None else (preview["filters"] if preview else None))
        digest = self._plan_digest(plan)
        if preview is not None and digest != preview["plan_digest"]:
            raise _policy_error(
                PLAN_CONFLICT_CODE,
                "history_backfill 计划自 preview 后发生变化，请重新 preview",
                {"preview_digest": preview["plan_digest"], "current_digest": digest},
            )
        if batch_id is None and preview is not None:
            batch_id = preview["batch_id"]
        batch_id = batch_id or f"hbfill_{int(self._clock() * 1000)}_{uuid.uuid4().hex[:8]}"
        existing = self._existing_batch(batch_id)
        if existing is not None:
            return self._batch_receipt(existing, status="already_applied", warnings=["idempotent_replay"])
        eligible = list(plan["eligible"])
        if not eligible:
            if preview is not None:
                with self._lock:
                    preview["used"] = True
            return {
                "ok": True,
                "status": "noop",
                "batch_id": None,
                "written": 0,
                "edges": [],
                "skipped": list(plan["skipped"]),
                "manifest_ref": None,
                "rollback_file": None,
                "op_id": None,
                "ledger_event_ids": [],
                "warnings": [],
            }
        snapshot = self.backfill_params_snapshot(plan["target_u"])
        params_hash = _sha256(_canonical(snapshot))
        tolerance = float(self._num("edge.snapshot.replay_tolerance"))
        op_id = f"op_hbfill_{batch_id}" if not preview else f"op_hbfill_{batch_id}"
        manifest_ref = f"reports/history-backfill-{batch_id}.json"
        rollback_ref = f"reports/history-backfill-{batch_id}-rollback.jsonl"
        batch_evidence = [
            {"kind": "event", "event_id": f"history_backfill:{batch_id}"},
            {
                "kind": "observation",
                "note": f"provenance={PROVENANCE}; weak historical U prior backfill",
                "provenance": PROVENANCE,
            },
        ]
        ops: list[Any] = []
        event_ids: list[str] = []
        for index, item in enumerate(eligible):
            edge_id = item["edge_id"]
            event_id = f"hbf_{hashlib.sha256((batch_id + ':' + edge_id).encode('utf-8')).hexdigest()[:24]}"
            edge_evidence = [
                {"kind": "event", "event_id": event_id},
                *batch_evidence,
                {"kind": "observation", "note": f"history_backfill; edge_id={edge_id}; target_u={item['target_u']}"},
            ]
            delta = {
                "edge_id": edge_id,
                "channel": "U",
                "direction": "+",
                "magnitude": item["delta"],
                "before": item["before_u"],
                "after": item["after_u"],
                "applied": True,
            }
            ledger = {
                "event_id": event_id,
                "idempotency_key": f"history_backfill:{batch_id}:{edge_id}",
                "scene_id": str(self._edge_scene(item)),
                "session_id": None,
                "query_id": None,
                "rcpt": None,
                "effect": None,
                "tier": None,
                "direction": "+",
                "used_ids": [],
                "unused_ids": [],
                "rejected_ids": [],
                "exposed_snapshot": None,
                "channel_deltas": [delta],
                "attribution": {
                    "batch_id": batch_id,
                    "provenance": PROVENANCE,
                    "target_u": item["target_u"],
                    "edge_id": edge_id,
                    "before_u": item["before_u"],
                    "after_u": item["after_u"],
                    "filters": plan["filters"],
                    "exposure": {},
                },
                "params_hash": params_hash,
                "params_snapshot": snapshot,
                "evidence": edge_evidence,
                "reason": "history_backfill",
                "confidence": None,
                "actor_id": actor.id,
                "operation_id": op_id,
                "batch_id": batch_id,
                "rollback_of_event_id": None,
            }
            ops.append(
                FeedbackApplyOp(
                    ledger=ledger,
                    deltas=[
                        FeedbackDeltaSpec(
                            edge_id=edge_id,
                            channel="U",
                            direction="+",
                            magnitude=float(item["delta"]),
                            before=float(item["before_u"]),
                            after=float(item["after_u"]),
                            evidence=edge_evidence,
                        )
                    ],
                    tolerance=tolerance,
                )
            )
            event_ids.append(event_id)
        node_ids = sorted({node_id for item in eligible for node_id in (item["src_id"], item["dst_id"]) if node_id})
        before_snapshot = {"edges": {item["edge_id"]: {"u": item["before_u"]} for item in eligible}}
        after_snapshot = {"edges": {item["edge_id"]: {"u": item["after_u"]} for item in eligible}}
        relation_op_id = f"rop_hbfill_{hashlib.sha256((batch_id + ':op').encode('utf-8')).hexdigest()[:24]}"
        ops.append(
            RelationOpAppendOp(
                action="history_backfill",
                actor_id=actor.id,
                source_node_ids=node_ids,
                target_node_ids=node_ids,
                before_snapshot=before_snapshot,
                after_snapshot=after_snapshot,
                evidence=batch_evidence,
                operation_id=op_id,
                basis=f"history_backfill:{_canonical(plan['filters'])[:300]}",
                batch_id=batch_id,
                manifest_ref=manifest_ref,
                metadata={
                    "provenance": PROVENANCE,
                    "phase": "apply",
                    "filters": plan["filters"],
                    "target_u": plan["target_u"],
                    "edge_ids": [item["edge_id"] for item in eligible],
                },
                op_id=relation_op_id,
            )
        )
        ctx = self._engine.issue_context(operation_id=op_id, actor=actor)
        result = self._engine.submit_batch(ops, ctx)
        warnings: list[str] = []
        manifest = {
            "batch_id": batch_id,
            "kind": "history_backfill",
            "provenance": PROVENANCE,
            "created_at": self._now_iso(),
            "actor_id": actor.id,
            "operation_id": op_id,
            "op_id": relation_op_id,
            "filters": plan["filters"],
            "target_u": plan["target_u"],
            "history_u_cap": plan["history_u_cap"],
            "channel_cap_u": plan["channel_cap_u"],
            "params_hash": params_hash,
            "params_snapshot": snapshot,
            "before_snapshot": before_snapshot,
            "after_snapshot": after_snapshot,
            "edges": [
                {
                    "edge_id": item["edge_id"],
                    "before_u": item["before_u"],
                    "after_u": item["after_u"],
                    "delta": item["delta"],
                }
                for item in eligible
            ],
            "ledger_event_ids": event_ids,
            "node_ids": node_ids,
            "manifest_ref": manifest_ref,
            "rollback_file": rollback_ref,
        }
        try:
            self._write_json(self._engine.reports_dir / Path(manifest_ref).name, manifest)
            self._write_rollback_jsonl(
                self._engine.reports_dir / Path(rollback_ref).name,
                [
                    {
                        "kind": "history_backfill",
                        "batch_id": batch_id,
                        "edge_id": item["edge_id"],
                        "before_u": item["before_u"],
                        "after_u": item["after_u"],
                        "ledger_event_id": event_ids[index],
                    }
                    for index, item in enumerate(eligible)
                ],
            )
        except OSError as exc:
            warnings.append("manifest_write_failed")
        if preview is not None:
            with self._lock:
                preview["used"] = True
        receipt = {
            "ok": True,
            "status": "applied",
            "batch_id": batch_id,
            "written": len(eligible),
            "edges": manifest["edges"],
            "skipped": list(plan["skipped"]),
            "manifest_ref": manifest_ref,
            "rollback_file": rollback_ref,
            "op_id": relation_op_id,
            "operation_id": op_id,
            "ledger_event_ids": event_ids,
            "params_hash": params_hash,
            "warnings": warnings,
        }
        tx_warnings = [warning.code if hasattr(warning, "code") else warning for warning in result.warnings]
        if tx_warnings:
            receipt["warnings"].extend(str(code) for code in tx_warnings)
        return receipt

    # ------------------------------------------------------------------ rollback
    def rollback(
        self,
        batch_id: str,
        *,
        actor: Actor | None = None,
        apply_changes: bool = False,
        reason: str | None = None,
    ) -> dict[str, Any]:
        if not isinstance(batch_id, str) or not batch_id.strip():
            raise _policy_error(BATCH_NOT_FOUND_CODE, "history_backfill rollback 需要 batch_id")
        original_rows = [
            row
            for row in self._ledger.list(batch_id=batch_id)
            if row.get("rollback_of_event_id") is None and row.get("tier") is None and row.get("effect") is None
        ]
        if not original_rows:
            raise _policy_error(BATCH_NOT_FOUND_CODE, "history_backfill 批不存在", {"batch_id": batch_id})
        rollback_rows = [row for row in self._ledger.list(batch_id=batch_id) if row.get("rollback_of_event_id")]
        if rollback_rows:
            return {
                "ok": True,
                "status": "already_rolled_back",
                "batch_id": batch_id,
                "restored": [
                    {
                        "edge_id": (row.get("attribution") or {}).get("edge_id")
                        or (row["channel_deltas"][0]["edge_id"] if row.get("channel_deltas") else None),
                        "restored_u": row["channel_deltas"][0]["after"] if row.get("channel_deltas") else None,
                    }
                    for row in rollback_rows
                ],
                "rows_written": 0,
                "op_id": None,
                "rollback_of_event_ids": [row.get("rollback_of_event_id") for row in rollback_rows],
                "warnings": ["idempotent_replay"],
            }
        actor = actor or Actor("agent", "agent:history-backfill")
        actions: list[dict[str, Any]] = []
        skipped: list[dict[str, Any]] = []
        for row in original_rows:
            deltas = [item for item in row.get("channel_deltas") or [] if item.get("applied") and item.get("channel") == "U"]
            if not deltas:
                continue
            delta = deltas[0]
            edge_id = delta["edge_id"]
            target_u = float(delta["before"])
            snapshot = self._engine.edges.get_snapshot(edge_id, self._engine.edge_params)
            if snapshot is None:
                skipped.append({"edge_id": edge_id, "reason": "edge_missing"})
                continue
            current_u = float(snapshot.u)
            self._policy_params()  # validate parameters before planning writes
            tolerance = float(self._num("edge.snapshot.replay_tolerance"))
            if abs(current_u - target_u) <= tolerance:
                skipped.append({"edge_id": edge_id, "reason": "already_at_before", "current_u": current_u})
                continue
            direction = "-" if current_u > target_u else "+"
            after_u = round(target_u, 10)
            magnitude = round(abs(current_u - target_u), 10)
            if magnitude <= 0:
                skipped.append({"edge_id": edge_id, "reason": "zero_delta", "current_u": current_u})
                continue
            actions.append(
                {
                    "edge_id": edge_id,
                    "original_event_id": row["event_id"],
                    "before_u": current_u,
                    "after_u": after_u,
                    "direction": direction,
                    "magnitude": magnitude,
                }
            )
        if not apply_changes:
            return {
                "ok": True,
                "status": "preview",
                "batch_id": batch_id,
                "would_restore": actions,
                "restored": [],
                "skipped": skipped,
                "rows_written": 0,
                "row_count_before": len(self._ledger.list()),
            }
        if not actions:
            return {
                "ok": True,
                "status": "noop",
                "batch_id": batch_id,
                "restored": [],
                "skipped": skipped,
                "rows_written": 0,
                "op_id": None,
                "warnings": [],
            }
        p = self._policy_params()
        snapshot_params = self.backfill_params_snapshot(min(float(item["after_u"]) for item in actions))
        params_hash = _sha256(_canonical(snapshot_params))
        tolerance = float(self._num("edge.snapshot.replay_tolerance"))
        op_id = f"op_hbfill_rb_{batch_id}"
        relation_op_id = f"rop_hbfill_rb_{hashlib.sha256((batch_id + ':rb:op').encode('utf-8')).hexdigest()[:24]}"
        rollback_evidence = [
            {"kind": "event", "event_id": f"history_backfill:{batch_id}:rollback"},
            {
                "kind": "observation",
                "note": f"provenance={PROVENANCE}; phase=rollback",
                "provenance": PROVENANCE,
            },
            {
                "kind": "observation",
                "note": "provenance=history_backfill_rollback; exact pre-batch U restore",
                "provenance": "history_backfill_rollback",
            },
        ]
        ops: list[Any] = []
        event_ids: list[str] = []
        for index, action in enumerate(actions):
            edge_id = action["edge_id"]
            event_id = f"hbfrb_{hashlib.sha256((batch_id + ':rollback:' + edge_id).encode('utf-8')).hexdigest()[:24]}"
            scene = self._edge_scene({"src_id": None, "dst_id": None, "edge_id": edge_id})
            ledger = {
                "event_id": event_id,
                "idempotency_key": f"history_backfill:{batch_id}:rollback:{edge_id}",
                "scene_id": scene,
                "session_id": None,
                "query_id": None,
                "rcpt": None,
                "effect": None,
                "tier": None,
                "direction": action["direction"],
                "used_ids": [],
                "unused_ids": [],
                "rejected_ids": [],
                "exposed_snapshot": None,
                "channel_deltas": [
                    {
                        "edge_id": edge_id,
                        "channel": "U",
                        "direction": action["direction"],
                        "magnitude": action["magnitude"],
                        "before": action["before_u"],
                        "after": action["after_u"],
                        "applied": True,
                    }
                ],
                "attribution": {
                    "batch_id": batch_id,
                    "provenance": "history_backfill_rollback",
                    "rollback_of_event_id": action["original_event_id"],
                    "edge_id": edge_id,
                    "before_u": action["before_u"],
                    "after_u": action["after_u"],
                    "exposure": {},
                },
                "params_hash": params_hash,
                "params_snapshot": snapshot_params,
                "evidence": [{"kind": "event", "event_id": event_id}, *rollback_evidence],
                "reason": reason or "history_backfill_rollback",
                "confidence": None,
                "actor_id": actor.id,
                "operation_id": op_id,
                "batch_id": batch_id,
                "rollback_of_event_id": action["original_event_id"],
            }
            ops.append(
                FeedbackApplyOp(
                    ledger=ledger,
                    deltas=[
                        FeedbackDeltaSpec(
                            edge_id=edge_id,
                            channel="U",
                            direction=action["direction"],
                            magnitude=float(action["magnitude"]),
                            before=float(action["before_u"]),
                            after=float(action["after_u"]),
                            evidence=[{"kind": "event", "event_id": event_id}, *rollback_evidence],
                        )
                    ],
                    tolerance=tolerance,
                )
            )
            event_ids.append(event_id)
        node_ids = sorted({node_id for action in actions for node_id in self._edge_nodes(action["edge_id"])})
        ops.append(
            RelationOpAppendOp(
                action="history_backfill",
                actor_id=actor.id,
                source_node_ids=node_ids,
                target_node_ids=node_ids,
                before_snapshot={"edges": {item["edge_id"]: {"u": item["before_u"]} for item in actions}},
                after_snapshot={"edges": {item["edge_id"]: {"u": item["after_u"]} for item in actions}},
                evidence=rollback_evidence,
                operation_id=op_id,
                basis=f"history_backfill_rollback:{batch_id}",
                batch_id=batch_id,
                manifest_ref=f"reports/history-backfill-{batch_id}-rollback.json",
                metadata={
                    "provenance": PROVENANCE,
                    "phase": "rollback",
                    "rollback_of_batch_id": batch_id,
                    "edge_ids": [item["edge_id"] for item in actions],
                    "reason": reason,
                },
                op_id=relation_op_id,
            )
        )
        ctx = self._engine.issue_context(operation_id=op_id, actor=actor)
        result = self._engine.submit_batch(ops, ctx)
        warnings: list[str] = []
        report = {
            "batch_id": batch_id,
            "kind": "history_backfill_rollback",
            "created_at": self._now_iso(),
            "actor_id": actor.id,
            "operation_id": op_id,
            "op_id": relation_op_id,
            "reason": reason,
            "restored": actions,
            "skipped": skipped,
            "ledger_event_ids": event_ids,
            "manifest_ref": f"reports/history-backfill-{batch_id}-rollback.json",
        }
        try:
            self._write_json(self._engine.reports_dir / f"history-backfill-{batch_id}-rollback.json", report)
        except OSError:
            warnings.append("rollback_report_write_failed")
        tx_warnings = [warning.code if hasattr(warning, "code") else warning for warning in result.warnings]
        receipt = {
            "ok": True,
            "status": "rolled_back",
            "batch_id": batch_id,
            "restored": actions,
            "skipped": skipped,
            "rows_written": len(actions),
            "op_id": relation_op_id,
            "operation_id": op_id,
            "ledger_event_ids": event_ids,
            "rollback_of_event_ids": [item["original_event_id"] for item in actions],
            "warnings": warnings + [str(code) for code in tx_warnings],
        }
        return receipt

    # ------------------------------------------------------------------ batches / helpers
    def list_batches(self) -> list[dict[str, Any]]:
        groups: dict[str, dict[str, Any]] = {}
        for row in self._ledger.list():
            batch_id = row.get("batch_id")
            if not batch_id:
                continue
            entry = groups.setdefault(
                batch_id,
                {"batch_id": batch_id, "rows": 0, "rollback_rows": 0, "edges": set(), "created_at": row["created_at"]},
            )
            if row.get("rollback_of_event_id"):
                entry["rollback_rows"] += 1
            else:
                entry["rows"] += 1
            for delta in row.get("channel_deltas") or []:
                if delta.get("edge_id"):
                    entry["edges"].add(delta["edge_id"])
        result = []
        for batch_id in sorted(groups):
            entry = groups[batch_id]
            entry["edges"] = sorted(entry["edges"])
            entry["rolled_back"] = entry["rollback_rows"] > 0
            entry["batch_id"] = batch_id
            result.append(entry)
        return result

    def _existing_batch(self, batch_id: str) -> dict[str, Any] | None:
        for mapping in self._safe_relation_ops(batch_id):
            if mapping.get("action") == "history_backfill" and (mapping.get("metadata") or {}).get("phase") != "rollback":
                return mapping
        return None

    def _safe_relation_ops(self, batch_id: str) -> list[dict[str, Any]]:
        try:
            records = self._engine.relation_ops.list(action="history_backfill", batch_id=batch_id)
        except Exception:  # noqa: BLE001 - read best effort
            return []
        out = []
        for record in records:
            if hasattr(record, "to_dict"):
                out.append(record.to_dict())
            elif isinstance(record, Mapping):
                out.append(dict(record))
        return out

    def _batch_receipt(self, op_record: Mapping[str, Any], *, status: str, warnings: list[str]) -> dict[str, Any]:
        metadata = op_record.get("metadata") or {}
        edge_ids = list(metadata.get("edge_ids") or [])
        batch_id = op_record.get("batch_id")
        rows = [
            row
            for row in self._ledger.list(batch_id=batch_id)
            if row.get("rollback_of_event_id") is None and row.get("tier") is None
        ]
        edges = []
        for row in rows:
            for delta in row.get("channel_deltas") or []:
                if delta.get("applied"):
                    edges.append(
                        {
                            "edge_id": delta["edge_id"],
                            "before_u": delta["before"],
                            "after_u": delta["after"],
                            "delta": delta["magnitude"],
                        }
                    )
        return {
            "ok": True,
            "status": status,
            "batch_id": batch_id,
            "written": len(edges),
            "edges": edges,
            "skipped": [],
            "manifest_ref": op_record.get("manifest_ref") or f"reports/history-backfill-{batch_id}.json",
            "rollback_file": f"reports/history-backfill-{batch_id}-rollback.jsonl",
            "op_id": op_record.get("op_id"),
            "operation_id": op_record.get("operation_id"),
            "ledger_event_ids": [row["event_id"] for row in rows],
            "warnings": warnings,
        }

    def _edge_nodes(self, edge_id: str) -> tuple[str, ...]:
        edge = self._engine.edges.get(edge_id)
        if edge is None:
            return ()
        return (edge.src_id, edge.dst_id)

    def _edge_scene(self, item: Mapping[str, Any]) -> str:
        edge_id = item.get("edge_id")
        if edge_id:
            edge = self._engine.edges.get(str(edge_id))
            if edge is not None:
                node = self._engine.nodes.get(edge.src_id) or self._engine.nodes.get(edge.dst_id)
                if node is not None and node.scene_id:
                    return node.scene_id
        for key in ("src_id", "dst_id"):
            node_id = item.get(key)
            if node_id:
                node = self._engine.nodes.get(str(node_id))
                if node is not None and node.scene_id:
                    return node.scene_id
        return "unknown"

    def _now_iso(self) -> str:
        return datetime.fromtimestamp(self._clock(), tz=timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")

    @staticmethod
    def _write_json(path: Path, payload: Mapping[str, Any]) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        temp = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
        with open(temp, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(json.dumps(dict(payload), ensure_ascii=False, indent=2, sort_keys=True) + "\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp, path)

    @staticmethod
    def _write_rollback_jsonl(path: Path, rows: Sequence[Mapping[str, Any]]) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        temp = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
        with open(temp, "w", encoding="utf-8", newline="\n") as handle:
            for row in rows:
                handle.write(json.dumps(dict(row), ensure_ascii=False, sort_keys=True) + "\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp, path)
