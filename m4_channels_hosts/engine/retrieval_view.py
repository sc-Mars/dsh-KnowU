"""MCP retrieval views: query match shaping and full-tier drill-down responses."""

from __future__ import annotations

from typing import Any, Mapping

from m1_memory_core.retrieval import RetrievalService
from m1_memory_core.storage import MemoryEngine
from m2_memory_policy.injection import classify_provenance
from m4_channels_hosts.mcp import ToolError


class RetrievalView:
    """Decorates retrieval envelopes with the frozen public fields and provenance metadata."""

    def __init__(self, engine: MemoryEngine, retrieval: RetrievalService) -> None:
        self._engine = engine
        self._retrieval = retrieval

    def query(self, arguments: Mapping[str, Any]) -> Mapping[str, Any]:
        scene_id = arguments.get("scene_id") or arguments.get("project_id")
        if not isinstance(scene_id, str) or not scene_id.strip():
            raise ToolError(
                "invalid_argument",
                "场景未解析（旧键 project_id 等价）；不会默认落到某个场景",
            )
        include_content = bool(arguments.get("include_content"))
        # piggyback feedback is processed by the MCP channel layer (single pipeline),
        # never twice; the retrieval service only handles retrieval itself here.
        envelope = self._retrieval.query(
            scene_id,
            arguments.get("query"),
            top_k=arguments.get("top_k"),
            include_superseded=arguments.get("include_superseded"),
            scene_scope=arguments.get("__scene_scope"),
        )
        matches: list[dict[str, Any]] = []
        for match in envelope.get("matches") or []:
            if not isinstance(match, Mapping):
                continue
            node_id = match.get("node_id") or match.get("card_id")
            node = self._engine.nodes.get(node_id) if isinstance(node_id, str) else None
            item = dict(match)
            item["card_id"] = node_id
            preview = ""
            simple = match.get("simple_tier")
            if isinstance(simple, Mapping):
                preview = str(simple.get("preview") or "")
            body = node.body if node is not None else ""
            item["content"] = body if include_content else preview
            if node is not None:
                item["last_activated_at"] = node.updated_at
                item["source"] = (
                    "hook_capture" if node.source_kind in ("hook_capture", "capture") else "model_save"
                )
                if node.source_refs:
                    first_ref = node.source_refs[0]
                    if isinstance(first_ref, Mapping):
                        ref_text = first_ref.get("uri") or first_ref.get("event_id")
                        if isinstance(ref_text, str):
                            item["source_ref"] = ref_text
                try:
                    item["source_category"] = classify_provenance(node).value
                except Exception:  # noqa: BLE001 - additive metadata must never break retrieval
                    pass
            matches.append(item)
        envelope["matches"] = matches
        return envelope

    def read(self, arguments: Mapping[str, Any]) -> Mapping[str, Any]:
        node_id = arguments.get("node_id") or arguments.get("card_id")
        detail = self._retrieval.read_node(
            node_id,
            query_id=arguments.get("query_id"),
            scene_id=arguments.get("scene_id") or arguments.get("project_id"),
            pointer=arguments.get("pointer") if isinstance(arguments.get("pointer"), Mapping) else None,
        )
        content = detail.get("content")
        content_map = content if isinstance(content, Mapping) else {}
        node = self._engine.nodes.get(node_id) if isinstance(node_id, str) else None
        result = dict(detail)
        body = content_map.get("body")
        result["content"] = body if isinstance(body, str) else ""
        result["card_id"] = detail.get("node_id")
        result["status"] = node.status if node is not None else "active"
        result["source_refs"] = [dict(item) for item in node.source_refs] if node is not None else []
        result["created_at"] = node.created_at if node is not None else ""
        result["last_activated_at"] = node.updated_at if node is not None else ""
        result["reference_text"] = content_map.get("reference_text")
        result["reference_pointers"] = list(content_map.get("reference_pointers") or [])
        result["original_index_refs"] = list(content_map.get("original_index_refs") or [])
        if node is not None:
            try:
                result["source_category"] = classify_provenance(node).value
            except Exception:  # noqa: BLE001
                pass
        return result
