"""Pure write-gate evaluation: four ordered stages, external level mapping, receipts."""

from __future__ import annotations

import re
from typing import Any, Mapping, Sequence

from .duplicates import (
    apply_duplicate_decision,
    build_duplicate_summary,
    classify_candidates,
    public_candidate,
    resolve_keep_title,
)
from .params import PolicyParams
from .text import is_anchor_id, normalize_title, view_get
from .validation import has_event_source, is_non_empty_str, validate_evidence_list, validate_source_ref

_MISSING = object()

# Fallback field paths for rules that do not attach explicit field-level issues.
_RULE_FIELD = {
    "title_missing": "title",
    "title_too_long": "title",
    "title_too_short": "title",
    "title_generic": "title",
    "body_too_long": "body",
    "reference_text_equals_body": "body",
    "granularity_multiple_units": "body",
    "empty_shell_without_source": "body",
    "body_equals_title": "body",
    "body_too_short": "body",
    "body_placeholder": "body",
    "source_missing": "source_refs",
    "source_invalid": "source_refs",
    "evidence_missing": "evidence",
    "evidence_invalid": "evidence",
    "retrieval_source_missing": "source_refs",
    "exact_duplicate": "title",
    "same_title_decision_required": "duplicate_decision",
    "same_title_decision_invalid": "duplicate_decision",
    "duplicate_decision_invalid": "duplicate_decision",
    "near_title_similar": "title",
    "cross_scene_same_title": "title",
}

# Rule metadata mirrors the frozen contract appendix (stage/order/reasons/suggestion action).
# Levels for configurable rules are never stored here; they are read from PolicyParams.
RULE_SPECS: tuple[dict[str, Any], ...] = (
    {
        "rule_id": "write.title_present",
        "stage": "write_gate",
        "hard_rule": True,
        "reason_codes": ("title_missing",),
        "suggestion_action": "rewrite",
    },
    {
        "rule_id": "write.title_length",
        "stage": "write_gate",
        "hard_rule": True,
        "reason_codes": ("title_too_long",),
        "suggestion_action": "rewrite",
    },
    {
        "rule_id": "write.title_specific",
        "stage": "write_gate",
        "hard_rule": False,
        "reason_codes": ("title_too_short", "title_generic"),
        "suggestion_action": "rewrite",
    },
    {
        "rule_id": "write.body_length",
        "stage": "write_gate",
        "hard_rule": True,
        "reason_codes": ("body_too_long",),
        "suggestion_action": "split",
    },
    {
        "rule_id": "write.reference_text_not_body",
        "stage": "write_gate",
        "hard_rule": True,
        "reason_codes": ("reference_text_equals_body",),
        "suggestion_action": "rewrite",
    },
    {
        "rule_id": "write.granularity",
        "stage": "write_gate",
        "hard_rule": False,
        "reason_codes": ("granularity_multiple_units",),
        "suggestion_action": "split",
    },
    {
        "rule_id": "quality.empty_shell",
        "stage": "quality_gate",
        "hard_rule": True,
        "reason_codes": ("empty_shell_without_source",),
        "suggestion_action": "add_source",
    },
    {
        "rule_id": "quality.body_equals_title",
        "stage": "quality_gate",
        "hard_rule": False,
        "reason_codes": ("body_equals_title",),
        "suggestion_action": "rewrite",
    },
    {
        "rule_id": "quality.body_too_short",
        "stage": "quality_gate",
        "hard_rule": False,
        "reason_codes": ("body_too_short",),
        "suggestion_action": "rewrite",
    },
    {
        "rule_id": "quality.body_placeholder",
        "stage": "quality_gate",
        "hard_rule": False,
        "reason_codes": ("body_placeholder",),
        "suggestion_action": "rewrite",
    },
    {
        "rule_id": "source.required",
        "stage": "source_required",
        "hard_rule": True,
        "reason_codes": ("source_missing", "source_invalid"),
        "suggestion_action": "add_source",
    },
    {
        "rule_id": "source.evidence_required",
        "stage": "source_required",
        "hard_rule": True,
        "reason_codes": ("evidence_missing", "evidence_invalid"),
        "suggestion_action": "add_source",
    },
    {
        "rule_id": "source.retrieval_event_required",
        "stage": "source_required",
        "hard_rule": True,
        "reason_codes": ("retrieval_source_missing",),
        "suggestion_action": "add_source",
    },
    {
        "rule_id": "pre_write.exact_duplicate",
        "stage": "pre_write_gate",
        "hard_rule": False,
        "reason_codes": ("exact_duplicate",),
        "suggestion_action": "update_existing",
    },
    {
        "rule_id": "pre_write.same_title",
        "stage": "pre_write_gate",
        "hard_rule": False,
        "reason_codes": (
            "same_title_decision_required",
            "same_title_decision_invalid",
            "duplicate_decision_invalid",
            "merge_not_available_in_v1",
        ),
        "suggestion_action": "choose_duplicate_action",
    },
    {
        "rule_id": "pre_write.near_title",
        "stage": "pre_write_gate",
        "hard_rule": False,
        "reason_codes": ("near_title_similar", "cross_scene_same_title"),
        "suggestion_action": None,
    },
)

RULE_STAGE = {spec["rule_id"]: spec["stage"] for spec in RULE_SPECS}
STAGE_ORDER = ("write_gate", "quality_gate", "source_required", "pre_write_gate")


def _suggestion(action: str, hint: str, extra: Mapping[str, Any] | None = None) -> dict[str, Any]:
    result: dict[str, Any] = {"action": action, "hint": hint}
    if extra:
        result.update(extra)
    return result


def _finding(
    rule_id: str,
    severity: str,
    reason_code: str,
    message: str,
    *,
    suggestion: Mapping[str, Any] | None = None,
    existing_node_id: str | None = None,
    details: Mapping[str, Any] | None = None,
    extra: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    result: dict[str, Any] = {
        "rule_id": rule_id,
        "stage": RULE_STAGE[rule_id],
        "severity": severity,
        "reason_code": reason_code,
        "message": message,
        "suggestion": dict(suggestion) if suggestion is not None else None,
    }
    if existing_node_id is not None:
        result["existing_node_id"] = existing_node_id
    if details:
        result["details"] = dict(details)
    if extra:
        result.update(extra)
    return result


def _rule_finding(
    rule_id: str,
    reason_code: str,
    message: str,
    params: PolicyParams,
    *,
    suggestion: Mapping[str, Any] | None = None,
    existing_node_id: str | None = None,
    details: Mapping[str, Any] | None = None,
    extra: Mapping[str, Any] | None = None,
) -> dict[str, Any] | None:
    level = params.level_for(rule_id)
    if level == "off":
        return None
    return _finding(
        rule_id,
        level,
        reason_code,
        message,
        suggestion=suggestion,
        existing_node_id=existing_node_id,
        details=details,
        extra=extra,
    )


def _forced_block(
    rule_id: str,
    reason_code: str,
    message: str,
    *,
    suggestion: Mapping[str, Any] | None = None,
    details: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    return _finding(
        rule_id,
        "block",
        reason_code,
        message,
        suggestion=suggestion,
        details=details,
    )


def _unique_rule_ids(findings: Sequence[Mapping[str, Any]]) -> list[str]:
    seen: list[str] = []
    for item in findings:
        rule_id = item.get("rule_id")
        if rule_id not in seen:
            seen.append(rule_id)
    return seen


def _finding_issues(finding: Mapping[str, Any]) -> list[dict[str, Any]]:
    """Concrete issues of one finding (explicit details.issues or a reason fallback)."""

    explicit = None
    details = finding.get("details")
    if isinstance(details, Mapping):
        raw = details.get("issues")
        if isinstance(raw, list) and raw:
            explicit = [dict(item) for item in raw if isinstance(item, Mapping)]
    if explicit:
        return explicit
    reason = str(finding.get("reason_code") or "gate_blocked")
    field = None
    if isinstance(details, Mapping) and isinstance(details.get("field"), str):
        field = details["field"]
    if not field:
        field = _RULE_FIELD.get(reason, "body")
    return [{"code": reason, "path": field, "message": str(finding.get("message") or "")}]


def _all_blocking_issues(findings: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    issues: list[dict[str, Any]] = []
    for finding in findings:
        if finding.get("severity") != "block":
            continue
        issues.extend(_finding_issues(finding))
    return issues


def _blocked_receipt(state: dict[str, Any], stage: str, blocking: Mapping[str, Any]) -> dict[str, Any]:
    findings = list(state["findings"])
    candidates = list(state["duplicate_candidates"])
    existing_node_id = state["existing_node_id"]
    summary = state.get("duplicate_summary")
    block_issues = _all_blocking_issues(findings)
    details: dict[str, Any] = {
        "stage": stage,
        "reason_code": blocking.get("reason_code"),
        "rule_id": blocking.get("rule_id"),
        "existing_node_id": existing_node_id,
        "suggestion": blocking.get("suggestion"),
        "findings": findings,
        "duplicate_candidates": candidates,
        "duplicate_summary": summary,
        "needs_review": bool(state.get("needs_review", False)),
        "same_title_count": int(state.get("same_title_count", 0)),
    }
    if isinstance(blocking.get("details"), Mapping):
        for key, value in blocking["details"].items():
            details.setdefault(key, value)
    # v5.1.2 KU-PRD-C-6031: aggregate every blocking issue (cross-rule) with its
    # precise JSON path while keeping the legacy reason_code/findings/field shape.
    details["issues"] = block_issues
    if block_issues:
        details["sub_reason"] = block_issues[0].get("code")
    else:
        details.setdefault("sub_reason", blocking.get("reason_code"))
    if not isinstance(details.get("field"), str) or not details.get("field"):
        if block_issues:
            first_issue = block_issues[0]
            path = first_issue.get("path") if isinstance(first_issue, Mapping) else None
            details["field"] = path if isinstance(path, str) and path else "body"
        else:
            details["field"] = _RULE_FIELD.get(str(blocking.get("reason_code") or ""), "body")
    message = str(blocking.get("message", "写入被门禁拦截"))
    if len(block_issues) > 1:
        message = f"{message}；另有 {len(block_issues) - 1} 项问题"
    return {
        "decision": "blocked",
        "ok": False,
        "stage_reached": stage,
        "findings": findings,
        "warnings": [],
        "duplicate_candidates": candidates,
        "duplicate_summary": summary,
        "needs_review": bool(state.get("needs_review", False)),
        "same_title_count": int(state.get("same_title_count", 0)),
        "requires_choice": bool(state["requires_choice"]),
        "allowed_actions": list(state["allowed_actions"]),
        "chosen_action": None,
        "existing_node_id": existing_node_id,
        "node_id": None,
        "error": {
            "code": "E_CARD_GATE_BLOCKED",
            "message": message,
            "details": details,
        },
        "audit": {
            "decision": "blocked",
            "rule_ids": _unique_rule_ids(findings),
            "gate_error": None,
            "warning_count": 0,
        },
    }


def _allowed_receipt(state: dict[str, Any], chosen_action: str | None) -> dict[str, Any]:
    findings = list(state["findings"])
    has_warning = any(item.get("severity") == "warn" for item in findings)
    decision = "allowed_with_warnings" if has_warning else "allowed"
    receipt = {
        "decision": decision,
        "ok": True,
        "stage_reached": "persisted",
        "findings": findings,
        "warnings": [],
        "duplicate_candidates": list(state["duplicate_candidates"]),
        "duplicate_summary": state.get("duplicate_summary"),
        "needs_review": bool(state.get("needs_review", False)),
        "same_title_count": int(state.get("same_title_count", 0)),
        "requires_choice": bool(state["requires_choice"]),
        "allowed_actions": list(state["allowed_actions"]),
        "chosen_action": chosen_action,
        "existing_node_id": state["existing_node_id"],
        "node_id": state["node_id"],
        "error": None,
        "audit": {
            "decision": decision,
            "rule_ids": _unique_rule_ids(findings),
            "gate_error": None,
            "warning_count": 0,
        },
    }
    if state.get("keep_title"):
        receipt["keep_title"] = state["keep_title"]
    return receipt


def _first_block(findings: Sequence[Mapping[str, Any]], stage: str) -> Mapping[str, Any] | None:
    for item in findings:
        if item.get("stage") == stage and item.get("severity") == "block":
            return item
    return None


def _granularity_units(body: str, params: PolicyParams) -> list[str]:
    delimiters = [item for item in params.granularity_delimiters if isinstance(item, str) and item]
    if delimiters:
        pattern = "|".join(re.escape(item) for item in delimiters)
        pieces = re.split(pattern, body)
    else:
        pieces = [body]
    return [piece.strip() for piece in pieces if len(piece.strip()) >= params.granularity_min_unit_chars]


def evaluate_write(
    request: Mapping[str, Any],
    existing: Sequence[Any],
    params: PolicyParams,
) -> dict[str, Any]:
    """Pure four-stage gate evaluation returning the frozen WriteGateReceipt shape."""

    path = request.get("path") or "save"
    is_retrieval = path == "retrieval_word_upsert"
    is_save = path == "save"
    req_id = request.get("id")
    anchor_subject = is_anchor_id(req_id)
    state: dict[str, Any] = {
        "findings": [],
        "duplicate_candidates": [],
        "requires_choice": False,
        "allowed_actions": [],
        "existing_node_id": None,
        "node_id": req_id if isinstance(req_id, str) and req_id else None,
        "needs_review": False,
        "same_title_count": 0,
        "duplicate_summary": None,
        "keep_title": None,
    }

    def add(finding: dict[str, Any] | None) -> None:
        if finding is not None:
            state["findings"].append(finding)

    title_raw = view_get(request, "title", "")
    title_text = "" if title_raw is None else str(title_raw)
    title_trim = title_text.strip()
    title_len = len(title_trim)
    body_raw = view_get(request, "body", "")
    body_text = "" if body_raw is None else str(body_raw)
    body_trim = body_text.strip()
    source_kind_norm = str(view_get(request, "source_kind", "") or "").strip().lower()
    source_refs = view_get(request, "source_refs")
    evidence = view_get(request, "evidence")
    legal_empty = body_trim == "" and source_kind_norm == "retrieval_event" and has_event_source(source_refs)

    # Stage 1: write_gate (format + granularity)
    add(
        _rule_finding(
            "write.title_present",
            "title_missing",
            "标题为空",
            params,
            suggestion=_suggestion("rewrite", "补充含具体内容的标题"),
        )
        if title_trim == ""
        else None
    )
    if title_len > params.title_max_chars:
        add(
            _rule_finding(
                "write.title_length",
                "title_too_long",
                "标题超长，不静默截断",
                params,
                suggestion=_suggestion("rewrite", "压缩标题到上限内，不静默截断", {"max_chars": params.title_max_chars}),
                details={"max_chars": params.title_max_chars, "length": title_len},
                extra={"max_chars": params.title_max_chars},
            )
        )
    if not is_retrieval and title_len > 0:
        if title_len < params.title_min_chars:
            add(
                _rule_finding(
                    "write.title_specific",
                    "title_too_short",
                    "标题过短/空泛",
                    params,
                    suggestion=_suggestion("rewrite", "写出具体对象与判断/动作/结果"),
                    details={"min_chars": params.title_min_chars},
                    extra={"min_chars": params.title_min_chars},
                )
            )
        else:
            generic = {normalize_title(item, params) for item in params.generic_titles}
            if normalize_title(title_trim, params) in generic:
                add(
                    _rule_finding(
                        "write.title_specific",
                        "title_generic",
                        "标题为空泛词",
                        params,
                        suggestion=_suggestion("rewrite", "标题须含具体内容"),
                    )
                )
    if not is_retrieval and len(body_text) > params.body_max_chars:
        add(
            _rule_finding(
                "write.body_length",
                "body_too_long",
                "正文超长，不静默截断",
                params,
                suggestion=_suggestion("split", "拆分或重写，不静默截断", {"max_chars": params.body_max_chars}),
                details={"max_chars": params.body_max_chars, "length": len(body_text)},
                extra={"max_chars": params.body_max_chars},
            )
        )
    reference_text = view_get(request, "reference_text")
    if not is_retrieval and is_non_empty_str(reference_text) and body_text == reference_text:
        add(
            _rule_finding(
                "write.reference_text_not_body",
                "reference_text_equals_body",
                "正文不得等于参考原文",
                params,
                suggestion=_suggestion("rewrite", "正文写成可判断言"),
            )
        )
    if not is_retrieval and body_trim != "":
        units = _granularity_units(body_trim, params)
        if len(units) > params.granularity_max_units:
            add(
                _rule_finding(
                    "write.granularity",
                    "granularity_multiple_units",
                    "疑似包含多个独立事实",
                    params,
                    suggestion=_suggestion("split", "一条记忆只装一个可独立检索的事实/结论（出现另一件事才拆）"),
                    details={"units": len(units), "max_units": params.granularity_max_units},
                    extra={"units": len(units)},
                )
            )
    blocking = _first_block(state["findings"], "write_gate")
    if blocking is not None:
        return _blocked_receipt(state, "write_gate", blocking)

    # Stage 2: quality_gate (empty shell + low quality)
    if body_trim == "" and not legal_empty:
        add(
            _rule_finding(
                "quality.empty_shell",
                "empty_shell_without_source",
                "禁止预建无来源空壳",
                params,
                suggestion=_suggestion("add_source", "补齐正文与可解析来源；仅检索抽词词节点可空正文且须事件来源"),
            )
        )
    if not is_retrieval and body_trim != "":
        body_normalized = normalize_title(body_trim, params)
        title_normalized = normalize_title(title_trim, params)
        if body_normalized == title_normalized:
            add(
                _rule_finding(
                    "quality.body_equals_title",
                    "body_equals_title",
                    "正文与标题相同",
                    params,
                    suggestion=_suggestion("rewrite", "写出断言正文"),
                )
            )
        if len(body_trim) < params.low_quality_min_body_chars:
            add(
                _rule_finding(
                    "quality.body_too_short",
                    "body_too_short",
                    "正文过短",
                    params,
                    suggestion=_suggestion("rewrite", "补足断言正文"),
                    details={"min_chars": params.low_quality_min_body_chars},
                    extra={"min_chars": params.low_quality_min_body_chars},
                )
            )
        placeholders = {normalize_title(item, params) for item in params.placeholder_bodies}
        if body_normalized in placeholders:
            add(
                _rule_finding(
                    "quality.body_placeholder",
                    "body_placeholder",
                    "正文是占位词",
                    params,
                    suggestion=_suggestion("rewrite", "替换占位内容"),
                )
            )
    blocking = _first_block(state["findings"], "quality_gate")
    if blocking is not None:
        return _blocked_receipt(state, "quality_gate", blocking)

    # Stage 3: source_required (parseable SourceRef / EvidenceItem)
    source_missing = not isinstance(source_refs, (list, tuple)) or len(source_refs) < 1
    # KU-PRD-C-6000: note_taking.require_source=false relaxes source/evidence
    # requirements only for proactive agent writes; user-direct saves stay strict.
    allow_no_source = (
        not params.note_taking_require_source
        and source_kind_norm == "agent"
        and source_missing
    )
    if source_missing and not allow_no_source:
        source_issue = {
            "code": "missing_or_empty",
            "path": "source_refs",
            "message": "缺少来源 source_refs：source_refs 缺失或为空数组",
        }
        add(
            _rule_finding(
                "source.required",
                "source_missing",
                source_issue["message"],
                params,
                suggestion=_suggestion("add_source", "补充可解析 source_refs"),
                details={
                    "field": "source_refs",
                    "sub_reason": source_issue["code"],
                    "issues": [source_issue],
                },
            )
        )
    elif isinstance(source_refs, (list, tuple)):
        ref_issues: list[dict[str, Any]] = []
        for ref_index, item in enumerate(source_refs):
            ref_issues.extend(validate_source_ref(item, f"source_refs[{ref_index}]"))
        if ref_issues:
            first_ref = ref_issues[0]
            add(
                _rule_finding(
                    "source.required",
                    "source_invalid",
                    f"来源不可解析：{first_ref.get('message') or 'SourceRef 非法'}",
                    params,
                    suggestion=_suggestion("add_source", "按 SourceRef 结构修正来源"),
                    details={
                        "field": "source_refs",
                        "sub_reason": first_ref.get("code"),
                        "issues": ref_issues,
                    },
                )
            )
    evidence_provided = False
    if isinstance(request, Mapping):
        evidence_provided = "evidence" in request
        raw_evidence = request.get("evidence", _MISSING)
    else:
        raw_evidence = getattr(request, "evidence", _MISSING)
        evidence_provided = raw_evidence is not _MISSING
    ev = validate_evidence_list(
        None if raw_evidence is _MISSING else raw_evidence,
        reference_text,
        provided=evidence_provided,
    )
    if ev["state"] == "missing":
        if not allow_no_source:
            first_ev = ev["issues"][0]
            add(
                _rule_finding(
                    "source.evidence_required",
                    "evidence_missing",
                    "缺少证据 evidence：evidence 缺失或为空数组",
                    params,
                    suggestion=_suggestion("add_source", "补充合法 EvidenceItem"),
                    details={
                        "field": "evidence",
                        "sub_reason": first_ev.get("code"),
                        "issues": ev["issues"],
                    },
                )
            )
    elif ev["state"] == "invalid":
        first_ev = ev["issues"][0]
        add(
            _rule_finding(
                "source.evidence_required",
                "evidence_invalid",
                f"证据不可解析：{first_ev.get('message') or 'EvidenceItem 非法'}",
                params,
                suggestion=_suggestion("add_source", "按 EvidenceItem 结构修正证据"),
                details={
                    "field": "evidence",
                    "sub_reason": first_ev.get("code"),
                    "issues": ev["issues"],
                },
            )
        )
    if source_kind_norm == "retrieval_event" and not has_event_source(source_refs):
        event_issue = {
            "code": "retrieval_source_missing",
            "path": "source_refs",
            "message": "抽词词节点缺少检索事件来源（需 {kind:'event', event_id}）",
        }
        add(
            _rule_finding(
                "source.retrieval_event_required",
                "retrieval_source_missing",
                event_issue["message"],
                params,
                suggestion=_suggestion("add_source", "补充 {kind:'event', event_id} 抽词/检索来源"),
                details={
                    "field": "source_refs",
                    "sub_reason": event_issue["code"],
                    "issues": [event_issue],
                },
            )
        )
    blocking = _first_block(state["findings"], "source_required")
    if blocking is not None:
        return _blocked_receipt(state, "source_required", blocking)

    # Stage 4: pre_write_gate (exact / same_title / near_title)
    chosen_action: str | None = None
    if not is_retrieval and not anchor_subject:
        internal = classify_candidates(request, existing, params)
        state["duplicate_candidates"] = [public_candidate(item) for item in internal]
        exact = [item for item in internal if item["_category"] == "exact"]
        same = [item for item in internal if item["_category"] == "same_title"]
        near = [item for item in internal if item["_category"] == "near_title"]
        summary = build_duplicate_summary(request, internal)
        state["duplicate_summary"] = summary
        state["needs_review"] = bool(summary["needs_review"])
        state["same_title_count"] = len(same)
        # KU-PRD-C-5745: the same-title three-way choice belongs to the active
        # save path only. Non-save paths (update_memory in-place revision) never
        # enter it and never accept a duplicate_decision.
        if not is_save and request.get("duplicate_decision") is not None:
            decision = request.get("duplicate_decision")
            block_message = (
                "duplicate_decision（同标题三选一）仅用于 save_memory 存卡；"
                "update_memory 仅原地修订，不接受该字段"
            )
            add(
                _forced_block(
                    "pre_write.same_title",
                    "duplicate_decision_invalid",
                    block_message,
                    suggestion=_suggestion(
                        "use_save_memory",
                        "update_memory 请移除 duplicate_decision；如需 merge/supersede/keep 请用 save_memory 新建节点提交",
                    ),
                    details={
                        "field": "duplicate_decision",
                        "path": path,
                        "action": decision.get("action") if isinstance(decision, Mapping) else None,
                        "suggested_tool": "save_memory",
                        "reason": "duplicate_decision_only_for_save",
                        "sub_reason": "duplicate_decision_only_for_save",
                        "issues": [
                            {
                                "code": "duplicate_decision_only_for_save",
                                "path": "duplicate_decision",
                                "message": block_message,
                            }
                        ],
                    },
                )
            )
        if exact:
            state["existing_node_id"] = exact[0]["card_id"]
            add(
                _rule_finding(
                    "pre_write.exact_duplicate",
                    "exact_duplicate",
                    "同场景同标题同正文完全重复",
                    params,
                    suggestion=_suggestion(
                        "update_existing",
                        "改用 update_memory 更新既有节点，或经确认走 supersede",
                    ),
                    existing_node_id=exact[0]["card_id"],
                    details={"existing_node_id": exact[0]["card_id"]},
                    extra={"existing_node_id": exact[0]["card_id"]},
                )
            )
        blocking = _first_block(state["findings"], "pre_write_gate")
        if blocking is not None:
            return _blocked_receipt(state, "pre_write_gate", blocking)
        if exact:
            state["existing_node_id"] = None
        if same and is_save:
            state["allowed_actions"] = ["merge", "supersede", "keep"]
            state["existing_node_id"] = same[0]["card_id"]
            decision = request.get("duplicate_decision")
            if decision is not None:
                outcome = apply_duplicate_decision(decision, state["duplicate_candidates"], params)
                if not outcome["ok"]:
                    outcome_details = dict(outcome.get("details") or {})
                    outcome_issues = list(
                        outcome.get("issues") or outcome_details.get("issues") or []
                    )
                    if outcome_issues:
                        outcome_details["issues"] = outcome_issues
                        outcome_details.setdefault(
                            "sub_reason", outcome_issues[0].get("code")
                        )
                    add(
                        _forced_block(
                            "pre_write.same_title",
                            outcome.get("reason_code") or "duplicate_decision_invalid",
                            str(outcome.get("message") or "duplicate_decision 非法"),
                            suggestion=outcome["suggestion"],
                            details=outcome_details,
                        )
                    )
                else:
                    chosen_action = outcome["chosen_action"]
                    state["requires_choice"] = False
                    if chosen_action == "keep":
                        resolved = resolve_keep_title(
                            request.get("title"),
                            existing,
                            params,
                            requested=decision.get("keep_title"),
                            scene_id=request.get("scene_id"),
                        )
                        if not resolved["ok"]:
                            keep_message = str(resolved.get("message") or "keep_title 非法")
                            add(
                                _forced_block(
                                    "pre_write.same_title",
                                    "duplicate_decision_invalid",
                                    keep_message,
                                    suggestion=_suggestion(
                                        "choose_duplicate_action",
                                        "传入合法且可区分的 keep_title，或省略 keep_title 由系统自动生成“（区分N）”",
                                    ),
                                    details={
                                        "field": "keep_title",
                                        "keep_title_reason": resolved.get("reason"),
                                        "max_chars": params.title_max_chars,
                                        "sub_reason": "keep_title_invalid",
                                        "issues": [
                                            {
                                                "code": "keep_title_invalid",
                                                "path": "duplicate_decision.keep_title",
                                                "max_chars": params.title_max_chars,
                                                "message": keep_message,
                                            }
                                        ],
                                    },
                                )
                            )
                            chosen_action = None
                        else:
                            state["keep_title"] = resolved["title"]
            else:
                same_level = params.level_for("pre_write.same_title")
                if same_level == "block":
                    state["requires_choice"] = True
                add(
                    _rule_finding(
                        "pre_write.same_title",
                        "same_title_decision_required",
                        "同标题异内容需显式三选一，不静默合并/替代",
                        params,
                        suggestion=_suggestion(
                            "choose_duplicate_action",
                            "选择 merge/supersede/keep 后在 duplicate_decision 显式提交",
                        ),
                    )
                )
        blocking = _first_block(state["findings"], "pre_write_gate")
        if blocking is not None:
            return _blocked_receipt(state, "pre_write_gate", blocking)
        if near:
            reason = near[0]["reason"]
            add(
                _rule_finding(
                    "pre_write.near_title",
                    reason,
                    "存在近标题候选，供复核",
                    params,
                    details={"candidates": len(near)},
                    extra={"candidates": len(near)},
                )
            )
            blocking = _first_block(state["findings"], "pre_write_gate")
            if blocking is not None:
                return _blocked_receipt(state, "pre_write_gate", blocking)

    return _allowed_receipt(state, chosen_action)
