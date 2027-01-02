"""Engine handler module for ``log_search`` + read-only provenance (wired by T-1834).

No facade/registry/tool_specs edits happen here.  ``LogSearchTools`` implements
the frozen read-only B.3.2 ``log_search`` contract over ``LogSearchService``;
``ProvenanceTools`` exposes the additive ``read_memory`` provenance payload and
the read-only trace helper for T-1834 wiring.  ``build_original_chain_link_port``
assembles the 5754 full-tier P-link port from injected T-1828/T-1829 public
interfaces (the p_links function is injected by composition so this module does
not import undeclared M2 subpackages).
"""

from __future__ import annotations

from typing import Any, Callable, Mapping

from m1_memory_core.retrieval import (
    OriginalChainLinker,
    OriginalChainLinkPort,
    RetrievalError,
)

from ..mcp.errors import ToolError

_INVALID_CODES = ("invalid_argument", "invalid_query", "invalid_top_k")
_LAYER_LABELS = {"memory": "记忆层", "log": "原文层"}


def _log_search_additive(result: Mapping[str, Any]) -> dict[str, Any]:
    """Pass through v5.1.2 additive fields while keeping the legacy envelope intact.

    The engine service already emits ``source_layer_label``, the log item fields
    (``reference_pointers``/``readback_status``/...) and
    ``retrieval.log_layer.{reason,disabled_cause,source_layer_label}``.  This
    wrapper copies the mapping (no legacy key is dropped or rewritten) and only
    fills the additive layer label when an older/partial service payload lacks
    it, so the handler stays backward compatible.
    """

    payload = dict(result)
    results = payload.get("results")
    if isinstance(results, list):
        normalized: list[Any] = []
        for item in results:
            if isinstance(item, Mapping):
                entry = dict(item)
                layer = entry.get("source_layer")
                if (
                    "source_layer_label" not in entry
                    and isinstance(layer, str)
                    and layer in _LAYER_LABELS
                ):
                    entry["source_layer_label"] = _LAYER_LABELS[layer]
                normalized.append(entry)
            else:
                normalized.append(item)
        payload["results"] = normalized
    retrieval = payload.get("retrieval")
    if isinstance(retrieval, Mapping):
        retrieval_view = dict(retrieval)
        log_layer = retrieval_view.get("log_layer")
        if isinstance(log_layer, Mapping):
            layer_view = dict(log_layer)
            layer_view.setdefault("source_layer_label", _LAYER_LABELS["log"])
            retrieval_view["log_layer"] = layer_view
        payload["retrieval"] = retrieval_view
    return payload


def _tool_error(exc: Exception) -> ToolError:
    code = getattr(exc, "code", None)
    message = getattr(exc, "message", None) or str(exc) or "log_search failed"
    details = dict(getattr(exc, "details", None) or {})
    if isinstance(code, str) and code in _INVALID_CODES:
        details["engine_code"] = code
        return ToolError("invalid_argument", message, details=details)
    return ToolError(code if isinstance(code, str) and code else "internal_error", message, details=details)


class PLinkPortAdapter:
    """Adapter that calls the injected T-1829 ``feedback.p_links.apply_p_links`` function."""

    def __init__(
        self,
        write_service: Any,
        actor: Any,
        *,
        apply_p_links_fn: Callable[..., Any],
    ) -> None:
        self._write = write_service
        self._actor = actor
        self._apply = apply_p_links_fn

    def apply_p_links(
        self,
        query_id: str,
        pairs: Any,
        *,
        source: str,
        actor: Any | None = None,
        query_round_id: str | None = None,
        result_node_ids: Any = None,
        query_term_node_ids: Any = None,
    ) -> Mapping[str, Any]:
        return self._apply(
            self._write,
            query_id,
            pairs,
            source=source,
            actor=actor or self._actor,
            query_round_id=query_round_id,
            result_node_ids=result_node_ids,
            query_term_node_ids=query_term_node_ids,
        )


def build_original_chain_link_port(
    engine: Any,
    *,
    terms_port: Any,
    write_service: Any,
    apply_p_links_fn: Callable[..., Any],
    actor: Any,
) -> OriginalChainLinkPort:
    """Assemble the drop-in ``RetrievalService(link_port=...)`` for 5754 full-tier P links."""

    linker = OriginalChainLinker(
        engine,
        terms_port=terms_port,
        p_link_port=PLinkPortAdapter(
            write_service, actor, apply_p_links_fn=apply_p_links_fn
        ),
        actor=actor,
    )
    return OriginalChainLinkPort(linker)


class LogSearchTools:
    """Handler for the frozen ``log_search`` tool contract (read-only)."""

    def __init__(self, log_search_service: Any) -> None:
        self._service = log_search_service

    @property
    def service(self) -> Any:
        return self._service

    def _require_service(self) -> Any:
        if self._service is None:
            raise ToolError(
                "internal_error",
                "日志检索服务尚未接入（log_search service unavailable）",
                details={"capability": "log_search"},
            )
        return self._service

    @staticmethod
    def _scene_id(arguments: Mapping[str, Any]) -> str:
        scene_id = arguments.get("scene_id") or arguments.get("project_id")
        if not isinstance(scene_id, str) or not scene_id.strip():
            raise ToolError(
                "invalid_argument",
                "场景未解析（scene_id/project_id 等价）；不会默认落到某个场景",
            )
        return scene_id

    def log_search(self, arguments: Mapping[str, Any]) -> Mapping[str, Any]:
        service = self._require_service()
        query = arguments.get("query")
        if not isinstance(query, str) or not query.strip():
            raise ToolError(
                "invalid_argument", "query 必须是非空字符串", details={"field": "query"}
            )
        scene_id = self._scene_id(arguments)
        source_layer = arguments.get("source_layer", "all")
        if source_layer not in ("all", "memory", "log"):
            raise ToolError(
                "invalid_argument",
                "source_layer 只能是 all/memory/log",
                details={"field": "source_layer"},
            )
        top_k = arguments.get("top_k")
        settings = getattr(service, "settings", None)
        max_top_k = getattr(settings, "max_result_top_k", None)
        if top_k is not None:
            if isinstance(top_k, bool) or not isinstance(top_k, int) or top_k < 1:
                raise ToolError(
                    "invalid_argument", "top_k 必须是 >=1 的整数", details={"field": "top_k"}
                )
            if isinstance(max_top_k, int) and top_k > max_top_k:
                raise ToolError(
                    "invalid_argument",
                    f"top_k 超过 search.result.max_top_k={max_top_k}，不静默截断",
                    details={"field": "top_k", "max_top_k": max_top_k},
                )
        include_content = arguments.get("include_content", False)
        if not isinstance(include_content, bool):
            raise ToolError(
                "invalid_argument",
                "include_content 必须是布尔值",
                details={"field": "include_content"},
            )
        query_kwargs: dict[str, Any] = {
            "source_layer": source_layer,
            "top_k": top_k,
            "include_content": include_content,
        }
        raw_scope = arguments.get("__scene_scope")
        if isinstance(raw_scope, (list, tuple)) and raw_scope:
            query_kwargs["scene_scope"] = list(raw_scope)
        try:
            result = service.query(scene_id, query, **query_kwargs)
        except RetrievalError as exc:
            raise _tool_error(exc) from exc
        return _log_search_additive(result)

    def drill(self, arguments: Mapping[str, Any]) -> Mapping[str, Any]:
        """Internal full-tier drill by log ref id/pointer (not a new MCP tool)."""

        service = self._require_service()
        ref_id = arguments.get("ref_id")
        pointer = arguments.get("pointer")
        include_content = arguments.get("include_content", True)
        if not isinstance(include_content, bool):
            raise ToolError(
                "invalid_argument",
                "include_content 必须是布尔值",
                details={"field": "include_content"},
            )
        try:
            result = service.drill(
                ref_id if isinstance(ref_id, str) else None,
                pointer=pointer if isinstance(pointer, Mapping) else None,
                include_content=include_content,
                scene_id=arguments.get("scene_id"),
            )
        except RetrievalError as exc:
            raise _tool_error(exc) from exc
        payload = _log_search_additive(result)
        # Writable full-tier drill call site for the 5754 fragment -> query-side
        # term P-link chain.  Only runs when the caller supplies the confirming
        # query context (query_id + scene): readback itself stays read-only, and
        # an un-deposited fragment links nothing (no auto-created A/B nodes).
        query_id = arguments.get("query_id")
        scene_id = arguments.get("scene_id")
        pointers = payload.get("reference_pointers")
        validated_pointer = (
            pointers[0]
            if isinstance(pointers, list) and pointers and isinstance(pointers[0], Mapping)
            else None
        )
        if (
            isinstance(query_id, str)
            and query_id.strip()
            and isinstance(scene_id, str)
            and scene_id.strip()
            and validated_pointer is not None
        ):
            try:
                linker = getattr(service, "linker", None)
                if linker is None:
                    raise RuntimeError("log_search linker unavailable")
                payload["p_link"] = dict(
                    linker.link_fragment(
                        query_id.strip(),
                        scene_id.strip(),
                        validated_pointer,
                        query_text=arguments.get("query_text")
                        or arguments.get("query")
                        or "",
                        round_kind="drill",
                    )
                )
            except Exception as exc:  # noqa: BLE001 - P link failure never blocks drill
                payload["p_link"] = {
                    "linked": False,
                    "reason": "p_link_failed",
                    "error": {
                        "code": getattr(exc, "code", "p_link_failed"),
                        "message": str(exc)[:200],
                    },
                }
        return payload


class ProvenanceTools:
    """Handler helper for read-only provenance (read_memory additive; no new tool name)."""

    def __init__(self, provenance_service: Any) -> None:
        self._service = provenance_service

    def _require_service(self) -> Any:
        if self._service is None:
            raise ToolError(
                "internal_error",
                "出处溯源服务尚未接入（provenance service unavailable）",
                details={"capability": "provenance"},
            )
        return self._service

    @staticmethod
    def _node_id(arguments: Mapping[str, Any]) -> str:
        node_id = arguments.get("node_id") or arguments.get("card_id")
        if not isinstance(node_id, str) or not node_id.strip():
            raise ToolError(
                "invalid_argument",
                "node_id/card_id 必须是非空字符串",
                details={"field": "node_id"},
            )
        return node_id

    def trace(self, arguments: Mapping[str, Any]) -> Mapping[str, Any]:
        service = self._require_service()
        node_id = self._node_id(arguments)
        try:
            return dict(service.trace(node_id))
        except Exception as exc:  # noqa: BLE001 - structured mapping only
            raise _tool_error(exc) from exc

    def read_memory_additive(self, arguments: Mapping[str, Any]) -> Mapping[str, Any]:
        """Payload T-1834 merges into read_memory: provenance + reference_readback_status."""

        service = self._require_service()
        node_id = self._node_id(arguments)
        try:
            return dict(service.read_memory_provenance(node_id))
        except Exception as exc:  # noqa: BLE001
            raise _tool_error(exc) from exc


__all__ = [
    "LogSearchTools",
    "PLinkPortAdapter",
    "ProvenanceTools",
    "build_original_chain_link_port",
]
