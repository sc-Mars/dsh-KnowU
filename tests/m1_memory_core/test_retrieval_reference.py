"""Reference attach/readback/hash rules, host reader failures, derived index and no-fabrication."""

from __future__ import annotations

import sqlite3
import unittest

from m1_memory_core.retrieval import RetrievalError, build_original_index_ref
from tests.m1_memory_core.retrieval_test_support import (
    FakeEmbedder,
    FakeFeedbackPort,
    FakeHostReader,
    HostError,
    make_node,
    make_pointer,
    make_reference_node,
    make_stack,
    new_context,
)


class ReferenceAttachAndReadTests(unittest.TestCase):
    def test_attach_success_readback_and_no_full_host_copy(self) -> None:
        host_slice = "命中原文片段，保留留档。"
        host_full = "OUTSIDE_MARKER_HEAD\n" + host_slice + "\nOUTSIDE_MARKER_TAIL"
        start = len("OUTSIDE_MARKER_HEAD\n")
        pointer = make_pointer(host_full, start=start, end=start + len(host_slice))
        host_reader = FakeHostReader()
        host_reader.put("dsh", "t1", host_full)
        stack = make_stack(self, host_reader=host_reader)
        node = make_node(
            stack.engine, title="原文节点", body="正文与原文不同", scene_id=stack.scene_id
        )
        attached = stack.service.attach_reference_text(
            node.id,
            host_slice,
            [pointer],
            node.revision,
            new_context(stack.engine, "attach"),
        )
        self.assertEqual(attached.body, node.body)
        self.assertEqual(attached.title, node.title)
        self.assertEqual(attached.reference_text, host_slice)
        self.assertEqual(attached.reference_pointers, (pointer,))
        self.assertEqual(attached.original_index_refs, (build_original_index_ref(pointer),))
        self.assertEqual(attached.revision, node.revision + 1)
        self.assertEqual(len(host_reader.calls), 1)
        verified = stack.service.verify_and_read(node.id)
        self.assertTrue(verified["verified"])
        self.assertEqual(verified["reference_text"], host_slice)
        self.assertEqual(verified["pointer"], pointer)
        plain = stack.service.read_node(node.id)
        self.assertEqual(plain["content"]["reference_text"], host_slice)
        self.assertEqual(plain["content"]["reference_pointers"], [pointer])
        background = plain["user_original_dialogue_background"]
        self.assertEqual(background["label"], "用户原文的对话背景")
        self.assertEqual(background["host"], "dsh")
        self.assertEqual(background["pointer"], pointer)
        self.assertNotIn("上下文", background["label"])
        self.assertNotIn("context", plain)
        connection = sqlite3.connect(str(stack.service.cache_path))
        try:
            row = connection.execute(
                "SELECT id, ref_sha256, pointer FROM reference_index WHERE node_id = ?",
                (node.id,),
            ).fetchone()
        finally:
            connection.close()
        self.assertIsNotNone(row)
        self.assertEqual(row[0], build_original_index_ref(pointer))
        self.assertEqual(row[1], pointer["sha256"])
        marker = b"OUTSIDE_MARKER"
        for path in stack.root.rglob("*"):
            if path.is_file():
                self.assertNotIn(marker, path.read_bytes(), str(path))

    def test_attach_validation_errors_leave_node_unchanged(self) -> None:
        host_slice = "合法的原文片段"
        pointer = make_pointer(host_slice)
        host_reader = FakeHostReader()
        host_reader.put("dsh", "t1", host_slice)
        stack = make_stack(self, host_reader=host_reader)
        node = make_node(
            stack.engine, title="校验节点", body="正文", scene_id=stack.scene_id
        )
        cases = (
            (
                lambda: stack.service.attach_reference_text(
                    node.id, host_slice, [pointer], node.revision + 1, new_context(stack.engine)
                ),
                "E_NODE_REVISION_CONFLICT",
            ),
            (
                lambda: stack.service.attach_reference_text(
                    node.id, "  ", [pointer], node.revision, new_context(stack.engine)
                ),
                "reference_text_empty",
            ),
            (
                lambda: stack.service.attach_reference_text(
                    node.id, host_slice, [pointer, dict(pointer)], node.revision, new_context(stack.engine)
                ),
                "reference_pointer_multiple_unsupported",
            ),
            (
                lambda: stack.service.attach_reference_text(
                    node.id, host_slice, [], node.revision, new_context(stack.engine)
                ),
                "reference_pointer_invalid",
            ),
            (
                lambda: stack.service.attach_reference_text(
                    node.id,
                    host_slice,
                    [{**pointer, "sha256": "A" * 64}],
                    node.revision,
                    new_context(stack.engine),
                ),
                "reference_pointer_invalid",
            ),
            (
                lambda: stack.service.attach_reference_text(
                    "node:missing", host_slice, [pointer], 1, new_context(stack.engine)
                ),
                "node_not_found",
            ),
        )
        for action, code in cases:
            with self.assertRaises(RetrievalError) as ctx:
                action()
            self.assertEqual(ctx.exception.code, code)
        with self.assertRaises(RetrievalError) as ctx:
            stack.service.attach_reference_text(
                node.id, host_slice, [pointer], True, new_context(stack.engine)
            )
        self.assertEqual(ctx.exception.code, "E_NODE_REVISION_CONFLICT")
        equal_node = make_node(
            stack.engine,
            title="同文节点",
            body=host_slice,
            scene_id=stack.scene_id,
        )
        with self.assertRaises(RetrievalError) as ctx:
            stack.service.attach_reference_text(
                equal_node.id,
                host_slice,
                [pointer],
                equal_node.revision,
                new_context(stack.engine),
            )
        self.assertEqual(ctx.exception.code, "reference_text_equals_body")
        with self.assertRaises(RetrievalError) as ctx:
            stack.service.attach_reference_text(
                node.id,
                "另一段不同文本",
                [pointer],
                node.revision,
                new_context(stack.engine),
            )
        self.assertEqual(ctx.exception.code, "reference_archive_mismatch")
        self.assertEqual(stack.engine.nodes.get(node.id).revision, node.revision)
        self.assertIsNone(stack.engine.nodes.get(node.id).reference_text)

    def test_too_long_uses_reference_slice_max_chars(self) -> None:
        host_slice = "12345678901"
        pointer = make_pointer(host_slice)
        host_reader = FakeHostReader()
        host_reader.put("dsh", "t1", host_slice)
        stack = make_stack(
            self,
            host_reader=host_reader,
            overrides={"reference.slice.max_chars": 10},
        )
        node = make_node(stack.engine, title="长度节点", body="正文", scene_id=stack.scene_id)
        with self.assertRaises(RetrievalError) as ctx:
            stack.service.attach_reference_text(
                node.id,
                host_slice,
                [pointer],
                node.revision,
                new_context(stack.engine),
            )
        self.assertEqual(ctx.exception.code, "reference_text_too_long")
        self.assertEqual(stack.engine.nodes.get(node.id).revision, 1)

    def test_host_reader_failures_and_hash_mismatch_rules(self) -> None:
        host_slice = "宿主原文片段"
        host_full = host_slice
        pointer = make_pointer(host_full)
        host_reader = FakeHostReader()
        host_reader.put("dsh", "t1", host_full)
        stack = make_stack(self, host_reader=host_reader)
        node = make_node(stack.engine, title="宿主失败节点", body="正文", scene_id=stack.scene_id)

        no_reader_stack = make_stack(self)
        node2 = make_node(
            no_reader_stack.engine, title="无宿主节点", body="正文", scene_id=no_reader_stack.scene_id
        )
        with self.assertRaises(RetrievalError) as ctx:
            no_reader_stack.service.attach_reference_text(
                node2.id, host_slice, [pointer], node2.revision, new_context(no_reader_stack.engine)
            )
        self.assertEqual(ctx.exception.code, "reference_host_unavailable")

        missing = make_pointer("未知位置", turn="t_missing")
        with self.assertRaises(RetrievalError) as ctx:
            stack.service.attach_reference_text(
                node.id, "未知位置", [missing], node.revision, new_context(stack.engine)
            )
        self.assertEqual(ctx.exception.code, "reference_pointer_not_found")

        host_reader.error = HostError("reference_pointer_not_found")
        with self.assertRaises(RetrievalError) as ctx:
            stack.service.attach_reference_text(
                node.id, host_slice, [pointer], node.revision, new_context(stack.engine)
            )
        self.assertEqual(ctx.exception.code, "reference_pointer_not_found")
        host_reader.error = OSError("io")
        with self.assertRaises(RetrievalError) as ctx:
            stack.service.attach_reference_text(
                node.id, host_slice, [pointer], node.revision, new_context(stack.engine)
            )
        self.assertEqual(ctx.exception.code, "reference_readback_failed")
        host_reader.error = None
        host_reader.put("dsh", "t1", "短")
        with self.assertRaises(RetrievalError) as ctx:
            stack.service.attach_reference_text(
                node.id, host_slice, [pointer], node.revision, new_context(stack.engine)
            )
        self.assertEqual(ctx.exception.code, "reference_pointer_out_of_range")
        host_reader.put("dsh", "t1", "宿主原文片断")
        with self.assertRaises(RetrievalError) as ctx:
            stack.service.attach_reference_text(
                node.id, host_slice, [pointer], node.revision, new_context(stack.engine)
            )
        self.assertEqual(ctx.exception.code, "reference_hash_mismatch")
        self.assertIsNone(stack.engine.nodes.get(node.id).reference_text)

        time_reader = FakeHostReader()
        time_reader.put("dsh", "t1", host_full)
        time_reader.delay = 0.25
        slow_stack = make_stack(
            self,
            host_reader=time_reader,
            overrides={"reference.readback.host_timeout_ms": 50},
        )
        slow_node = make_node(
            slow_stack.engine, title="超时节点", body="正文", scene_id=slow_stack.scene_id
        )
        with self.assertRaises(RetrievalError) as ctx:
            slow_stack.service.attach_reference_text(
                slow_node.id,
                host_slice,
                [pointer],
                slow_node.revision,
                new_context(slow_stack.engine),
            )
        self.assertEqual(ctx.exception.code, "reference_host_unavailable")

    def test_readback_detects_host_tamper_and_archive_mismatch(self) -> None:
        host_slice = "宿主原文片段"
        pointer = make_pointer(host_slice)
        host_reader = FakeHostReader()
        host_reader.put("dsh", "t1", host_slice)
        stack = make_stack(self, host_reader=host_reader)
        node = make_node(stack.engine, title="回读节点", body="正文", scene_id=stack.scene_id)
        stack.service.attach_reference_text(
            node.id, host_slice, [pointer], node.revision, new_context(stack.engine)
        )
        host_reader.put("dsh", "t1", "宿主原文片断")
        with self.assertRaises(RetrievalError) as ctx:
            stack.service.verify_and_read(node.id)
        self.assertEqual(ctx.exception.code, "reference_hash_mismatch")
        self.assertNotIn(host_slice, str(ctx.exception.details))
        host_reader.put("dsh", "t1", host_slice)
        wrong_ref_node = make_node(
            stack.engine,
            title="引用错节点",
            body="正文",
            scene_id=stack.scene_id,
            reference_text=host_slice,
            reference_pointers=[pointer],
            original_index_refs=["orig:v1:" + "0" * 32],
        )
        with self.assertRaises(RetrievalError) as ctx:
            stack.service.verify_and_read(wrong_ref_node.id)
        self.assertEqual(ctx.exception.code, "reference_archive_mismatch")
        empty_refs_node = make_node(
            stack.engine,
            title="待补引用节点",
            body="正文",
            scene_id=stack.scene_id,
            reference_text=host_slice,
            reference_pointers=[pointer],
            original_index_refs=[],
        )
        self.assertTrue(stack.service.verify_and_read(empty_refs_node.id)["verified"])
        bad_archive_pointer = make_pointer("完全不同的原文")
        bad_archive_node = make_node(
            stack.engine,
            title="归档错节点",
            body="正文",
            scene_id=stack.scene_id,
            reference_text=host_slice,
            reference_pointers=[bad_archive_pointer],
            original_index_refs=[build_original_index_ref(bad_archive_pointer)],
        )
        with self.assertRaises(RetrievalError) as ctx:
            stack.service.verify_and_read(bad_archive_node.id)
        self.assertEqual(ctx.exception.code, "reference_archive_mismatch")

    def test_verify_and_read_pointer_membership_and_missing_reference(self) -> None:
        host_slice = "宿主原文片段"
        pointer = make_pointer(host_slice)
        host_reader = FakeHostReader()
        host_reader.put("dsh", "t1", host_slice)
        stack = make_stack(self, host_reader=host_reader)
        plain_node = make_node(
            stack.engine, title="无原文节点", body="正文", scene_id=stack.scene_id
        )
        with self.assertRaises(RetrievalError) as ctx:
            stack.service.verify_and_read(plain_node.id)
        self.assertEqual(ctx.exception.code, "reference_not_attached")
        node = make_node(stack.engine, title="指针节点", body="正文", scene_id=stack.scene_id)
        stack.service.attach_reference_text(
            node.id, host_slice, [pointer], node.revision, new_context(stack.engine)
        )
        other = make_pointer("别的文本")
        with self.assertRaises(RetrievalError) as ctx:
            stack.service.verify_and_read(node.id, pointer=other)
        self.assertEqual(ctx.exception.code, "reference_pointer_not_found")
        with self.assertRaises(RetrievalError) as ctx:
            stack.service.verify_and_read(node.id, pointer={"bad": "shape"})
        self.assertEqual(ctx.exception.code, "reference_pointer_invalid")
        with self.assertRaises(RetrievalError) as ctx:
            stack.service.verify_and_read(node.id, expected_revision=node.revision)
        self.assertEqual(ctx.exception.code, "E_NODE_REVISION_CONFLICT")
        self.assertTrue(stack.service.verify_and_read(node.id, pointer=pointer)["verified"])

    def test_verify_host_false_is_local_hash_only_and_multi_pointer_unverifiable(self) -> None:
        host_slice = "本地哈希片段"
        pointer = make_pointer(host_slice)
        stack = make_stack(
            self, overrides={"reference.readback.verify_host": False}
        )
        node = make_node(stack.engine, title="免宿主节点", body="正文", scene_id=stack.scene_id)
        stack.service.attach_reference_text(
            node.id, host_slice, [pointer], node.revision, new_context(stack.engine)
        )
        self.assertTrue(stack.service.verify_and_read(node.id)["verified"])
        bad_node = make_node(
            stack.engine, title="免宿主错节点", body="正文", scene_id=stack.scene_id
        )
        with self.assertRaises(RetrievalError) as ctx:
            stack.service.attach_reference_text(
                bad_node.id,
                "哈希不对",
                [pointer],
                bad_node.revision,
                new_context(stack.engine),
            )
        self.assertEqual(ctx.exception.code, "reference_archive_mismatch")
        part_a, part_b = "AAA", "BBB"
        pointer_a = make_pointer(part_a, turn="t1")
        pointer_b = make_pointer(part_b, turn="t2")
        multi = make_node(
            stack.engine,
            title="多指针节点",
            body="正文",
            scene_id=stack.scene_id,
            reference_text=part_a + part_b,
            reference_pointers=[pointer_a, pointer_b],
            original_index_refs=[
                build_original_index_ref(pointer_a),
                build_original_index_ref(pointer_b),
            ],
        )
        with self.assertRaises(RetrievalError) as ctx:
            stack.service.verify_and_read(multi.id)
        self.assertEqual(ctx.exception.code, "reference_archive_unverifiable")
        host_reader = FakeHostReader()
        host_reader.put("dsh", "t1", part_a)
        host_reader.put("dsh", "t2", part_b)
        verified_stack = make_stack(self, host_reader=host_reader)
        host_multi = make_node(
            verified_stack.engine,
            title="多指针校验节点",
            body="正文",
            scene_id=verified_stack.scene_id,
            reference_text=part_a + part_b,
            reference_pointers=[pointer_a, pointer_b],
            original_index_refs=[
                build_original_index_ref(pointer_a),
                build_original_index_ref(pointer_b),
            ],
        )
        result = verified_stack.service.verify_and_read(host_multi.id)
        self.assertTrue(result["verified"])
        self.assertEqual(len(result["pointers"]), 2)

    def test_failed_drill_readback_registers_no_pending(self) -> None:
        host_slice = "正确原文"
        host_reader = FakeHostReader()
        host_reader.put("dsh", "t1", host_slice)
        stack = make_stack(
            self,
            host_reader=host_reader,
            feedback_port=FakeFeedbackPort(),
            overrides={"search.semantic.enabled": False},
        )
        wrong_pointer = make_pointer("被引用文本", session="dsh", turn="t1")
        node = make_node(
            stack.engine,
            title="坏原文节点",
            body="正文",
            scene_id=stack.scene_id,
            reference_text=host_slice,
            reference_pointers=[wrong_pointer],
            original_index_refs=[build_original_index_ref(wrong_pointer)],
        )
        query = stack.service.query(stack.scene_id, "坏原文节点")
        self.assertIn(node.id, [item["node_id"] for item in query["matches"]])
        with self.assertRaises(RetrievalError) as ctx:
            stack.service.read_node(node.id, query_id=query["query_id"])
        self.assertEqual(ctx.exception.code, "reference_archive_mismatch")
        self.assertNotIn("reference_text", ctx.exception.details)
        self.assertNotIn("content", ctx.exception.details)
        self.assertEqual(
            stack.service.get_pending_feedback(query_id=query["query_id"])["count"], 0
        )

    def test_reference_vector_backfill_and_rebuild(self) -> None:
        host_slice = "向量回填原文片段"
        pointer = make_pointer(host_slice)
        host_reader = FakeHostReader()
        host_reader.put("dsh", "t1", host_slice)
        embedder = FakeEmbedder(query_vector=[1.0, 0.0], default_vector=[1.0, 0.0])
        stack = make_stack(self, host_reader=host_reader, embedder=embedder)
        node = make_node(
            stack.engine, title="向量回填节点", body="正文命中", scene_id=stack.scene_id
        )
        stack.service.attach_reference_text(
            node.id, host_slice, [pointer], node.revision, new_context(stack.engine)
        )
        before = stack.engine.nodes.get(node.id).to_dict()
        result = stack.service.query(stack.scene_id, "向量回填")
        self.assertIn(node.id, [item["node_id"] for item in result["matches"]])
        connection = sqlite3.connect(str(stack.service.cache_path))
        try:
            ref_vector = connection.execute(
                "SELECT vector FROM reference_index WHERE node_id = ?", (node.id,)
            ).fetchone()[0]
            node_vector = connection.execute(
                "SELECT vector FROM node_vectors WHERE node_id = ?", (node.id,)
            ).fetchone()[0]
        finally:
            connection.close()
        self.assertIsNotNone(ref_vector)
        self.assertIsNotNone(node_vector)
        stack.service.rebuild_indexes(include_vectors=True)
        self.assertEqual(stack.engine.nodes.get(node.id).to_dict(), before)
        stack.service.query(stack.scene_id, "向量回填")
        connection = sqlite3.connect(str(stack.service.cache_path))
        try:
            ref_vector_after = connection.execute(
                "SELECT vector FROM reference_index WHERE node_id = ?", (node.id,)
            ).fetchone()[0]
        finally:
            connection.close()
        self.assertIsNotNone(ref_vector_after)


if __name__ == "__main__":
    unittest.main()
