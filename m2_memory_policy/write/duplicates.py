"""Same-title duplicate classification, suggestion engine and explicit three-way decision.

v5.1 (KU-PRD-C-5745/5746):
* same scene + same normalized title + different content -> explicit merge/supersede/keep;
* exact same title+body still blocks (existing gate behaviour);
* merge now runs through the T-1824 RelationOpsService confirmation flow;
* keep requires a genuinely distinguishable new title (``keep_title`` or auto suffix);
* the same suggestion engine feeds both the write gate and read-only duplicate checks.
"""

from __future__ import annotations

from typing import Any, Mapping, Sequence

from ..terms.shell import is_term_shell
from .params import PolicyParams
from .text import (
    body_similarity,
    is_anchor_id,
    normalize_body_exact,
    normalize_title,
    string_similarity,
    view_get,
)
from .validation import validate_evidence_item

_CATEGORY_ORDER = ("exact", "same_title", "near_title")
_SAME_TITLE_REASONS = ("same_title_body_similar", "same_title_body_differs")
_ALLOWED_ACTIONS = ("merge", "supersede", "keep")
_CANDIDATE_FIELDS = ("card_id", "title", "similarity", "recommended_action", "reason", "needs_review")
_DECISION_KEYS = frozenset(
    {
        "action",
        "candidate_card_id",
        "reason",
        "evidence",
        "keep_title",
        "confirm",
        "confirm_token",
        "confirmed_by",
        "preview",
        "merge_basis",
    }
)
_LEGACY_DECISION_FIELDS = frozenset(
    {
        "keep_card_id",
        "merge_card_ids",
        "merged_content",
        "merged_title",
        "token",
        "dry_run",
        "source_card_id",
    }
)

DUPLICATE_ACTION_MEANINGS: dict[str, str] = {
    "merge": (
        "显式确认后经 RelationOpsService 生成一个新结果节点，旧同标题节点全部 archived，"
        "每个旧节点各一条 旧→新 替代边；不复制旧来源/证据/原文。需 preview→一次性 confirm_token→"
        "confirm=true+confirmed_by=user:<id>。"
    ),
    "supersede": (
        "保存新节点并建立恰一条 旧→新 替代边；旧节点保持 active 但读时派生 superseded（不删除，可沿边回溯）；"
        "旧 source_refs/evidence 留在旧节点。需显式选择。"
    ),
    "keep": (
        "显式并存：新节点使用可区分标题（keep_title 或自动“（区分N）”），两节点均 active、无替代边；"
        "旧节点标题/正文/来源零改动；keep 留痕 basis。"
    ),
}


def _candidate_key(entry: Mapping[str, Any]) -> tuple[Any, ...]:
    category = entry.get("_category", "near_title")
    return (
        _CATEGORY_ORDER.index(category) if category in _CATEGORY_ORDER else _CATEGORY_ORDER.index("near_title"),
        -float(entry.get("similarity", 0.0)),
        str(entry.get("card_id", "")),
    )


def _candidate(
    category: str,
    card_id: str,
    title: str,
    similarity: float,
    recommended_action: str,
    reason: str,
    needs_review: bool,
    *,
    body_score: float | None = None,
) -> dict[str, Any]:
    return {
        "_category": category,
        "_body_similarity": body_score,
        "card_id": card_id,
        "title": title,
        "similarity": similarity,
        "recommended_action": recommended_action,
        "reason": reason,
        "needs_review": needs_review,
    }


def public_candidate(entry: Mapping[str, Any]) -> dict[str, Any]:
    return {field: entry.get(field) for field in _CANDIDATE_FIELDS}


def classify_candidates(req: Mapping[str, Any], existing: Sequence[Any], params: PolicyParams) -> list[dict[str, Any]]:
    """Internal classifier returning candidates tagged with their private category."""

    req_id = req.get("id")
    if is_anchor_id(req_id):
        return []
    path = req.get("path") or "save"
    req_title_norm = normalize_title(req.get("title"), params)
    req_body_norm = normalize_body_exact(req.get("body"))
    req_scene = req.get("scene_id")
    # KU-PRD-C-6030: a non-empty-body (substantive) request must never treat
    # active same-scene/same-title ``term_shell`` nodes as same-title/exact
    # candidates.  The read-only duplicate_check and the write gate both go
    # through this classifier, so both share the same content layer.
    request_substantive = req_body_norm != ""
    found: list[dict[str, Any]] = []
    for node in existing or ():
        if node is None:
            continue
        if view_get(node, "status") != "active":
            continue
        card_id = view_get(node, "id")
        if not isinstance(card_id, str) or not card_id or is_anchor_id(card_id):
            continue
        if view_get(node, "derived_status") == "superseded" or bool(view_get(node, "superseded")):
            continue
        if path == "update" and req_id is not None and card_id == req_id:
            continue
        title = view_get(node, "title", "")
        body = view_get(node, "body", "")
        scene_id = view_get(node, "scene_id")
        same_scene = scene_id == req_scene
        same_title = normalize_title(title, params) == req_title_norm
        if same_scene and same_title and request_substantive and is_term_shell(node):
            continue
        if same_scene and same_title and normalize_body_exact(body) == req_body_norm:
            found.append(_candidate("exact", card_id, title, 1.0, "update_existing", "exact_duplicate", False, body_score=1.0))
            continue
        if same_scene and same_title:
            body_score = body_similarity(req_body_norm, body)
            if body_score >= params.body_similarity_merge_threshold:
                found.append(
                    _candidate(
                        "same_title",
                        card_id,
                        title,
                        1.0,
                        "merge",
                        "same_title_body_similar",
                        True,
                        body_score=body_score,
                    )
                )
            else:
                found.append(
                    _candidate(
                        "same_title",
                        card_id,
                        title,
                        1.0,
                        "supersede",
                        "same_title_body_differs",
                        True,
                        body_score=body_score,
                    )
                )
            continue
        if same_title and not same_scene:
            if params.cross_scene_hint:
                found.append(
                    _candidate(
                        "near_title",
                        card_id,
                        title,
                        1.0,
                        "keep",
                        "cross_scene_same_title",
                        True,
                    )
                )
            continue
        title_score = string_similarity(req_title_norm, normalize_title(title, params))
        if title_score >= params.similarity_threshold and (same_scene or params.cross_scene_hint):
            reason = "near_title_similar" if same_scene else "cross_scene_same_title"
            found.append(_candidate("near_title", card_id, title, title_score, "keep", reason, True))
    level_of = {
        "exact": params.exact_duplicate_level,
        "same_title": params.same_title_level,
        "near_title": params.near_title_level,
    }
    kept = [entry for entry in found if level_of.get(entry["_category"]) != "off"]
    kept.sort(key=_candidate_key)
    return kept[: params.max_candidates]


def compute_duplicate_candidates(
    req: Mapping[str, Any], existing: Sequence[Any], params: PolicyParams
) -> list[dict[str, Any]]:
    """Public six-field candidate list sorted by category, similarity desc, card_id asc."""

    return [public_candidate(entry) for entry in classify_candidates(req, existing, params)]


def _difference_summary(entry: Mapping[str, Any]) -> str:
    category = entry.get("_category")
    title = entry.get("title", "")
    if category == "exact":
        return f"同场景同标题《{title}》且正文完全一致（exact）：按门禁拦截，请改用 update_memory。"
    if category == "same_title":
        score = entry.get("_body_similarity")
        score_text = "n/a" if score is None else f"{float(score):.4f}"
        hint = "正文高度相似，建议合并" if entry.get("recommended_action") == "merge" else "正文明显不同，需显式选择替代/并存"
        return f"同场景同标题《{title}》但正文不同（body_similarity={score_text}）：{hint}。"
    return f"标题相近/同标题跨场景《{title}》（similarity={float(entry.get('similarity', 0.0)):.4f}）：仅提示复核，不触发三选一。"


def build_duplicate_summary(request: Mapping[str, Any], internal: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    """Structured, receipt-safe duplicate summary shared by gate and duplicate_check."""

    exact = [entry for entry in internal if entry.get("_category") == "exact"]
    same = [entry for entry in internal if entry.get("_category") == "same_title"]
    near = [entry for entry in internal if entry.get("_category") == "near_title"]
    if exact:
        match = "exact"
        recommended = "update_existing"
    elif same:
        match = "same_title"
        recommended = str(same[0].get("recommended_action") or "review")
    elif near:
        match = "near_title"
        recommended = "keep"
    else:
        match = "none"
        recommended = None
    differences = [
        {
            "card_id": entry.get("card_id"),
            "title": entry.get("title"),
            "category": entry.get("_category"),
            "body_similarity": entry.get("_body_similarity"),
            "suggested_action": entry.get("recommended_action"),
            "reason": entry.get("reason"),
            "summary": _difference_summary(entry),
        }
        for entry in internal
    ]
    return {
        "match": match,
        "recommended_action": recommended,
        "needs_review": bool(same or near),
        "requires_choice": bool(same),
        "same_title_count": len(same),
        "same_title_candidate_ids": [entry.get("card_id") for entry in same],
        "actions": list(_ALLOWED_ACTIONS) if same else [],
        "action_meanings": dict(DUPLICATE_ACTION_MEANINGS),
        "differences": differences,
    }


def duplicate_check_report(
    request: Mapping[str, Any],
    existing: Sequence[Any],
    params: PolicyParams,
    *,
    limit: int | None = None,
) -> dict[str, Any]:
    """Read-only duplicate check payload (same classifier as the write gate)."""

    internal = classify_candidates(request, existing, params)
    if limit is not None and limit >= 0:
        internal = internal[:limit]
    summary = build_duplicate_summary(request, internal)
    candidates = [public_candidate(entry) for entry in internal]
    suggestions = [
        {
            "card_id": entry.get("card_id"),
            "title": entry.get("title"),
            "action": entry.get("recommended_action"),
            "reason": entry.get("reason"),
            "basis": _difference_summary(entry),
            "needs_review": entry.get("needs_review"),
        }
        for entry in internal
    ]
    return {
        "ok": True,
        "read_only": True,
        "title": request.get("title"),
        "scene_id": request.get("scene_id"),
        **summary,
        "candidates": candidates,
        "suggestions": suggestions,
        "candidate_count": len(candidates),
    }


def _decision_failure(
    *,
    code: str,
    path: str,
    message: str,
    field: str | None = None,
    details: Mapping[str, Any] | None = None,
    issues: Sequence[Mapping[str, Any]] | None = None,
    suggestion: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Build a duplicate_decision failure with a stable sub-reason and issue list."""

    issue_list = [dict(item) for item in (issues or ())]
    if not issue_list:
        issue_list = [{"code": code, "path": path, "message": message}]
    merged = dict(details or {})
    merged["field"] = field if isinstance(field, str) and field else str(path)
    merged["sub_reason"] = code
    merged["issues"] = issue_list
    return {
        "ok": False,
        "chosen_action": None,
        "reason_code": "duplicate_decision_invalid",
        "message": message,
        "issues": issue_list,
        "details": merged,
        "suggestion": dict(suggestion) if suggestion is not None else _choose_suggestion(),
    }


def _json_safe(value: Any) -> Any:
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    return str(value)


def apply_duplicate_decision(
    decision: Mapping[str, Any] | None,
    candidates: Sequence[Mapping[str, Any]],
    params: PolicyParams,
) -> dict[str, Any]:
    """Validate an explicit keep/supersede/merge choice against this receipt's same-title candidates.

    Returns ``message``/``issues`` on failure with a stable ``sub_reason`` (the
    legacy top-level ``reason_code`` stays ``duplicate_decision_invalid``).
    """

    if not isinstance(decision, Mapping):
        return _decision_failure(
            code="decision_not_object",
            path="duplicate_decision",
            field="duplicate_decision",
            message=f"duplicate_decision 必须是对象（实际类型：{type(decision).__name__}）",
            details={"reason": "decision_missing"},
        )
    unknown = sorted(str(key) for key in decision if key not in _DECISION_KEYS)
    if unknown:
        legacy = sorted(key for key in unknown if key in _LEGACY_DECISION_FIELDS)
        hint = (
            "merge 的旧占位字段（" + ", ".join(legacy) + "）已移除且不兼容；请改用 "
            "action=candidate_card_id 语义 + preview/confirm/confirm_token/confirmed_by"
            if legacy
            else "duplicate_decision 含未支持字段：" + ", ".join(unknown)
        )
        first_unknown = unknown[0]
        return _decision_failure(
            code="unknown_fields",
            path=f"duplicate_decision.{first_unknown}",
            field=f"duplicate_decision.{first_unknown}",
            message=hint,
            details={"unknown_fields": unknown, "legacy_fields": legacy, "hint": hint},
            issues=[
                {
                    "code": "unknown_fields",
                    "path": f"duplicate_decision.{first_unknown}",
                    "unknown_fields": unknown,
                    "legacy_fields": legacy,
                    "allowed": sorted(_DECISION_KEYS),
                    "message": hint,
                }
            ],
            suggestion={"action": "choose_duplicate_action", "hint": hint},
        )
    action = decision.get("action")
    candidate_id = decision.get("candidate_card_id")
    same_ids = [c.get("card_id") for c in candidates if c.get("reason") in _SAME_TITLE_REASONS]
    shared = {"action": action, "candidate_card_id": candidate_id, "same_title_ids": same_ids}
    if action not in _ALLOWED_ACTIONS:
        message = (
            f"duplicate_decision.action 缺失或非法（实际：{action!r}）；"
            f"允许 {list(_ALLOWED_ACTIONS)}"
        )
        return _decision_failure(
            code="action_missing_or_invalid",
            path="duplicate_decision.action",
            field="duplicate_decision.action",
            message=message,
            details=shared,
            issues=[
                {
                    "code": "action_missing_or_invalid",
                    "path": "duplicate_decision.action",
                    "allowed": list(_ALLOWED_ACTIONS),
                    "expected": "merge|supersede|keep",
                    "actual": _json_safe(action),
                    "message": message,
                }
            ],
        )
    if candidate_id not in same_ids:
        message = (
            "duplicate_decision.candidate_card_id 缺失或不属于本次同标题候选"
            f"（实际：{candidate_id!r}；允许 {same_ids}）"
        )
        return _decision_failure(
            code="candidate_missing_or_not_in_receipt",
            path="duplicate_decision.candidate_card_id",
            field="duplicate_decision.candidate_card_id",
            message=message,
            details=shared,
            issues=[
                {
                    "code": "candidate_missing_or_not_in_receipt",
                    "path": "duplicate_decision.candidate_card_id",
                    "allowed": same_ids,
                    "actual": _json_safe(candidate_id),
                    "message": message,
                }
            ],
        )
    evidence = decision.get("evidence")
    if evidence is not None:
        if not isinstance(evidence, (list, tuple)):
            message = f"duplicate_decision.evidence 必须是数组（实际类型：{type(evidence).__name__}）"
            return _decision_failure(
                code="evidence_not_array",
                path="duplicate_decision.evidence",
                field="evidence",
                message=message,
                details={"field": "evidence"},
                issues=[
                    {
                        "code": "evidence_not_array",
                        "path": "duplicate_decision.evidence",
                        "expected": "array",
                        "message": message,
                    }
                ],
            )
        item_issues: list[dict[str, Any]] = []
        for index, item in enumerate(evidence):
            for inner in validate_evidence_item(
                item, f"duplicate_decision.evidence[{index}]", index
            ):
                mapped: dict[str, Any] = {
                    "code": "evidence_item_invalid",
                    "reason": inner.get("code"),
                    "path": inner.get("path"),
                    "index": index,
                    "message": inner.get("message"),
                }
                if "allowed" in inner:
                    mapped["allowed"] = inner["allowed"]
                if "expected" in inner:
                    mapped["expected"] = inner["expected"]
                item_issues.append(mapped)
        if item_issues:
            first = item_issues[0]
            message = "duplicate_decision.evidence 非法：" + str(
                first.get("message") or "证据项不可解析"
            )
            return _decision_failure(
                code="evidence_item_invalid",
                path=str(first.get("path") or "duplicate_decision.evidence"),
                field="evidence",
                message=message,
                details={"field": "evidence"},
                issues=item_issues,
            )
    reason = decision.get("reason")
    if reason is not None and not isinstance(reason, str):
        message = f"duplicate_decision.reason 必须是字符串（实际类型：{type(reason).__name__}）"
        return _decision_failure(
            code="reason_not_string",
            path="duplicate_decision.reason",
            field="reason",
            message=message,
            details={"field": "reason"},
            issues=[
                {
                    "code": "reason_not_string",
                    "path": "duplicate_decision.reason",
                    "expected": "string",
                    "message": message,
                }
            ],
        )
    if action == "keep":
        keep_title = decision.get("keep_title")
        if keep_title is not None:
            if (
                not isinstance(keep_title, str)
                or not keep_title.strip()
                or len(keep_title.strip()) > params.title_max_chars
            ):
                if not isinstance(keep_title, str):
                    why = "必须是字符串"
                elif not keep_title.strip():
                    why = "不能为空"
                else:
                    why = f"超过 {params.title_max_chars} 字上限"
                hint = (
                    f"keep_title 必须是 1..{params.title_max_chars} 字的可区分新标题，"
                    "或省略由系统自动生成“（区分N）”"
                )
                message = f"duplicate_decision.keep_title 非法：{why}"
                return _decision_failure(
                    code="keep_title_invalid",
                    path="duplicate_decision.keep_title",
                    field="keep_title",
                    message=message,
                    details={
                        "field": "keep_title",
                        "keep_title_reason": "keep_title_invalid",
                        "max_chars": params.title_max_chars,
                    },
                    issues=[
                        {
                            "code": "keep_title_invalid",
                            "path": "duplicate_decision.keep_title",
                            "max_chars": params.title_max_chars,
                            "message": message,
                        }
                    ],
                    suggestion={"action": "choose_duplicate_action", "hint": hint},
                )
    if action == "merge":
        for flag in ("confirm", "preview"):
            if flag in decision and not isinstance(decision.get(flag), bool):
                message = f"duplicate_decision.{flag} 必须是布尔值"
                return _decision_failure(
                    code="confirm_flag_not_boolean",
                    path=f"duplicate_decision.{flag}",
                    field=flag,
                    message=message,
                    details={"field": flag},
                    issues=[
                        {
                            "code": "confirm_flag_not_boolean",
                            "path": f"duplicate_decision.{flag}",
                            "expected": "boolean",
                            "actual": _json_safe(decision.get(flag)),
                            "message": message,
                        }
                    ],
                )
        token = decision.get("confirm_token")
        if token is not None and (not isinstance(token, str) or not token.strip()):
            message = "duplicate_decision.confirm_token 非法（需为非空字符串）"
            return _decision_failure(
                code="confirm_token_invalid",
                path="duplicate_decision.confirm_token",
                field="confirm_token",
                message=message,
                details={"field": "confirm_token"},
                issues=[
                    {
                        "code": "confirm_token_invalid",
                        "path": "duplicate_decision.confirm_token",
                        "expected": "non_empty_string",
                        "message": message,
                    }
                ],
            )
        confirmed_by = decision.get("confirmed_by")
        if confirmed_by is not None and not isinstance(confirmed_by, str):
            message = (
                "duplicate_decision.confirmed_by 必须是字符串"
                f"（实际类型：{type(confirmed_by).__name__}）"
            )
            return _decision_failure(
                code="confirmed_by_not_string",
                path="duplicate_decision.confirmed_by",
                field="confirmed_by",
                message=message,
                details={"field": "confirmed_by"},
                issues=[
                    {
                        "code": "confirmed_by_not_string",
                        "path": "duplicate_decision.confirmed_by",
                        "expected": "string",
                        "message": message,
                    }
                ],
            )
    return {
        "ok": True,
        "chosen_action": action,
        "reason_code": None,
        "details": {},
        "suggestion": None,
        "message": None,
        "issues": [],
    }


def resolve_keep_title(
    title: Any,
    existing: Sequence[Any],
    params: PolicyParams,
    *,
    requested: Any = None,
    scene_id: Any = None,
) -> dict[str, Any]:
    """Choose a distinguishable, in-bounds, collision-free title for the keep branch.

    * ``requested`` wins when valid; it must differ from the old title and must not
      collide (after normalisation) with any existing effective-active title in the scene.
    * otherwise ``"{title}（区分N）"`` is generated with N increasing until unique, truncated
      so the final title never exceeds ``node.title.max_chars``.
    """

    base_title = "" if title is None else str(title).strip()
    old_norm = normalize_title(base_title, params)
    max_chars = params.title_max_chars
    reserved: set[str] = set()
    for node in existing or ():
        if node is None or view_get(node, "status") != "active":
            continue
        if view_get(node, "derived_status") == "superseded" or bool(view_get(node, "superseded")):
            continue
        card_id = view_get(node, "id")
        if is_anchor_id(card_id):
            continue
        if scene_id is not None and view_get(node, "scene_id") != scene_id:
            continue
        reserved.add(normalize_title(view_get(node, "title", ""), params))

    if requested is not None:
        if not isinstance(requested, str):
            return {"ok": False, "reason": "keep_title_invalid", "message": "keep_title 必须是字符串"}
        candidate = requested.strip()
        if not candidate:
            return {"ok": False, "reason": "keep_title_invalid", "message": "keep_title 不能为空"}
        if len(candidate) > max_chars:
            return {
                "ok": False,
                "reason": "keep_title_invalid",
                "message": f"keep_title 超过 {max_chars} 字上限",
                "max_chars": max_chars,
            }
        candidate_norm = normalize_title(candidate, params)
        if not candidate_norm or candidate_norm == old_norm:
            return {
                "ok": False,
                "reason": "keep_title_invalid",
                "message": "keep_title 必须与旧节点标题实质区分（不得与旧标题相同）",
            }
        if candidate_norm in reserved:
            return {
                "ok": False,
                "reason": "keep_title_invalid",
                "message": "keep_title 与同场景现有 active 标题冲突，请换一个标题",
                "conflict": True,
            }
        return {"ok": True, "title": candidate, "source": "requested", "old_title": base_title}

    for index in range(1, 10000):
        suffix = f"（区分{index}）"
        budget = max_chars - len(suffix)
        if budget < 1:
            return {
                "ok": False,
                "reason": "keep_title_required",
                "message": f"标题上限 {max_chars} 字不足以为自动后缀预留空间，请显式传入 keep_title",
                "max_chars": max_chars,
            }
        candidate = (base_title[:budget].rstrip() + suffix).strip()
        if len(candidate) > max_chars:
            continue
        candidate_norm = normalize_title(candidate, params)
        if candidate_norm and candidate_norm != old_norm and candidate_norm not in reserved:
            return {"ok": True, "title": candidate, "source": "auto", "old_title": base_title, "index": index}
    return {
        "ok": False,
        "reason": "keep_title_required",
        "message": "无法生成不冲突的区分标题，请显式传入 keep_title",
    }


def _choose_suggestion() -> dict[str, Any]:
    return {
        "action": "choose_duplicate_action",
        "hint": "从本次回执候选中显式选择 merge / supersede / keep 后以 duplicate_decision 重试",
        "actions": list(_ALLOWED_ACTIONS),
        "meanings": dict(DUPLICATE_ACTION_MEANINGS),
    }
