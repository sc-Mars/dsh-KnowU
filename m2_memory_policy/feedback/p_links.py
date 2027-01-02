"""P channel six-source callback interfaces (5724) for retrieval slices T-1831/T-1832/T-1833.

All P sources funnel through ``WritePolicyService.apply_retrieval_p_links`` so that the
single P cap ``edge.channel_cap.p=0.3`` and the step ``edge.channel_step.p=0.05`` are
enforced in one place with no second threshold. Result nodes are never interlinked:
callers pass the query-side term node ids and result node ids, and pairs whose both
endpoints are result nodes are skipped (``result_nodes_not_interlinked``).
"""

from __future__ import annotations

from typing import Any, Mapping, Sequence

P_SOURCE_DESCRIPTIONS = {
    "user_utterance_cooccurrence": "用户原话词/节点共现",
    "llm_query_cooccurrence": "LLM 检索句共现",
    "co_retrieval": "共检索/同上下文共现",
    "query_term_strongest_result": "检索词↔最强结果",
    "damped_strongest_path_endpoints": "阻尼最强路径首尾",
    "query_term_extraction_backlink": "检索句抽词建边/回连",
    "concept_promotion": "概念升格规则 P 连边",
}
P_SOURCES = tuple(P_SOURCE_DESCRIPTIONS)
DEFAULT_P_SOURCE = "co_retrieval"


def _policy_error(code: str, message: str, details: dict[str, Any] | None = None) -> Exception:
    from ..write.errors import PolicyError

    return PolicyError(code, message, details=details or {})


def p_link_evidence(
    query_id: Any,
    *,
    source: str = DEFAULT_P_SOURCE,
    query_round_id: str | None = None,
) -> list[dict[str, Any]]:
    """Deterministic P evidence: event receipt first + observation note naming the source."""

    if not isinstance(query_id, str) or not query_id.strip():
        raise _policy_error(
            "E_CHANNEL_EVIDENCE_REQUIRED",
            "query_id is required for the P link",
            {"channel": "P"},
        )
    if source not in P_SOURCE_DESCRIPTIONS:
        raise _policy_error(
            "E_EDGE_VALIDATION",
            f"unknown P source: {source}",
            {"source": source, "allowed": list(P_SOURCES)},
        )
    note = (
        "retrieval_full_tier_p_link; source={source}; {description}"
        if source != DEFAULT_P_SOURCE
        else "retrieval_full_tier_p_link; {description}"
    )
    note = note.format(source=source, description=P_SOURCE_DESCRIPTIONS[source])
    if isinstance(query_round_id, str) and query_round_id:
        note += f"; query_round_id={query_round_id}"
    stripped_query_id = query_id.strip()
    observation: dict[str, Any] = {
        "kind": "observation",
        "note": note,
        "source": source,
        "query_id": stripped_query_id,
    }
    if isinstance(query_round_id, str) and query_round_id:
        observation["query_round_id"] = query_round_id
    return [
        {"kind": "event", "event_id": stripped_query_id},
        observation,
    ]


def _canonical_pair(left: str, right: str) -> tuple[str, str]:
    return (left, right) if left < right else (right, left)


def apply_p_links(
    write_service: Any,
    query_id: str,
    node_pairs: Sequence[Sequence[str]],
    *,
    source: str,
    actor: Any,
    query_round_id: str | None = None,
    result_node_ids: Sequence[str] | None = None,
    query_term_node_ids: Sequence[str] | None = None,
    operation_id: str | None = None,
) -> dict[str, Any]:
    """Apply P deltas through the single write-policy entry point (six sources)."""

    if source not in P_SOURCE_DESCRIPTIONS:
        raise _policy_error(
            "E_EDGE_VALIDATION",
            f"unknown P source: {source}",
            {"source": source, "allowed": list(P_SOURCES)},
        )
    return write_service.apply_retrieval_p_links(
        query_id,
        node_pairs,
        actor=actor,
        operation_id=operation_id,
        source=source,
        query_round_id=query_round_id,
        result_node_ids=result_node_ids,
        query_term_node_ids=query_term_node_ids,
    )


def apply_cooccurrence_p_links(
    write_service: Any,
    query_id: str,
    node_pairs: Sequence[Sequence[str]],
    *,
    source: str = "co_retrieval",
    actor: Any,
    query_round_id: str | None = None,
    operation_id: str | None = None,
) -> dict[str, Any]:
    """Sources 1–3: user utterance / LLM query sentence / co-retrieval cooccurrence."""

    if source not in ("user_utterance_cooccurrence", "llm_query_cooccurrence", "co_retrieval"):
        raise _policy_error("E_EDGE_VALIDATION", "cooccurrence source invalid", {"source": source})
    return apply_p_links(
        write_service,
        query_id,
        node_pairs,
        source=source,
        actor=actor,
        query_round_id=query_round_id,
        operation_id=operation_id,
    )


def apply_strongest_result_p_links(
    write_service: Any,
    query_id: str,
    *,
    query_term_node_ids: Sequence[str],
    strongest_result_id: str,
    actor: Any,
    query_round_id: str | None = None,
    operation_id: str | None = None,
) -> dict[str, Any]:
    """Source 4: only query-side term nodes ↔ the strongest result node (no result-result)."""

    terms = [term for term in (query_term_node_ids or ()) if isinstance(term, str) and term]
    if not terms or not isinstance(strongest_result_id, str) or not strongest_result_id:
        raise _policy_error(
            "E_EDGE_VALIDATION",
            "query_term_strongest_result requires query_term_node_ids and strongest_result_id",
            {"reason": "p_source_requires_result_and_term_sets", "source": "query_term_strongest_result"},
        )
    pairs = [(term, strongest_result_id) for term in terms if term != strongest_result_id]
    return apply_p_links(
        write_service,
        query_id,
        pairs,
        source="query_term_strongest_result",
        actor=actor,
        query_round_id=query_round_id,
        result_node_ids=[strongest_result_id],
        query_term_node_ids=terms,
        operation_id=operation_id,
    )


def apply_strongest_path_p_links(
    write_service: Any,
    query_id: str,
    *,
    paths: Sequence[Sequence[str] | Mapping[str, Any]],
    query_term_node_ids: Sequence[str],
    result_node_ids: Sequence[str] | None = None,
    actor: Any,
    query_round_id: str | None = None,
    operation_id: str | None = None,
) -> dict[str, Any]:
    """Source 5: query-side term node ↔ strongest-path endpoints (head/tail).

    The path endpoints are result/context nodes; pairs are always term↔endpoint, never
    result↔result. ``query_term_node_ids`` is required (5724) and every endpoint is added
    to the result set used by the non-interlink guard.
    """

    terms = [term for term in (query_term_node_ids or ()) if isinstance(term, str) and term]
    if not terms:
        raise _policy_error(
            "E_EDGE_VALIDATION",
            "damped_strongest_path_endpoints requires query_term_node_ids",
            {"reason": "p_source_requires_result_and_term_sets", "source": "damped_strongest_path_endpoints"},
        )
    pairs: list[tuple[str, str]] = []
    endpoints: set[str] = set()
    for raw in paths or ():
        if isinstance(raw, Mapping):
            nodes = raw.get("nodes")
        else:
            nodes = raw
        if not isinstance(nodes, (list, tuple)) or len(nodes) < 2:
            continue
        head, tail = nodes[0], nodes[-1]
        for endpoint in (head, tail):
            if not isinstance(endpoint, str) or not endpoint:
                continue
            endpoints.add(endpoint)
            for term in terms:
                if term != endpoint:
                    pairs.append((term, endpoint))
    result_ids = sorted(endpoints | set(result_node_ids or ()))
    return apply_p_links(
        write_service,
        query_id,
        pairs,
        source="damped_strongest_path_endpoints",
        actor=actor,
        query_round_id=query_round_id,
        result_node_ids=result_ids,
        query_term_node_ids=terms,
        operation_id=operation_id,
    )


def apply_term_extraction_p_links(
    write_service: Any,
    query_id: str,
    node_pairs: Sequence[Sequence[str]],
    *,
    actor: Any,
    query_round_id: str | None = None,
    operation_id: str | None = None,
) -> dict[str, Any]:
    """Source 6: query-sentence term extraction writeback/backlink pairs (query term ↔ node)."""

    return apply_p_links(
        write_service,
        query_id,
        node_pairs,
        source="query_term_extraction_backlink",
        actor=actor,
        query_round_id=query_round_id,
        operation_id=operation_id,
    )
