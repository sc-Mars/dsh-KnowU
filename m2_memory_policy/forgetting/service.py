"""ForgettingService — ledger-first forgetting, silent-zero retention and recovery.

``ForgettingService`` is a drop-in subclass of the T-1829 ``FeedbackPolicyService``:
the constructor and ``apply_feedback`` signature/receipt are unchanged, but every
feedback transaction additionally evaluates the silent-zero lifecycle after the
T1–T7 channel actions. Silence zeroing deltas are appended to the *same*
``FeedbackApplyOp`` (ledger row first, then every channel delta, then exposure
counters), so weakening and silent conversion commit or roll back together.

Silent state is derived (never a second source of truth): a ledger row records
``attribution.forgetting.silenced`` / ``.restored`` and the service folds those markers
in seq order. Silent edges keep their edge row and active lifecycle state; only the
U/A/P channels become zero through recorded negative ``related_delta`` events.
"""

from __future__ import annotations

import hashlib
import json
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

from ..feedback.policy import feedback_evidence_items, plan_feedback
from ..feedback.service import FeedbackPolicyService
from ..write.errors import PolicyError
from .policy import (
    CHANNELS,
    ForgettingParams,
    classify_signal,
    compose_forgetting_weight,
    exists_at_weight,
    resolve_forgetting_params,
    restore_candidates,
    retrieval_candidate_at_weight,
    silence_candidates,
    silence_deltas,
    silent_boundary_met,
)

_PLAN_MISMATCH_CODE = "E_FEEDBACK_PLAN_MISMATCH"
_FEEDBACK_EVENT_INVALID_CODE = "E_FEEDBACK_EVENT_INVALID"


def _canonical(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _policy_error(code: str, message: str, details: dict[str, Any] | None = None) -> Exception:
    return PolicyError(code, message, details=details or {})


def _string_list(value: Any, field: str) -> list[str]:
    if value is None:
        return []
    if not isinstance(value, (list, tuple)) or not all(isinstance(item, str) and item.strip() for item in value):
        raise _policy_error(
            _FEEDBACK_EVENT_INVALID_CODE,
            f"{field} must be an array of non-empty ids",
            {"field": field},
        )
    return list(value)


class ForgettingService(FeedbackPolicyService):
    """Ledger-first forgetting policy layered on the T-1829 feedback service."""

    def __init__(
        self,
        engine: MemoryEngine,
        parameter_source: Any,
        *,
        ledger: FeedbackLedgerStore | None = None,
        clock: Callable[[], float] | None = None,
    ) -> None:
        super().__init__(engine, parameter_source, ledger=ledger, clock=clock)

    # ------------------------------------------------------------------ params
    def forgetting_params(self) -> ForgettingParams:
        return resolve_forgetting_params(self._parameters)

    def params_snapshot(self, params: Any | None = None) -> dict[str, Any]:
        snapshot = dict(super().params_snapshot(params))
        fp = self.forgetting_params()
        snapshot.update(
            {
                "edge.silent_zero_threshold": fp.silent_zero_threshold,
                "edge.existence_threshold": fp.existence_threshold,
                "edge.edge_floor": fp.edge_floor,
            }
        )
        return snapshot

    # ------------------------------------------------------------------ derived state
    def _silent_edge_ids(self) -> set[str]:
        """Derive currently-silent edges by folding ledger forgetting markers in seq order."""

        silent: set[str] = set()
        for row in self._ledger.list():
            attribution = row.get("attribution") or {}
            forgetting = attribution.get("forgetting") or {}
            for item in forgetting.get("restored") or []:
                if isinstance(item, str):
                    silent.discard(item)
            for item in forgetting.get("silenced") or []:
                edge_id = item.get("edge_id") if isinstance(item, Mapping) else item
                if isinstance(edge_id, str):
                    silent.add(edge_id)
            # Any applied positive channel delta on an edge is an effective activation and
            # exits silent state even if it was produced by an older/plain feedback row.
            for delta in row.get("channel_deltas") or []:
                if not isinstance(delta, Mapping):
                    continue
                if delta.get("applied") and delta.get("direction") == "+":
                    edge_id = delta.get("edge_id")
                    if isinstance(edge_id, str):
                        silent.discard(edge_id)
        return silent

    def _view_states(self, views: Sequence[Mapping[str, Any]]) -> dict[str, dict[str, float]]:
        return {
            str(view["id"]): {
                "U": float(view.get("u", 0.0) or 0.0),
                "A": float(view.get("a", 0.0) or 0.0),
                "P": float(view.get("p", 0.0) or 0.0),
            }
            for view in views
        }

    def _active_related_views(self) -> list[dict[str, Any]]:
        views, _ = self._read_state(exposure=False)
        return views

    def _edge_scene(self, edge_id: str, cache: dict[str, str | None] | None = None) -> str | None:
        edge = self._engine.edges.get(edge_id)
        if edge is None:
            return None
        for node_id in (edge.src_id, edge.dst_id):
            if cache is not None and node_id in cache:
                scene_id = cache[node_id]
            else:
                node = self._engine.nodes.get(node_id)
                scene_id = getattr(node, "scene_id", None) if node is not None else None
                if cache is not None:
                    cache[node_id] = scene_id
            if isinstance(scene_id, str) and scene_id:
                return scene_id
        return None

    # ------------------------------------------------------------------ plan extension
    def _extend_plan_with_forgetting(
        self,
        plan: dict[str, Any],
        views: Sequence[Mapping[str, Any]],
        fp: ForgettingParams,
        silent_before: set[str],
    ) -> dict[str, Any]:
        """Append silent-zero deltas and forgetting audit markers after the T1–T7 plan."""

        tier = plan.get("tier")
        direction = plan.get("direction")
        sets = plan.get("sets") or {}
        rejected = sets.get("R") or []
        attribution_in = plan.get("attribution") or {}
        exposure_weaken_set = set(attribution_in.get("exposure_weaken_edges") or [])
        # Annotate T-1829's ledger deltas with a forgetting phase (extra JSON key only).
        annotated: list[dict[str, Any]] = []
        for raw in plan.get("channel_deltas") or []:
            item = dict(raw)
            if item.get("kind") is None:
                if item.get("direction") == "+":
                    item["kind"] = "adoption"
                elif tier == "T6" or item.get("edge_id") in exposure_weaken_set:
                    item["kind"] = "exposure_weaken"
                else:
                    item["kind"] = "tier_negative"
            annotated.append(item)
        # Simulate the actual channel arithmetic (M1 does not round snapshot values) so the
        # silent-zero delta equals the exact stored channel and lands on an exact 0.0.
        actual_states = self._view_states(views)
        caps = {"U": fp.cap_u, "A": fp.cap_a, "P": fp.cap_p}
        for item in annotated:
            if not item.get("applied"):
                continue
            state = actual_states.get(item.get("edge_id"))
            channel = item.get("channel")
            if state is None or channel not in CHANNELS:
                continue
            current = float(state[channel])
            magnitude = float(item.get("magnitude") or 0.0)
            if item.get("direction") == "+":
                candidate = current + magnitude
                cap = caps[channel]
                if candidate > cap:
                    candidate = cap if candidate - cap <= fp.replay_tolerance else cap
            else:
                candidate = current - magnitude
                if candidate < 0:
                    candidate = 0.0
            state[channel] = candidate
        positive_edges = {
            delta["edge_id"]
            for delta in annotated
            if delta.get("applied") and delta.get("direction") == "+"
        }
        negative_edges = sorted(
            {
                delta["edge_id"]
                for delta in annotated
                if delta.get("applied") and delta.get("direction") == "-"
            }
        )
        weakened_edges = sorted(
            {
                delta["edge_id"]
                for delta in annotated
                if delta.get("applied") and delta.get("kind") == "exposure_weaken"
            }
        )
        restored = restore_candidates(silent_before, positive_edges)
        silenced: list[dict[str, Any]] = []
        new_deltas: list[dict[str, Any]] = []
        if fp.evo_enabled:
            # Silent conversion is a lifecycle transition after a negative channel action
            # (T6 consecutive weakening, T1/rejected/T3- strong negative). Positive adoption
            # events never auto-silence; they lift the edge out of silence instead.
            for edge_id in negative_edges:
                state = actual_states.get(edge_id)
                if state is None:
                    continue
                total = state["U"] + state["A"] + state["P"]
                if total <= 0:
                    continue
                weight = compose_forgetting_weight(state["U"], state["A"], state["P"], fp)
                if not silent_boundary_met(weight, fp):
                    continue
                zeroed = silence_deltas(edge_id, state, fp)
                if not zeroed:
                    continue
                before = dict(state)
                for item in zeroed:
                    item["weight_before"] = weight
                    new_deltas.append(dict(item))
                for channel in CHANNELS:
                    state[channel] = 0.0
                silenced.append(
                    {
                        "edge_id": edge_id,
                        "weight_before": weight,
                        "threshold": float(fp.silent_zero_threshold),
                        "u": before["U"],
                        "a": before["A"],
                        "p": before["P"],
                    }
                )
        plan = dict(plan)
        plan["channel_deltas"] = annotated + new_deltas
        if new_deltas:
            applied = [item for item in plan["channel_deltas"] if item.get("applied")]
            plan["edges_weakened"] = len(
                {item["edge_id"] for item in applied if item.get("direction") == "-"}
            )
            plan["edges_strengthened"] = len(
                {item["edge_id"] for item in applied if item.get("direction") == "+"}
            )

        attribution = dict(plan.get("attribution") or {})
        forgetting = {
            "signal": classify_signal(tier, rejected=rejected, direction=direction),
            "evo_enabled": bool(fp.evo_enabled),
            "consecutive_n": int(fp.consecutive_n),
            "weaken_step": float(fp.weaken_step),
            "silent_zero_threshold": float(fp.silent_zero_threshold),
            "existence_threshold": float(fp.existence_threshold),
            "edge_floor": float(fp.edge_floor),
            "w_cap": float(fp.w_cap),
            "w_cap_ratio": float(fp.w_cap_ratio),
            "weakened_edges": weakened_edges,
            "negative_edges": negative_edges,
            "silenced": silenced,
            "restored": restored,
        }
        attribution["forgetting"] = forgetting
        plan = dict(plan)
        plan["attribution"] = attribution
        plan["forgetting"] = forgetting
        return plan

    # ------------------------------------------------------------------ feedback apply
    def apply_feedback(
        self,
        feedback_event: Mapping[str, Any],
        *,
        actor: Actor | None = None,
        operation_id: str | None = None,
    ) -> dict[str, Any]:
        """Apply one feedback event with ledger-first weakening + silent conversion in one transaction."""

        if not isinstance(feedback_event, Mapping):
            raise _policy_error(_FEEDBACK_EVENT_INVALID_CODE, "feedback event must be an object")
        actor = actor or Actor("agent", "agent:forgetting-policy")
        params = self._policy_params()
        fp = self.forgetting_params()
        identity = self._identity(feedback_event)
        stored_idempotency_key = identity["stored_idempotency_key"]
        event_id = identity["event_id"]
        scene_id = identity["scene_id"]
        session_id = identity["session_id"]
        operation_id = operation_id or self._engine.id_factory.new("op")
        snapshot = self.params_snapshot(params)
        params_hash = _sha256(_canonical(snapshot))
        tolerance = self._tolerance()
        confidence = feedback_event.get("confidence")
        if confidence is not None:
            if isinstance(confidence, bool) or not isinstance(confidence, (int, float)):
                raise _policy_error(_FEEDBACK_EVENT_INVALID_CODE, "confidence must be a number or null")
            confidence = float(confidence)
        reason = feedback_event.get("reason")
        if reason is not None and not isinstance(reason, str):
            raise _policy_error(_FEEDBACK_EVENT_INVALID_CODE, "reason must be a string")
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
            plan = self._extend_plan_with_forgetting(plan, views, fp, self._silent_edge_ids())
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
                evidence = feedback_evidence_items(action["channel"], feedback_event, event_id)
                if action.get("kind") == "silence_zero":
                    evidence = [
                        *evidence,
                        {
                            "kind": "observation",
                            "note": (
                                "forgetting_silence_zero; "
                                f"weight_before={action.get('weight_before')}; "
                                f"silent_zero_threshold={fp.silent_zero_threshold}"
                            ),
                        },
                    ]
                deltas.append(
                    FeedbackDeltaSpec(
                        edge_id=action["edge_id"],
                        channel=action["channel"],
                        direction=action["direction"],
                        magnitude=float(action["magnitude"]),
                        before=float(action["before"]),
                        after=float(action["after"]),
                        evidence=evidence,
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
        receipt = self._receipt(result, plan or {}, feedback_event, actor, scene_id)
        record = result["event"]
        attribution = record.get("attribution") or {}
        receipt["forgetting"] = attribution.get("forgetting") or (plan or {}).get("forgetting")
        return receipt

    # ------------------------------------------------------------------ exposure helpers
    def process_exposure(
        self,
        exposed_ids: Sequence[str],
        *,
        used: Sequence[str] = (),
        rejected: Sequence[str] = (),
        unused: Sequence[str] = (),
        query_id: str | None = None,
        rcpt: str | None = None,
        session_id: str | None = None,
        scene_id: str | None = None,
        feedback_event_id: str | None = None,
        idempotency_key: str | None = None,
        evidence: Any = None,
        reason: str | None = None,
        actor: Actor | None = None,
        operation_id: str | None = None,
    ) -> dict[str, Any]:
        """T6 exposure-unadopted round: increment counters and weakly weaken from the n-th round."""

        exposed = _string_list(list(exposed_ids) if exposed_ids is not None else None, "exposed_ids")
        if not exposed:
            raise _policy_error(_FEEDBACK_EVENT_INVALID_CODE, "exposed_ids must contain at least one node id")
        event: dict[str, Any] = {
            "tier": "T6",
            "used": list(used or ()),
            "unused": list(unused or ()),
            "rejected": list(rejected or ()),
            "exposed_ids": exposed,
        }
        for key, value in (
            ("query_id", query_id),
            ("rcpt", rcpt),
            ("session_id", session_id),
            ("scene_id", scene_id),
            ("feedback_event_id", feedback_event_id),
            ("idempotency_key", idempotency_key),
            ("evidence", evidence),
            ("reason", reason),
        ):
            if value is not None:
                event[key] = value
        return self.apply_feedback(event, actor=actor, operation_id=operation_id)

    def process_unused(
        self,
        node_ids: Sequence[str],
        *,
        query_id: str | None = None,
        rcpt: str | None = None,
        session_id: str | None = None,
        scene_id: str | None = None,
        feedback_event_id: str | None = None,
        idempotency_key: str | None = None,
        evidence: Any = None,
        reason: str | None = None,
        actor: Actor | None = None,
        operation_id: str | None = None,
    ) -> dict[str, Any]:
        """T6 unused-node round: the incident related edges count as exposed-but-unadopted."""

        nodes = _string_list(list(node_ids) if node_ids is not None else None, "unused")
        if not nodes:
            raise _policy_error(_FEEDBACK_EVENT_INVALID_CODE, "unused must contain at least one node id")
        event: dict[str, Any] = {"tier": "T6", "unused": nodes}
        for key, value in (
            ("query_id", query_id),
            ("rcpt", rcpt),
            ("session_id", session_id),
            ("scene_id", scene_id),
            ("feedback_event_id", feedback_event_id),
            ("idempotency_key", idempotency_key),
            ("evidence", evidence),
            ("reason", reason),
        ):
            if value is not None:
                event[key] = value
        return self.apply_feedback(event, actor=actor, operation_id=operation_id)

    def restore_on_adoption(
        self,
        node_ids: Sequence[str],
        *,
        tier: str = "T2",
        evidence: Any = None,
        query_id: str | None = None,
        rcpt: str | None = None,
        session_id: str | None = None,
        scene_id: str | None = None,
        feedback_event_id: str | None = None,
        idempotency_key: str | None = None,
        reason: str | None = None,
        actor: Actor | None = None,
        operation_id: str | None = None,
    ) -> dict[str, Any]:
        """Adoption / activation (T2 or T4): clear counters, raise channels, exit silence."""

        if tier not in ("T2", "T4"):
            raise _policy_error(
                _FEEDBACK_EVENT_INVALID_CODE,
                "restore_on_adoption only accepts tier T2 or T4",
                {"tier": tier},
            )
        nodes = _string_list(list(node_ids) if node_ids is not None else None, "used")
        if not nodes:
            raise _policy_error(_FEEDBACK_EVENT_INVALID_CODE, "used must contain at least one node id")
        event: dict[str, Any] = {"tier": tier, "used": nodes}
        for key, value in (
            ("evidence", evidence),
            ("query_id", query_id),
            ("rcpt", rcpt),
            ("session_id", session_id),
            ("scene_id", scene_id),
            ("feedback_event_id", feedback_event_id),
            ("idempotency_key", idempotency_key),
            ("reason", reason),
        ):
            if value is not None:
                event[key] = value
        return self.apply_feedback(event, actor=actor, operation_id=operation_id)

    # ------------------------------------------------------------------ explicit silence
    def apply_silence(
        self,
        edge_ids: Sequence[str] | None = None,
        *,
        actor: Actor | None = None,
        reason: str | None = None,
        operation_id: str | None = None,
        event_id: str | None = None,
        idempotency_key: str | None = None,
        dry_run: bool = False,
    ) -> dict[str, Any]:
        """Explicitly convert qualifying low-weight related edges to silent zero (ledger-first)."""

        fp = self.forgetting_params()
        explicit = None if edge_ids is None else _string_list(list(edge_ids), "edge_ids")
        if explicit is not None and not explicit:
            raise _policy_error(_FEEDBACK_EVENT_INVALID_CODE, "edge_ids must not be empty when provided")
        views = self._active_related_views()
        states = self._view_states(views)
        restrict = None if explicit is None else set(explicit)
        candidates = silence_candidates(states, fp, edge_ids=restrict)
        skipped: list[dict[str, Any]] = []
        if restrict is not None:
            candidate_ids = {item["edge_id"] for item in candidates}
            for edge_id in explicit:
                if edge_id not in states:
                    skipped.append({"edge_id": edge_id, "reason": "not_active_related_edge"})
                elif edge_id not in candidate_ids:
                    weight = compose_forgetting_weight(
                        states[edge_id]["U"], states[edge_id]["A"], states[edge_id]["P"], fp
                    )
                    skipped.append(
                        {
                            "edge_id": edge_id,
                            "reason": "above_silent_zero_threshold_or_already_zero",
                            "weight": weight,
                        }
                    )
        base: dict[str, Any] = {
            "ok": True,
            "service": "forgetting",
            "threshold": float(fp.silent_zero_threshold),
            "existence_threshold": float(fp.existence_threshold),
            "edge_floor": float(fp.edge_floor),
            "skipped": skipped,
        }
        # Persistent idempotency is checked before candidate short-circuits so retries of an
        # already-applied explicit sweep replay the stored ledger row (zero new writes).
        explicit_event = isinstance(event_id, str) and bool(event_id.strip())
        effective_event_id = event_id if explicit_event else None
        effective_key = idempotency_key or (
            f"forgetting:silence:{event_id}" if explicit_event else None
        )
        if effective_event_id is not None or effective_key is not None:
            existing = self._ledger.find_duplicate(
                event_id=effective_event_id, idempotency_key=effective_key
            )
            if existing is not None:
                record_forgetting = (existing.get("attribution") or {}).get("forgetting") or {}
                applied_existing = [
                    item
                    for item in existing.get("channel_deltas") or []
                    if item.get("applied")
                ]
                return {
                    **base,
                    "written": False,
                    "applied": False,
                    "duplicate": True,
                    "idempotent_replay": True,
                    "ledger_event_id": existing["event_id"],
                    "event_seq": existing["seq"],
                    "tier": existing["tier"],
                    "effect": existing["effect"],
                    "silenced": record_forgetting.get("silenced") or [],
                    "applied_edges": applied_existing,
                    "edges_weakened": len({item["edge_id"] for item in applied_existing}),
                    "warnings": ["idempotent_replay"],
                    "params_hash": existing["params_hash"],
                    "params_snapshot": existing["params_snapshot"],
                    "scene_id": existing["scene_id"],
                }
        if not fp.evo_enabled:
            return {**base, "written": False, "applied": False, "duplicate": False, "silenced": [], "warnings": ["evo_disabled"]}
        if not candidates:
            empty = {
                **base,
                "written": False,
                "applied": False,
                "duplicate": False,
                "silenced": [],
                "warnings": ["no_silence_candidates"],
            }
            if dry_run:
                empty["dry_run"] = True
                empty["planned"] = []
            return empty
        if dry_run:
            return {
                **base,
                "dry_run": True,
                "written": False,
                "applied": False,
                "silenced": [],
                "planned": candidates,
                "warnings": [],
            }
        actor = actor or Actor("agent", "agent:forgetting-policy")
        event_id = event_id or self._engine.id_factory.new("fgsil")
        if not isinstance(event_id, str) or not event_id.strip():
            raise _policy_error(_FEEDBACK_EVENT_INVALID_CODE, "event_id must be a non-empty string")
        idempotency_key = idempotency_key or f"forgetting:silence:{event_id}"
        snapshot = self.params_snapshot()
        params_hash = _sha256(_canonical(snapshot))
        tolerance = self._tolerance()
        operation_id = operation_id or self._engine.id_factory.new("op")
        deltas: list[dict[str, Any]] = []
        silenced: list[dict[str, Any]] = []
        for candidate in candidates:
            edge_id = candidate["edge_id"]
            state = states[edge_id]
            for channel in CHANNELS:
                value = float(state[channel])
                if value <= 0:
                    continue
                deltas.append(
                    {
                        "edge_id": edge_id,
                        "channel": channel,
                        "direction": "-",
                        "magnitude": value,
                        "before": value,
                        "after": 0.0,
                        "applied": True,
                        "kind": "silence_zero",
                        "weight_before": float(candidate["weight"]),
                    }
                )
            silenced.append(
                {
                    "edge_id": edge_id,
                    "weight_before": float(candidate["weight"]),
                    "threshold": float(fp.silent_zero_threshold),
                    "u": float(state["U"]),
                    "a": float(state["A"]),
                    "p": float(state["P"]),
                }
            )
        scene_id = self._edge_scene(candidates[0]["edge_id"]) or "forgetting"
        note = reason.strip() if isinstance(reason, str) and reason.strip() else "explicit forgetting silence sweep"
        forgetting = {
            "signal": "silence_sweep",
            "evo_enabled": True,
            "consecutive_n": int(fp.consecutive_n),
            "weaken_step": float(fp.weaken_step),
            "silent_zero_threshold": float(fp.silent_zero_threshold),
            "existence_threshold": float(fp.existence_threshold),
            "edge_floor": float(fp.edge_floor),
            "w_cap": float(fp.w_cap),
            "w_cap_ratio": float(fp.w_cap_ratio),
            "weakened_edges": [],
            "negative_edges": [item["edge_id"] for item in sorted(silenced, key=lambda x: x["edge_id"])],
            "silenced": silenced,
            "restored": [],
            "explicit": True,
        }
        ledger = {
            "event_id": event_id,
            "idempotency_key": idempotency_key,
            "scene_id": scene_id,
            "session_id": None,
            "query_id": None,
            "rcpt": None,
            "effect": "irrelevant",
            "tier": "T6",
            "direction": None,
            "used_ids": [],
            "unused_ids": [],
            "rejected_ids": [],
            "exposed_snapshot": None,
            "channel_deltas": deltas,
            "attribution": {
                "targets": [],
                "skipped": skipped,
                "max_edges_applied": len(silenced),
                "exposure": {"incremented": [], "reset": []},
                "tier": "T6",
                "effect": "irrelevant",
                "direction": None,
                "forgetting": forgetting,
            },
            "params_hash": params_hash,
            "params_snapshot": snapshot,
            "evidence": [
                {"kind": "event", "event_id": event_id},
                {"kind": "observation", "note": f"forgetting_silence_sweep; {note}"},
            ],
            "reason": note,
            "confidence": None,
            "actor_id": actor.id,
            "operation_id": operation_id,
            "batch_id": None,
            "rollback_of_event_id": None,
        }
        specs = [
            FeedbackDeltaSpec(
                edge_id=item["edge_id"],
                channel=item["channel"],
                direction=item["direction"],
                magnitude=float(item["magnitude"]),
                before=float(item["before"]),
                after=float(item["after"]),
                evidence=[
                    {"kind": "event", "event_id": event_id},
                    {
                        "kind": "observation",
                        "note": (
                            "forgetting_silence_zero; "
                            f"weight_before={item.get('weight_before')}; "
                            f"silent_zero_threshold={fp.silent_zero_threshold}"
                        ),
                    },
                ],
            )
            for item in deltas
        ]
        op = FeedbackApplyOp(ledger=ledger, deltas=specs, exposure_updates=(), tolerance=tolerance)
        ctx = self._engine.issue_context(operation_id=operation_id, actor=actor)
        result = self._engine.submit(op, ctx).first
        record = result["event"]
        duplicate = bool(result.get("duplicate"))
        applied = list(result.get("applied") or [])
        record_forgetting = (record.get("attribution") or {}).get("forgetting") or {}
        receipt = {
            **base,
            "written": not duplicate,
            "applied": bool(applied) and not duplicate,
            "duplicate": duplicate,
            "idempotent_replay": duplicate,
            "ledger_event_id": record["event_id"],
            "event_seq": record["seq"],
            "tier": record["tier"],
            "effect": record["effect"],
            "silenced": record_forgetting.get("silenced") or [],
            "applied_edges": applied if not duplicate else [
                item
                for item in record.get("channel_deltas") or []
                if item.get("applied")
            ],
            "edges_weakened": len({item["edge_id"] for item in applied}),
            "warnings": ["idempotent_replay"] if duplicate else [],
            "params_hash": record["params_hash"],
            "params_snapshot": record["params_snapshot"],
            "scene_id": record["scene_id"],
        }
        return receipt

    # ------------------------------------------------------------------ observability
    def _low_weight_entry(
        self,
        edge_id: str,
        state: Mapping[str, float],
        fp: ForgettingParams,
        silent_ids: set[str],
    ) -> dict[str, Any]:
        u, a, p = float(state["U"]), float(state["A"]), float(state["P"])
        total = u + a + p
        weight = compose_forgetting_weight(u, a, p, fp)
        silent = edge_id in silent_ids and total <= 0
        exists = exists_at_weight(weight, fp)
        candidate = retrieval_candidate_at_weight(weight, fp)
        if silent:
            forgetting_state = "silent"
        elif weight <= fp.silent_zero_threshold or not exists:
            forgetting_state = "weak"
        else:
            forgetting_state = "active"
        return {
            "edge_id": edge_id,
            "u": u,
            "a": a,
            "p": p,
            "weight": weight,
            "state": forgetting_state,
            "silent": silent,
            "effective_state": self._engine.edges.effective_state(edge_id),
            "exists": exists,
            "retrieval_candidate": candidate,
            "default_recallable": bool(candidate and not silent),
            "silent_zero_threshold": float(fp.silent_zero_threshold),
            "existence_threshold": float(fp.existence_threshold),
            "edge_floor": float(fp.edge_floor),
            "w_cap": float(fp.w_cap),
            "w_cap_ratio": float(fp.w_cap_ratio),
        }

    def query_low_weight_edges(
        self,
        *,
        scene_id: str | None = None,
        include_silent: bool = True,
        edge_ids: Sequence[str] | None = None,
        limit: int | None = None,
    ) -> list[dict[str, Any]]:
        """Low-weight / silent / weak related edges (default retrieval never returns these)."""

        fp = self.forgetting_params()
        silent_ids = self._silent_edge_ids()
        views = self._active_related_views()
        edge_map = {view["id"]: view for view in views}
        restrict = None if edge_ids is None else {str(item) for item in edge_ids}
        node_scene_cache: dict[str, str | None] = {}
        entries: list[dict[str, Any]] = []
        for edge_id in sorted(edge_map):
            if restrict is not None and edge_id not in restrict:
                continue
            if scene_id is not None and self._edge_scene(edge_id, node_scene_cache) != scene_id:
                continue
            state = {
                "U": float(edge_map[edge_id].get("u", 0.0) or 0.0),
                "A": float(edge_map[edge_id].get("a", 0.0) or 0.0),
                "P": float(edge_map[edge_id].get("p", 0.0) or 0.0),
            }
            entry = self._low_weight_entry(edge_id, state, fp, silent_ids)
            if entry["state"] == "silent" and not include_silent:
                continue
            if entry["silent"] or entry["weight"] <= fp.silent_zero_threshold or not entry["exists"]:
                entries.append(entry)
        entries.sort(key=lambda item: (float(item["weight"]), item["edge_id"]))
        if limit is not None:
            entries = entries[: max(0, int(limit))]
        return entries

    def low_weight_report(self, **kwargs: Any) -> dict[str, Any]:
        fp = self.forgetting_params()
        entries = self.query_low_weight_edges(**kwargs)
        return {
            "ok": True,
            "service": "forgetting",
            "low_weight_edges": entries,
            "count": len(entries),
            "thresholds": {
                "silent_zero_threshold": float(fp.silent_zero_threshold),
                "existence_threshold": float(fp.existence_threshold),
                "edge_floor": float(fp.edge_floor),
            },
            "params_hash": self.params_hash(),
        }

    def get_status(self, *, scene_id: str | None = None) -> dict[str, Any]:
        """Forgetting observability: parameters, counts, exposure state and low-weight edges."""

        fp = self.forgetting_params()
        snapshot = self.params_snapshot()
        views = self._active_related_views()
        silent_ids = self._silent_edge_ids()
        node_scene_cache: dict[str, str | None] = {}
        scoped_views = [
            view
            for view in views
            if scene_id is None or self._edge_scene(view["id"], node_scene_cache) == scene_id
        ]
        states = self._view_states(scoped_views)
        silent_count = 0
        weak_count = 0
        for edge_id, state in states.items():
            total = state["U"] + state["A"] + state["P"]
            weight = compose_forgetting_weight(state["U"], state["A"], state["P"], fp)
            if edge_id in silent_ids and total <= 0:
                silent_count += 1
            elif weight <= fp.silent_zero_threshold or not exists_at_weight(weight, fp):
                weak_count += 1
        ledger_rows = self._ledger.list(scene_id=scene_id)
        by_tier: dict[str, int] = {}
        silence_zero_events = 0
        restore_events = 0
        weaken_events = 0
        for row in ledger_rows:
            key = row.get("tier") or "history_backfill"
            by_tier[key] = by_tier.get(key, 0) + 1
            forgetting = (row.get("attribution") or {}).get("forgetting") or {}
            if forgetting.get("silenced"):
                silence_zero_events += 1
            if forgetting.get("restored"):
                restore_events += 1
            if forgetting.get("weakened_edges"):
                weaken_events += 1
        exposure_rows = self._ledger.exposure_state()
        exposure_rows = [
            dict(row) for row in exposure_rows if scene_id is None or row.get("edge_id") in states
        ] if scene_id is not None else [dict(row) for row in exposure_rows]
        low = self.query_low_weight_edges(scene_id=scene_id)
        return {
            "ok": True,
            "service": "forgetting",
            "scene_id": scene_id,
            "params": {
                "evo_enabled": bool(fp.evo_enabled),
                "edge.evo_consecutive_n": int(fp.consecutive_n),
                "edge.evo_weaken_step": float(fp.weaken_step),
                "edge.silent_zero_threshold": float(fp.silent_zero_threshold),
                "edge.existence_threshold": float(fp.existence_threshold),
                "edge.edge_floor": float(fp.edge_floor),
                "edge.w_cap": float(fp.w_cap),
                "edge.w_cap_ratio": float(fp.w_cap_ratio),
                "edge.channel_cap.u": float(fp.cap_u),
                "edge.channel_cap.a": float(fp.cap_a),
                "edge.channel_cap.p": float(fp.cap_p),
                "edge.snapshot.replay_tolerance": float(fp.replay_tolerance),
            },
            "thresholds": {
                "existence_threshold": float(fp.existence_threshold),
                "silent_zero_threshold": float(fp.silent_zero_threshold),
                "edge_floor": float(fp.edge_floor),
            },
            "params_hash": _sha256(_canonical(snapshot)),
            "params_snapshot": snapshot,
            "counts": {
                "related_edges_active": len(scoped_views),
                "silent_edges": silent_count,
                "weak_edges": weak_count,
                "low_weight_edges": len(low),
                "exposure_tracked_edges": sum(1 for row in exposure_rows if row["consecutive_unadopted"] > 0),
                "ledger_events": len(ledger_rows),
                "silence_zero_events": silence_zero_events,
                "restore_events": restore_events,
                "weaken_events": weaken_events,
                "silence_restores": sum(1 for row in ledger_rows if ((row.get("attribution") or {}).get("forgetting") or {}).get("restored")),
                "by_tier": by_tier,
            },
            "exposure_state": exposure_rows,
            "low_weight_edges": low,
        }

    def edge_history(self, edge_id: str, *, include_edge_events: bool = True) -> dict[str, Any]:
        """Audit trajectory for one edge: every applied ledger delta + silent/restore transitions."""

        edge = self._engine.edges.get(edge_id)
        if edge is None:
            raise _policy_error("E_EDGE_NOT_FOUND", "边不存在", {"edge_id": edge_id})
        fp = self.forgetting_params()
        if edge.type != "related":
            return {
                "ok": True,
                "edge_id": edge_id,
                "type": edge.type,
                "effective_state": edge.effective_state,
                "trajectory": [],
                "silent_transitions": [],
                "silent": False,
                "warnings": ["not_related"],
            }
        rows = self._ledger.list()
        trajectory: list[dict[str, Any]] = []
        transitions: list[dict[str, Any]] = []
        for row in rows:
            forgetting = (row.get("attribution") or {}).get("forgetting") or {}
            for item in forgetting.get("silenced") or []:
                entry = item if isinstance(item, Mapping) else {"edge_id": item}
                if entry.get("edge_id") != edge_id:
                    continue
                transitions.append(
                    {
                        "seq": row["seq"],
                        "ledger_event_id": row["event_id"],
                        "created_at": row["created_at"],
                        "tier": row.get("tier"),
                        "effect": row.get("effect"),
                        "action": "silenced",
                        "weight_before": entry.get("weight_before"),
                        "threshold": entry.get("threshold"),
                    }
                )
            for item in forgetting.get("restored") or []:
                if item != edge_id:
                    continue
                transitions.append(
                    {
                        "seq": row["seq"],
                        "ledger_event_id": row["event_id"],
                        "created_at": row["created_at"],
                        "tier": row.get("tier"),
                        "effect": row.get("effect"),
                        "action": "restored",
                    }
                )
            for delta in row.get("channel_deltas") or []:
                if not isinstance(delta, Mapping) or delta.get("edge_id") != edge_id:
                    continue
                if not delta.get("applied"):
                    continue
                kind = delta.get("kind")
                if kind == "silence_zero":
                    phase = "silence_zero"
                elif kind == "exposure_weaken" or (row.get("tier") == "T6" and delta.get("direction") == "-"):
                    phase = "weaken"
                elif delta.get("direction") == "+":
                    phase = "adoption"
                else:
                    phase = "tier_negative"
                trajectory.append(
                    {
                        "seq": row["seq"],
                        "ledger_event_id": row["event_id"],
                        "created_at": row["created_at"],
                        "tier": row.get("tier"),
                        "effect": row.get("effect"),
                        "phase": phase,
                        "channel": delta.get("channel"),
                        "direction": delta.get("direction"),
                        "magnitude": delta.get("magnitude"),
                        "before": delta.get("before"),
                        "after": delta.get("after"),
                        "reason": row.get("reason"),
                    }
                )
        snapshot = self._engine.edges.get_snapshot(edge_id, self._engine.edge_params)
        state = {
            "U": 0.0 if snapshot is None else float(snapshot.u),
            "A": 0.0 if snapshot is None else float(snapshot.a),
            "P": 0.0 if snapshot is None else float(snapshot.p),
        }
        current = self._low_weight_entry(edge_id, state, fp, self._silent_edge_ids())
        edge_events: list[dict[str, Any]] = []
        if include_edge_events:
            for event in self._engine.ledger.read_events(edge_id):
                edge_events.append(
                    {
                        "seq": event.seq,
                        "event_id": event.event_id,
                        "kind": event.kind,
                        "actor_kind": event.actor_kind,
                        "direction": event.direction,
                        "magnitude": event.magnitude,
                        "time": event.time,
                        "operation_id": event.operation_id,
                        "evidence": [dict(item) for item in event.evidence],
                    }
                )
        return {
            "ok": True,
            "edge_id": edge_id,
            "type": edge.type,
            "effective_state": edge.effective_state,
            "current": current,
            "silent": bool(current["silent"]),
            "trajectory": trajectory,
            "silent_transitions": transitions,
            "edge_events": edge_events,
            "thresholds": {
                "silent_zero_threshold": float(fp.silent_zero_threshold),
                "existence_threshold": float(fp.existence_threshold),
                "edge_floor": float(fp.edge_floor),
            },
            "params_hash": self.params_hash(),
        }

    def restore_trajectory(self, edge_id: str) -> dict[str, Any]:
        """Recovery-focused view over :meth:`edge_history` (silence → adoption trajectory)."""

        history = self.edge_history(edge_id)
        if history.get("warnings"):
            return history
        steps = [
            item
            for item in history["trajectory"]
            if item.get("phase") in ("adoption", "weaken", "silence_zero", "tier_negative")
        ]
        return {
            "ok": True,
            "edge_id": edge_id,
            "silent": bool(history["silent"]),
            "restored": any(item.get("action") == "restored" for item in history["silent_transitions"]),
            "transitions": history["silent_transitions"],
            "steps": steps,
            "current": history["current"],
            "thresholds": history["thresholds"],
        }

    query_edge_history = edge_history
