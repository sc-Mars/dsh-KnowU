"""Write-policy persistence service: gate evaluation + M1 MemoryEngine writes + audit."""

from __future__ import annotations

from typing import Any, Callable, Mapping, Sequence

from m1_memory_core.storage import Actor, MemoryEngine, NodeCreate, NodePatch

from .audit import GateAuditLog
from .edges import (
    channel_evidence_ok,
    channel_step,
    plan_feedback_edges,
    retrieval_p_evidence,
    validate_creation_signals,
)
from .errors import (
    CHANNEL_EVIDENCE_REQUIRED_CODE,
    EDGE_VALIDATION_CODE,
    GATE_BLOCKED_CODE,
    GATE_UNAVAILABLE_CODE,
    NODE_NOT_FOUND_CODE,
    WRITE_REQUEST_INVALID_CODE,
    PolicyError,
)
from .gates import evaluate_write
from .params import PolicyParams, resolve_policy_params
from .text import is_anchor_id, normalize_title

_UPDATE_PATCH_FIELDS = ("title", "body", "source_kind", "source_refs", "evidence", "type")


def _read_keep_previous_body(source: Any) -> bool:
    getter = getattr(source, "get", None)
    if not callable(getter):
        raise TypeError("parameter source must provide get(key)")
    value = getter("update.keep_previous_body")
    if not isinstance(value, bool):
        raise TypeError("update.keep_previous_body must be a boolean")
    return value


class WritePolicyService:
    """Reusable M2 write/edge policy component bound to one M1 bank engine."""

    def __init__(
        self,
        engine: MemoryEngine,
        parameter_source: Any,
        *,
        evaluator: Callable[[Mapping[str, Any], Sequence[Any], PolicyParams], Mapping[str, Any]] | None = None,
        audit_log: GateAuditLog | None = None,
    ) -> None:
        self._engine = engine
        self._parameters = parameter_source
        self._evaluator = evaluator or evaluate_write
        self._audit = audit_log or GateAuditLog(engine.logs_dir, clock=engine.now_rfc3339)

    @property
    def engine(self) -> MemoryEngine:
        return self._engine

    @property
    def audit_log(self) -> GateAuditLog:
        return self._audit

    def gate_health(self) -> dict[str, Any]:
        return self._audit.health()

    # -------------------------------------------------------------- parameters
    def _params(self) -> PolicyParams:
        return resolve_policy_params(self._parameters)

    # -------------------------------------------------------------- reads/views
    def _superseded_ids(self) -> set[str]:
        return {
            edge.src_id
            for edge in self._engine.edges.list(edge_type="supersede", status="active")
        }

    def _existing_views(self) -> list[dict[str, Any]]:
        superseded = self._superseded_ids()
        views: list[dict[str, Any]] = []
        for node in self._engine.nodes.list(status="active", exclude_anchors=True):
            views.append(
                {
                    "id": node.id,
                    "scene_id": node.scene_id,
                    "title": node.title,
                    "body": node.body,
                    "status": node.status,
                    "derived_status": "superseded" if node.id in superseded else None,
                }
            )
        return views

    # -------------------------------------------------------------- gate faults
    def _ctx(self, operation_id: str, actor: Actor) -> Any:
        return self._engine.issue_context(operation_id=operation_id, actor=actor)

    def _gate_error_of(self, exc: BaseException) -> tuple[list[str], str, str]:
        failed = getattr(exc, "failed_stages", None)
        if isinstance(failed, (list, tuple)) and failed:
            failed_stages = [str(item) for item in failed]
        else:
            failed_stages = ["write_gate"]
        code = getattr(exc, "code", None) or "GATE_INTERNAL_ERROR"
        message = str(exc) or type(exc).__name__
        return failed_stages, str(code), message

    def _fail_closed_receipt(self, failed_stages: list[str], gate_error: dict[str, Any], node_id: Any) -> dict[str, Any]:
        stage = failed_stages[0] if failed_stages else "write_gate"
        return {
            "decision": "blocked",
            "ok": False,
            "stage_reached": stage,
            "findings": [],
            "warnings": [],
            "duplicate_candidates": [],
            "requires_choice": False,
            "allowed_actions": [],
            "chosen_action": None,
            "existing_node_id": None,
            "node_id": None,
            "error": {
                "code": GATE_UNAVAILABLE_CODE,
                "message": "门禁不可用且 fail-open 已关闭",
                "details": {
                    "stage": stage,
                    "reason_code": "gate_unavailable",
                    "rule_id": None,
                    "existing_node_id": None,
                    "suggestion": None,
                    "findings": [],
                    "duplicate_candidates": [],
                },
            },
            "audit": {
                "decision": "blocked",
                "rule_ids": [],
                "gate_error": gate_error,
                "warning_count": 0,
            },
        }

    def _fault_receipt(self, exc: BaseException, params: PolicyParams, request: Mapping[str, Any]) -> dict[str, Any]:
        failed_stages, code, message = self._gate_error_of(exc)
        gate_error = {"failed_stages": failed_stages, "code": code, "message": message}
        if not params.fail_open_enabled:
            return self._fail_closed_receipt(failed_stages, gate_error, request.get("id"))
        warning_id = self._engine.id_factory.new("gate_warning")
        warning = {
            "code": "gate_fail_open",
            "warning_id": warning_id,
            "failed_stages": failed_stages,
            "gate_error_code": code,
            "message": "门禁执行异常，已按 fail-open 放行",
            "at": self._engine.now_rfc3339(),
        }
        return {
            "decision": "fail_open_allowed",
            "ok": True,
            "stage_reached": "persisted",
            "findings": [],
            "warnings": [warning],
            "duplicate_candidates": [],
            "requires_choice": False,
            "allowed_actions": [],
            "chosen_action": None,
            "existing_node_id": None,
            "node_id": request.get("id"),
            "error": None,
            "audit": {
                "decision": "fail_open_allowed",
                "rule_ids": [],
                "gate_error": gate_error,
                "warning_count": 1,
            },
        }

    def _run_gate(self, request: Mapping[str, Any], params: PolicyParams, existing: Sequence[Any]) -> dict[str, Any]:
        try:
            receipt = self._evaluator(request, existing, params)
            if not isinstance(receipt, Mapping):
                raise TypeError("gate evaluator must return a mapping receipt")
            return dict(receipt)
        except Exception as exc:  # noqa: BLE001 - gate faults become fail-open/fail-closed receipts
            return self._fault_receipt(exc, params, request)

    def _params_unavailable_receipt(self, exc: BaseException, request: Mapping[str, Any]) -> dict[str, Any]:
        code = getattr(exc, "code", None) or "GATE_PARAMETERS_UNAVAILABLE"
        gate_error = {"failed_stages": ["write_gate"], "code": str(code), "message": str(exc) or type(exc).__name__}
        return self._fail_closed_receipt(["write_gate"], gate_error, request.get("id"))

    # -------------------------------------------------------------- audit helpers
    def _record_blocked(self, operation_id: str, receipt: Mapping[str, Any]) -> None:
        error = receipt.get("error") or {}
        if error.get("code") != GATE_BLOCKED_CODE:
            return
        audit = receipt.get("audit") or {}
        self._audit.record_blocked(
            operation_id=operation_id,
            stage=str(receipt.get("stage_reached") or "write_gate"),
            rule_ids=list(audit.get("rule_ids") or []),
        )

    def _record_fail_open(self, operation_id: str, receipt: Mapping[str, Any]) -> None:
        if receipt.get("decision") != "fail_open_allowed":
            return
        warnings = list(receipt.get("warnings") or [])
        if len(warnings) != 1:
            return
        warning = warnings[0]
        gate_error = (receipt.get("audit") or {}).get("gate_error") or {}
        failed_stages = list(warning.get("failed_stages") or [])
        stage = failed_stages[0] if failed_stages else "write_gate"
        self._audit.record_fail_open(
            operation_id=operation_id,
            stage=stage,
            failed_stages=failed_stages,
            gate_error_code=str(warning.get("gate_error_code") or gate_error.get("code") or ""),
            gate_error_message=str(gate_error.get("message") or ""),
            warning_id=str(warning.get("warning_id") or ""),
        )

    def _record_choice(self, operation_id: str, receipt: Mapping[str, Any], decision: Mapping[str, Any], actor: Actor) -> None:
        action = receipt.get("chosen_action")
        if action not in ("keep", "supersede"):
            return
        self._audit.append_decision(
            {
                "action": action,
                "candidate_card_id": decision.get("candidate_card_id"),
                "actor_kind": actor.kind,
                "actor_id": actor.id,
                "operation_id": operation_id,
                "reason": decision.get("reason"),
                "at": self._engine.now_rfc3339(),
            }
        )

    # -------------------------------------------------------------- node builders
    def _node_create(self, request: Mapping[str, Any]) -> NodeCreate:
        title_raw = request.get("title")
        body_raw = request.get("body")
        source_kind_raw = request.get("source_kind")
        return NodeCreate(
            title="" if title_raw is None else str(title_raw),
            body="" if body_raw is None else str(body_raw),
            source_kind="" if source_kind_raw is None else str(source_kind_raw),
            source_refs=list(request.get("source_refs") or ()),
            evidence=list(request.get("evidence") or ()),
            scene_id=request.get("scene_id"),
            id=request.get("id"),
            reference_text=request.get("reference_text"),
            reference_pointers=list(request.get("reference_pointers") or ()),
            original_index_refs=list(request.get("original_index_refs") or ()),
            type=request.get("type"),
            status="active",
        )

    def _apply_creation_signals(
        self,
        saved_node_id: str,
        signals: Sequence[Mapping[str, Any]],
        params: PolicyParams,
        *,
        actor: Actor,
        operation_id: str,
    ) -> list[dict[str, Any]]:
        applied: list[dict[str, Any]] = []
        for signal in signals:
            channel = signal["channel"]
            direction = signal["direction"]
            evidence = signal["evidence"]
            target_id = signal["target_node_id"]
            edge = self._engine.edges.get_or_create_related(
                saved_node_id, target_id, actor, self._ctx(operation_id, actor)
            )
            snapshot = self._engine.edges.get_snapshot(edge.id, self._engine.edge_params)
            if snapshot is None:
                current = 0.0
            else:
                current = {"U": snapshot.u, "A": snapshot.a, "P": snapshot.p}[channel]
            step = channel_step(channel, direction, current, params)
            if step["noop"]:
                continue
            self._engine.edges.append_related_delta(
                edge.id,
                channel,
                direction,
                step["magnitude"],
                evidence,
                actor,
                self._engine.edge_params,
                self._ctx(operation_id, actor),
            )
            applied.append(
                {
                    "edge_id": edge.id,
                    "target_node_id": target_id,
                    "channel": channel,
                    "direction": direction,
                    "magnitude": step["magnitude"],
                }
            )
        return applied

    # -------------------------------------------------------------- public write API
    def evaluate_request(
        self,
        request: Mapping[str, Any],
        *,
        existing: Sequence[Any] | None = None,
    ) -> dict[str, Any]:
        """Dry-run gate evaluation without persistence or audit side effects."""

        params = self._params()
        payload = dict(request)
        payload.setdefault("path", "save")
        views = self._existing_views() if existing is None else existing
        return self._run_gate(payload, params, views)

    def save(
        self,
        request: Mapping[str, Any],
        *,
        actor: Actor,
        operation_id: str | None = None,
    ) -> dict[str, Any]:
        op_id = operation_id or self._engine.id_factory.new("op")
        payload = dict(request)
        payload["path"] = "save"
        if not payload.get("id"):
            payload["id"] = self._engine.id_factory.new("node")
        try:
            params = self._params()
        except Exception as exc:  # noqa: BLE001 - parameter source failure -> structured unavailable
            return self._params_unavailable_receipt(exc, payload)
        if (
            not params.note_taking_require_source
            and payload.get("source_kind") == "agent"
            and not payload.get("source_refs")
        ):
            # require_source=false relaxes only proactive agent writes. M1 storage
            # still requires a parseable non-empty list, so persist an explicit
            # "unsourced" marker instead of silently inventing a real source.
            payload["source_refs"] = [{"kind": "uri", "uri": "knowu:unsourced"}]
            if not payload.get("evidence"):
                payload["evidence"] = [
                    {
                        "kind": "observation",
                        "note": "主动记笔记：未提供外部来源（note_taking.require_source=false）",
                    }
                ]
        existing = self._existing_views()
        receipt = self._run_gate(payload, params, existing)
        if receipt["decision"] == "blocked":
            self._record_blocked(op_id, receipt)
            return receipt

        signals: list[dict[str, Any]] = []
        if params.create_link_enabled and payload.get("edge_signals"):
            signals = validate_creation_signals(
                payload.get("edge_signals"),
                params,
                node=payload,
                node_exists=self._engine.nodes.exists,
            )

        saved = self._engine.nodes.insert(self._node_create(payload), self._ctx(op_id, actor))
        receipt["node_id"] = saved.id
        decision = payload.get("duplicate_decision")
        if isinstance(decision, Mapping) and receipt.get("chosen_action") == "supersede":
            evidence = decision.get("evidence") or payload.get("evidence") or []
            self._engine.edges.create_supersede(
                decision.get("candidate_card_id"),
                saved.id,
                list(evidence),
                actor,
                self._ctx(op_id, actor),
            )
        if isinstance(decision, Mapping):
            self._record_choice(op_id, receipt, decision, actor)
        if signals:
            self._apply_creation_signals(saved.id, signals, params, actor=actor, operation_id=op_id)
        self._record_fail_open(op_id, receipt)
        return receipt

    def update(
        self,
        node_id: str,
        patch: Mapping[str, Any],
        *,
        expected_revision: int,
        actor: Actor,
        operation_id: str | None = None,
        duplicate_decision: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        op_id = operation_id or self._engine.id_factory.new("op")
        if (
            isinstance(duplicate_decision, Mapping)
            and duplicate_decision.get("action") == "supersede"
        ):
            # KU-PRD-C-6002: update_memory is in-place revision only (same node id,
            # no new node, no supersede edge, no archive). Supersede belongs to the
            # save path / dedicated maintenance tools.
            raise PolicyError(
                WRITE_REQUEST_INVALID_CODE,
                "update_memory 是原地修订，不创建替代边；如需纠正/否定/替代旧结论，请用 save_memory 新建节点并提交 duplicate_decision.action=supersede",
                details={
                    "field": "duplicate_decision",
                    "action": "supersede",
                    "suggested_tool": "save_memory",
                    "reason": "update_is_in_place_revision_only",
                },
            )
        try:
            params = self._params()
            keep_previous_body = _read_keep_previous_body(self._parameters)
        except Exception as exc:  # noqa: BLE001
            return self._params_unavailable_receipt(exc, {"id": node_id})
        current = self._engine.nodes.get(node_id)
        if current is None:
            raise PolicyError(NODE_NOT_FOUND_CODE, "节点不存在", details={"node_id": node_id})
        patch_data = dict(patch or {})
        unknown = sorted(set(patch_data) - set(_UPDATE_PATCH_FIELDS))
        if unknown:
            raise PolicyError(
                WRITE_REQUEST_INVALID_CODE,
                "update patch 含不支持字段",
                details={"fields": unknown},
            )
        payload: dict[str, Any] = {
            "path": "update",
            "id": node_id,
            "scene_id": current.scene_id,
            "title": patch_data.get("title", current.title),
            "body": patch_data.get("body", current.body),
            "source_kind": patch_data.get("source_kind", current.source_kind),
            "source_refs": patch_data.get("source_refs", list(current.source_refs)),
            "evidence": patch_data.get("evidence", list(current.evidence)),
            "reference_text": current.reference_text,
            "type": patch_data.get("type", current.type),
        }
        if duplicate_decision is not None:
            payload["duplicate_decision"] = duplicate_decision
        existing = self._existing_views()
        receipt = self._run_gate(payload, params, existing)
        if receipt["decision"] == "blocked":
            self._record_blocked(op_id, receipt)
            return receipt
        node_patch = NodePatch(**{key: patch_data[key] for key in patch_data})
        updated = self._engine.nodes.update(
            node_id,
            node_patch,
            expected_revision,
            self._ctx(op_id, actor),
            keep_previous_body=keep_previous_body,
        )
        receipt["node_id"] = updated.id
        receipt["revision"] = updated.revision
        receipt["changed"] = updated.revision != current.revision
        if duplicate_decision is not None:
            self._record_choice(op_id, receipt, duplicate_decision, actor)
        self._record_fail_open(op_id, receipt)
        return receipt

    def retrieval_word_upsert(
        self,
        request: Mapping[str, Any],
        *,
        actor: Actor,
        operation_id: str | None = None,
    ) -> dict[str, Any]:
        op_id = operation_id or self._engine.id_factory.new("op")
        payload = dict(request)
        payload["path"] = "retrieval_word_upsert"
        payload.setdefault("body", "")
        payload["source_kind"] = "retrieval_event"
        if not payload.get("id"):
            payload["id"] = self._engine.id_factory.new("node")
        try:
            params = self._params()
        except Exception as exc:  # noqa: BLE001
            return self._params_unavailable_receipt(exc, payload)
        existing = self._existing_views()
        receipt = self._run_gate(payload, params, existing)
        if receipt["decision"] == "blocked":
            self._record_blocked(op_id, receipt)
            return receipt
        title_norm = normalize_title(payload.get("title"), params)
        superseded = self._superseded_ids()
        match = None
        for node in self._engine.nodes.list(status="active", exclude_anchors=True):
            if node.id in superseded or is_anchor_id(node.id):
                continue
            if node.scene_id != payload.get("scene_id"):
                continue
            if normalize_title(node.title, params) == title_norm:
                match = node
                break
        if match is not None:
            merged_refs = list(match.source_refs)
            for ref in payload.get("source_refs") or ():
                if ref not in merged_refs:
                    merged_refs.append(dict(ref))
            if len(merged_refs) != len(match.source_refs):
                self._engine.nodes.update(
                    match.id,
                    NodePatch(source_refs=merged_refs),
                    match.revision,
                    self._ctx(op_id, actor),
                )
            receipt["node_id"] = match.id
        else:
            saved = self._engine.nodes.insert(self._node_create(payload), self._ctx(op_id, actor))
            receipt["node_id"] = saved.id
        self._record_fail_open(op_id, receipt)
        return receipt

    # -------------------------------------------------------------- edge event execution
    def apply_feedback(
        self,
        feedback_event: Mapping[str, Any],
        *,
        actor: Actor,
        operation_id: str | None = None,
    ) -> dict[str, Any]:
        op_id = operation_id or self._engine.id_factory.new("op")
        params = self._params()
        edge_views = [
            {
                "id": edge.id,
                "src_id": edge.src_id,
                "dst_id": edge.dst_id,
                "type": edge.type,
                "status": edge.status,
            }
            for edge in self._engine.edges.list(edge_type="related", status="active")
        ]
        plan = plan_feedback_edges(feedback_event, edge_views, params)
        strengthened: set[str] = set()
        weakened: set[str] = set()
        created: list[dict[str, Any]] = []
        executed: list[dict[str, Any]] = []
        for action in plan["actions"]:
            channel = action["channel"]
            direction = action["direction"]
            evidence = action["evidence"]
            if not channel_evidence_ok(channel, evidence):
                raise PolicyError(
                    CHANNEL_EVIDENCE_REQUIRED_CODE,
                    "通道证据不满足该通道的证据规则",
                    details={"channel": channel},
                )
            if action["create_edge"]:
                edge = self._engine.edges.get_or_create_related(
                    action["src_id"], action["dst_id"], actor, self._ctx(op_id, actor)
                )
                edge_id = edge.id
                created.append(
                    {
                        "edge_id": edge_id,
                        "src_id": action["src_id"],
                        "dst_id": action["dst_id"],
                        "channel": channel,
                    }
                )
            else:
                edge_id = action["edge_id"]
            snapshot = self._engine.edges.get_snapshot(edge_id, self._engine.edge_params)
            if snapshot is None:
                continue
            current = {"U": snapshot.u, "A": snapshot.a, "P": snapshot.p}[channel]
            step = channel_step(channel, direction, current, params)
            if step["noop"]:
                continue
            self._engine.edges.append_related_delta(
                edge_id,
                channel,
                direction,
                step["magnitude"],
                evidence,
                actor,
                self._engine.edge_params,
                self._ctx(op_id, actor),
            )
            if direction == "+":
                strengthened.add(edge_id)
            else:
                weakened.add(edge_id)
            executed.append(
                {
                    "edge_id": edge_id,
                    "channel": channel,
                    "direction": direction,
                    "magnitude": step["magnitude"],
                    "next": step["next"],
                }
            )
        return {
            "feedback_event_id": plan["feedback_event_id"],
            "effect": plan["effect"],
            "actions": executed,
            "created_edges": created,
            "edges_strengthened": len(strengthened),
            "edges_weakened": len(weakened),
            "nodes_touched": plan["nodes_touched"],
            "sets": plan["sets"],
        }

    def apply_retrieval_p_links(
        self,
        query_id: str,
        node_pairs: Sequence[Sequence[str]],
        *,
        actor: Actor,
        operation_id: str | None = None,
    ) -> dict[str, Any]:
        op_id = operation_id or self._engine.id_factory.new("op")
        params = self._params()
        evidence = retrieval_p_evidence(query_id)
        links_created = 0
        links_strengthened = 0
        noops = 0
        executed: list[dict[str, Any]] = []
        for pair in node_pairs:
            try:
                a_id, b_id = pair
            except (TypeError, ValueError) as exc:
                raise PolicyError(EDGE_VALIDATION_CODE, "each P link request must be a node id pair") from exc
            if not isinstance(a_id, str) or not a_id.strip() or not isinstance(b_id, str) or not b_id.strip():
                raise PolicyError(EDGE_VALIDATION_CODE, "node ids must be non-empty strings")
            if a_id == b_id:
                raise PolicyError(EDGE_VALIDATION_CODE, "self pair is not allowed")
            existing = self._engine.edges.get_related_between(a_id, b_id)
            if existing is None:
                step = channel_step("P", "+", 0.0, params)
                if step["noop"]:
                    noops += 1
                    continue
                edge = self._engine.edges.get_or_create_related(
                    a_id, b_id, actor, self._ctx(op_id, actor)
                )
                snapshot = self._engine.edges.get_snapshot(edge.id, self._engine.edge_params)
                current = snapshot.p if snapshot is not None else 0.0
                step = channel_step("P", "+", current, params)
                if step["noop"]:
                    noops += 1
                    continue
                self._engine.edges.append_related_delta(
                    edge.id,
                    "P",
                    "+",
                    step["magnitude"],
                    evidence,
                    actor,
                    self._engine.edge_params,
                    self._ctx(op_id, actor),
                )
                links_created += 1
                executed.append(
                    {
                        "edge_id": edge.id,
                        "channel": "P",
                        "direction": "+",
                        "magnitude": step["magnitude"],
                        "next": step["next"],
                        "created": True,
                    }
                )
                continue
            snapshot = self._engine.edges.get_snapshot(existing.id, self._engine.edge_params)
            current = snapshot.p if snapshot is not None else 0.0
            step = channel_step("P", "+", current, params)
            if step["noop"]:
                noops += 1
                continue
            self._engine.edges.append_related_delta(
                existing.id,
                "P",
                "+",
                step["magnitude"],
                evidence,
                actor,
                self._engine.edge_params,
                self._ctx(op_id, actor),
            )
            links_strengthened += 1
            executed.append(
                {
                    "edge_id": existing.id,
                    "channel": "P",
                    "direction": "+",
                    "magnitude": step["magnitude"],
                    "next": step["next"],
                    "created": False,
                }
            )
        return {
            "query_id": query_id,
            "links_created": links_created,
            "links_strengthened": links_strengthened,
            "noops": noops,
            "actions": executed,
        }

    def apply_p_link(
        self,
        query_id: str,
        a_id: str,
        b_id: str,
        *,
        actor: Actor,
        operation_id: str | None = None,
    ) -> dict[str, Any]:
        """Convenience wrapper: execute one full-tier P link request for (A, B)."""

        return self.apply_retrieval_p_links(
            query_id, [(a_id, b_id)], actor=actor, operation_id=operation_id
        )
