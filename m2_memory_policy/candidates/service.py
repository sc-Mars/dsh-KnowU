"""Candidate admission service: pending -> submitted -> confirmed/rejected (5712).

Design boundaries (frozen by the v5.1 spec):

* Candidates live only in ``candidate_nodes``.  Nothing is written to ``nodes``
  during capture / label / reject, so pending candidates can never appear in
  retrieval, memory lists or memory statistics (except ``candidate_count``).
* Confirmation always runs the full M2 write gate (write/quality/source/
  duplicate stages via ``WritePolicyService.evaluate_request``) and then writes
  the node through ``WritePolicyService.save``, followed by a separate
  ``CandidateTransitionOp(confirmed, node_id)`` transaction.  The two steps are
  serialized by an in-process lock; cross-process atomicity is NOT claimed (a
  failure between the two steps can leave a written node with the candidate
  still submitted).  A gate block never writes a node and never changes the
  candidate status.
* Every state change appends a ``candidate_events`` row (actor/time/session/
  operation detail) inside the same transaction.  Candidate rows are never
  deleted and rejected/expired candidates remain auditable.
"""

from __future__ import annotations

import threading
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Mapping, Sequence

from m1_memory_core.storage import (
    UNSET,
    Actor,
    CandidateCaptureOp,
    CandidateTransitionOp,
)

from ..write.errors import PolicyError

E_CANDIDATE_INVALID = "E_CANDIDATE_INVALID"
E_CANDIDATE_INVALID_TRANSITION = "E_CANDIDATE_INVALID_TRANSITION"
E_CANDIDATE_LIMIT = "E_CANDIDATE_LIMIT"
E_CANDIDATE_NOT_FOUND = "E_CANDIDATE_NOT_FOUND"
E_CANDIDATE_CONFIRMATION_REQUIRED = "E_CANDIDATE_CONFIRMATION_REQUIRED"


def _read_raw(source: Any, key: str) -> Any:
    getter = getattr(source, "get", None)
    if not callable(getter):
        raise TypeError("parameter source must provide get(key)")
    return getter(key)


def _read_int(source: Any, key: str) -> int:
    getter = getattr(source, "get_int", None)
    value = getter(key) if callable(getter) else _read_raw(source, key)
    if isinstance(value, bool) or not isinstance(value, int):
        raise PolicyError(
            "E_PARAM_INVALID_VALUE",
            f"{key} must be an integer",
            details={"key": key},
        )
    return value


def _parse_ts(value: str) -> datetime:
    text = str(value)
    try:
        if text.endswith("Z"):
            text = text[:-1] + "+00:00"
        moment = datetime.fromisoformat(text)
    except ValueError:
        from m1_memory_core.storage import parse_rfc3339_utc

        moment = parse_rfc3339_utc(str(value))
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return moment.astimezone(timezone.utc)


@dataclass(frozen=True)
class CandidateSettings:
    """Effective hot-reloadable candidate parameters (no second default source)."""

    queue_max: int
    expire_warn_days: int
    batch_confirm_max: int
    batch_submit_max: int


def _error_result(candidate_id: Any, exc: Exception) -> dict[str, Any]:
    code = getattr(exc, "code", None) or "E_CANDIDATE_INVALID"
    details = getattr(exc, "details", None) or {}
    return {
        "candidate_id": candidate_id,
        "ok": False,
        "status": None,
        "error": {
            "code": str(code),
            "message": str(exc),
            "details": dict(details) if isinstance(details, Mapping) else {},
        },
    }


class CandidateService:
    """Persistent candidate queue with write-gated confirmation (M2 policy)."""

    _PENDING_LIMIT_MAX = 10

    def __init__(
        self,
        engine: Any,
        parameter_source: Any,
        *,
        write_service: Any | None = None,
        clock: Any | None = None,
    ) -> None:
        self._engine = engine
        self._parameters = parameter_source
        if write_service is None:
            from ..write.service import WritePolicyService

            write_service = WritePolicyService(engine, parameter_source)
        self._write = write_service
        self._clock = clock
        self._lock = threading.RLock()

    # ------------------------------------------------------------------ props
    @property
    def engine(self) -> Any:
        return self._engine

    @property
    def write_service(self) -> Any:
        return self._write

    # ------------------------------------------------------------------ params
    def load_settings(self) -> CandidateSettings:
        return CandidateSettings(
            queue_max=_read_int(self._parameters, "candidate.queue_max"),
            expire_warn_days=_read_int(self._parameters, "candidate.expire_warn_days"),
            batch_confirm_max=_read_int(self._parameters, "candidate.batch_confirm_max"),
            batch_submit_max=_read_int(self._parameters, "candidate.batch_submit_max"),
        )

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
    def _ctx(self, operation_id: str | None, actor: Actor) -> Any:
        return self._engine.issue_context(
            operation_id=operation_id or self._engine.id_factory.new("op"),
            actor=actor,
        )

    @staticmethod
    def _require_actor(actor: Any) -> Actor:
        if not isinstance(actor, Actor):
            raise PolicyError(E_CANDIDATE_INVALID, "actor must be an Actor", details={"field": "actor"})
        return actor

    # ------------------------------------------------------------------ reads
    def get(self, candidate_id: str) -> dict[str, Any] | None:
        return self._engine.candidates.get(candidate_id)

    def events(self, candidate_id: str) -> tuple[dict[str, Any], ...]:
        return self._engine.candidates.events(candidate_id)

    def candidate_count(self, scene_id: str | None = None) -> int:
        """Active (pending+submitted) candidates waiting for admission."""

        return self._engine.candidates.count_active(scene_id)

    def pending_count(self, scene_id: str | None = None) -> int:
        return self._engine.candidates.count(scene_id=scene_id, status="pending")

    def submitted_count(self, scene_id: str | None = None) -> int:
        return self._engine.candidates.count(scene_id=scene_id, status="submitted")

    def queue_count(self, scene_id: str | None = None) -> int:
        return self._engine.candidates.count_active(scene_id)

    # ------------------------------------------------------------------ capture
    def capture(
        self,
        *,
        title: str,
        body: str = "",
        scene_id: str,
        source_kind: str,
        source_refs: Sequence[Mapping[str, Any]],
        evidence: Sequence[Mapping[str, Any]],
        actor: Actor,
        type: str | None = None,
        session_id: str | None = None,
        batch_id: str | None = None,
        candidate_id: str | None = None,
        queue_max: int | None = None,
    ) -> dict[str, Any]:
        actor = self._require_actor(actor)
        settings = self.load_settings()
        chosen_max = settings.queue_max if queue_max is None else int(queue_max)
        cid = candidate_id or self._engine.id_factory.new("candidate")
        op_id = self._engine.id_factory.new("op")
        ctx = self._ctx(op_id, actor)
        result = self._engine.submit(
            CandidateCaptureOp(
                candidate_id=cid,
                scene_id=scene_id,
                title=title,
                body=body,
                source_kind=source_kind,
                source_refs=list(source_refs or ()),
                evidence=list(evidence or ()),
                actor_id=actor.id,
                type=type,
                session_id=session_id,
                batch_id=batch_id,
                queue_max=chosen_max,
            ),
            ctx,
        ).first
        result = dict(result)
        result["operation_id"] = op_id
        result["queue_max"] = chosen_max
        result["queue_count"] = self.queue_count(scene_id)
        return result

    def capture_from_write_request(
        self,
        request: Mapping[str, Any],
        *,
        actor: Actor,
        scene_id: str | None = None,
        session_id: str | None = None,
        candidate_id: str | None = None,
        batch_id: str | None = None,
    ) -> dict[str, Any]:
        """Bridge for ``save_memory(write_state=proposed)``: candidate, never a node."""

        payload = dict(request or {})
        target_scene = scene_id or payload.get("scene_id")
        if not isinstance(target_scene, str) or not target_scene.strip():
            raise PolicyError(
                E_CANDIDATE_INVALID,
                "capture requires scene_id",
                details={"field": "scene_id"},
            )
        title = payload.get("title")
        body = payload.get("body")
        body_text = body if isinstance(body, str) else ("" if body is None else str(body))
        if not isinstance(title, str) or not title.strip():
            derived = " ".join(body_text.split())
            title = derived[:32]
        source_refs = payload.get("source_refs")
        evidence = payload.get("evidence")
        if not isinstance(source_refs, (list, tuple)) or len(source_refs) < 1:
            raise PolicyError(
                E_CANDIDATE_INVALID,
                "candidate requires parseable source_refs (pending cannot be captured without source)",
                details={"field": "source_refs", "reason": "source_required"},
            )
        if not isinstance(evidence, (list, tuple)) or len(evidence) < 1:
            raise PolicyError(
                E_CANDIDATE_INVALID,
                "candidate requires evidence",
                details={"field": "evidence", "reason": "source_required"},
            )
        return self.capture(
            title=title,
            body=body_text,
            scene_id=target_scene,
            source_kind=str(payload.get("source_kind") or "agent"),
            source_refs=list(source_refs),
            evidence=list(evidence),
            actor=actor,
            type=payload.get("type"),
            session_id=session_id,
            batch_id=batch_id,
            candidate_id=candidate_id,
        )

    # ------------------------------------------------------------------ pending list
    def label_pending(
        self,
        *,
        scene_id: str | None = None,
        limit: int = 10,
        cursor: int = 0,
        status: str = "active",
    ) -> dict[str, Any]:
        """Read only the candidate queue (never the formal nodes table)."""

        if isinstance(limit, bool) or not isinstance(limit, int) or not (1 <= limit <= self._PENDING_LIMIT_MAX):
            raise PolicyError(
                E_CANDIDATE_INVALID,
                f"limit must be 1..{self._PENDING_LIMIT_MAX}",
                details={"field": "limit", "max": self._PENDING_LIMIT_MAX},
            )
        if isinstance(cursor, bool) or not isinstance(cursor, int) or cursor < 0:
            raise PolicyError(E_CANDIDATE_INVALID, "cursor must be an integer >= 0", details={"field": "cursor"})
        if status == "active":
            statuses: tuple[str, ...] = ("pending", "submitted")
        elif status in ("pending", "submitted"):
            statuses = (status,)
        elif status in ("all", None):
            statuses = ("pending", "submitted", "confirmed", "rejected")
        else:
            raise PolicyError(
                E_CANDIDATE_INVALID,
                "status must be active|pending|submitted|all",
                details={"field": "status"},
            )
        settings = self.load_settings()
        now = _parse_ts(self._now_rfc3339())
        rows = self._engine.candidates.list(scene_id=scene_id, statuses=statuses)
        active_rows = [
            row
            for row in self._engine.candidates.list(scene_id=scene_id, statuses=("pending", "submitted"))
        ]
        items: list[dict[str, Any]] = []
        expired = 0
        for row in rows:
            created = _parse_ts(row["created_at"])
            age_days = max(0.0, (now - created).total_seconds() / 86400.0)
            expired_flag = age_days >= settings.expire_warn_days
            if row["status"] in ("pending", "submitted") and expired_flag:
                expired += 1
            items.append(
                {
                    "candidate_id": row["candidate_id"],
                    "scene_id": row["scene_id"],
                    "status": row["status"],
                    "title": row["title"],
                    "type": row["type"],
                    "body_excerpt": str(row["body"])[:200],
                    "source_kind": row["source_kind"],
                    "source_refs_count": len(row["source_refs"]),
                    "evidence_count": len(row["evidence"]),
                    "actor_id": row["actor_id"],
                    "session_id": row["session_id"],
                    "created_at": row["created_at"],
                    "updated_at": row["updated_at"],
                    "age_days": round(age_days, 3),
                    "expire_warn": bool(row["status"] in ("pending", "submitted") and expired_flag),
                    "expired": bool(row["status"] in ("pending", "submitted") and expired_flag),
                    "ready_to_confirm": row["status"] == "submitted",
                }
            )
        page = items[cursor : cursor + limit]
        next_cursor = cursor + limit if cursor + limit < len(items) else None
        pending_total = self.pending_count(scene_id)
        submitted_total = self.submitted_count(scene_id)
        warnings: list[str] = []
        if expired:
            warnings.append(
                f"{expired} active candidate(s) older than candidate.expire_warn_days={settings.expire_warn_days}; "
                "warning only, nothing was deleted"
            )
        return {
            "items": page,
            "pending_label_count": pending_total,
            "confirmable_count": submitted_total,
            "queue_count": len(active_rows),
            "expired_count": expired,
            "expire_warn_days": settings.expire_warn_days,
            "next_cursor": next_cursor,
            "batch_limit": settings.batch_submit_max,
            "confirm_batch_limit": settings.batch_confirm_max,
            "warnings": warnings,
            "total": len(items),
        }

    # ------------------------------------------------------------------ submit labels
    def label_submit(
        self,
        items: Sequence[Mapping[str, Any]],
        *,
        actor: Actor,
        session_id: str | None = None,
        batch_id: str | None = None,
        scene_id: str | None = None,
    ) -> dict[str, Any]:
        actor = self._require_actor(actor)
        settings = self.load_settings()
        if (
            isinstance(items, (str, bytes))
            or not isinstance(items, Sequence)
            or not (1 <= len(items) <= settings.batch_submit_max)
        ):
            raise PolicyError(
                E_CANDIDATE_LIMIT,
                f"label_submit requires 1..{settings.batch_submit_max} items",
                details={"field": "items", "max": settings.batch_submit_max},
            )
        chosen_batch = batch_id or self._engine.id_factory.new("labelbatch")
        results: list[dict[str, Any]] = []
        accepted = 0
        for entry in items:
            cid = entry.get("candidate_id") if isinstance(entry, Mapping) else None
            try:
                if not isinstance(entry, Mapping):
                    raise PolicyError(E_CANDIDATE_INVALID, "item must be an object", details={"field": "items"})
                title = entry.get("title")
                if not isinstance(title, str) or not title.strip():
                    raise PolicyError(
                        E_CANDIDATE_INVALID,
                        "title must be a non-empty string",
                        details={"field": "title", "candidate_id": cid},
                    )
                if len(title.strip()) > 32:
                    raise PolicyError(
                        E_CANDIDATE_INVALID,
                        "label_submit title must be <= 32 characters",
                        details={"field": "title", "max_chars": 32, "candidate_id": cid},
                    )
                if scene_id is not None:
                    existing = self._engine.candidates.get(cid) if isinstance(cid, str) else None
                    if existing is not None and existing["scene_id"] != scene_id:
                        raise PolicyError(
                            "E_SCENE_MISMATCH",
                            "candidate belongs to a different scene",
                            details={
                                "candidate_id": cid,
                                "candidate_scene_id": existing["scene_id"],
                                "scene_id": scene_id,
                            },
                        )
                has_type = "type" in entry
                type_value = entry.get("type") if has_type else UNSET
                if has_type and type_value is not None and not isinstance(type_value, str):
                    raise PolicyError(
                        E_CANDIDATE_INVALID,
                        "type must be NULL or a string",
                        details={"field": "type", "candidate_id": cid},
                    )
                op_id = self._engine.id_factory.new("op")
                outcome = self._engine.submit(
                    CandidateTransitionOp(
                        candidate_id=cid if isinstance(cid, str) else "",
                        action="submitted",
                        actor_id=actor.id,
                        session_id=session_id,
                        batch_id=chosen_batch,
                        title=title,
                        type=type_value,
                        detail={"operation_id": op_id},
                    ),
                    self._ctx(op_id, actor),
                ).first
                accepted += 1
                results.append(
                    {
                        "candidate_id": cid,
                        "ok": True,
                        "status": outcome["status"],
                        "title": outcome["candidate"]["title"],
                        "type": outcome["candidate"]["type"],
                        "batch_id": chosen_batch,
                        "event_id": outcome["event_id"],
                        "operation_id": op_id,
                    }
                )
            except Exception as exc:  # noqa: BLE001 - per-item receipt, never silent batch
                result = _error_result(cid, exc)
                results.append(result)
        return {
            "batch_id": chosen_batch,
            "results": results,
            "accepted": accepted,
            "submitted": accepted,
            "failed": len(results) - accepted,
            "pending_label_count": self.pending_count(),
            "confirmable_count": self.submitted_count(),
            "queue_count": self.queue_count(),
        }

    # ------------------------------------------------------------------ confirm / reject
    def _node_request(self, candidate: Mapping[str, Any], node_id: str) -> dict[str, Any]:
        return {
            "id": node_id,
            "scene_id": candidate["scene_id"],
            "title": candidate["title"],
            "body": candidate["body"],
            "type": candidate["type"],
            "source_kind": candidate["source_kind"],
            "source_refs": list(candidate["source_refs"]),
            "evidence": list(candidate["evidence"]),
        }

    def preview_confirm(self, candidate_ids: Sequence[str], *, actor: Actor | None = None) -> dict[str, Any]:
        """Explicit batch governance interface: dry-run gate preview, no writes."""

        settings = self.load_settings()
        ids = list(candidate_ids or [])
        if not (1 <= len(ids) <= settings.batch_confirm_max):
            raise PolicyError(
                E_CANDIDATE_LIMIT,
                f"batch confirm requires 1..{settings.batch_confirm_max} candidate_ids",
                details={"field": "candidate_ids", "max": settings.batch_confirm_max},
            )
        results: list[dict[str, Any]] = []
        for cid in ids:
            candidate = self._engine.candidates.get(cid) if isinstance(cid, str) else None
            if candidate is None:
                results.append(
                    {
                        "candidate_id": cid,
                        "ok": False,
                        "eligible": False,
                        "error": {"code": E_CANDIDATE_NOT_FOUND, "message": "candidate not found", "details": {}},
                    }
                )
                continue
            if candidate["status"] != "submitted":
                results.append(
                    {
                        "candidate_id": cid,
                        "ok": False,
                        "eligible": False,
                        "status": candidate["status"],
                        "error": {
                            "code": E_CANDIDATE_INVALID_TRANSITION,
                            "message": "only submitted candidates may be confirmed",
                            "details": {"status": candidate["status"]},
                        },
                    }
                )
                continue
            request = self._node_request(candidate, self._engine.id_factory.new("node"))
            receipt = self._write.evaluate_request(request)
            allowed = receipt.get("decision") in ("allowed", "allowed_with_warnings", "fail_open_allowed")
            results.append(
                {
                    "candidate_id": cid,
                    "ok": bool(allowed),
                    "eligible": bool(allowed),
                    "status": candidate["status"],
                    "decision": receipt.get("decision"),
                    "stage_reached": receipt.get("stage_reached"),
                    "error": None if allowed else receipt.get("error"),
                    "findings": receipt.get("findings") or [],
                    "requires_choice": bool(receipt.get("requires_choice")),
                }
            )
        return {
            "results": results,
            "eligible": sum(1 for item in results if item.get("eligible")),
            "blocked": sum(1 for item in results if not item.get("eligible")),
            "batch_limit": settings.batch_confirm_max,
            "dry_run": True,
        }

    def label_confirm(
        self,
        candidate_ids: Sequence[str],
        *,
        actor: Actor,
        decision: str = "confirm",
        user_confirmed: bool | None = None,
        reason: str | None = None,
        session_id: str | None = None,
        batch_id: str | None = None,
        tier: str | None = None,
        scene_id: str | None = None,
    ) -> dict[str, Any]:
        actor = self._require_actor(actor)
        settings = self.load_settings()
        if decision not in ("confirm", "reject"):
            raise PolicyError(
                E_CANDIDATE_INVALID,
                "decision must be 'confirm' or 'reject'",
                details={"field": "decision"},
            )
        if not isinstance(candidate_ids, Sequence) or isinstance(candidate_ids, (str, bytes)):
            raise PolicyError(
                E_CANDIDATE_INVALID,
                "candidate_ids must be an array",
                details={"field": "candidate_ids"},
            )
        ids = list(candidate_ids)
        if not (1 <= len(ids) <= settings.batch_confirm_max):
            raise PolicyError(
                E_CANDIDATE_LIMIT,
                f"label_confirm requires 1..{settings.batch_confirm_max} candidate_ids",
                details={"field": "candidate_ids", "max": settings.batch_confirm_max},
            )
        if decision == "confirm" and user_confirmed is not True:
            raise PolicyError(
                E_CANDIDATE_CONFIRMATION_REQUIRED,
                "label_confirm(decision='confirm') requires user_confirmed=true",
                details={"field": "user_confirmed"},
            )
        chosen_batch = batch_id or self._engine.id_factory.new("labelbatch")
        results: list[dict[str, Any]] = []
        confirmed = 0
        rejected = 0
        with self._lock:
            for cid in ids:
                try:
                    item_result = self._confirm_one(
                        cid,
                        actor=actor,
                        decision=decision,
                        reason=reason,
                        session_id=session_id,
                        batch_id=chosen_batch,
                        tier=tier,
                        scene_id=scene_id,
                    )
                    results.append(item_result)
                    if not item_result.get("ok"):
                        continue
                    if decision == "confirm":
                        confirmed += 1
                    else:
                        rejected += 1
                except Exception as exc:  # noqa: BLE001 - explicit per-item failure receipt
                    results.append(_error_result(cid, exc))
        return {
            "decision": decision,
            "batch_id": chosen_batch,
            "results": results,
            "confirmed": confirmed,
            "rejected": rejected,
            "failed": len(results) - confirmed - rejected,
            "pending_label_count": self.pending_count(),
            "confirmable_count": self.submitted_count(),
            "queue_count": self.queue_count(),
        }

    def _confirm_one(
        self,
        cid: Any,
        *,
        actor: Actor,
        decision: str,
        reason: str | None,
        session_id: str | None,
        batch_id: str,
        tier: str | None,
        scene_id: str | None = None,
    ) -> dict[str, Any]:
        if not isinstance(cid, str) or not cid:
            raise PolicyError(E_CANDIDATE_NOT_FOUND, "candidate not found", details={"candidate_id": cid})
        candidate = self._engine.candidates.get(cid)
        if candidate is None:
            raise PolicyError(E_CANDIDATE_NOT_FOUND, "candidate not found", details={"candidate_id": cid})
        if scene_id is not None and candidate["scene_id"] != scene_id:
            raise PolicyError(
                "E_SCENE_MISMATCH",
                "candidate belongs to a different scene",
                details={
                    "candidate_id": cid,
                    "candidate_scene_id": candidate["scene_id"],
                    "scene_id": scene_id,
                },
            )
        op_id = self._engine.id_factory.new("op")
        if decision == "reject":
            outcome = self._engine.submit(
                CandidateTransitionOp(
                    candidate_id=cid,
                    action="rejected",
                    actor_id=actor.id,
                    session_id=session_id if session_id is not None else candidate["session_id"],
                    reason=reason,
                    batch_id=batch_id,
                    detail={"operation_id": op_id, "decision": "reject", "tier": tier},
                ),
                self._ctx(op_id, actor),
            ).first
            return {
                "candidate_id": cid,
                "ok": True,
                "status": outcome["status"],
                "decision": "reject",
                "node_id": None,
                "event_id": outcome["event_id"],
                "operation_id": op_id,
                "reason": reason,
            }

        current = candidate["status"]
        if current != "submitted":
            raise PolicyError(
                E_CANDIDATE_INVALID_TRANSITION,
                "only submitted candidates may be confirmed",
                details={"candidate_id": cid, "status": current},
            )
        node_id = self._engine.id_factory.new("node")
        request = self._node_request(candidate, node_id)
        # Always go through the canonical M2 write entry (full write/quality/
        # source/pre-write gate + blocked/fail-open audit).  It returns a
        # blocked receipt without writing a node, or a persisted node_id.
        receipt = self._write.save(request, actor=actor, operation_id=op_id)
        allowed = receipt.get("decision") in ("allowed", "allowed_with_warnings", "fail_open_allowed")
        if not allowed or not receipt.get("node_id"):
            error = receipt.get("error") or {}
            details = dict(error.get("details") or {})
            return {
                "candidate_id": cid,
                "ok": False,
                "status": current,
                "decision": "confirm",
                "node_id": None,
                "operation_id": op_id,
                "stage_reached": receipt.get("stage_reached"),
                "gate_decision": receipt.get("decision"),
                "error": {
                    "code": error.get("code") or "E_CARD_GATE_BLOCKED",
                    "message": error.get("message") or "write gate blocked",
                    "details": details,
                },
                "findings": receipt.get("findings") or [],
                "requires_choice": bool(receipt.get("requires_choice")),
            }
        saved_id = str(receipt["node_id"])
        detail: dict[str, Any] = {
            "operation_id": op_id,
            "decision": "confirm",
            "gate_decision": receipt.get("decision"),
            "stage_reached": receipt.get("stage_reached"),
            "gate_rule_ids": list((receipt.get("audit") or {}).get("rule_ids") or []),
            "warning_count": len(receipt.get("warnings") or []),
            "tier": tier,
        }
        if reason is not None:
            detail["reason"] = reason
        transition = self._engine.submit(
            CandidateTransitionOp(
                candidate_id=cid,
                action="confirmed",
                actor_id=actor.id,
                session_id=session_id if session_id is not None else candidate["session_id"],
                node_id=saved_id,
                reason=reason,
                batch_id=batch_id,
                detail=detail,
            ),
            self._ctx(op_id, actor),
        ).first
        saved_node = self._engine.nodes.get(saved_id)
        return {
            "candidate_id": cid,
            "ok": True,
            "status": transition["status"],
            "decision": "confirm",
            "node_id": saved_id,
            "revision": saved_node.revision if saved_node is not None else receipt.get("revision"),
            "gate_decision": receipt.get("decision"),
            "stage_reached": receipt.get("stage_reached"),
            "findings": receipt.get("findings") or [],
            "warnings": receipt.get("warnings") or [],
            "event_id": transition["event_id"],
            "operation_id": op_id,
            "source_refs_count": len(saved_node.source_refs) if saved_node is not None else len(candidate["source_refs"]),
        }

    # ------------------------------------------------------------------ expiry hint
    def warn_expired(
        self,
        *,
        actor: Actor,
        scene_id: str | None = None,
        session_id: str | None = None,
    ) -> dict[str, Any]:
        """Append idempotent expire_warned events; never deletes or changes status."""

        actor = self._require_actor(actor)
        settings = self.load_settings()
        now = _parse_ts(self._now_rfc3339())
        warned: list[str] = []
        for row in self._engine.candidates.list(scene_id=scene_id, statuses=("pending", "submitted")):
            age_days = max(0.0, (now - _parse_ts(row["created_at"])).total_seconds() / 86400.0)
            if age_days < settings.expire_warn_days:
                continue
            op_id = self._engine.id_factory.new("op")
            outcome = self._engine.submit(
                CandidateTransitionOp(
                    candidate_id=row["candidate_id"],
                    action="expire_warned",
                    actor_id=actor.id,
                    session_id=session_id if session_id is not None else row["session_id"],
                    detail={"operation_id": op_id, "age_days": round(age_days, 3), "expire_warn_days": settings.expire_warn_days},
                ),
                self._ctx(op_id, actor),
            ).first
            if outcome.get("updated"):
                warned.append(row["candidate_id"])
        return {
            "warned": warned,
            "warned_count": len(warned),
            "expire_warn_days": settings.expire_warn_days,
            "queue_count": self.queue_count(scene_id),
        }


__all__ = [
    "CandidateService",
    "CandidateSettings",
    "E_CANDIDATE_CONFIRMATION_REQUIRED",
    "E_CANDIDATE_INVALID",
    "E_CANDIDATE_INVALID_TRANSITION",
    "E_CANDIDATE_LIMIT",
    "E_CANDIDATE_NOT_FOUND",
]
