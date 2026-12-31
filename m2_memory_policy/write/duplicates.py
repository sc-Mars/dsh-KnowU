"""Same-title duplicate classification and explicit duplicate-decision evaluation."""

from __future__ import annotations

from typing import Any, Mapping, Sequence

from .params import PolicyParams
from .text import (
    body_similarity,
    is_anchor_id,
    normalize_body_exact,
    normalize_title,
    string_similarity,
    view_get,
)
from .validation import is_valid_evidence_item

_CATEGORY_ORDER = ("exact", "same_title", "near_title")
_SAME_TITLE_REASONS = ("same_title_body_similar", "same_title_body_differs")
_ALLOWED_ACTIONS = ("merge", "supersede", "keep")
_CANDIDATE_FIELDS = ("card_id", "title", "similarity", "recommended_action", "reason", "needs_review")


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
) -> dict[str, Any]:
    return {
        "_category": category,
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
        if same_scene and same_title and normalize_body_exact(body) == req_body_norm:
            found.append(_candidate("exact", card_id, title, 1.0, "update_existing", "exact_duplicate", False))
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


def apply_duplicate_decision(
    decision: Mapping[str, Any] | None,
    candidates: Sequence[Mapping[str, Any]],
    params: PolicyParams,
) -> dict[str, Any]:
    """Validate an explicit keep/supersede/merge choice against this receipt's same-title candidates."""

    if not isinstance(decision, Mapping):
        return {
            "ok": False,
            "chosen_action": None,
            "reason_code": "duplicate_decision_invalid",
            "suggestion": _choose_suggestion(),
        }
    action = decision.get("action")
    candidate_id = decision.get("candidate_card_id")
    same_ids = [c.get("card_id") for c in candidates if c.get("reason") in _SAME_TITLE_REASONS]
    if action not in _ALLOWED_ACTIONS or candidate_id not in same_ids:
        return {
            "ok": False,
            "chosen_action": None,
            "reason_code": "duplicate_decision_invalid",
            "suggestion": _choose_suggestion(),
        }
    evidence = decision.get("evidence")
    if evidence is not None:
        if not isinstance(evidence, (list, tuple)):
            return {
                "ok": False,
                "chosen_action": None,
                "reason_code": "duplicate_decision_invalid",
                "suggestion": _choose_suggestion(),
            }
        if len(evidence) > 0 and not all(is_valid_evidence_item(item) for item in evidence):
            return {
                "ok": False,
                "chosen_action": None,
                "reason_code": "duplicate_decision_invalid",
                "suggestion": _choose_suggestion(),
            }
    if action == "merge":
        return {
            "ok": False,
            "chosen_action": None,
            "reason_code": "merge_not_available_in_v1",
            "suggestion": {
                "action": "update_existing",
                "hint": "V1 不实现自动合并；请改用 update_memory 更新既有节点，或改选 keep / supersede",
            },
        }
    return {"ok": True, "chosen_action": action, "reason_code": None, "suggestion": None}


def _choose_suggestion() -> dict[str, Any]:
    return {
        "action": "choose_duplicate_action",
        "hint": "从本次回执候选中显式选择 merge / supersede / keep 后以 duplicate_decision 重试",
    }
