"""ConceptPromotionService: >=N referencing nodes -> one ordinary upper node.

v5.1 delivers only the ordinary-node reuse, external threshold, evidence and an
append-only promote record.  ``concept.promote_edge_type`` is restricted to
``"none"`` and no connecting edge is ever written here; the edge type remains a
user decision (M-158).  No periodic reflection, scheduler, hub table or bias is
introduced.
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

    @property
    def engine(self) -> Any:
        return self._engine

    @property
    def terms(self) -> TermExtractionService:
        return self._terms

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
        if value != "none":
            raise PolicyError(
                "E_PARAM_INVALID_VALUE",
                "concept.promote_edge_type 在 v5.1 仅允许 none（M-158 待用户决定，不静默写连接边）",
                details={
                    "parameter": "concept.promote_edge_type",
                    "value": value,
                    "allowed": ["none"],
                },
            )
        return "none"

    # ------------------------------------------------------------------ references
    def _superseded_ids(self) -> set[str]:
        return {
            edge.src_id
            for edge in self._engine.edges.list(
                edge_type="supersede", status="active"
            )
        }

    def _discover_references(
        self, scene_id: str, normalized_name: str
    ) -> list[NodeRecord]:
        superseded = self._superseded_ids()
        references: list[NodeRecord] = []
        for node in self._engine.nodes.list(status="active", exclude_anchors=True):
            if node.id in superseded or is_anchor_id(node.id):
                continue
            if node.scene_id != scene_id:
                continue
            # Empty-body word nodes (retrieval_event shells) are the vocabulary
            # itself, not evidence of a concept's use in concrete facts.
            if node.source_kind == "retrieval_event" and not node.body.strip():
                continue
            if self._terms.normalize_title(node.title) == normalized_name:
                continue
            haystack_title = self._terms.normalize_title(node.title)
            haystack_body = self._terms.normalize_title(node.body)
            if normalized_name in haystack_title or normalized_name in haystack_body:
                references.append(node)
        return sorted(references, key=lambda node: node.id)

    def _explicit_references(
        self,
        node_ids: Sequence[str],
        scene_id: str,
        normalized_name: str,
    ) -> list[NodeRecord]:
        references: list[NodeRecord] = []
        seen: set[str] = set()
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
            if is_anchor_id(node.id):
                continue
            if self._terms.normalize_title(node.title) == normalized_name:
                continue
            references.append(node)
        return references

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
    ) -> dict[str, Any]:
        target_ids = list(existing.target_node_ids)
        return {
            "promoted": True,
            "idempotent": True,
            "reason": "already_promoted",
            "op_id": existing.op_id,
            "action": "promote",
            "node_id": target_ids[0] if target_ids else None,
            "target_node_ids": target_ids,
            "source_node_ids": list(existing.source_node_ids),
            "basis": existing.basis,
            "reviewer_kind": existing.reviewer_kind,
            "edge_type": edge_type,
            "edges_written": 0,
            "ref_count": len(existing.source_node_ids),
            "min_refs": min_refs,
            "scene_id": scene_id,
            "name": name,
            "normalized_name": normalized_name,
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
        the normalized name are auto-discovered.  Repeated calls for the same scene
        and name are idempotent (same node, same deterministic op id/record).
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
        min_refs = self._int_param("concept.promote_min_refs")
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
            "ref_count": 0,
            "min_refs": min_refs,
            "scene_id": scene_id,
            "name": name,
            "normalized_name": normalized_name,
        }
        if not enabled:
            return {**base, "reason": "concept_promote_disabled"}
        if referenced_node_ids is not None:
            if isinstance(referenced_node_ids, (str, bytes)) or not isinstance(
                referenced_node_ids, Sequence
            ):
                raise PolicyError(
                    WRITE_REQUEST_INVALID_CODE,
                    "referenced_node_ids must be an array of node ids",
                    details={"field": "referenced_node_ids"},
                )
            references = self._explicit_references(
                referenced_node_ids, scene_id, normalized_name
            )
            discovery = "explicit"
        else:
            references = self._discover_references(scene_id, normalized_name)
            discovery = "auto"
        reference_ids = sorted({node.id for node in references})
        base["source_node_ids"] = list(reference_ids)
        base["ref_count"] = len(reference_ids)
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
        basis = (
            f"concept.promote_min_refs={min_refs}; concept.promote_edge_type=none; "
            f"name={normalized_name}; ref_count={len(reference_ids)}"
        )
        metadata = {
            "name": name,
            "normalized_name": normalized_name,
            "scene_id": scene_id,
            "threshold": min_refs,
            "ref_count": len(reference_ids),
            "edge_type": "none",
            "discovery": discovery,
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
                "edge_type": "none",
            },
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
                )
            raise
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
        }


__all__ = ["ConceptPromotionService"]
