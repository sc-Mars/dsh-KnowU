"""Structured active-query no-hit payload (M-30/M-31)."""

from __future__ import annotations

from typing import Any

from .errors import InjectionError

NO_HIT_MESSAGE = "未找到匹配记忆"
NO_HIT_MESSAGE_CODE = "no_matching_memory"


def active_query_no_result(query_id: str) -> dict[str, Any]:
    if not isinstance(query_id, str) or not query_id.strip():
        raise InjectionError("query_id_required", "主动查询无命中结果必须携带非空 query_id")
    return {
        "matches": [],
        "empty": True,
        "pending_related": 0,
        "query_id": query_id,
        "message": NO_HIT_MESSAGE,
        "message_code": NO_HIT_MESSAGE_CODE,
    }
