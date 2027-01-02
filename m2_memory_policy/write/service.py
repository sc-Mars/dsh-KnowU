"""Write-policy persistence service: gate evaluation + M1 MemoryEngine writes + audit."""

from __future__ import annotations

import re
from dataclasses import replace as _dataclass_replace
from typing import Any, Callable, Mapping, Sequence

from m1_memory_core.storage import (
    Actor,
    MemoryEngine,
    NodeCreate,
    NodeCreateOp,
    NodePatch,
    SupersedeCreateOp,
    TermUpsertOp,
)

from .audit import GateAuditLog
from .edges import (
    channel_step,
    validate_creation_signals,
)
from .errors import (
    EDGE_VALIDATION_CODE,
    GATE_BLOCKED_CODE,
    GATE_UNAVAILABLE_CODE,
    NODE_NOT_FOUND_CODE,
    WRITE_REQUEST_INVALID_CODE,
    PolicyError,
)
from .gates import evaluate_write
from .params import PolicyParams, resolve_policy_params
from .relation_records import RelationOpRecorder, node_snapshot
from .text import normalize_title

_UPDATE_PATCH_FIELDS = ("title", "body", "source_kind", "source_refs", "evidence", "type")
_QUERY_ROUND_ID_PATTERN = re.compile(r"[A-Za-z0-9_.:-]{1,128}")
_QUERY_ROUND_ID_ALLOWED_PATTERN = "^[A-Za-z0-9_.:-]{1,128}$"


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
        relation_ops: Any | None = None,
    ) -> None:
        self._engine = engine
        self._parameters = parameter_source
        self._evaluator = evaluator or evaluate_write
        self._audit = audit_log or GateAuditLog(engine.logs_dir, clock=engine.now_rfc3339)
        self._relation_ops = relation_ops
        self._relation_records = RelationOpRecorder(engine)
        self._p_rounds: dict[tuple[str, str], set[tuple[str, str]]] = {}

    @property
    def engine(self) -> MemoryEngine:
        return self._engine

    @property
    def audit_log(self) -> GateAuditLog:
        return self._audit

    @property
    def parameters(self) -> Any:
        return self._parameters

    @property
    def relation_ops(self) -> Any | None:
        return self._relation_ops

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
                    "source_kind": node.source_kind,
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

        decision = payload.get("duplicate_decision")
        action = receipt.get("chosen_action")
        if action == "merge":
            return self._save_merge(payload, receipt, decision, actor, op_id)
        if action == "keep" and receipt.get("keep_title"):
            # KU-PRD-C-5746: the new node must carry the distinguishable keep title.
            payload["title"] = receipt["keep_title"]

        signals: list[dict[str, Any]] = []
        if params.create_link_enabled and payload.get("edge_signals"):
            signals = validate_creation_signals(
                payload.get("edge_signals"),
                params,
                node=payload,
                node_exists=self._engine.nodes.exists,
            )

        # v5.1.2 KU-PRD-C-6030: a substantive save retires every active
        # same-scene/same-title term_shell to the saved card and rebinds the
        # title's term_keys in the SAME transaction as the card insert.  Any
        # failure rolls the whole batch back (no half-retired shells, dangling
        # edges or wrong index targets).  Substantive cards are never touched.
        from m1_memory_core.retrieval import normalize_term_title
        from ..terms.shell import active_same_title_shell_ids

        scene_value = payload.get("scene_id")
        title_value = payload.get("title")
        shell_ids = active_same_title_shell_ids(
            existing,
            scene_id=scene_value,
            normalized_title=normalize_title(title_value, params),
            normalize_title=lambda raw: normalize_title(raw, params),
        )
        new_card = self._node_create(payload)
        new_id = new_card.id
        if not isinstance(new_id, str) or not new_id:
            new_id = self._engine.id_factory.new("node")
            new_card = _dataclass_replace(new_card, id=new_id)
        node_evidence = [dict(item) for item in (payload.get("evidence") or ())]
        explicit_candidate = (
            decision.get("candidate_card_id")
            if isinstance(decision, Mapping) and action == "supersede"
            else None
        )
        explicit_evidence = (
            list(decision.get("evidence") or node_evidence)
            if isinstance(decision, Mapping) and action == "supersede"
            else node_evidence
        )

        # term_keys rebinding: only when a binding for this title already
        # exists, or when term_shell(s) for the title are being retired (they
        # are vocabulary shells and must resolve to the landing card).
        term_norm = ""
        term_row: Mapping[str, Any] | None = None
        if isinstance(scene_value, str) and scene_value.strip():
            traditional = False
            try:
                getter = getattr(self._parameters, "get_bool", None)
                if callable(getter):
                    traditional = bool(
                        getter("term_extract.normalize.traditional_simplified")
                    )
                else:
                    raw_get = getattr(self._parameters, "get", None)
                    if callable(raw_get):
                        traditional = bool(
                            raw_get("term_extract.normalize.traditional_simplified")
                        )
            except Exception:  # noqa: BLE001 - optional term normalization switch
                traditional = False
            term_norm = normalize_term_title(
                title_value,
                trim=params.title_trim,
                nfkc=params.title_nfkc,
                collapse_whitespace=params.title_collapse_whitespace,
                strip_trailing_punctuation=params.title_strip_trailing_punctuation,
                case_fold_latin=params.title_case_fold_latin,
                traditional_simplified=traditional,
            )
            if term_norm:
                term_row = self._engine.term_keys.get(scene_value, term_norm)
        rebind_term_keys = bool(term_norm) and (
            bool(shell_ids) or term_row is not None
        )

        ops: list[Any] = [NodeCreateOp(new_card)]
        if explicit_candidate is not None:
            ops.append(
                SupersedeCreateOp(
                    str(explicit_candidate), new_id, explicit_evidence, actor.id
                )
            )
        for shell_id in shell_ids:
            ops.append(
                SupersedeCreateOp(shell_id, new_id, node_evidence, actor.id)
            )
        if rebind_term_keys:
            ops.append(
                TermUpsertOp(
                    scene_id=str(scene_value),
                    normalized_title=term_norm,
                    node=_dataclass_replace(new_card, type=None),
                    preferred_node_id=new_id,
                )
            )

        tx = self._engine.submit_batch(ops, self._ctx(op_id, actor))
        values = list(tx.results)
        saved = values[0]
        cursor = 1
        explicit_edge = None
        if explicit_candidate is not None:
            explicit_edge = values[cursor]
            cursor += 1
        auto_supersede_edges: list[dict[str, Any]] = []
        for shell_id in shell_ids:
            shell_edge = values[cursor]
            cursor += 1
            auto_supersede_edges.append(
                {"edge_id": shell_edge.id, "from": shell_id, "to": saved.id}
            )
        term_rebind = values[cursor] if rebind_term_keys else None

        receipt["node_id"] = saved.id
        supersede_record: list[dict[str, Any]] = []
        if explicit_edge is not None:
            supersede_record.append(
                {
                    "edge_id": explicit_edge.id,
                    "from": explicit_candidate,
                    "to": saved.id,
                }
            )
        supersede_record.extend(auto_supersede_edges)
        if supersede_record:
            receipt["supersede_edges"] = supersede_record
        if shell_ids or term_rebind is not None:
            receipt["term_shell_retirement"] = {
                "shell_ids": list(shell_ids),
                "supersede_edges": auto_supersede_edges,
                "term_keys_rebound": bool(
                    term_rebind is not None
                    and isinstance(term_rebind, Mapping)
                    and term_rebind.get("node_id") == saved.id
                ),
                "term_key": term_rebind.get("term_key") if isinstance(term_rebind, Mapping) else None,
            }
        if explicit_edge is not None:
            receipt["relation_op_id"] = self._record_supersede_choice(
                decision, saved, explicit_edge, actor, op_id
            )
        elif isinstance(decision, Mapping) and action == "keep":
            receipt["relation_op_id"] = self._record_keep_choice(decision, saved, actor, op_id)
        if isinstance(decision, Mapping):
            self._record_choice(op_id, receipt, decision, actor)
        if signals:
            self._apply_creation_signals(saved.id, signals, params, actor=actor, operation_id=op_id)
        self._record_fail_open(op_id, receipt)
        return receipt

    # -------------------------------------------------------------- duplicate choices (5745/5746)
    @staticmethod
    def _bounded_basis(value: Any, fallback: str) -> str:
        text = value if isinstance(value, str) and value.strip() else fallback
        return text.strip()[:500]

    def _record_keep_choice(
        self,
        decision: Mapping[str, Any],
        saved: Any,
        actor: Actor,
        operation_id: str,
    ) -> str:
        old = self._engine.nodes.get(str(decision.get("candidate_card_id")))
        if old is None:
            raise PolicyError(NODE_NOT_FOUND_CODE, "keep 的旧节点不存在", details={"candidate_card_id": decision.get("candidate_card_id")})
        basis = self._bounded_basis(
            decision.get("reason"),
            f"显式保留：新标题《{saved.title}》与旧标题《{old.title}》区分并存",
        )
        old_snapshot = node_snapshot(old)
        new_snapshot = node_snapshot(saved)
        return self._relation_records.record(
            action="keep",
            actor_id=actor.id,
            source_node_ids=[old.id],
            target_node_ids=[saved.id],
            before_snapshot={"nodes": {old.id: old_snapshot}, "edges": []},
            after_snapshot={
                "nodes": {old.id: old_snapshot, saved.id: new_snapshot},
                "edges": [],
                "kept": True,
                "keep_title": saved.title,
            },
            operation_id=operation_id,
            evidence=[{"kind": "event", "event_id": f"duplicate_keep:{operation_id}"}],
            basis=basis,
            metadata={
                "chosen_action": "keep",
                "old_title": old.title,
                "keep_title": saved.title,
                "scene_id": saved.scene_id,
            },
            actor=actor,
        )

    def _record_supersede_choice(
        self,
        decision: Mapping[str, Any],
        saved: Any,
        edge: Any,
        actor: Actor,
        operation_id: str,
    ) -> str:
        old = self._engine.nodes.get(str(decision.get("candidate_card_id")))
        if old is None:
            raise PolicyError(NODE_NOT_FOUND_CODE, "supersede 的旧节点不存在", details={"candidate_card_id": decision.get("candidate_card_id")})
        basis = self._bounded_basis(
            decision.get("reason"),
            f"同标题显式替代：{old.title} -> {saved.title}",
        )
        return self._relation_records.record(
            action="supersede",
            actor_id=actor.id,
            source_node_ids=[old.id],
            target_node_ids=[saved.id],
            before_snapshot={"nodes": {old.id: node_snapshot(old)}, "edges": []},
            after_snapshot={
                "nodes": {saved.id: node_snapshot(saved)},
                "edges": [
                    {
                        "edge_id": edge.id,
                        "src_id": old.id,
                        "dst_id": saved.id,
                        "type": "supersede",
                        "state": "active",
                    }
                ],
            },
            operation_id=operation_id,
            evidence=[{"kind": "event", "event_id": f"supersede_choice:{operation_id}"}],
            basis=basis,
            metadata={
                "chosen_action": "supersede",
                "old_title": old.title,
                "new_title": saved.title,
                "scene_id": saved.scene_id,
            },
            actor=actor,
        )

    def _merge_blocked(
        self,
        receipt: Mapping[str, Any],
        reason_code: str,
        message: str,
        details: Mapping[str, Any] | None = None,
        *,
        stage: str = "pre_write_gate",
    ) -> dict[str, Any]:
        blocked = dict(receipt)
        findings = list(blocked.get("findings") or [])
        rule_id = "pre_write.same_title"
        finding = {
            "rule_id": rule_id,
            "stage": "pre_write_gate",
            "severity": "block",
            "reason_code": reason_code,
            "message": message,
            "suggestion": {"action": "merge_preview", "hint": "以 duplicate_decision.action=merge 调用取得 preview 与一次性 confirm_token，再携带 confirm=true、confirm_token、confirmed_by=user:<id> 重试"},
        }
        if details:
            finding["details"] = dict(details)
        findings.append(finding)
        blocked.update(
            {
                "decision": "blocked",
                "ok": False,
                "stage_reached": stage,
                "findings": findings,
                "node_id": None,
                "chosen_action": None,
                "error": {
                    "code": GATE_BLOCKED_CODE,
                    "message": message,
                    "details": {
                        "stage": stage,
                        "reason_code": reason_code,
                        "rule_id": rule_id,
                        "findings": findings,
                        **dict(details or {}),
                    },
                },
                "audit": {
                    "decision": "blocked",
                    "rule_ids": [rule_id],
                    "gate_error": None,
                    "warning_count": 0,
                },
            }
        )
        return blocked

    def _merge_failure_receipt(self, receipt: Mapping[str, Any], exc: BaseException) -> dict[str, Any]:
        code = getattr(exc, "code", None)
        message = getattr(exc, "message", None) or str(exc) or type(exc).__name__
        raw_details = getattr(exc, "details", None)
        details = dict(raw_details) if isinstance(raw_details, Mapping) else {}
        if code:
            details["engine_code"] = code
        mapping = {
            "E_RELATION_CONFIRMATION_REQUIRED": ("confirmation_required", "confirmation"),
            "E_RELATION_CONFIRM_TOKEN_INVALID": ("confirm_token_invalid", "confirmation"),
            "E_RELATION_CONFIRMATION_INVALID": ("confirm_token_invalid", "confirmation"),
            "E_RELATION_CONFIRMATION_CONFLICT": ("confirmation_conflict", "confirmation"),
        }
        reason_code, stage = mapping.get(str(code), ("merge_failed", "pre_write_gate"))
        return self._merge_blocked(receipt, reason_code, str(message), details, stage=stage)

    def _save_merge(
        self,
        payload: Mapping[str, Any],
        receipt: Mapping[str, Any],
        decision: Any,
        actor: Actor,
        operation_id: str,
    ) -> dict[str, Any]:
        """KU-PRD-C-5745/5747: save_memory merge goes through RelationOpsService only."""

        if not isinstance(decision, Mapping):
            return self._merge_blocked(receipt, "duplicate_decision_invalid", "merge 需要 duplicate_decision 对象")
        relation_ops = self._relation_ops
        if relation_ops is None:
            return self._merge_blocked(
                receipt,
                "relation_ops_unavailable",
                "merge 需要注入 RelationOpsService（T-1824 确认流）；未注入时零状态变更",
                {"capability": "relation_ops"},
            )
        same_ids = [
            str(candidate.get("card_id"))
            for candidate in (receipt.get("duplicate_candidates") or ())
            if candidate.get("reason") in ("same_title_body_similar", "same_title_body_differs")
        ]
        candidate_id = decision.get("candidate_card_id")
        if candidate_id not in same_ids:
            return self._merge_blocked(
                receipt,
                "duplicate_decision_invalid",
                "merge 的 candidate_card_id 不属于本次同标题候选",
                {"candidate_card_id": candidate_id, "same_title_ids": same_ids},
            )
        sources = same_ids
        basis = self._bounded_basis(
            decision.get("reason") or decision.get("merge_basis"),
            f"save_memory 同标题合并：将 {len(sources)} 张旧卡合并为新结果节点",
        )
        result: dict[str, Any] = {
            "title": payload.get("title") or "",
            "content": payload.get("body") or "",
        }
        if payload.get("type"):
            result["type"] = payload.get("type")
        if payload.get("source_refs"):
            result["source_refs"] = [dict(item) for item in payload.get("source_refs") or ()]
        if payload.get("evidence"):
            result["evidence"] = [dict(item) for item in payload.get("evidence") or ()]
        confirm = decision.get("confirm") is True
        token = decision.get("confirm_token")
        has_token = isinstance(token, str) and bool(token.strip())
        try:
            if confirm and has_token:
                out = relation_ops.apply_merge(
                    sources,
                    result,
                    basis,
                    confirm_token=token,
                    confirm=True,
                    confirmed_by=decision.get("confirmed_by"),
                    actor=actor,
                    scene_id=payload.get("scene_id"),
                    allow_single_source=True,
                )
            elif confirm and not has_token:
                return self._merge_blocked(
                    receipt,
                    "confirmation_required",
                    "merge 需要 preview 返回的一次性 confirm_token；零状态变更",
                    {"field": "confirm_token"},
                    stage="confirmation",
                )
            else:
                out = relation_ops.preview_merge(
                    sources,
                    result,
                    basis,
                    actor=actor,
                    scene_id=payload.get("scene_id"),
                    allow_single_source=True,
                )
        except Exception as exc:  # noqa: BLE001 - confirmation/storage errors become a zero-write receipt
            return self._merge_failure_receipt(receipt, exc)

        shaped = dict(receipt)
        shaped.update(out)
        shaped["decision"] = "allowed"
        shaped["ok"] = True
        shaped["node_id"] = None
        shaped["chosen_action"] = "merge"
        shaped["merge_sources"] = list(sources)
        if out.get("status") == "applied" and out.get("result_node_id"):
            retired = self._retire_shells_after_merge(
                payload, str(out["result_node_id"]), actor, operation_id
            )
            if retired is not None:
                shaped["term_shell_retirement"] = retired
        if out.get("status") == "preview":
            shaped["requires_confirmation"] = True
            shaped["persisted"] = False
        else:
            shaped["requires_confirmation"] = False
        return shaped

    def _retire_shells_after_merge(
        self,
        payload: Mapping[str, Any],
        result_node_id: str,
        actor: Actor,
        operation_id: str,
    ) -> dict[str, Any] | None:
        """Retire coexisting same-title term_shell nodes to a persisted merge result.

        v5.1.2 KU-PRD-C-6030.  The merge result card itself is created by
        RelationOpsService in its own transaction; this follow-up batch is
        all-or-nothing for the shell supersede edges + term_keys rebinding
        (only term_shell nodes are touched; substantive cards are never
        auto-retired here).
        """

        from m1_memory_core.retrieval import normalize_term_title
        from ..terms.shell import active_same_title_shell_ids

        params = self._params()
        shell_ids = active_same_title_shell_ids(
            self._existing_views(),
            scene_id=payload.get("scene_id"),
            normalized_title=normalize_title(payload.get("title"), params),
            normalize_title=lambda raw: normalize_title(raw, params),
        )
        scene_value = payload.get("scene_id")
        term_norm = ""
        term_row: Mapping[str, Any] | None = None
        if isinstance(scene_value, str) and scene_value.strip():
            traditional = False
            try:
                getter = getattr(self._parameters, "get_bool", None)
                if callable(getter):
                    traditional = bool(
                        getter("term_extract.normalize.traditional_simplified")
                    )
                else:
                    raw_get = getattr(self._parameters, "get", None)
                    if callable(raw_get):
                        traditional = bool(
                            raw_get("term_extract.normalize.traditional_simplified")
                        )
            except Exception:  # noqa: BLE001 - optional term normalization switch
                traditional = False
            term_norm = normalize_term_title(
                payload.get("title"),
                trim=params.title_trim,
                nfkc=params.title_nfkc,
                collapse_whitespace=params.title_collapse_whitespace,
                strip_trailing_punctuation=params.title_strip_trailing_punctuation,
                case_fold_latin=params.title_case_fold_latin,
                traditional_simplified=traditional,
            )
            if term_norm:
                term_row = self._engine.term_keys.get(scene_value, term_norm)
        if not shell_ids and term_row is None:
            return None
        evidence = [dict(item) for item in (payload.get("evidence") or ())]
        ops: list[Any] = [
            SupersedeCreateOp(shell_id, result_node_id, evidence, actor.id)
            for shell_id in shell_ids
        ]
        rebind = bool(term_norm) and (bool(shell_ids) or term_row is not None)
        if rebind:
            ops.append(
                TermUpsertOp(
                    scene_id=str(scene_value),
                    normalized_title=term_norm,
                    node=_dataclass_replace(self._node_create(payload), type=None),
                    preferred_node_id=result_node_id,
                )
            )
        if not ops:
            return None
        tx = self._engine.submit_batch(ops, self._ctx(operation_id, actor))
        values = list(tx.results)
        edges: list[dict[str, Any]] = []
        cursor = 0
        for shell_id in shell_ids:
            edge = values[cursor]
            cursor += 1
            edges.append({"edge_id": edge.id, "from": shell_id, "to": result_node_id})
        term_rebind = values[cursor] if rebind else None
        return {
            "shell_ids": list(shell_ids),
            "supersede_edges": edges,
            "term_keys_rebound": bool(
                term_rebind is not None
                and isinstance(term_rebind, Mapping)
                and term_rebind.get("node_id") == result_node_id
            ),
            "term_key": term_rebind.get("term_key")
            if isinstance(term_rebind, Mapping)
            else None,
        }

    def update(
        self,
        node_id: str,
        patch: Mapping[str, Any],
        *,
        expected_revision: int,
        actor: Actor,
        operation_id: str | None = None,
        duplicate_decision: Any = None,
    ) -> dict[str, Any]:
        if duplicate_decision is not None:
            action = (
                duplicate_decision.get("action")
                if isinstance(duplicate_decision, Mapping)
                else None
            )
            # KU-PRD-C-5745: the same-title three-way choice (merge / supersede /
            # keep) belongs to the active save path only. update_memory is in-place
            # revision (same node id, no new node / supersede edge / archive) and
            # must reject every duplicate_decision action with zero state change
            # rather than accepting it and silently editing the node in place.
            raise PolicyError(
                WRITE_REQUEST_INVALID_CODE,
                "update_memory 仅做原地修订，不接受 duplicate_decision；"
                "同标题三选一（merge/supersede/keep）仅用于 save_memory 存卡路径，"
                "如需合并/替代/并存请用 save_memory 新建节点并提交 duplicate_decision",
                details={
                    "field": "duplicate_decision",
                    "action": action,
                    "suggested_tool": "save_memory",
                    "reason": "update_is_in_place_revision_only",
                },
            )
        op_id = operation_id or self._engine.id_factory.new("op")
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
        self._record_fail_open(op_id, receipt)
        return receipt

    def retrieval_word_upsert(
        self,
        request: Mapping[str, Any],
        *,
        actor: Actor,
        operation_id: str | None = None,
    ) -> dict[str, Any]:
        """v5.1 compatibility entry: delegate term extraction to the terms service."""

        from ..terms.service import TermExtractionService

        service = TermExtractionService(self._engine, self._parameters, write_service=self)
        return service.get_or_create_term_request(request, actor=actor, operation_id=operation_id)

    def upsert_term_node(
        self,
        request: Mapping[str, Any],
        *,
        normalized_title: str,
        preferred_node_id: str | None = None,
        actor: Actor,
        operation_id: str | None = None,
    ) -> dict[str, Any]:
        """Gate + atomic term_keys get-or-create through the M1 TermUpsertOp.

        The gate keeps the retrieval path semantics (no three-choice duplicate
        prompt for the same-scene/same-word reuse, empty body only legal with a
        retrieval event source).  The actual lookup + insert happens inside the
        single writer transaction so concurrent identical requests return one id.
        """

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
        scene_id = payload.get("scene_id")
        op = TermUpsertOp(
            scene_id="" if scene_id is None else str(scene_id),
            normalized_title=normalized_title,
            node=self._node_create(payload),
            preferred_node_id=preferred_node_id,
        )
        result = self._engine.submit(op, self._ctx(op_id, actor)).first
        receipt["node_id"] = result["node_id"]
        receipt["created"] = bool(result["created"])
        receipt["reused"] = bool(result["reused"])
        receipt["normalized_title"] = result["normalized_title"]
        receipt["term_key"] = result["term_key"]
        receipt["source_refs_added"] = int(result["source_refs_added"])
        receipt["term"] = {
            "scene_id": result["scene_id"],
            "normalized_title": result["normalized_title"],
            "via": result["via"],
            "created": bool(result["created"]),
            "reused": bool(result["reused"]),
        }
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
        """v5.1: delegate to the ledger-first T1–T7 FeedbackPolicyService.

        Kept as a compatibility entry for M2 callers / facade wiring; the returned dict
        carries the legacy keys (actions/created_edges/edges_strengthened/edges_weakened/
        nodes_touched/sets) plus the new tier/ledger/receipt fields.
        """

        from ..forgetting.service import ForgettingService

        # v5.1 production path: the forgetting service extends the T1–T7
        # feedback policy with the silent-zero conversion appended inside the
        # same feedback transaction (KU-PRD-C-5706/5707).
        service = ForgettingService(self._engine, self._parameters)
        return service.apply_feedback(feedback_event, actor=actor, operation_id=operation_id)

    def peek_feedback_duplicate(self, feedback_event: Mapping[str, Any]) -> dict[str, Any] | None:
        """Read-only persistent idempotency lookup for M4 rate-limit ordering."""

        from ..feedback.service import FeedbackPolicyService

        service = FeedbackPolicyService(self._engine, self._parameters)
        return service.peek_duplicate(feedback_event)

    def apply_retrieval_p_links(
        self,
        query_id: str,
        node_pairs: Sequence[Sequence[str]],
        *,
        actor: Actor,
        operation_id: str | None = None,
        source: str = "co_retrieval",
        query_round_id: str | None = None,
        result_node_ids: Sequence[str] | None = None,
        query_term_node_ids: Sequence[str] | None = None,
    ) -> dict[str, Any]:
        if query_round_id is not None and (
            not isinstance(query_round_id, str)
            or _QUERY_ROUND_ID_PATTERN.fullmatch(query_round_id) is None
        ):
            raise PolicyError(
                EDGE_VALIDATION_CODE,
                "query_round_id must match ^[A-Za-z0-9_.:-]{1,128}$",
                details={
                    "field": "query_round_id",
                    "allowed_pattern": _QUERY_ROUND_ID_ALLOWED_PATTERN,
                },
            )
        op_id = operation_id or self._engine.id_factory.new("op")
        params = self._params()
        from ..feedback.p_links import P_SOURCE_DESCRIPTIONS, p_link_evidence

        if source not in P_SOURCE_DESCRIPTIONS:
            raise PolicyError(
                EDGE_VALIDATION_CODE,
                f"unknown P source: {source}",
                details={"source": source, "allowed": sorted(P_SOURCE_DESCRIPTIONS)},
            )
        evidence = p_link_evidence(query_id, source=source, query_round_id=query_round_id)
        result_set = set(result_node_ids or ())
        term_set = set(query_term_node_ids) if query_term_node_ids is not None else None
        if source in ("query_term_strongest_result", "damped_strongest_path_endpoints"):
            if not result_set or not term_set:
                raise PolicyError(
                    EDGE_VALIDATION_CODE,
                    f"P source {source} 需要 result_node_ids 与 query_term_node_ids（保证只连查询侧与最强结果/路径首尾，不出现结果互连）",
                    details={
                        "source": source,
                        "reason": "p_source_requires_result_and_term_sets",
                    },
                )
        round_key = (query_id.strip(), query_round_id) if query_round_id is not None else None
        if round_key is not None:
            if len(self._p_rounds) > 4096:
                self._p_rounds.clear()
            seen_round = self._p_rounds.setdefault(round_key, set())
        else:
            seen_round = set()
        seen_this_call: set[tuple[str, str]] = set()
        step_p = params.channel_step("P")
        deduped = 0
        skipped: list[dict[str, Any]] = []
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
            canonical = (a_id, b_id) if a_id < b_id else (b_id, a_id)
            if canonical in seen_this_call or canonical in seen_round:
                deduped += 1
                continue
            if result_set and a_id in result_set and b_id in result_set:
                skipped.append({"pair": [a_id, b_id], "reason": "result_nodes_not_interlinked"})
                continue
            if result_set and term_set is not None:
                touches_result = a_id in result_set or b_id in result_set
                if not touches_result:
                    skipped.append({"pair": [a_id, b_id], "reason": "not_strongest_result_pair"})
                    continue
                if not ((a_id in term_set and b_id in result_set) or (b_id in term_set and a_id in result_set)):
                    skipped.append({"pair": [a_id, b_id], "reason": "result_nodes_not_interlinked"})
                    continue
            seen_this_call.add(canonical)
            # One storage transaction performs the persistent ledger lookup,
            # related-edge get/create, P step/cap calculation, delta append and
            # snapshot update.  SQLite's write lock makes this read-check-write
            # unit atomic across threads, engines and processes; the in-memory
            # cache below is now only a fast-path accelerator.
            outcome = self._engine.edges.apply_retrieval_p_link(
                a_id,
                b_id,
                query_id=query_id,
                query_round_id=query_round_id,
                evidence=evidence,
                step=step_p,
                actor=actor,
                ctx=self._ctx(op_id, actor),
            )
            status = outcome.get("status")
            if status == "deduped":
                seen_round.add(canonical)
                deduped += 1
                continue
            if status == "noop":
                seen_round.add(canonical)
                noops += 1
                continue
            if status not in ("created", "strengthened"):
                raise RuntimeError(f"unexpected retrieval P link status: {status!r}")
            seen_round.add(canonical)
            created = status == "created"
            if created:
                links_created += 1
            else:
                links_strengthened += 1
            executed.append(
                {
                    "edge_id": outcome["edge_id"],
                    "channel": "P",
                    "direction": "+",
                    "magnitude": outcome["magnitude"],
                    "next": outcome["next"],
                    "created": created,
                }
            )
        return {
            "query_id": query_id,
            "links_created": links_created,
            "links_strengthened": links_strengthened,
            "noops": noops,
            "actions": executed,
            "source": source,
            "query_round_id": query_round_id,
            "deduped": deduped,
            "skipped": skipped,
        }

    def _round_pair_recorded(
        self,
        edge_id: str,
        query_id: str,
        query_round_id: str,
    ) -> bool:
        """Return whether this exact round already recorded a P delta on the edge.

        Structured observation fields are compared for exact equality. Legacy
        note-only observations fall back to an exact ``query_round_id=<round>``
        token in ``note.split("; ")``; note substrings/prefixes never match.
        """

        qid = query_id.strip()
        for event in self._engine.ledger.read_events(edge_id, view="all"):
            if event.kind != "related_delta" or event.actor_kind != "P":
                continue
            evidence = tuple(event.evidence or ())
            has_event = any(
                isinstance(item, Mapping)
                and item.get("kind") == "event"
                and item.get("event_id") == qid
                for item in evidence
            )
            if not has_event:
                continue
            round_match = False
            for item in evidence:
                if not isinstance(item, Mapping) or item.get("kind") != "observation":
                    continue
                if "query_round_id" in item:
                    if (
                        item.get("query_round_id") == query_round_id
                        and item.get("query_id") == qid
                    ):
                        round_match = True
                        break
                else:
                    tokens = str(item.get("note") or "").split("; ")
                    if f"query_round_id={query_round_id}" in tokens:
                        round_match = True
                        break
            if round_match:
                return True
        return False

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
