"""Query optimization, task six-element extraction and multi-term RRF (5761).

Pure stdlib helpers only (no third-party tokenizer / dictionary).  The module
is intentionally parameter-source agnostic: callers pass the values loaded
from the single M2 registry (``search.query_opt.*`` / ``search.rrf.k``).

The six task-element labels are frozen: 意图 / 动作 / 对象 / 约束 / 角色 / 风险.
``search.query_opt.enabled`` (default False) controls whether the multi-term
RRF result feeds the main retrieval path; ``search.query_opt.observe`` only
records shadow observations.  The T10 write-back switch
(``retrieval.writeback_terms_enabled``) is a separate key and is never read or
changed here.
"""

from __future__ import annotations

import re
from typing import Any, Iterable, Mapping, Sequence

TASK_KINDS = ("意图", "动作", "对象", "约束", "角色", "风险")

_CLAUSE_SPLIT_RE = re.compile(r"[\s,，。.;；!！?？:：、|/\\()（）\[\]【】\"'“”‘’]+")

_CUES: dict[str, tuple[str, ...]] = {
    "约束": (
        "必须",
        "需要",
        "不要",
        "不能",
        "禁止",
        "限制",
        "不超过",
        "至少",
        "最多",
        "只能",
        "不得",
        "only",
        "must",
    ),
    "角色": (
        "用户",
        "管理员",
        "agent",
        "代理",
        "子代理",
        "开发者",
        "经理",
        "角色",
        "user",
        "admin",
    ),
    "风险": (
        "风险",
        "失败",
        "错误",
        "回滚",
        "安全",
        "凭据",
        "泄露",
        "崩溃",
        "异常",
        "risk",
        "error",
        "fail",
    ),
    "动作": (
        "实现",
        "修复",
        "扩容",
        "检索",
        "查询",
        "测试",
        "验证",
        "添加",
        "删除",
        "修改",
        "合并",
        "更新",
        "生成",
        "接入",
        "保留",
        "构建",
        "配置",
        "读取",
        "写入",
        "search",
        "query",
        "build",
        "fix",
        "test",
    ),
    "意图": (
        "如何",
        "怎么",
        "帮我",
        "请",
        "希望",
        "想要",
        "计划",
        "目标",
        "确认",
        "intent",
        "goal",
    ),
}


def _require_positive_int(name: str, value: Any) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise ValueError(f"{name} must be an integer >= 1")
    return value


def _normalize_fields(task_fields: Sequence[str]) -> tuple[str, ...]:
    if isinstance(task_fields, str):
        raise ValueError("task_fields must be an array of task labels")
    fields = tuple(task_fields)
    if (
        not fields
        or len(fields) > len(TASK_KINDS)
        or len(set(fields)) != len(fields)
        or any(item not in TASK_KINDS for item in fields)
    ):
        raise ValueError("task_fields must be unique labels from TASK_KINDS")
    return fields


def split_query_clauses(query: str) -> list[str]:
    if not isinstance(query, str):
        raise ValueError("query must be a string")
    clauses: list[str] = []
    for raw in _CLAUSE_SPLIT_RE.split(query.strip()):
        clause = raw.strip()
        if clause and clause not in clauses:
            clauses.append(clause)
    return clauses


def _has_cue(clause: str, field: str) -> bool:
    lowered = clause.lower()
    return any(cue in lowered for cue in _CUES.get(field, ()))


def extract_task_elements(
    query: str,
    *,
    task_fields: Sequence[str],
    extract_enabled: bool = True,
) -> dict[str, str | None]:
    """Deterministically extract the selected task elements from ``query``."""

    fields = _normalize_fields(task_fields)
    elements: dict[str, str | None] = {field: None for field in fields}
    if not extract_enabled:
        return elements
    clauses = split_query_clauses(query)
    if not clauses:
        return elements
    used: set[int] = set()

    # Cue-driven fields first so constraints / roles / risks are not swallowed
    # by the positional intent/action/object fields.
    for field in ("约束", "角色", "风险"):
        if field not in elements:
            continue
        for index, clause in enumerate(clauses):
            if index in used:
                continue
            if _has_cue(clause, field):
                elements[field] = clause
                used.add(index)
                break

    for field in ("意图", "动作", "对象"):
        if field not in elements:
            continue
        unused = [index for index in range(len(clauses)) if index not in used]
        if not unused:
            continue
        chosen: int | None = None
        if field == "意图":
            chosen = unused[0]
        elif field == "动作":
            for index in unused:
                if _has_cue(clauses[index], field):
                    chosen = index
                    break
            if chosen is None:
                chosen = unused[0]
        else:  # 对象: longest remaining clause, earliest on ties
            chosen = max(unused, key=lambda index: (len(clauses[index]), -index))
        elements[field] = clauses[chosen]
        used.add(chosen)

    # Fill still-empty selected fields from leftover clauses, in field order.
    leftover = [index for index in range(len(clauses)) if index not in used]
    for field in fields:
        if elements[field] is None and leftover:
            elements[field] = clauses[leftover.pop(0)]
    return elements


def analyze_query(
    query: str,
    *,
    extract_enabled: bool,
    task_fields: Sequence[str],
    max_rewrites: int,
    max_terms: int,
) -> dict[str, Any]:
    """Return ``{elements, rewrites, terms, clauses}`` for one query."""

    if not isinstance(query, str):
        raise ValueError("query must be a string")
    rewritten_limit = _require_positive_int("max_rewrites", max_rewrites)
    terms_limit = _require_positive_int("max_terms", max_terms)
    fields = _normalize_fields(task_fields)
    clauses = split_query_clauses(query)
    elements = extract_task_elements(
        query, task_fields=fields, extract_enabled=bool(extract_enabled)
    )

    candidates: list[str] = []
    if extract_enabled:
        values = [elements[field] for field in fields if elements.get(field)]
        for first_index in range(len(values)):
            for second_index in range(first_index + 1, len(values)):
                candidates.append(f"{values[first_index]} {values[second_index]}")
        # Field values alone are useful rewrites when only one element exists.
        for value in values:
            if value and value != query.strip():
                candidates.append(value)
    else:
        for index in range(len(clauses) - 1):
            candidates.append(f"{clauses[index]} {clauses[index + 1]}")

    rewrites: list[str] = []
    normalized_query = query.strip()
    for candidate in candidates:
        text = candidate.strip()
        if not text or text == normalized_query or text in rewrites:
            continue
        rewrites.append(text)
        if len(rewrites) >= rewritten_limit:
            break

    terms: list[str] = []
    seen: set[str] = set()

    def add(value: Any) -> None:
        if not isinstance(value, str):
            return
        text = value.strip()
        if not text or text in seen:
            return
        seen.add(text)
        terms.append(text)

    add(query)
    for clause in clauses:
        add(clause)
    if extract_enabled:
        for field in fields:
            add(elements.get(field))
    for rewrite in rewrites:
        add(rewrite)
    return {
        "elements": elements,
        "rewrites": rewrites,
        "terms": terms[:terms_limit],
        "clauses": clauses,
    }


def rrf_fuse(ranked_lists: Iterable[Sequence[str]], *, k: int) -> list[tuple[str, float]]:
    """Reciprocal-rank fusion ``sum(1 / (k + rank))`` with rank starting at 1."""

    if isinstance(k, bool) or not isinstance(k, int) or k < 1:
        raise ValueError("rrf k must be a positive integer")
    scores: dict[str, float] = {}
    for ranked in ranked_lists:
        seen_in_list: set[str] = set()
        for rank, node_id in enumerate(ranked, start=1):
            if not isinstance(node_id, str) or not node_id:
                continue
            if node_id in seen_in_list:
                continue
            seen_in_list.add(node_id)
            scores[node_id] = scores.get(node_id, 0.0) + 1.0 / (float(k) + float(rank))
    return sorted(scores.items(), key=lambda item: (-item[1], item[0]))
