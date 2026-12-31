"""Single-query flow, drill-down pending feedback, piggyback feedback and P-link timing."""

from __future__ import annotations

import unittest

from m1_memory_core.retrieval import RetrievalError, build_original_index_ref
from tests.m1_memory_core.retrieval_test_support import (
    FakeFeedbackPort,
    FakeHostReader,
    FakeLinkPort,
    make_node,
    make_pointer,
    make_stack,
    new_context,
)


class QueryFlowTests(unittest.TestCase):
    def _stack(self, overrides=None, **kwargs):
        merged = {"search.semantic.enabled": False, "search.action.window_seconds": 60}
        merged.update(overrides or {})
        feedback_port = kwargs.pop("feedback_port", None) or FakeFeedbackPort()
        stack = make_stack(
            self, overrides=merged, feedback_port=feedback_port, **kwargs
        )
        nodes = [
            make_node(
                stack.engine,
                title=f"记录指令{index}",
                body=f"记录正文{index}",
                scene_id=stack.scene_id,
            )
            for index in range(3)
        ]
        return stack, feedback_port, nodes

    def test_drill_pending_counts_and_feedback_non_blocking(self) -> None:
        stack, port, nodes = self._stack()
        service = stack.service
        q1 = service.query(stack.scene_id, "记录")
        self.assertEqual(len(q1["matches"]), 3)
        for match in q1["matches"]:
            self.assertEqual(match["hit_channels"], ["keyword"])
            for forbidden in ("body", "reference_text", "content"):
                self.assertNotIn(forbidden, match)
        counts = []
        for node in nodes[:2]:
            response = service.read_node(node.id, query_id=q1["query_id"])
            counts.append(response["pending_feedback"]["count"])
        self.assertEqual(counts, [1, 2])
        third = service.read_node(nodes[2].id, query_id=q1["query_id"])
        self.assertEqual(third["pending_feedback"]["count"], 3)
        self.assertEqual(third["retrieval_tier"], "full")
        self.assertEqual(third["query_id"], q1["query_id"])
        self.assertEqual(third["content"]["body"], nodes[2].body)
        self.assertIsNone(third["user_original_dialogue_background"])
        self.assertIn("hit_channels", third)
        duplicate = service.read_node(nodes[0].id, query_id=q1["query_id"])
        self.assertEqual(duplicate["pending_feedback"]["count"], 3)
        hint = third["pending_feedback"]["feedback_hint"]
        self.assertEqual(hint["tool"], "memory_feedback")
        self.assertIn("有 3 条节点内容待反馈", hint["text"])
        self.assertEqual(
            third["pending_feedback"]["shown_ids"],
            [nodes[0].id, nodes[1].id, nodes[2].id],
        )
        self.assertEqual(service.get_pending_feedback(query_id=q1["query_id"])["count"], 3)

        q2 = service.query(stack.scene_id, "记录")
        self.assertFalse(q2["empty"])
        self.assertNotEqual(q1["query_id"], q2["query_id"])
        self.assertEqual(service.get_pending_feedback(query_id=q1["query_id"])["count"], 3)

        q3 = service.query(
            stack.scene_id,
            "记录",
            feedback={
                "scene_id": stack.scene_id,
                "query_id": q1["query_id"],
                "used": [nodes[0].id],
                "effect": "helped",
                "evidence": "采纳",
            },
        )
        self.assertEqual(len(q3["matches"]), 3)
        receipt = q3["feedback_receipt"]
        self.assertTrue(receipt["applied"])
        self.assertEqual(receipt["recorded"], {"used": 1, "unused": 0, "rejected": 0})
        self.assertEqual(receipt["pending_feedback"]["count"], 2)
        self.assertEqual(len(port.events), 1)
        event = port.events[0]
        self.assertEqual(event.query_id, q1["query_id"])
        self.assertEqual(event.scene_id, stack.scene_id)
        self.assertEqual(event.used, (nodes[0].id,))
        self.assertEqual(event.effect, "helped")
        self.assertEqual(event.evidence, "采纳")

        second = service.submit_feedback(
            {"scene_id": stack.scene_id, "query_id": q1["query_id"], "unused": [nodes[1].id]}
        )
        self.assertEqual(second["pending_feedback"]["count"], 1)
        self.assertEqual(second["recorded"], {"used": 0, "unused": 1, "rejected": 0})
        third_receipt = service.submit_feedback(
            {"scene_id": stack.scene_id, "query_id": q1["query_id"], "rejected": [nodes[2].id]}
        )
        self.assertEqual(third_receipt["pending_feedback"]["count"], 0)
        self.assertEqual(len(port.events), 3)
        self.assertEqual(service.get_pending_feedback(query_id=q1["query_id"])["count"], 0)

    def test_hint_truncation_keeps_full_count(self) -> None:
        stack, _port, nodes = self._stack({"search.feedback.hint_max_pending": 2})
        q = stack.service.query(stack.scene_id, "记录")
        for node in nodes:
            response = stack.service.read_node(node.id, query_id=q["query_id"])
        pending = response["pending_feedback"]
        self.assertEqual(pending["count"], 3)
        self.assertEqual(len(pending["shown_ids"]), 2)
        self.assertTrue(pending["shown_ids_truncated"])

    def test_plain_detail_and_unexposed_read_do_not_register_pending(self) -> None:
        stack, _port, nodes = self._stack()
        service = stack.service
        plain = service.read_node(nodes[0].id)
        self.assertEqual(plain["retrieval_tier"], "full")
        self.assertIsNone(plain["query_id"])
        self.assertEqual(plain["pending_feedback"]["count"], 0)
        self.assertEqual(plain["content"]["body"], nodes[0].body)
        q = service.query(stack.scene_id, "记录")
        extra = make_node(
            stack.engine,
            title="额外节点",
            body="不在本次命中里",
            scene_id=stack.scene_id,
        )
        outside = service.read_node(extra.id, query_id=q["query_id"])
        self.assertNotIn("hit_channels", outside)
        self.assertEqual(outside["pending_feedback"]["count"], 0)
        self.assertEqual(service.get_pending_feedback(query_id=q["query_id"])["count"], 0)

    def test_drill_errors(self) -> None:
        stack, _port, nodes = self._stack()
        service = stack.service
        q = service.query(stack.scene_id, "记录")
        cases = (
            ("", q["query_id"], "node_id_required"),
            (nodes[0].id, "qid_" + "0" * 32, "query_id_not_found"),
            (nodes[0].id, "   ", "query_id_required"),
        )
        for node_id, query_id, code in cases:
            with self.assertRaises(RetrievalError) as ctx:
                service.read_node(node_id, query_id=query_id)
            self.assertEqual(ctx.exception.code, code)
        with self.assertRaises(RetrievalError) as ctx:
            service.read_node("node:missing", query_id=q["query_id"])
        self.assertEqual(ctx.exception.code, "node_not_found")
        with self.assertRaises(RetrievalError) as ctx:
            service.read_node(nodes[0].id, query_id=q["query_id"], scene_id="scene:other")
        self.assertEqual(ctx.exception.code, "feedback_receipt_mismatch")
        stack.clock.advance(seconds=61)
        with self.assertRaises(RetrievalError) as ctx:
            service.read_node(nodes[0].id, query_id=q["query_id"])
        self.assertEqual(ctx.exception.code, "query_id_expired")
        with self.assertRaises(RetrievalError) as ctx:
            service.get_pending_feedback(query_id=q["query_id"])
        self.assertEqual(ctx.exception.code, "query_id_expired")
        with self.assertRaises(RetrievalError) as ctx:
            service.submit_feedback(
                {"scene_id": stack.scene_id, "query_id": q["query_id"], "used": [nodes[0].id]}
            )
        self.assertEqual(ctx.exception.code, "feedback_unattributed")

    def test_idempotency_replay_calls_port_once(self) -> None:
        stack, port, nodes = self._stack()
        service = stack.service
        q = service.query(stack.scene_id, "记录")
        request = {
            "scene_id": stack.scene_id,
            "query_id": q["query_id"],
            "used": [nodes[0].id],
            "idempotency_key": "idem-key-0001",
        }
        first = service.submit_feedback(request)
        self.assertFalse(first["idempotent_replay"])
        second = service.submit_feedback(request)
        self.assertTrue(second["idempotent_replay"])
        self.assertTrue(second["duplicate"])
        self.assertEqual(len(port.events), 1)
        self.assertEqual(second["pending_feedback"]["count"], 0)

    def test_derived_idempotency_and_rcpt_compatibility(self) -> None:
        stack, port, nodes = self._stack()
        service = stack.service
        q = service.query(stack.scene_id, "记录")
        receipt_info = service.register_receipt("rcpt_legacy_001", q["query_id"])
        self.assertEqual(receipt_info["scene_id"], stack.scene_id)
        service.read_node(nodes[0].id, query_id=q["query_id"])
        request = {
            "scene_id": stack.scene_id,
            "rcpt": "rcpt_legacy_001",
            "used": [nodes[0].id],
        }
        first = service.submit_feedback(request)
        self.assertTrue(first["applied"])
        replay = service.submit_feedback(request)
        self.assertTrue(replay["idempotent_replay"])
        self.assertEqual(len(port.events), 1)
        with self.assertRaises(RetrievalError) as ctx:
            service.submit_feedback(
                {
                    "scene_id": stack.scene_id,
                    "query_id": q["query_id"],
                    "rcpt": "rcpt_legacy_unknown",
                    "used": [nodes[1].id],
                }
            )
        self.assertEqual(ctx.exception.code, "feedback_unattributed")
        with self.assertRaises(RetrievalError) as ctx:
            service.register_receipt("rcpt_x", "qid_" + "2" * 32)
        self.assertEqual(ctx.exception.code, "query_id_not_found")

    def test_rate_limit_returns_retry_after_and_zero_state_change(self) -> None:
        stack, port, nodes = self._stack(
            {
                "search.action.window_seconds": 86400,
                "feedback.rate_limit.max_requests": 1,
                "feedback.rate_limit.window_seconds": 60,
            }
        )
        service = stack.service
        q = service.query(stack.scene_id, "记录")
        base = {"scene_id": stack.scene_id, "query_id": q["query_id"]}
        first = service.submit_feedback({**base, "used": [nodes[0].id]})
        self.assertTrue(first["applied"])
        with self.assertRaises(RetrievalError) as ctx:
            service.submit_feedback({**base, "unused": [nodes[1].id]})
        self.assertEqual(ctx.exception.code, "feedback_rate_limited")
        self.assertGreaterEqual(ctx.exception.details["retry_after_s"], 1)
        self.assertEqual(len(port.events), 1)
        stack.clock.advance(seconds=61)
        after = service.submit_feedback({**base, "unused": [nodes[1].id]})
        self.assertTrue(after["applied"])
        self.assertEqual(len(port.events), 2)

    def test_unexposed_ids_are_skipped_and_all_unexposed_rejected(self) -> None:
        stack, port, nodes = self._stack()
        service = stack.service
        q = service.query(stack.scene_id, "记录")
        extra = make_node(
            stack.engine, title="外部节点", body="未曝光", scene_id=stack.scene_id
        )
        receipt = service.submit_feedback(
            {
                "scene_id": stack.scene_id,
                "query_id": q["query_id"],
                "used": [extra.id, nodes[0].id],
            }
        )
        self.assertTrue(receipt["applied"])
        self.assertEqual(
            receipt["skipped"],
            [{"card_id": extra.id, "reason": "not_recently_exposed"}],
        )
        self.assertEqual(receipt["recorded"]["used"], 1)
        self.assertEqual(port.events[0].used, (nodes[0].id,))
        with self.assertRaises(RetrievalError) as ctx:
            service.submit_feedback(
                {
                    "scene_id": stack.scene_id,
                    "query_id": q["query_id"],
                    "used": [extra.id],
                }
            )
        self.assertEqual(ctx.exception.code, "feedback_unattributed")
        self.assertEqual(len(port.events), 1)

    def test_feedback_validation_errors(self) -> None:
        stack, port, nodes = self._stack({"feedback.max_ids_per_request": 1})
        service = stack.service
        q = service.query(stack.scene_id, "记录")
        base = {"scene_id": stack.scene_id, "query_id": q["query_id"]}
        cases = (
            ({**base, "used": []}, "feedback_ids_required"),
            ({**base, "used": [nodes[0].id, nodes[1].id]}, "feedback_ids_too_many"),
            (
                {"scene_id": "scene:wrong", "query_id": q["query_id"], "used": [nodes[0].id]},
                "feedback_receipt_mismatch",
            ),
            (
                {"scene_id": stack.scene_id, "query_id": "qid_" + "1" * 32, "used": [nodes[0].id]},
                "feedback_unattributed",
            ),
            ({**base, "used": [nodes[0].id], "effect": "bogus"}, "invalid_argument"),
            (
                {**base, "used": [nodes[0].id], "idempotency_key": "short"},
                "invalid_argument",
            ),
            ({**base, "used": [nodes[0].id], "evidence": "x" * 201}, "invalid_argument"),
            ({"query_id": q["query_id"], "used": [nodes[0].id]}, "feedback_scene_required"),
            ({"scene_id": stack.scene_id, "used": [nodes[0].id]}, "query_id_required"),
        )
        for request, code in cases:
            with self.assertRaises(RetrievalError) as ctx:
                service.submit_feedback(request)
            self.assertEqual(ctx.exception.code, code, request)
        self.assertEqual(port.events, [])

    def test_port_failure_does_not_remove_pending_and_piggyback_never_fails_query(self) -> None:
        stack, port, nodes = self._stack()
        service = stack.service
        q = service.query(stack.scene_id, "记录")
        service.read_node(nodes[0].id, query_id=q["query_id"])
        port.error = RuntimeError("ledger unavailable")
        failed = service.submit_feedback(
            {"scene_id": stack.scene_id, "query_id": q["query_id"], "used": [nodes[0].id]}
        )
        self.assertFalse(failed["applied"])
        self.assertEqual(failed["error_code"], "feedback_failed")
        self.assertEqual(failed["pending_feedback"]["count"], 1)
        response = service.query(
            stack.scene_id,
            "记录",
            feedback={
                "scene_id": "scene:wrong",
                "query_id": q["query_id"],
                "used": [nodes[0].id],
            },
        )
        self.assertEqual(len(response["matches"]), 3)
        self.assertFalse(response["feedback_receipt"]["applied"])
        self.assertEqual(
            response["feedback_receipt"]["error_code"], "feedback_receipt_mismatch"
        )
        self.assertEqual(response["feedback_receipt"]["pending_feedback"]["count"], 1)
        malformed = service.query(stack.scene_id, "记录", feedback="not-an-object")
        self.assertEqual(len(malformed["matches"]), 3)
        self.assertEqual(malformed["feedback_receipt"]["error_code"], "invalid_argument")
        self.assertFalse(malformed["feedback_receipt"]["ok"])

    def test_session_id_only_narrows_exposure_and_counter_queries(self) -> None:
        stack, _port, nodes = self._stack()
        service = stack.service
        q = service.query(stack.scene_id, "记录", session_id="sess-1")
        service.read_node(nodes[0].id, query_id=q["query_id"])
        self.assertEqual(
            service.get_pending_feedback(scene_id=stack.scene_id, session_id="sess-1")["count"],
            1,
        )
        self.assertEqual(
            service.get_pending_feedback(scene_id=stack.scene_id, session_id="other")["count"],
            0,
        )
        with self.assertRaises(RetrievalError) as ctx:
            service.submit_feedback(
                {
                    "scene_id": stack.scene_id,
                    "query_id": q["query_id"],
                    "used": [nodes[0].id],
                    "session_id": "other",
                }
            )
        self.assertEqual(ctx.exception.code, "feedback_unattributed")
        ok = service.submit_feedback(
            {
                "scene_id": stack.scene_id,
                "query_id": q["query_id"],
                "used": [nodes[0].id],
                "session_id": "sess-1",
            }
        )
        self.assertTrue(ok["applied"])
        self.assertEqual(ok["pending_feedback"]["count"], 0)

    def test_counter_query_kill_switch(self) -> None:
        stack, _port, _nodes = self._stack(
            {"search.feedback.counter_query_enabled": False}
        )
        q = stack.service.query(stack.scene_id, "记录")
        with self.assertRaises(RetrievalError) as ctx:
            stack.service.get_pending_feedback(query_id=q["query_id"])
        self.assertEqual(ctx.exception.code, "forbidden")

    def test_exposure_max_ids_caps_attributable_set(self) -> None:
        stack, _port, nodes = self._stack({"feedback.exposure.max_ids": 1})
        service = stack.service
        q = service.query(stack.scene_id, "记录")
        self.assertEqual(len(q["matches"]), 3)
        first_id = q["matches"][0]["node_id"]
        other_ids = [item["node_id"] for item in q["matches"][1:]]
        self.assertTrue(service.submit_feedback(
            {"scene_id": stack.scene_id, "query_id": q["query_id"], "used": [first_id]}
        )["applied"])
        with self.assertRaises(RetrievalError) as ctx:
            service.submit_feedback(
                {"scene_id": stack.scene_id, "query_id": q["query_id"], "used": [other_ids[0]]}
            )
        self.assertEqual(ctx.exception.code, "feedback_unattributed")


class FullTierLinkAndReferenceDrillTests(unittest.TestCase):
    def test_simple_and_plain_read_do_not_link_full_tier_links_once(self) -> None:
        host_text = "原文唯一片段用于链接"
        host_reader = FakeHostReader()
        host_reader.put("dsh", "t1", host_text)
        link_port = FakeLinkPort()
        stack = make_stack(
            self,
            overrides={"search.semantic.enabled": False},
            host_reader=host_reader,
            link_port=link_port,
            feedback_port=FakeFeedbackPort(),
        )
        service = stack.service
        node = make_node(
            stack.engine,
            title="链接节点",
            body="节点正文",
            scene_id=stack.scene_id,
        )
        pointer = make_pointer(host_text)
        attached = service.attach_reference_text(
            node.id, host_text, [pointer], node.revision, new_context(stack.engine)
        )
        self.assertEqual(attached.original_index_refs, (build_original_index_ref(pointer),))
        q = service.query(stack.scene_id, "链接节点")
        self.assertEqual(len(q["matches"]), 1)
        self.assertEqual(link_port.requests, [])
        plain = service.read_node(node.id)
        self.assertEqual(link_port.requests, [])
        self.assertEqual(plain["content"]["reference_text"], host_text)
        background = plain["user_original_dialogue_background"]
        self.assertEqual(background["label"], "用户原文的对话背景")
        self.assertNotIn("context", plain)
        drilled = service.read_node(node.id, query_id=q["query_id"])
        self.assertEqual(len(link_port.requests), 1)
        request = link_port.requests[0]
        self.assertEqual(request.query_id, q["query_id"])
        self.assertEqual(request.scene_id, stack.scene_id)
        self.assertEqual(request.source_text_node_id, node.id)
        self.assertEqual(request.keyword_terms, ("链接节点",))
        service.read_node(node.id, query_id=q["query_id"])
        self.assertEqual(len(link_port.requests), 1)
        q2 = service.query(stack.scene_id, "链接节点")
        link_port.error = RuntimeError("edge writer down")
        failed = service.read_node(node.id, query_id=q2["query_id"])
        self.assertEqual(failed["retrieval_tier"], "full")
        self.assertEqual(failed["content"]["reference_text"], host_text)
        self.assertEqual(len(link_port.requests), 2)
        self.assertGreaterEqual(
            service.observations()["p_link_failures"], 1
        )


if __name__ == "__main__":
    unittest.main()
