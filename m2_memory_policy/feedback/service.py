"""FeedbackPolicyService: ledger-first atomic feedback application, persistent idempotency, receipts.

One ``FeedbackApplyOp`` is submitted per feedback event: M1 inserts the append-only
``feedback_events`` row first and then applies the planned U/A/P deltas and exposure
counter updates in the same SQLite transaction. A duplicate idempotency key or event id
returns the stored row and performs zero writes.
"""

from __future__ import annotations

import hashlib
import json
import time
from typing import Any, Callable, Mapping, Sequence

from m1_memory_core.storage import (
    Actor,
    FeedbackApplyOp,
    FeedbackDeltaSpec,
    FeedbackExposureUpdate,
    FeedbackLedgerStore,
    MemoryEngine,
    StorageError,
)

from .policy import (
    CHANNEL_EVIDENCE_REQUIRED_CODE,
    FEEDBACK_EVENT_INVALID_CODE,
    feedback_evidence_items,
    plan_feedback,
)
from .tiers import FeedbackTierError, resolve_feedback_tier

PARAMS_HASH_LENGTH = 64
_PLAN_MISMATCH_CODE = "E_FEEDBACK_PLAN_MISMATCH"


def _policy_error(code: str, message: str, details: dict[str, Any] | None = None) -> Exception:
    from ..write.errors import PolicyError

    return PolicyError(code, message, details=details or {})


def _canonical(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _read_int(source: Any, key: str) -> int:
    getter = getattr(source, "get_int", None)
    if callable(getter):
        return int(getter(key))
    value = source.get(key)
    if isinstance(value, bool) or not isinstance(value, int):
        raise TypeError(f"{key} must be an integer")
    return int(value)


def _read_number(source: Any, key: str) -> float:
    value = source.get(key)
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise TypeError(f"{key} must be a number")
    return float(value)


def _id_list(value: Any, field: str) -> list[str]:
    if value is None:
        return []
    if not isinstance(value, (list, tuple)) or not all(isinstance(item, str) and item.strip() for item in value):
        raise _policy_error(
            FEEDBACK_EVENT_INVALID_CODE,
            f"feedback event {field} must be an array of non-empty node ids",
            {"field": field},
        )
    return list(value)


def _dedupe(values: Sequence[str]) -> list[str]:
    seen: set[str] = set()
    out: list[str] = []
    for value in values:
        if value not in seen:
            seen.add(value)
            out.append(value)
    return out


class FeedbackPolicyService:
    """M2 feedback domain service over one M1 MemoryEngine."""

    def __init__(
        self,
        engine: MemoryEngine,
        parameter_source: Any,
        *,
        ledger: FeedbackLedgerStore | None = None,
        clock: Callable[[], float] | None = None,
    ) -> None:
        self._engine = engine
        self._parameters = parameter_source
        self._ledger = ledger or getattr(engine, "feedback", None) or FeedbackLedgerStore(engine)
        self._clock = clock or time.time

    # ------------------------------------------------------------------ properties
    @property
    def engine(self) -> MemoryEngine:
        return self._engine

    @property
    def ledger(self) -> FeedbackLedgerStore:
        return self._ledger

    def _policy_params(self) -> Any:
        from ..write.params import resolve_policy_params

        return resolve_policy_params(self._parameters)

    def _tolerance(self) -> float:
        return float(_read_number(self._parameters, "edge.snapshot.replay_tolerance"))

    def _idempotency_window(self) -> int:
        return max(1, _read_int(self._parameters, "feedback.idempotency_window_seconds"))

    def params_snapshot(self, params: Any | None = None) -> dict[str, Any]:
        p = params if params is not None else self._policy_params()
        return {
            "feedback.tier.t1.magnitude": p.tier_t1,
            "feedback.tier.t2.magnitude": p.tier_t2,
            "feedback.tier.t3.magnitude": p.tier_t3,
            "feedback.tier.t4.magnitude": p.tier_t4,
            "feedback.max_edges_per_update": p.max_edges_per_update,
            "feedback.attribution.path_decay": p.attribution_path_decay,
            "feedback.attribution.max_hops": p.attribution_max_hops,
            "edge.channel_cap.u": p.cap_u,
            "edge.channel_cap.a": p.cap_a,
            "edge.channel_cap.p": p.cap_p,
            "edge.channel_step.p": p.step_p,
            "edge.w_cap": p.w_cap,
            "edge.w_cap_ratio": p.w_cap_ratio,
            "edge.evo_consecutive_n": p.evo_consecutive_n,
            "edge.evo_weaken_step": p.evo_weaken_step,
            "evo_enabled": bool(p.evo_enabled),
            "edge.history_u_cap": p.history_u_cap,
        }

    def params_hash(self, snapshot: Mapping[str, Any] | None = None) -> str:
        return _sha256(_canonical(dict(snapshot if snapshot is not None else self.params_snapshot())))

    # ------------------------------------------------------------------ helpers
    def _base_idempotency_key(
        self,
        event: Mapping[str, Any],
        *,
        session_id: str | None,
        scene_id: str,
        tier: str,
        effect: str,
        direction: str | None,
        used: Sequence[str],
        unused: Sequence[str],
        rejected: Sequence[str],
    ) -> str:
        explicit = event.get("idempotency_key")
        if isinstance(explicit, str) and explicit.strip():
            material: Any = ["key", session_id, scene_id, explicit.strip()]
        else:
            material = [
                "derived",
                session_id,
                scene_id,
                event.get("query_id"),
                event.get("rcpt"),
                event.get("feedback_event_id"),
                sorted(used),
                sorted(unused),
                sorted(rejected),
                tier,
                effect,
                direction,
                event.get("evidence") if isinstance(event.get("evidence"), (str, type(None))) else _canonical(event.get("evidence")),
                event.get("reason"),
            ]
        return _sha256(_canonical(material))

    def _scene_for(
        self,
        event: Mapping[str, Any],
        used: Sequence[str],
        unused: Sequence[str],
        rejected: Sequence[str],
    ) -> str:
        scene = event.get("scene_id")
        if isinstance(scene, str) and scene.strip():
            return scene.strip()
        for node_id in [*used, *rejected, *unused]:
            node = self._engine.nodes.get(node_id)
            if node is not None and node.scene_id:
                return node.scene_id
        return "unknown"

    def _read_state(self, exposure: bool = True) -> tuple[list[dict[str, Any]], dict[str, int]]:
        views: list[dict[str, Any]] = []
        for edge in self._engine.edges.list(edge_type="related", status="active"):
            snapshot = self._engine.edges.get_snapshot(edge.id, self._engine.edge_params)
            views.append(
                {
                    "id": edge.id,
                    "src_id": edge.src_id,
                    "dst_id": edge.dst_id,
                    "type": "related",
                    "status": "active",
                    "state": "active",
                    "u": 0.0 if snapshot is None else snapshot.u,
                    "a": 0.0 if snapshot is None else snapshot.a,
                    "p": 0.0 if snapshot is None else snapshot.p,
                }
            )
        counts: dict[str, int] = {}
        if exposure:
            for row in self._ledger.exposure_state():
                counts[row["edge_id"]] = int(row["consecutive_unadopted"])
        return views, counts

    def _ledger_evidence(self, event: Mapping[str, Any], event_id: str) -> list[dict[str, Any]]:
        items: list[dict[str, Any]] = [{"kind": "event", "event_id": event_id}]
        raw = event.get("evidence")
        if isinstance(raw, (list, tuple)):
            for item in raw:
                if isinstance(item, Mapping) and item.get("kind"):
                    items.append(dict(item))
        if isinstance(raw, str) and raw.strip():
            items.append({"kind": "observation", "note": raw.strip()})
        reason = event.get("reason")
        if isinstance(reason, str) and reason.strip():
            items.append({"kind": "observation", "note": reason.strip()})
        return items

    # ------------------------------------------------------------------ public API
    def _identity(self, feedback_event: Mapping[str, Any]) -> dict[str, Any]:
        """Resolve tier/effective ids/idempotency identity (never raises for duplicates)."""

        if not isinstance(feedback_event, Mapping):
            raise _policy_error(FEEDBACK_EVENT_INVALID_CODE, "feedback event must be an object")
        try:
            resolved = resolve_feedback_tier(
                effect=feedback_event.get("effect"),
                tier=feedback_event.get("tier"),
                tier_direction=feedback_event.get("tier_direction"),
            )
        except FeedbackTierError as exc:
            raise _policy_error(FEEDBACK_EVENT_INVALID_CODE, exc.message, exc.details) from exc
        used_raw = _id_list(feedback_event.get("used"), "used")
        unused_raw = _id_list(feedback_event.get("unused"), "unused")
        rejected_raw = _id_list(feedback_event.get("rejected"), "rejected")
        rejected_set = set(rejected_raw)
        used_eff = [node for node in used_raw if node not in rejected_set]
        unused_eff = [node for node in unused_raw if node not in rejected_set and node not in set(used_eff)]
        scene_id = self._scene_for(feedback_event, used_raw, unused_raw, rejected_raw)
        session_id = feedback_event.get("session_id")
        if session_id is not None and not isinstance(session_id, str):
            raise _policy_error(FEEDBACK_EVENT_INVALID_CODE, "session_id must be a string or null")
        now = float(self._clock())
        window = self._idempotency_window()
        explicit_input = feedback_event.get("idempotency_key")
        explicit_key = isinstance(explicit_input, str) and bool(explicit_input.strip())
        base = self._base_idempotency_key(
            feedback_event,
            session_id=session_id,
            scene_id=scene_id,
            tier=resolved["tier"],
            effect=resolved["effect"],
            direction=resolved["direction"],
            used=used_eff,
            unused=unused_eff,
            rejected=rejected_raw,
        )
        if explicit_key:
            # Explicit caller keys are permanent unique (no clock bucketing): any repeat,
            # even after the window elapses, is a duplicate with the same event_id.
            stored_idempotency_key = base
        else:
            # Derived keys use a sliding window measured from the newest recorded request
            # of the same base key (the epoch-ms suffix records when that request was made):
            # within `feedback.idempotency_window_seconds` -> duplicate; only after the
            # window has elapsed from that recorded request does the same payload become a
            # new event with a new suffix/event_id.
            stored_idempotency_key = f"{base}#{int(now * 1000)}"
            latest = self._ledger.find_latest_by_base_key(base)
            if latest is not None:
                latest_key = str(latest["idempotency_key"])
                first_epoch: float | None = None
                if "#" in latest_key:
                    try:
                        first_epoch = int(latest_key.rsplit("#", 1)[1]) / 1000.0
                    except ValueError:
                        first_epoch = None
                if first_epoch is None or now < first_epoch + window:
                    stored_idempotency_key = latest_key
        explicit_event_id = feedback_event.get("feedback_event_id")
        if isinstance(explicit_event_id, str) and explicit_event_id.strip():
            event_id = explicit_event_id
        else:
            event_id = "fb_" + _sha256(stored_idempotency_key)[:32]
        return {
            "resolved": resolved,
            "used_eff": used_eff,
            "unused_eff": unused_eff,
            "rejected_raw": rejected_raw,
            "scene_id": scene_id,
            "session_id": session_id,
            "stored_idempotency_key": stored_idempotency_key,
            "event_id": event_id,
            "explicit_key": explicit_key,
            "window": window,
        }

    def peek_duplicate(self, feedback_event: Mapping[str, Any]) -> dict[str, Any] | None:
        """Read-only persistent idempotency pre-check (used by M4 before rate limiting)."""

        identity = self._identity(feedback_event)
        return self._ledger.find_duplicate(
            event_id=identity["event_id"], idempotency_key=identity["stored_idempotency_key"]
        )

    def apply_feedback(
        self,
        feedback_event: Mapping[str, Any],
        *,
        actor: Actor | None = None,
        operation_id: str | None = None,
    ) -> dict[str, Any]:
        if not isinstance(feedback_event, Mapping):
            raise _policy_error(FEEDBACK_EVENT_INVALID_CODE, "feedback event must be an object")
        actor = actor or Actor("agent", "agent:feedback-policy")
        params = self._policy_params()
        identity = self._identity(feedback_event)
        stored_idempotency_key = identity["stored_idempotency_key"]
        event_id = identity["event_id"]
        scene_id = identity["scene_id"]
        session_id = identity["session_id"]
        operation_id = operation_id or self._engine.id_factory.new("op")
        snapshot = self.params_snapshot(params)
        params_hash = self.params_hash(snapshot)
        tolerance = self._tolerance()
        confidence = feedback_event.get("confidence")
        if confidence is not None:
            if isinstance(confidence, bool) or not isinstance(confidence, (int, float)):
                raise _policy_error(FEEDBACK_EVENT_INVALID_CODE, "confidence must be a number or null")
            confidence = float(confidence)
        reason = feedback_event.get("reason")
        if reason is not None and not isinstance(reason, str):
            raise _policy_error(FEEDBACK_EVENT_INVALID_CODE, "reason must be a string")
        listed_evidence = self._ledger_evidence(feedback_event, event_id)
        event_for_plan = dict(feedback_event)
        event_for_plan["feedback_event_id"] = event_id

        last_error: Exception | None = None
        result: dict[str, Any] | None = None
        plan: dict[str, Any] | None = None
        for attempt in range(3):
            views, exposure_counts = self._read_state()
            plan = plan_feedback(
                event_for_plan,
                views,
                params,
                feedback_event_id=event_id,
                exposure_state=exposure_counts,
                paths=feedback_event.get("attribution_paths") or feedback_event.get("paths"),
            )
            ledger = {
                "event_id": event_id,
                "idempotency_key": stored_idempotency_key,
                "scene_id": scene_id,
                "session_id": session_id,
                "query_id": feedback_event.get("query_id"),
                "rcpt": feedback_event.get("rcpt"),
                "effect": plan["effect"],
                "tier": plan["tier"],
                "direction": plan["direction"],
                "used_ids": plan["sets"]["U"],
                "unused_ids": plan["sets"]["N"],
                "rejected_ids": plan["sets"]["R"],
                "exposed_snapshot": plan["exposed_ids"],
                "channel_deltas": plan["channel_deltas"],
                "attribution": plan["attribution"],
                "params_hash": params_hash,
                "params_snapshot": snapshot,
                "evidence": listed_evidence,
                "reason": reason,
                "confidence": confidence,
                "actor_id": actor.id,
                "operation_id": operation_id,
                "batch_id": None,
                "rollback_of_event_id": None,
            }
            deltas = []
            for action in plan["channel_deltas"]:
                if not action.get("applied"):
                    continue
                deltas.append(
                    FeedbackDeltaSpec(
                        edge_id=action["edge_id"],
                        channel=action["channel"],
                        direction=action["direction"],
                        magnitude=float(action["magnitude"]),
                        before=float(action["before"]),
                        after=float(action["after"]),
                        evidence=feedback_evidence_items(action["channel"], feedback_event, event_id),
                    )
                )
            exposure_updates = [
                FeedbackExposureUpdate(edge_id=item["edge_id"], action=item["action"])
                for item in plan["exposure_updates"]
            ]
            op = FeedbackApplyOp(
                ledger=ledger,
                deltas=deltas,
                exposure_updates=exposure_updates,
                tolerance=tolerance,
            )
            ctx = self._engine.issue_context(operation_id=operation_id, actor=actor)
            try:
                result = self._engine.submit(op, ctx).first
                last_error = None
                break
            except StorageError as exc:
                if exc.code == _PLAN_MISMATCH_CODE and attempt < 2:
                    last_error = exc
                    operation_id = self._engine.id_factory.new("op")
                    continue
                raise
        if result is None:
            raise last_error or RuntimeError("feedback apply did not produce a result")
        return self._receipt(result, plan or {}, feedback_event, actor, scene_id)

    # ------------------------------------------------------------------ receipts
    def _receipt(
        self,
        result: Mapping[str, Any],
        plan: Mapping[str, Any],
        event: Mapping[str, Any],
        actor: Actor,
        scene_id: str,
    ) -> dict[str, Any]:
        record = result["event"]
        if result.get("duplicate"):
            applied = [dict(item) for item in record["channel_deltas"] if item.get("applied")]
            attribution = dict(record.get("attribution") or {})
            used = list(record.get("used_ids") or [])
            unused = list(record.get("unused_ids") or [])
            rejected = list(record.get("rejected_ids") or [])
            applied_edges = [
                {
                    "edge_id": item["edge_id"],
                    "channel": item["channel"],
                    "direction": item["direction"],
                    "magnitude": item["magnitude"],
                    "before": item["before"],
                    "after": item["after"],
                }
                for item in applied
            ]
            receipt = {
                "ok": True,
                "feedback_event_id": record["event_id"],
                "ledger_event_id": record["event_id"],
                "event_seq": record["seq"],
                "tier": record["tier"],
                "effect": record["effect"],
                "direction": record["direction"],
                "explicit_tier": (record.get("attribution") or {}).get("explicit_tier"),
                "label": attribution.get("label"),
                "recorded": {
                    "used": len(used),
                    "partial": 0,
                    "unused": len(unused),
                    "rejected": len(rejected),
                },
                "skipped": list(attribution.get("skipped") or []),
                "nodes_touched": len(set(used) | set(rejected) | set(unused)),
                "edges_strengthened": len({item["edge_id"] for item in applied if item["direction"] == "+"}),
                "edges_weakened": len({item["edge_id"] for item in applied if item["direction"] == "-"}),
                "strengthened": len({item["edge_id"] for item in applied if item["direction"] == "+"}),
                "weakened": len({item["edge_id"] for item in applied if item["direction"] == "-"}),
                "written": False,
                "reason": record.get("reason"),
                "applied_edges": applied_edges,
                "actions": applied_edges,
                "created_edges": [],
                "sets": {"U": used, "R": rejected, "N": unused},
                "correction_required": bool(attribution.get("correction_required", False)),
                "supersede_candidate_node_ids": list(attribution.get("supersede_candidate_node_ids") or []),
                "attribution": attribution,
                "duplicate": 1,
                "idempotent_replay": True,
                "observe_only": False,
                "error_code": None,
                "warnings": ["idempotent_replay"],
                "scene_id": record["scene_id"],
                "params_hash": record["params_hash"],
                "duplicate_of_event_id": record["event_id"],
                "replayed_from_seq": record["seq"],
                "actor_id": record["actor_id"],
                "session_id": record.get("session_id"),
                "query_id": record.get("query_id"),
            }
            return receipt
        applied_actions = list(result.get("applied") or [])
        attribution = dict(record.get("attribution") or {})
        attribution.setdefault("explicit_tier", bool(plan.get("explicit_tier")))
        # Receipt-only observability: start from the ledger's channel_deltas (so every
        # existing field and service extension such as forgetting's annotations is kept
        # verbatim) and attach the inline weight projection for the deltas the planner
        # produced. The stored ledger row is never modified.
        observable_deltas = list(plan.get("receipt_channel_deltas") or [])
        receipt_channel_deltas: list[dict[str, Any]] = []
        for index, raw_delta in enumerate(record.get("channel_deltas") or []):
            item = dict(raw_delta)
            projected = observable_deltas[index] if index < len(observable_deltas) else None
            if isinstance(projected, Mapping) and all(
                projected.get(key) == item.get(key)
                for key in ("edge_id", "channel", "direction", "before", "after")
            ):
                for key in (
                    "weight_before",
                    "weight_after",
                    "weight_cap",
                    "weight_saturated",
                    "weight_delta",
                ):
                    if key in projected:
                        item[key] = projected[key]
            receipt_channel_deltas.append(item)
        receipt = {
            "ok": True,
            "feedback_event_id": record["event_id"],
            "ledger_event_id": record["event_id"],
            "event_seq": record["seq"],
            "tier": record["tier"],
            "effect": record["effect"],
            "direction": record["direction"],
            "explicit_tier": bool(plan.get("explicit_tier")),
            "label": plan.get("label"),
            "recorded": {
                "used": len(record["used_ids"]),
                "partial": 0,
                "unused": len(record["unused_ids"]),
                "rejected": len(record["rejected_ids"]),
            },
            "skipped": list(attribution.get("skipped") or []),
            "nodes_touched": int(plan.get("nodes_touched", 0)),
            "edges_strengthened": int(plan.get("edges_strengthened", 0)),
            "edges_weakened": int(plan.get("edges_weakened", 0)),
            "strengthened": int(plan.get("edges_strengthened", 0)),
            "weakened": int(plan.get("edges_weakened", 0)),
            "written": True,
            "reason": record.get("reason"),
            "applied_edges": applied_actions,
            "actions": applied_actions,
            "created_edges": [],
            "sets": plan.get("sets") or {"U": [], "R": [], "N": []},
            "correction_required": bool(plan.get("correction_required", False)),
            "supersede_candidate_node_ids": list(plan.get("supersede_candidate_node_ids") or []),
            "attribution": attribution,
            "exposure": {
                "incremented": [item for item in attribution.get("exposure", {}).get("incremented", [])],
                "reset": list(attribution.get("exposure", {}).get("reset", [])),
                "applied": list(result.get("exposure") or []),
            },
            "duplicate": 0,
            "idempotent_replay": False,
            "observe_only": False,
            "error_code": None,
            "warnings": [],
            "scene_id": record["scene_id"],
            "params_hash": record["params_hash"],
            "params_snapshot": record["params_snapshot"],
            "channel_deltas": receipt_channel_deltas,
            "not_effective_reasons": dict(plan.get("not_effective_reasons") or {}),
            "actor_id": actor.id,
            "session_id": record.get("session_id"),
            "query_id": record.get("query_id"),
        }
        return receipt

    # ------------------------------------------------------------------ observability
    def stats(self, *, scene_id: str | None = None) -> dict[str, Any]:
        rows = self._ledger.list(scene_id=scene_id)
        by_tier: dict[str, int] = {}
        by_effect: dict[str, int] = {}
        scenes: set[str] = set()
        sessions: set[str] = set()
        exposed_total = 0
        covered_total = 0
        tiers = ("T1", "T2", "T3", "T4", "T5", "T6", "T7")
        for row in rows:
            tier_key = row.get("tier") or "history_backfill"
            by_tier[tier_key] = by_tier.get(tier_key, 0) + 1
            effect_key = row.get("effect") or "history_backfill"
            by_effect[effect_key] = by_effect.get(effect_key, 0) + 1
            scenes.add(row["scene_id"])
            if row.get("session_id"):
                sessions.add(row["session_id"])
            exposed = set(row.get("exposed_snapshot") or [])
            mentioned = set(row.get("used_ids") or []) | set(row.get("unused_ids") or []) | set(row.get("rejected_ids") or [])
            exposed_total += len(exposed)
            covered_total += len(exposed & mentioned) if exposed else len(mentioned)
        return {
            "events": len(rows),
            "realtime_events": sum(1 for row in rows if row.get("batch_id") is None),
            "backfill_rows": sum(1 for row in rows if row.get("batch_id") is not None),
            "by_tier": {tier: by_tier.get(tier, 0) for tier in tiers if tier in by_tier}
            | ({"history_backfill": by_tier["history_backfill"]} if "history_backfill" in by_tier else {}),
            "by_effect": by_effect,
            "scenes": sorted(scenes),
            "sessions": len(sessions),
            "coverage": {
                "exposed_total": exposed_total,
                "covered_total": covered_total,
                "ratio": (covered_total / exposed_total) if exposed_total else 0.0,
            },
            "params_hash": self.params_hash(),
        }


def feedback_stats(engine: MemoryEngine, *, scene_id: str | None = None) -> dict[str, Any]:
    """Read-only ledger observability (used by memory_status wiring / tests)."""

    ledger = getattr(engine, "feedback", None) or FeedbackLedgerStore(engine)
    rows = ledger.list(scene_id=scene_id)
    by_tier: dict[str, int] = {}
    for row in rows:
        key = row.get("tier") or "history_backfill"
        by_tier[key] = by_tier.get(key, 0) + 1
    return {
        "events": len(rows),
        "realtime_events": sum(1 for row in rows if row.get("batch_id") is None),
        "backfill_rows": sum(1 for row in rows if row.get("batch_id") is not None),
        "by_tier": by_tier,
        "latest_seq": ledger.latest_seq(),
    }
