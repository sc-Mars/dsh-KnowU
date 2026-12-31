"""Unit tests for the M2 retrieval port adapters over the write policy service."""

from __future__ import annotations

import unittest

from m1_memory_core.retrieval import FeedbackEvent, FullTierLinkRequest
from m1_memory_core.storage import Actor
from m2_memory_policy.write import FullTierLinkPort, WriteFeedbackPort


class _StubWriteService:
    def __init__(self):
        self.feedback = []
        self.upserts = []
        self.links = []

    def apply_feedback(self, payload, *, actor):
        self.feedback.append((payload, actor))
        return {"ok": True, "recorded": {"used": len(payload["used"])}}

    def retrieval_word_upsert(self, request, *, actor):
        self.upserts.append((request, actor))
        if request["title"] == "alpha":
            return {"node_id": "word:alpha"}
        return {}

    def apply_retrieval_p_links(self, query_id, pairs, *, actor):
        self.links.append((query_id, pairs, actor))
        return {"query_id": query_id, "links_created": len(pairs)}


class WriteRetrievalPortTests(unittest.TestCase):
    def setUp(self):
        self.actor = Actor("agent", "mcp:test")
        self.write = _StubWriteService()

    def test_feedback_port_maps_event_payload_and_actor(self):
        event = FeedbackEvent(
            feedback_event_id="fe-1",
            scene_id="scene-1",
            query_id="q-1",
            rcpt="rcpt:1",
            used=("n1",),
            unused=("n2",),
            rejected=("n3",),
            effect="helped",
            evidence="evidence",
            reason="reason",
            confidence=0.9,
            idempotency_key="idem-1",
            client_session_id="client",
            server_session_id="server",
        )
        result = WriteFeedbackPort(self.write, self.actor).apply_feedback(event)
        self.assertEqual(result, {"ok": True, "recorded": {"used": 1}})
        payload, actor = self.write.feedback[0]
        self.assertEqual(actor, self.actor)
        self.assertEqual(payload["feedback_event_id"], "fe-1")
        self.assertEqual(payload["used"], ["n1"])
        self.assertEqual(payload["unused"], ["n2"])
        self.assertEqual(payload["rejected"], ["n3"])
        self.assertEqual(payload["effect"], "helped")
        self.assertEqual(payload["idempotency_key"], "idem-1")

    def test_full_tier_port_creates_links_for_upserted_terms_only(self):
        request = FullTierLinkRequest(
            query_id="q-1",
            scene_id="scene-1",
            source_text_node_id="n1",
            keyword_terms=("alpha", " beta ", "", "missing"),
        )
        result = FullTierLinkPort(self.write, self.actor).request_p_link(request)
        self.assertEqual(result["links_created"], 1)
        query_id, pairs, actor = self.write.links[0]
        self.assertEqual((query_id, pairs), ("q-1", [("n1", "word:alpha")]))
        self.assertEqual(actor, self.actor)
        titles = [item[0]["title"] for item in self.write.upserts]
        self.assertEqual(titles, ["alpha", "beta", "missing"])
        # self-link is skipped and an empty request returns a zero-action envelope
        self_id_result = FullTierLinkPort(self.write, self.actor).request_p_link(
            FullTierLinkRequest(
                query_id="q-2",
                scene_id="scene-1",
                source_text_node_id="word:alpha",
                keyword_terms=("alpha",),
            )
        )
        self.assertEqual(self_id_result["links_created"], 0)
        empty = FullTierLinkPort(self.write, self.actor).request_p_link(
            FullTierLinkRequest(query_id="q-3", scene_id="scene-1", source_text_node_id="n1")
        )
        self.assertEqual(
            empty,
            {
                "query_id": "q-3",
                "links_created": 0,
                "links_strengthened": 0,
                "noops": 0,
                "actions": [],
            },
        )
        self.assertEqual(len(self.write.links), 1)


if __name__ == "__main__":
    unittest.main()
