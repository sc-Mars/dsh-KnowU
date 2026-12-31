"""T10 retrieval write-back port over TermExtractionService + P links."""

from __future__ import annotations

from typing import Any, Mapping, Sequence

from m1_memory_core.storage import Actor

from .service import TermExtractionService


class TermWritebackPort:
    """Called by RetrievalService on formal hits (first round / full tier).

    The port owns all T10 policy: ``retrieval.writeback_terms_enabled`` and
    ``retrieval.writeback_terms_first_round_enabled`` are read on every call
    (hot), extraction respects ``term_extract.max_terms_per_query``, and links
    go through the single P entry point as ordinary related P <= 0.3.
    """

    def __init__(
        self,
        write_service: Any,
        actor: Actor | None = None,
        *,
        parameter_source: Any | None = None,
    ) -> None:
        self._write = write_service
        self._actor = actor or Actor("agent", "agent:term-writeback")
        self._parameters = (
            parameter_source
            if parameter_source is not None
            else write_service.parameters
        )
        self._terms = TermExtractionService(
            write_service.engine, self._parameters, write_service=write_service
        )

    @property
    def terms(self) -> TermExtractionService:
        return self._terms

    @staticmethod
    def _unique_strs(values: Sequence[Any] | None) -> list[str]:
        ordered: list[str] = []
        seen: set[str] = set()
        for value in values or ():
            if not isinstance(value, str) or not value.strip():
                continue
            if value in seen:
                continue
            seen.add(value)
            ordered.append(value)
        return ordered

    def request_writeback(self, request: Mapping[str, Any]) -> dict[str, Any]:
        settings = self._terms.load_settings()
        query_id = request.get("query_id")
        scene_id = request.get("scene_id")
        raw_round = request.get("round_kind") or "first"
        round_kind = raw_round if raw_round in ("first", "full") else "first"
        base: dict[str, Any] = {
            "enabled": bool(settings.writeback_enabled),
            "query_id": query_id if isinstance(query_id, str) else None,
            "scene_id": scene_id if isinstance(scene_id, str) else None,
            "round_kind": round_kind,
            "max_terms_per_query": int(settings.max_terms_per_query),
            "terms": [],
            "node_ids": [],
            "result_node_ids": [],
            "pairs": 0,
            "links_created": 0,
            "links_strengthened": 0,
            "noops": 0,
            "deduped": 0,
            "blocked_terms": [],
        }
        if not settings.writeback_enabled:
            return {**base, "skipped": True, "reason": "writeback_terms_disabled"}
        if round_kind == "first" and not settings.writeback_first_round_enabled:
            return {**base, "skipped": True, "reason": "first_round_writeback_disabled"}
        if not isinstance(query_id, str) or not query_id.strip():
            return {**base, "skipped": True, "reason": "query_id_required"}
        query_id = query_id.strip()
        base["query_id"] = query_id
        if not isinstance(scene_id, str) or not scene_id.strip():
            return {**base, "skipped": True, "reason": "scene_required"}
        results = self._unique_strs(request.get("result_node_ids"))
        base["result_node_ids"] = list(results)
        if not results:
            return {**base, "skipped": True, "reason": "no_hits"}
        query = request.get("query")
        if not isinstance(query, str) or not query.strip():
            query_terms = self._unique_strs(request.get("query_terms"))
            query = " ".join(query_terms)
        extracted = self._terms.extract_terms(query) if query.strip() else []
        if not extracted:
            return {**base, "skipped": True, "reason": "no_terms"}
        source_ref = {"kind": "event", "event_id": query_id}
        evidence = [dict(source_ref)]
        entries: list[dict[str, Any]] = []
        node_ids: list[str] = []
        blocked: list[dict[str, Any]] = []
        for item in extracted:
            receipt = self._terms.get_or_create_term(
                item["term"],
                scene_id=scene_id,
                source_refs=[source_ref],
                evidence=evidence,
                actor=self._actor,
            )
            node_id = receipt.get("node_id") if isinstance(receipt, Mapping) else None
            if not isinstance(node_id, str) or not node_id:
                error = receipt.get("error") if isinstance(receipt, Mapping) else None
                details = error.get("details") if isinstance(error, Mapping) else {}
                blocked.append(
                    {
                        "term": item["term"],
                        "normalized": item["normalized"],
                        "stage": receipt.get("stage_reached") if isinstance(receipt, Mapping) else None,
                        "reason": (details or {}).get("reason_code"),
                    }
                )
                continue
            entries.append(
                {
                    "term": item["term"],
                    "normalized": item["normalized"],
                    "weight": int(item["weight"]),
                    "node_id": node_id,
                    "created": bool(receipt.get("created")),
                    "reused": bool(receipt.get("reused")),
                }
            )
            if node_id not in node_ids:
                node_ids.append(node_id)
        base["terms"] = entries
        base["node_ids"] = list(node_ids)
        base["blocked_terms"] = blocked
        term_set = set(node_ids)
        pairs: list[tuple[str, str]] = []
        seen_pairs: set[tuple[str, str]] = set()
        for term_id in node_ids:
            for result_id in results:
                if result_id == term_id or result_id in term_set:
                    continue
                canonical = (
                    (term_id, result_id)
                    if term_id < result_id
                    else (result_id, term_id)
                )
                if canonical in seen_pairs:
                    continue
                seen_pairs.add(canonical)
                pairs.append((term_id, result_id))
        base["pairs"] = len(pairs)
        if not pairs:
            return {**base, "skipped": False, "reason": "no_pairs"}
        from ..feedback.p_links import apply_p_links

        round_id = request.get("query_round_id")
        if not isinstance(round_id, str) or not round_id:
            round_id = f"{query_id}:{round_kind}"
        p_summary = apply_p_links(
            self._write,
            query_id,
            pairs,
            source="query_term_extraction_backlink",
            actor=self._actor,
            query_round_id=round_id,
            result_node_ids=results,
            query_term_node_ids=node_ids,
        )
        base.update(
            {
                "skipped": False,
                "reason": None,
                "query_round_id": round_id,
                "links_created": int(p_summary.get("links_created", 0)),
                "links_strengthened": int(p_summary.get("links_strengthened", 0)),
                "noops": int(p_summary.get("noops", 0)),
                "deduped": int(p_summary.get("deduped", 0)),
                "p_source": p_summary.get("source"),
                "p_skipped": list(p_summary.get("skipped") or []),
            }
        )
        return base


__all__ = ["TermWritebackPort"]
