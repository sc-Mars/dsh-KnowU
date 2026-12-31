"""Port adapters from M1 retrieval contracts to the M2 write policy service."""

from __future__ import annotations

from typing import Any, Mapping

from m1_memory_core.retrieval import FeedbackEvent, FullTierLinkRequest
from m1_memory_core.storage import Actor

from .service import WritePolicyService


class WriteFeedbackPort:
    """FeedbackPort over WritePolicyService.apply_feedback."""

    def __init__(self, write_service: WritePolicyService, actor: Actor) -> None:
        self._write = write_service
        self._actor = actor

    def apply_feedback(self, event: FeedbackEvent) -> Mapping[str, Any]:
        payload = {
            "feedback_event_id": event.feedback_event_id,
            "scene_id": event.scene_id,
            "query_id": event.query_id,
            "rcpt": event.rcpt,
            "used": list(event.used),
            "unused": list(event.unused),
            "rejected": list(event.rejected),
            "effect": event.effect,
            "evidence": event.evidence,
            "reason": event.reason,
            "confidence": event.confidence,
            "idempotency_key": event.idempotency_key,
        }
        return self._write.apply_feedback(payload, actor=self._actor)


class FullTierLinkPort:
    """FullTierLinkPort over retrieval_word_upsert + apply_retrieval_p_links."""

    def __init__(self, write_service: WritePolicyService, actor: Actor) -> None:
        self._write = write_service
        self._actor = actor

    def request_p_link(self, request: FullTierLinkRequest) -> Mapping[str, Any]:
        pairs: list[tuple[str, str]] = []
        evidence = [{"kind": "event", "event_id": request.query_id}]
        for raw_term in request.keyword_terms:
            title = str(raw_term).strip()
            if not title:
                continue
            receipt = self._write.retrieval_word_upsert(
                {
                    "title": title,
                    "scene_id": request.scene_id,
                    "source_refs": evidence,
                    "evidence": evidence,
                },
                actor=self._actor,
            )
            word_id = receipt.get("node_id") if isinstance(receipt, Mapping) else None
            if not isinstance(word_id, str) or not word_id:
                continue
            if word_id == request.source_text_node_id:
                continue
            pairs.append((request.source_text_node_id, word_id))
        if not pairs:
            return {
                "query_id": request.query_id,
                "links_created": 0,
                "links_strengthened": 0,
                "noops": 0,
                "actions": [],
            }
        return self._write.apply_retrieval_p_links(request.query_id, pairs, actor=self._actor)
