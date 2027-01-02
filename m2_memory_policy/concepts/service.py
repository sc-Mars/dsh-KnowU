"""ConceptPromotionService: >=N eligible referencing nodes -> one ordinary upper node.

v5.1.2 (F1/M-158): concept promotion still reuses ordinary nodes and ordinary
``related`` edges only.  ``concept.promote_edge_type`` is ``related`` (default,
from the parameter registry) or ``none`` (promotion without connecting edges);
any other value is rejected with ``E_PARAM_INVALID_VALUE``.  Rule-based P for the
source-card -> concept-node pairs is written exclusively through the single
controlled entry ``WritePolicyService.apply_retrieval_p_links`` with
``source="concept_promotion"``, ``query_id=f"concept_promote:{op_id}"`` and
``query_round_id=f"{op_id}:promote"`` so the shared cap/step/evidence/ledger rules
apply unchanged (U/A are never touched).

Write order is node -> op (append-only commit point carrying the fixed
``source_node_ids`` snapshot, ``metadata.edge_type`` and
``after_snapshot.concept_pairs``) -> P.  Later calls for an existing promotion
only repair missing P links for the recorded snapshot; new referencing cards are
never absorbed, and repeated calls are idempotent through the edge ledger.  A
``none`` record is repaired only when the caller explicitly promotes again while
the current parameter is ``related``.  No save hook, scheduler, periodic
reflection or startup backfill is implemented here.
"""

from __future__ import annotations

from typing import Any, Mapping, Sequence

from m1_memory_core.storage import (
    Actor,
    NodeRecord,
    StorageError,
    canonical_json,
    sha256_hex,
)

from ..terms.service import TermExtractionService
from ..write.errors import WRITE_REQUEST_INVALID_CODE, PolicyError
from ..write.text import is_anchor_id

P_SOURCE = "concept_promotion"
_EDGE_TYPES = ("related", "none")
_MIN_REFS_LOWER = 2
_MIN_REFS_UPPER = 20


def _node_snapshot(node: NodeRecord) -> dict[str, Any]:
    return {
        "title": node.title,
        "body": node.body,
        "source_kind": node.source_kind,
        "source_refs": [dict(item) for item in node.source_refs],
        "evidence": [dict(item) for item in node.evidence],
        "type": node.type,
        "status": node.status,
        "revision": node.revision,
        "updated_at": node.updated_at,
    }


def _empty_p_links(
    op_id: str | None = None,
    *,
    reason: str | None = None,
    node_id: str | None = None,
) -> dict[str, Any]:
    """Summary shape matching ``apply_retrieval_p_links`` with zero delta written."""

    summary: dict[str, Any] = {
        "query_id": f"concept_promote:{op_id}" if op_id else None,
        "links_created": 0,
        "links_strengthened": 0,
        "noops": 0,
        "actions": [],
        "source": P_SOURCE,
        "query_round_id": f"{op_id}:promote" if op_id else None,
        "deduped": 0,
        "skipped": [],
    }
    if reason is not None:
        summary["reason"] = reason
    if node_id is not None:
        summary["node_id"] = node_id
    return summary


class ConceptPromotionService:
    def __init__(
        self,
        engine: Any,
        parameter_source: Any,
        *,
        write_service: Any | None = None,
        term_service: TermExtractionService | None = None,
    ) -> None:
        self._engine = engine
        self._parameters = parameter_source
        if term_service is None:
            term_service = TermExtractionService(
                engine, parameter_source, write_service=write_service
            )
        self._terms = term_service
        if write_service is None:
            write_service = getattr(term_service, "write_service", None)
        if write_service is None:
            from ..write.service import WritePolicyService

            write_service = WritePolicyService(engine, parameter_source)
        self._write = write_service

    @property
    def engine(self) -> Any:
        return self._engine

    @property
    def terms(self) -> TermExtractionService:
        return self._terms

    @property
    def write_service(self) -> Any:
        return self._write

    # ------------------------------------------------------------------ parameters
    def _bool_param(self, key: str) -> bool:
        getter = getattr(self._parameters, "get_bool", None)
        value = getter(key) if callable(getter) else self._parameters.get(key)
        if not isinstance(value, bool):
            raise TypeError(f"{key} must be a boolean")
        return value

    def _int_param(self, key: str) -> int:
        getter = getattr(self._parameters, "get_int", None)
        value = getter(key) if callable(getter) else self._parameters.get(key)
        if isinstance(value, bool) or not isinstance(value, int):
            raise TypeError(f"{key} must be an integer")
        return value

    def _edge_type(self) -> str:
        value = self._parameters.get("concept.promote_edge_type")
        if value not in _EDGE_TYPES:
            raise PolicyError(
                "E_PARAM_INVALID_VALUE",
                "concept.promote_edge_type 仅允许 related 或 none",
                details={
                    "parameter": "concept.promote_edge_type",
                    "value": value,
                    "allowed": list(_EDGE_TYPES),
                },
            )
        return value

    def _min_refs(self) -> int:
        value = self._int_param("concept.promote_min_refs")
        if value < _MIN_REFS_LOWER or value > _MIN_REFS_UPPER:
            raise PolicyError(
                "E_PARAM_INVALID_VALUE",
                "concept.promote_min_refs 必须在 2..20 之间",
                details={
                    "parameter": "concept.promote_min_refs",
                    "value": value,
                    "allowed_min": _MIN_REFS_LOWER,
                    "allowed_max": _MIN_REFS_UPPER,
                },
            )
        return value

    # ------------------------------------------------------------------ references
    def _superseded_ids(self) -> set[str]:
        return {
            edge.src_id
            for edge in self._engine.edges.list(
                edge_type="supersede", status="active"
            )
        }

    def _reference_eligible(
        self,
        node: NodeRecord | None,
        *,
        scene_id: str,
        normalized_name: str,
        superseded_ids: set[str],
        concept_node_id: str | None = None,
    ) -> bool:
        """Shared eligibility predicate for auto discovery and explicit references.

        Only active, non-anchor, non-superseded ordinary nodes in the same scene
        with a non-empty body count.  The concept node itself and nodes whose
        normalized title equals the concept name never count as references.
        """

        if node is None or node.status != "active":
            return False
        if is_anchor_id(node.id):
            return False
        if node.id in superseded_ids:
            return False
        if node.scene_id != scene_id:
            return False
        if concept_node_id is not None and node.id == concept_node_id:
            return False
        if self._terms.normalize_title(node.title) == normalized_name:
            return False
        body = node.body if isinstance(node.body, str) else ""
        if not body.strip():
            return False
        return True

    def _discover_references(
        self, scene_id: str, normalized_name: str
    ) -> list[NodeRecord]:
        superseded = self._superseded_ids()
        references: list[NodeRecord] = []
        seen: set[str] = set()
        for node in self._engine.nodes.list(status="active", exclude_anchors=True):
            if node.id in seen:
                continue
            seen.add(node.id)
            if not self._reference_eligible(
                node,
                scene_id=scene_id,
                normalized_name=normalized_name,
                superseded_ids=superseded,
            ):
                continue
            haystack_title = self._terms.normalize_title(node.title)
            haystack_body = self._terms.normalize_title(
                node.body if isinstance(node.body, str) else ""
            )
            if normalized_name in haystack_title or normalized_name in haystack_body:
                references.append(node)
        return sorted(references, key=lambda node: node.id)

    def _explicit_references(
        self,
        node_ids: Sequence[str],
        scene_id: str,
        normalized_name: str,
    ) -> tuple[list[NodeRecord], list[str]]:
        references: list[NodeRecord] = []
        ignored: list[str] = []
        seen: set[str] = set()
        superseded = self._superseded_ids()
        for raw_id in node_ids:
            if not isinstance(raw_id, str) or not raw_id.strip():
                raise PolicyError(
                    WRITE_REQUEST_INVALID_CODE,
                    "referenced_node_ids must contain non-empty node ids",
                    details={"field": "referenced_node_ids"},
                )
            if raw_id in seen:
                continue
            seen.add(raw_id)
            node = self._engine.nodes.get(raw_id)
            if node is None or node.status != "active":
                raise PolicyError(
                    WRITE_REQUEST_INVALID_CODE,
                    "referenced node must exist and be active",
                    details={
                        "field": "referenced_node_ids",
                        "node_id": raw_id,
                        "reason": "referenced_node_not_active",
                    },
                )
            if node.scene_id != scene_id:
                raise PolicyError(
                    WRITE_REQUEST_INVALID_CODE,
                    "referenced node must belong to the same scene",
                    details={
                        "field": "referenced_node_ids",
                        "node_id": raw_id,
                        "reason": "referenced_node_scene_mismatch",
                    },
                )
            # Hard validation above is kept; ineligible same-scene nodes are
            # filtered by the shared predicate and surfaced as ignored ids.
            if not self._reference_eligible(
                node,
                scene_id=scene_id,
                normalized_name=normalized_name,
                superseded_ids=superseded,
            ):
                ignored.append(raw_id)
                continue
            references.append(node)
        return references, ignored

    # ------------------------------------------------------------------ controlled P links
    def _ensure_promotion_links(
        self,
        op_id: str,
        node_id: str | None,
        source_node_ids: Sequence[str],
        actor: Actor,
    ) -> dict[str, Any]:
        """Repair/append P links for the recorded snapshot through the single P entry."""

        target = (
            self._engine.nodes.get(node_id)
            if isinstance(node_id, str) and node_id
            else None
        )
        if target is None or target.status != "active":
            return {
                "edges_written": 0,
                "edge_ids": [],
                "p_links": _empty_p_links(
                    op_id, reason="concept_node_inactive", node_id=node_id
                ),
                "reason": "concept_node_inactive",
            }
        pairs: list[tuple[str, str]] = []
        seen: set[str] = set()
        for src in source_node_ids:
            if not isinstance(src, str) or not src or src == node_id or src in seen:
                continue
            seen.add(src)
            pairs.append((src, node_id))
        if not pairs:
            return {
                "edges_written": 0,
                "edge_ids": [],
                "p_links": _empty_p_links(op_id),
                "reason": None,
            }
        summary = self._write.apply_retrieval_p_links(
            f"concept_promote:{op_id}",
            pairs,
            actor=actor,
            source=P_SOURCE,
            query_round_id=f"{op_id}:promote",
        )
        edge_ids: list[str] = []
        for action in summary.get("actions") or ():
            edge_id = action.get("edge_id") if isinstance(action, Mapping) else None
            if isinstance(edge_id, str) and edge_id and edge_id not in edge_ids:
                edge_ids.append(edge_id)
        edges_written = int(summary.get("links_created", 0)) + int(
            summary.get("links_strengthened", 0)
        )
        return {
            "edges_written": edges_written,
            "edge_ids": edge_ids,
            "p_links": dict(summary),
            "reason": None,
        }

    # ------------------------------------------------------------------ idempotent result
    def _existing_result(
        self,
        existing: Any,
        *,
        name: str,
        normalized_name: str,
        scene_id: str,
        min_refs: int,
        edge_type: str,
        enabled: bool,
        actor: Actor,
    ) -> dict[str, Any]:
        target_ids = list(existing.target_node_ids)
        node_id = target_ids[0] if target_ids else None
        target = (
            self._engine.nodes.get(node_id)
            if isinstance(node_id, str) and node_id
            else None
        )
        edges_written = 0
        edge_ids: list[str] = []
        links_reason: str | None = None
        p_links = _empty_p_links(existing.op_id)
        # Only an explicit re-promote reaches this branch.  When the current
        # parameter is related (and the feature is enabled), repair missing
        # pairs for the recorded snapshot; never absorb newly referencing cards.
        if enabled and edge_type == "related":
            outcome = self._ensure_promotion_links(
                existing.op_id, node_id, existing.source_node_ids, actor
            )
            edges_written = outcome["edges_written"]
            edge_ids = outcome["edge_ids"]
            p_links = outcome["p_links"]
            if outcome.get("reason") == "concept_node_inactive":
                links_reason = "concept_node_inactive"
        return {
            "promoted": True,
            "idempotent": True,
            "reason": links_reason or "already_promoted",
            "op_id": existing.op_id,
            "action": "promote",
            "node_id": node_id,
            "target_node_ids": target_ids,
            "source_node_ids": list(existing.source_node_ids),
            "basis": existing.basis,
            "reviewer_kind": existing.reviewer_kind,
            "edge_type": edge_type,
            "edges_written": edges_written,
            "edge_ids": edge_ids,
            "p_links": p_links,
            "ignored_reference_ids": [],
            "links_reason": links_reason,
            "ref_count": len(existing.source_node_ids),
            "min_refs": min_refs,
            "scene_id": scene_id,
            "name": name,
            "normalized_name": normalized_name,
            "node_created": False,
            "node_reused": target is not None,
        }

    # ------------------------------------------------------------------ promote
    def promote(
        self,
        name: str,
        scene_id: str,
        *,
        referenced_node_ids: Sequence[str] | None = None,
        actor: Actor | None = None,
        operation_id: str | None = None,
    ) -> dict[str, Any]:
        """Create/reuse one ordinary upper node when >= threshold nodes reference it.

        ``referenced_node_ids`` is an optional explicit reference list; when omitted
        active ordinary nodes in the same scene whose normalized title/body contain
        the normalized name are auto-discovered.  Both paths share one eligibility
        predicate.  Repeated calls for the same scene and name are idempotent (same
        deterministic op id/record, fixed source snapshot) and only repair missing
        P links of the recorded snapshot when enabled and ``edge_type=related``.
        """

        op_actor = actor or Actor("program", "program:concept-promotion")
        if not isinstance(name, str) or not name.strip():
            raise PolicyError(
                WRITE_REQUEST_INVALID_CODE,
                "concept name must be a non-empty string",
                details={"field": "name"},
            )
        if not isinstance(scene_id, str) or not scene_id.strip():
            raise PolicyError(
                WRITE_REQUEST_INVALID_CODE,
                "scene_id is required for concept promotion",
                details={"field": "scene_id"},
            )
        edge_type = self._edge_type()
        normalized_name = self._terms.normalize_title(name)
        if not normalized_name:
            raise PolicyError(
                WRITE_REQUEST_INVALID_CODE,
                "concept name is empty after normalization",
                details={"field": "name"},
            )
        enabled = self._bool_param("concept.promote_enabled")
        min_refs = self._min_refs()
        op_id = (
            "cpo_"
            + sha256_hex(
                canonical_json(["concept_promote", scene_id, normalized_name])
            )[:32]
        )
        existing = self._engine.relation_ops.get(op_id)
        if existing is not None:
            return self._existing_result(
                existing,
                name=name,
                normalized_name=normalized_name,
                scene_id=scene_id,
                min_refs=min_refs,
                edge_type=edge_type,
                enabled=enabled,
                actor=op_actor,
            )
        base: dict[str, Any] = {
            "promoted": False,
            "idempotent": False,
            "op_id": None,
            "action": "promote",
            "node_id": None,
            "target_node_ids": [],
            "source_node_ids": [],
            "edge_type": edge_type,
            "edges_written": 0,
            "edge_ids": [],
            "p_links": _empty_p_links(),
            "ignored_reference_ids": [],
            "ref_count": 0,
            "min_refs": min_refs,
            "scene_id": scene_id,
            "name": name,
            "normalized_name": normalized_name,
            "node_created": False,
            "node_reused": False,
        }
        if not enabled:
            return {**base, "reason": "concept_promote_disabled"}
        ignored_reference_ids: list[str] = []
        if referenced_node_ids is not None:
            if isinstance(referenced_node_ids, (str, bytes)) or not isinstance(
                referenced_node_ids, Sequence
            ):
                raise PolicyError(
                    WRITE_REQUEST_INVALID_CODE,
                    "referenced_node_ids must be an array of node ids",
                    details={"field": "referenced_node_ids"},
                )
            references, ignored_reference_ids = self._explicit_references(
                referenced_node_ids, scene_id, normalized_name
            )
            discovery = "explicit"
        else:
            references = self._discover_references(scene_id, normalized_name)
            discovery = "auto"
        reference_ids = sorted({node.id for node in references})
        base["source_node_ids"] = list(reference_ids)
        base["ref_count"] = len(reference_ids)
        base["ignored_reference_ids"] = list(ignored_reference_ids)
        if len(reference_ids) < min_refs:
            return {**base, "reason": "below_threshold"}

        evidence_event = f"concept_promote:{op_id}"
        node_source_refs: list[dict[str, Any]] = [
            {"kind": "event", "event_id": evidence_event}
        ]
        for ref_id in reference_ids:
            node_source_refs.append(
                {"kind": "uri", "uri": f"knowu://node/{ref_id}"}
            )
        node_evidence: list[dict[str, Any]] = [
            {"kind": "event", "event_id": evidence_event}
        ]
        for ref_id in reference_ids:
            node_evidence.append(
                {
                    "kind": "citation",
                    "source_ref": {"kind": "uri", "uri": f"knowu://node/{ref_id}"},
                }
            )
        if discovery == "auto":
            node_evidence.append(
                {
                    "kind": "observation",
                    "note": (
                        f"concept_promotion; name={name}; ref_count={len(reference_ids)}; "
                        f"refs={','.join(reference_ids)}"
                    )[:2000],
                }
            )
        before_snapshot = {
            "nodes": {node.id: _node_snapshot(node) for node in references},
            "edges": [],
        }
        receipt = self._terms.get_or_create_term(
            name,
            scene_id=scene_id,
            source_refs=node_source_refs,
            evidence=node_evidence,
            actor=op_actor,
            operation_id=operation_id or f"concept:{op_id}",
        )
        node_id = receipt.get("node_id") if isinstance(receipt, Mapping) else None
        if not isinstance(node_id, str) or not node_id:
            error = receipt.get("error") if isinstance(receipt, Mapping) else None
            return {
                **base,
                "reason": "node_gate_blocked",
                "gate": {
                    "stage_reached": receipt.get("stage_reached")
                    if isinstance(receipt, Mapping)
                    else None,
                    "error": dict(error) if isinstance(error, Mapping) else None,
                },
            }
        after_node = self._engine.nodes.get(node_id)
        pairs = (
            [[ref_id, node_id] for ref_id in reference_ids if ref_id != node_id]
            if edge_type == "related"
            else []
        )
        basis = (
            f"concept.promote_min_refs={min_refs}; "
            f"concept.promote_edge_type={edge_type}; "
            f"name={normalized_name}; ref_count={len(reference_ids)}"
        )
        metadata = {
            "name": name,
            "normalized_name": normalized_name,
            "scene_id": scene_id,
            "threshold": min_refs,
            "ref_count": len(reference_ids),
            "edge_type": edge_type,
            "discovery": discovery,
            "p_source": P_SOURCE,
            "edge_pair_count": len(pairs),
        }
        op_evidence: list[dict[str, Any]] = [
            {"kind": "event", "event_id": evidence_event}
        ]
        for ref_id in reference_ids:
            op_evidence.append(
                {
                    "kind": "citation",
                    "source_ref": {"kind": "uri", "uri": f"knowu://node/{ref_id}"},
                }
            )
        if discovery == "auto":
            op_evidence.append(
                {
                    "kind": "observation",
                    "note": (
                        f"concept_promotion; name={name}; ref_count={len(reference_ids)}; "
                        f"refs={','.join(reference_ids)}"
                    )[:2000],
                }
            )
        after_snapshot = {
            "nodes": {
                node_id: _node_snapshot(after_node)
                if after_node is not None
                else {"status": "unknown"}
            },
            "edges": [],
            "concept": {
                "name": name,
                "normalized_name": normalized_name,
                "source_node_ids": list(reference_ids),
                "edge_type": edge_type,
            },
            "concept_pairs": pairs,
        }
        append_operation_id = operation_id or op_id
        try:
            self._engine.relation_ops.append(
                action="promote",
                actor_id=op_actor.id,
                source_node_ids=reference_ids,
                target_node_ids=[node_id],
                before_snapshot=before_snapshot,
                after_snapshot=after_snapshot,
                evidence=op_evidence,
                operation_id=append_operation_id,
                basis=basis,
                reviewer_kind="rule",
                reviewer="concept_promotion",
                confidence=1.0,
                metadata=metadata,
                op_id=op_id,
                actor=op_actor,
            )
        except StorageError:
            existing = self._engine.relation_ops.get(op_id)
            if existing is not None:
                return self._existing_result(
                    existing,
                    name=name,
                    normalized_name=normalized_name,
                    scene_id=scene_id,
                    min_refs=min_refs,
                    edge_type=edge_type,
                    enabled=enabled,
                    actor=op_actor,
                )
            raise
        outcome: dict[str, Any] = {
            "edges_written": 0,
            "edge_ids": [],
            "p_links": _empty_p_links(op_id),
            "reason": None,
        }
        if edge_type == "related":
            outcome = self._ensure_promotion_links(
                op_id, node_id, reference_ids, op_actor
            )
        return {
            **base,
            "promoted": True,
            "reason": "promoted",
            "op_id": op_id,
            "node_id": node_id,
            "target_node_ids": [node_id],
            "basis": basis,
            "reviewer_kind": "rule",
            "node_created": bool(receipt.get("created")),
            "node_reused": bool(receipt.get("reused")),
            "edges_written": outcome["edges_written"],
            "edge_ids": outcome["edge_ids"],
            "p_links": outcome["p_links"],
            "ignored_reference_ids": ignored_reference_ids,
        }
__all__ = ["ConceptPromotionService", "P_SOURCE", "_empty_p_links"]
