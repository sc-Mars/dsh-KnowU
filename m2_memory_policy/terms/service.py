"""Term extraction service: normalization, ordinary word nodes and atomic reuse."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Mapping, Sequence

from m1_memory_core.retrieval import extract_query_terms, normalize_term_title
from m1_memory_core.storage import Actor

from ..write.errors import WRITE_REQUEST_INVALID_CODE, PolicyError
from ..write.params import resolve_policy_params
from ..write.text import is_anchor_id
from .shell import is_term_shell


def _read_raw(source: Any, key: str) -> Any:
    getter = getattr(source, "get", None)
    if not callable(getter):
        raise TypeError("parameter source must provide get(key)")
    return getter(key)


def _read_bool(source: Any, key: str) -> bool:
    getter = getattr(source, "get_bool", None)
    value = getter(key) if callable(getter) else _read_raw(source, key)
    if not isinstance(value, bool):
        raise TypeError(f"{key} must be a boolean")
    return value


def _read_int(source: Any, key: str) -> int:
    getter = getattr(source, "get_int", None)
    value = getter(key) if callable(getter) else _read_raw(source, key)
    if isinstance(value, bool) or not isinstance(value, int):
        raise TypeError(f"{key} must be an integer")
    return value


@dataclass(frozen=True)
class TermExtractionSettings:
    """Effective hot-reloadable term/T10 parameters (no second default source)."""

    writeback_enabled: bool
    writeback_first_round_enabled: bool
    max_terms_per_query: int
    traditional_simplified: bool
    title_nfkc: bool
    title_trim: bool
    title_collapse_whitespace: bool
    title_strip_trailing_punctuation: bool
    title_case_fold_latin: bool


class TermExtractionService:
    """Extract terms and get-or-create ordinary nodes using the M2 write entry."""

    def __init__(
        self,
        engine: Any,
        parameter_source: Any,
        *,
        write_service: Any | None = None,
    ) -> None:
        self._engine = engine
        self._parameters = parameter_source
        if write_service is None:
            from ..write.service import WritePolicyService

            write_service = WritePolicyService(engine, parameter_source)
        self._write = write_service

    @property
    def engine(self) -> Any:
        return self._engine

    @property
    def write_service(self) -> Any:
        return self._write

    # ------------------------------------------------------------------ parameters
    def load_settings(self) -> TermExtractionSettings:
        params = resolve_policy_params(self._parameters)
        return TermExtractionSettings(
            writeback_enabled=_read_bool(
                self._parameters, "retrieval.writeback_terms_enabled"
            ),
            writeback_first_round_enabled=_read_bool(
                self._parameters, "retrieval.writeback_terms_first_round_enabled"
            ),
            max_terms_per_query=_read_int(
                self._parameters, "term_extract.max_terms_per_query"
            ),
            traditional_simplified=_read_bool(
                self._parameters, "term_extract.normalize.traditional_simplified"
            ),
            title_nfkc=params.title_nfkc,
            title_trim=params.title_trim,
            title_collapse_whitespace=params.title_collapse_whitespace,
            title_strip_trailing_punctuation=params.title_strip_trailing_punctuation,
            title_case_fold_latin=params.title_case_fold_latin,
        )

    def normalize_title(self, raw: Any) -> str:
        params = resolve_policy_params(self._parameters)
        traditional = _read_bool(
            self._parameters, "term_extract.normalize.traditional_simplified"
        )
        return normalize_term_title(
            raw,
            trim=params.title_trim,
            nfkc=params.title_nfkc,
            collapse_whitespace=params.title_collapse_whitespace,
            strip_trailing_punctuation=params.title_strip_trailing_punctuation,
            case_fold_latin=params.title_case_fold_latin,
            traditional_simplified=traditional,
        )

    # ------------------------------------------------------------------ extraction
    def extract_terms(
        self, query: str, *, max_terms: int | None = None
    ) -> list[dict[str, Any]]:
        """Extract weighted terms, merge forms that normalize to the same word."""

        settings = self.load_settings()
        limit = settings.max_terms_per_query if max_terms is None else int(max_terms)
        if isinstance(limit, bool) or limit < 1:
            raise ValueError("max_terms must be an integer >= 1")
        raw_limit = min(max(limit * 8, 64), 250)
        raw = extract_query_terms(query, max_terms=raw_limit)
        merged: dict[str, dict[str, Any]] = {}
        for item in raw:
            normalized = self.normalize_title(item["term"])
            if not normalized:
                continue
            existing = merged.get(normalized)
            if existing is None:
                merged[normalized] = {
                    "term": item["term"],
                    "normalized": normalized,
                    "weight": int(item["weight"]),
                    "position": int(item["position"]),
                }
            else:
                existing["weight"] = int(existing["weight"]) + int(item["weight"])
                existing["position"] = min(
                    int(existing["position"]), int(item["position"])
                )
        ordered = sorted(
            merged.values(),
            key=lambda entry: (
                -int(entry["weight"]),
                int(entry["position"]),
                str(entry["normalized"]),
            ),
        )
        return ordered[:limit]

    # ------------------------------------------------------------------ reuse lookup
    def _existing_same_title_node(
        self, scene_id: str, normalized_title: str
    ) -> str | None:
        """Prefer a substantive same-title card; fall back to a term_shell.

        v5.1.2 KU-PRD-C-6030: term write-back reusing a substantive node must
        bind/rebind term_keys only; when a title has both a legacy shell and a
        substantive card, the real card is the binding target.
        """

        superseded = {
            edge.src_id
            for edge in self._engine.edges.list(
                edge_type="supersede", status="active"
            )
        }
        shell_candidate: str | None = None
        record = self._engine.term_keys.get(scene_id, normalized_title)
        if record is not None:
            node = self._engine.nodes.get(record["node_id"])
            if (
                node is not None
                and node.status == "active"
                and node.id not in superseded
                and node.scene_id == scene_id
                and not is_anchor_id(node.id)
            ):
                if not is_term_shell(node):
                    return node.id
                shell_candidate = node.id
        for node in self._engine.nodes.list(status="active", exclude_anchors=True):
            if node.id in superseded or is_anchor_id(node.id):
                continue
            if node.scene_id != scene_id:
                continue
            if self.normalize_title(node.title) != normalized_title:
                continue
            if not is_term_shell(node):
                return node.id
            if shell_candidate is None:
                shell_candidate = node.id
        return shell_candidate

    # ------------------------------------------------------------------ upsert API
    def get_or_create_term(
        self,
        title: str,
        *,
        scene_id: str,
        source_refs: Sequence[Mapping[str, Any]] | None = None,
        evidence: Sequence[Mapping[str, Any]] | None = None,
        body: str = "",
        type: str | None = None,
        actor: Actor | None = None,
        operation_id: str | None = None,
    ) -> dict[str, Any]:
        """Return the same-scene ordinary node for a normalized word.

        A brand-new word node is created only through the M2 write gate and the
        M1 atomic TermUpsertOp.  Empty-body shells without a valid retrieval
        event source are blocked by the quality/source gate.
        """

        op_actor = actor or Actor("program", "program:term-extraction")
        if not isinstance(title, str) or not title.strip():
            raise PolicyError(
                WRITE_REQUEST_INVALID_CODE,
                "term title must be a non-empty string",
                details={"field": "title"},
            )
        if not isinstance(scene_id, str) or not scene_id.strip():
            raise PolicyError(
                WRITE_REQUEST_INVALID_CODE,
                "scene_id is required for term get-or-create",
                details={"field": "scene_id"},
            )
        normalized = self.normalize_title(title)
        if not normalized:
            raise PolicyError(
                WRITE_REQUEST_INVALID_CODE,
                "term title is empty after normalization",
                details={"field": "title"},
            )
        preferred = self._existing_same_title_node(scene_id, normalized)
        request = {
            "title": title.strip(),
            "body": "" if body is None else str(body),
            "source_kind": "retrieval_event",
            "source_refs": [dict(item) for item in (source_refs or ())],
            "evidence": [dict(item) for item in (evidence or ())],
            "scene_id": scene_id,
            "type": type,
        }
        receipt = self._write.upsert_term_node(
            request,
            normalized_title=normalized,
            preferred_node_id=preferred,
            actor=op_actor,
            operation_id=operation_id,
        )
        if isinstance(receipt, Mapping) and receipt.get("node_id"):
            receipt = dict(receipt)
            receipt["normalized_title"] = normalized
            receipt["scene_id"] = scene_id
        return receipt

    def get_or_create_term_request(
        self,
        request: Mapping[str, Any],
        *,
        actor: Actor | None = None,
        operation_id: str | None = None,
    ) -> dict[str, Any]:
        """Compatibility adapter for the legacy retrieval_word_upsert request shape."""

        payload = dict(request or {})
        return self.get_or_create_term(
            payload.get("title"),
            scene_id=payload.get("scene_id"),
            source_refs=payload.get("source_refs") or (),
            evidence=payload.get("evidence") or (),
            body=payload.get("body", "") or "",
            type=payload.get("type"),
            actor=actor,
            operation_id=operation_id,
        )


__all__ = [
    "TermExtractionService",
    "TermExtractionSettings",
]
