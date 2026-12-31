"""T1 correction → explicit-confirmation supersede flow (5705/5742).

T1 never creates a replacement edge by itself. It returns ``correction_required=true`` and
``supersede_candidate_node_ids``; the correction only becomes a supersede after an explicit
confirmed action through T-1824 RelationOpsService (memory_merge, >=2 candidates) or the
save_memory supersede path (1 candidate, same-title three-way choice). The helpers below
build the request payloads and refuse to execute without confirm=true + confirmed_by=user:<id>.
"""

from __future__ import annotations

from typing import Any, Mapping, Sequence

WRITE_REQUEST_INVALID_CODE = "E_WRITE_REQUEST_INVALID"


def _policy_error(code: str, message: str, details: dict[str, Any] | None = None) -> Exception:
    from ..write.errors import PolicyError

    return PolicyError(code, message, details=details or {})


def correction_candidates(receipt: Mapping[str, Any]) -> list[str]:
    """Old node ids a T1 receipt asks the caller to replace (never auto-applied)."""

    return [str(item) for item in (receipt.get("supersede_candidate_node_ids") or [])]


def build_merge_supersede_request(
    receipt: Mapping[str, Any],
    result: Mapping[str, Any],
    *,
    basis: str,
) -> dict[str, Any]:
    """Payload for ``RelationOpsService.preview_merge`` (needs 2..10 old candidates)."""

    candidates = correction_candidates(receipt)
    if len(candidates) < 2:
        raise _policy_error(
            WRITE_REQUEST_INVALID_CODE,
            "memory_merge 需要 2..10 个旧候选；单候选请走 save_memory(supersede)",
            {"candidates": candidates},
        )
    return {
        "source_node_ids": candidates,
        "result": dict(result),
        "basis": basis,
    }


def build_save_supersede_decision(
    receipt: Mapping[str, Any],
    *,
    candidate_card_id: str | None = None,
    reason: str | None = None,
    evidence: Sequence[Mapping[str, Any]] | None = None,
) -> dict[str, Any]:
    """``duplicate_decision`` payload for save_memory(supersede) with one old candidate."""

    candidates = correction_candidates(receipt)
    target = candidate_card_id or (candidates[0] if len(candidates) == 1 else None)
    if not target:
        raise _policy_error(
            WRITE_REQUEST_INVALID_CODE,
            "save_memory supersede 需要明确的单个旧候选 id",
            {"candidates": candidates},
        )
    decision: dict[str, Any] = {
        "action": "supersede",
        "candidate_card_id": target,
        "reason": reason or "T1 纠正：显式确认替代旧结论",
    }
    if evidence:
        decision["evidence"] = [dict(item) for item in evidence]
    return decision


def apply_confirmed_supersede(
    relation_ops: Any,
    receipt: Mapping[str, Any],
    result: Mapping[str, Any],
    *,
    basis: str,
    confirm_token: Any,
    confirmed_by: Any = None,
    confirm: Any = False,
    actor: Any = None,
    session_id: str | None = None,
    scene_id: str | None = None,
) -> dict[str, Any]:
    """Execute the T1 correction replacement via the confirmed memory_merge flow."""

    if confirm is not True:
        raise _policy_error(
            WRITE_REQUEST_INVALID_CODE,
            "T1 纠正替代必须显式确认：preview→confirm_token→confirm=true + confirmed_by=user:<id>",
            {"reason": "confirmation_required", "candidates": correction_candidates(receipt)},
        )
    if not isinstance(confirmed_by, str) or not confirmed_by.startswith("user:"):
        raise _policy_error(
            WRITE_REQUEST_INVALID_CODE,
            "T1 纠正替代需要 confirmed_by=user:<id>（不得由 agent 自述）",
            {"reason": "confirmation_required"},
        )
    request = build_merge_supersede_request(receipt, result, basis=basis)
    if relation_ops is None:
        raise _policy_error(
            WRITE_REQUEST_INVALID_CODE,
            "未注入 RelationOpsService，无法建立确认替代",
            {"reason": "relation_ops_unavailable"},
        )
    return relation_ops.apply_merge(
        request["source_node_ids"],
        request["result"],
        request["basis"],
        confirm_token=confirm_token,
        confirm=True,
        confirmed_by=confirmed_by,
        actor=actor,
        session_id=session_id,
        scene_id=scene_id,
    )
