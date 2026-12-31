"""T-1833 / KU-PRD-C-5784: read-only four-element provenance trace and isolation."""

from __future__ import annotations

import json
import shutil
import sqlite3
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from m1_memory_core.retrieval import build_original_index_ref
from m1_memory_core.retrieval.defaults import FailClosedHostOriginalReader
from m1_memory_core.storage import Actor, ArchiveAudit
from m3_data_governance.provenance import ProvenanceError, ProvenanceService
from tests.m1_memory_core.retrieval_test_support import FakeHostReader, make_pointer
from tests.m1_memory_core.storage_test_support import (
    MutableClock,
    context,
    make_engine,
    make_node,
)

FRAGMENT = "宿主原文片段PROVENANCE_UNIQUE_7721"


def make_stack(testcase, *, host_reader="default"):
    root = Path(tempfile.mkdtemp(prefix="knowu-t1833-prov-"))
    testcase.addCleanup(shutil.rmtree, root, True)
    clock = MutableClock()
    engine = make_engine(root, clock=clock)
    testcase.addCleanup(engine.close)
    reader = FakeHostReader() if host_reader == "default" else host_reader
    if isinstance(reader, FakeHostReader):
        reader.put("dsh", "t1", FRAGMENT)
    scene = engine.scenes.bind_workspace(
        str(root / "ws"), context(engine, "op:scene:prov")
    )
    service = ProvenanceService(engine, reader, timeout_ms=500)
    return SimpleNamespace(
        root=root,
        engine=engine,
        reader=reader,
        scene_id=scene.scene_id,
        service=service,
    )


def pointer_for_host() -> dict:
    pointer = make_pointer(FRAGMENT, session="dsh", turn="t1", host="dsh")
    pointer["message_id"] = "msg-ext-provenance-1"
    return pointer


def make_traced_node(stack, *, pointer=None, reference_text=FRAGMENT, body="模型沉淀正文", title="带出处节点"):
    pointer = pointer or pointer_for_host()
    return make_node(
        stack.engine,
        title=title,
        body=body,
        scene_id=stack.scene_id,
        source_refs=[
            {"kind": "event", "event_id": "evt-source-1"},
            {"kind": "uri", "uri": "session://dsh/t1#seg1"},
        ],
        evidence=[{"kind": "observation", "note": "由原文片段沉淀"}],
        reference_text=reference_text,
        reference_pointers=[pointer],
        original_index_refs=[build_original_index_ref(pointer)],
    )


def table_counts(engine) -> dict[str, int]:
    connection = sqlite3.connect(str(engine.db_path))
    try:
        names = [
            row[0]
            for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table'"
            ).fetchall()
        ]
        return {
            name: int(connection.execute(f"SELECT COUNT(*) FROM \"{name}\"").fetchone()[0])
            for name in names
        }
    finally:
        connection.close()


class ProvenanceTraceTests(unittest.TestCase):
    def test_trace_quadruple_sha_readback_and_read_only(self) -> None:
        stack = make_stack(self)
        pointer = pointer_for_host()
        node = make_traced_node(stack, pointer=pointer)
        before = table_counts(stack.engine)
        revision = node.revision
        traced = stack.service.trace(node.id)
        self.assertEqual(traced["node_id"], node.id)
        self.assertEqual(traced["readback_status"], "verified")
        self.assertEqual(traced["source_refs"][0]["event_id"], "evt-source-1")
        self.assertEqual(traced["reference_pointers"], [pointer])
        self.assertEqual(traced["source_kind"], "user")
        self.assertEqual(traced["provenance"]["kind"], "original_source_pointer_only")
        self.assertEqual(
            traced["provenance"]["quadruple_keys"],
            ["host", "session", "turn", "offset", "sha256"],
        )
        quad = traced["pointers"][0]["quadruple"]
        self.assertEqual(quad["host"], "dsh")
        self.assertEqual(quad["session"], "dsh")
        self.assertEqual(quad["turn"], "t1")
        self.assertEqual(quad["offset"], pointer["offset"])
        self.assertEqual(traced["pointers"][0]["sha256"], pointer["sha256"])
        self.assertEqual(traced["pointers"][0]["extra_keys"], ["message_id"])
        self.assertTrue(traced["pointers"][0]["index_ref_listed"])
        self.assertTrue(traced["pointers"][0]["archive_matches_pointer"])
        self.assertEqual(traced["pointers"][0]["readback"]["status"], "verified")
        self.assertEqual(traced["pointers"][0]["status"], "verified")
        self.assertFalse(traced["body_used_as_original"])
        self.assertEqual(traced["errors"], [])
        self.assertTrue(traced["read_only"])
        # never returns node body or original text as if it were a quote
        serialized = json.dumps(traced, ensure_ascii=False)
        self.assertNotIn(FRAGMENT, serialized)
        self.assertNotIn("模型沉淀正文", serialized)
        self.assertNotIn('"body"', serialized)
        # repeated reads leave every bank table byte-count unchanged and revision same
        stack.service.trace(node.id)
        payload = stack.service.read_memory_provenance(node.id)
        self.assertEqual(payload["reference_readback_status"], "verified")
        self.assertEqual(payload["provenance"]["readback_status"], "verified")
        self.assertEqual(payload["provenance"]["trace"]["node_id"], node.id)
        self.assertEqual(table_counts(stack.engine), before)
        self.assertEqual(stack.engine.nodes.get(node.id).revision, revision)
        status = stack.service.source_records_status()
        self.assertFalse(status["table_exists"])
        self.assertEqual(status["record_count"], 0)
        self.assertFalse(status["full_text_stored"])
        self.assertFalse(status["ttl_physical_delete"])
        self.assertEqual(status["policy"], "dsh_pointer_only_no_full_text_no_ttl_delete")

    def test_tamper_offset_cleanup_and_bad_pointer_fail_closed(self) -> None:
        stack = make_stack(self)
        node = make_traced_node(stack)
        # 1 byte tamper, same length -> hash mismatch
        stack.reader.put("dsh", "t1", "宿主原文片段PROVENANCE_UNIQUE_7720")
        tampered = stack.service.trace(node.id)
        self.assertEqual(tampered["readback_status"], "failed")
        self.assertEqual(tampered["pointers"][0]["readback"]["code"], "reference_hash_mismatch")
        self.assertEqual(tampered["pointers"][0]["status"], "failed")
        self.assertIn("reference_hash_mismatch", [e["code"] for e in tampered["errors"]])
        serialized = json.dumps(tampered, ensure_ascii=False)
        self.assertNotIn("PROVENANCE_UNIQUE_7720", serialized)
        self.assertNotIn("模型沉淀正文", serialized)
        # host truncation -> offset span mismatch
        stack.reader.put("dsh", "t1", "宿主原文")
        truncated = stack.service.trace(node.id)
        self.assertEqual(truncated["pointers"][0]["readback"]["code"], "reference_pointer_out_of_range")
        self.assertEqual(truncated["readback_status"], "failed")
        # host cleanup -> explicit missing, never falls back to the archived fragment
        stack.reader.hosts.pop(("dsh", "t1"))
        cleaned = stack.service.trace(node.id)
        self.assertEqual(cleaned["readback_status"], "failed")
        self.assertEqual(cleaned["pointers"][0]["readback"]["code"], "reference_pointer_not_found")
        self.assertNotIn(FRAGMENT, json.dumps(cleaned, ensure_ascii=False))
        # bad pointer sha (valid shape) -> archive/readback fail closed
        stack.reader.put("dsh", "t1", FRAGMENT)
        bad_pointer = pointer_for_host()
        bad_pointer["sha256"] = "0" * 64
        bad_node = make_traced_node(
            stack, pointer=bad_pointer, title="哈希篡改节点"
        )
        bad = stack.service.trace(bad_node.id)
        self.assertEqual(bad["readback_status"], "failed")
        self.assertFalse(bad["pointers"][0]["archive_matches_pointer"])
        codes = [item["code"] for item in bad["errors"]]
        self.assertIn("reference_archive_mismatch", codes)
        self.assertIn("reference_hash_mismatch", codes)
        self.assertNotIn(FRAGMENT, json.dumps(bad, ensure_ascii=False))

    def test_no_reader_or_fail_closed_reader_reports_unavailable(self) -> None:
        for reader in (None, FailClosedHostOriginalReader()):
            stack = make_stack(self, host_reader=reader)
            node = make_traced_node(stack)
            before = table_counts(stack.engine)
            traced = stack.service.trace(node.id)
            self.assertEqual(traced["readback_status"], "unavailable")
            self.assertEqual(traced["pointers"][0]["readback"]["status"], "unavailable")
            self.assertEqual(
                traced["pointers"][0]["readback"]["code"], "reference_host_unavailable"
            )
            self.assertNotIn(FRAGMENT, json.dumps(traced, ensure_ascii=False))
            self.assertEqual(table_counts(stack.engine), before)

    def test_separate_tables_and_interfaces_never_mix_or_write(self) -> None:
        stack = make_stack(self)
        node = make_traced_node(stack)
        other = make_node(
            stack.engine,
            title="另一普通节点",
            body="正文",
            scene_id=stack.scene_id,
        )
        actor = Actor("user", "test:provenance")
        edge = stack.engine.edges.create_related(
            node.id,
            other.id,
            actor,
            context(stack.engine, "op:edge:prov"),
            initial_deltas=[],
        )
        op_id = stack.engine.relation_ops.append(
            action="history_backfill",
            actor_id="user:test:provenance",
            source_node_ids=[node.id],
            target_node_ids=[],
            before_snapshot={},
            after_snapshot={},
            evidence=[{"kind": "observation", "note": "只读出处测试的保留动作"}],
            operation_id="op:relation-review:prov",
            basis="provenance isolation test",
            batch_id="batch:provenance-isolation",
        )
        edge_events = stack.service.edge_events(edge.id)
        self.assertTrue(edge_events)
        ops = stack.service.relation_ops(node.id)
        self.assertEqual([item["op_id"] for item in ops], [op_id])
        self.assertEqual(ops[0]["action"], "history_backfill")
        before = table_counts(stack.engine)
        traced = stack.service.trace(node.id)
        self.assertNotIn("edge_events", traced)
        self.assertNotIn("relation_ops", traced)
        self.assertNotIn("node_relation_ops", traced)
        self.assertNotIn("edge_created", json.dumps(traced, ensure_ascii=False))
        self.assertNotIn(op_id, json.dumps(traced, ensure_ascii=False))
        self.assertEqual(table_counts(stack.engine), before)
        self.assertGreater(before["edge_events"], 0)
        self.assertEqual(before["node_relation_ops"], 1)
        self.assertNotIn("source_records", before)
        # no TTL/delete or source_records writer exists in the read-only service
        source = Path("m3_data_governance/provenance/service.py").read_text(encoding="utf-8")
        self.assertNotIn("DELETE FROM", source.upper())
        self.assertNotIn("INSERT INTO", source.upper())
        self.assertNotIn("UPDATE ", source.upper())

    def test_archived_node_still_traceable_and_reverse_lookup_is_read_only(self) -> None:
        stack = make_stack(self)
        pointer = pointer_for_host()
        node_one = make_traced_node(stack, pointer=pointer, title="出处节点一")
        node_two = make_traced_node(stack, pointer=pointer, title="出处节点二")
        found = stack.service.nodes_referencing(pointer)
        self.assertEqual({item["node_id"] for item in found}, {node_one.id, node_two.id})
        before_lookup = table_counts(stack.engine)
        stack.service.nodes_referencing(pointer)
        self.assertEqual(table_counts(stack.engine), before_lookup)
        audit = ArchiveAudit(
            batch_id="batch:archive:prov",
            operation_id="op:archive:prov",
            confirmation_ref={
                "preview_id": "preview:prov:1",
                "confirmed_by": "user:alice",
                "confirmed_at": "2026-12-30T00:00:00+00:00",
                "token_ref": "token:prov:1",
            },
        )
        stack.engine.nodes.archive(
            node_one.id,
            context(stack.engine, "op:archive:prov", Actor("user", "user:alice")),
            audit,
        )
        self.assertEqual(stack.engine.nodes.get(node_one.id).status, "archived")
        before = table_counts(stack.engine)
        traced = stack.service.trace(node_one.id)
        self.assertEqual(traced["node_status"], "archived")
        self.assertEqual(traced["readback_status"], "verified")
        self.assertEqual(traced["reference_pointers"], [pointer])
        self.assertEqual(traced["source_refs"][0]["event_id"], "evt-source-1")
        self.assertEqual(table_counts(stack.engine), before)
        found_after = stack.service.nodes_referencing(pointer)
        self.assertIn(
            {"node_id": node_one.id, "status": "archived"},
            [{"node_id": item["node_id"], "status": item["status"]} for item in found_after],
        )
        # restoring (undoing the archive) never alters source provenance either
        restore_audit = ArchiveAudit(
            batch_id="batch:restore:prov",
            operation_id="op:restore:prov",
            confirmation_ref={
                "preview_id": "preview:restore:prov:1",
                "confirmed_by": "user:alice",
                "confirmed_at": "2026-12-30T00:00:00+00:00",
                "token_ref": "token:restore:prov:1",
            },
        )
        stack.engine.nodes.restore(
            node_one.id,
            context(stack.engine, "op:restore:prov", Actor("user", "user:alice")),
            restore_audit,
        )
        self.assertEqual(stack.engine.nodes.get(node_one.id).status, "active")
        restored = stack.service.trace(node_one.id)
        self.assertEqual(restored["node_status"], "active")
        self.assertEqual(restored["readback_status"], "verified")
        self.assertEqual(restored["reference_pointers"], [pointer])
        self.assertEqual(restored["source_refs"], traced["source_refs"])
        with self.assertRaises(ProvenanceError) as ctx:
            stack.service.trace("node:missing")
        self.assertEqual(ctx.exception.code, "node_not_found")


if __name__ == "__main__":
    unittest.main()
