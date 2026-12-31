import sqlite3
import tempfile
import unittest
from pathlib import Path

from m1_memory_core.storage import (
    ArchiveAudit,
    Actor,
    NodeCreate,
    NodePatch,
    StorageError,
    UNSET,
)
from tests.m1_memory_core.storage_test_support import (
    MutableClock,
    SeqIdFactory,
    context,
    make_engine,
    make_node,
    observation_evidence,
    program_actor,
    uri_source,
    user_actor,
)


def pointer(sha: str = "a" * 64):
    return {
        "host": "dsh",
        "session": "s1",
        "turn": "3",
        "offset": {"start": 0, "end": 10},
        "sha256": sha,
    }


class NodeAndSceneTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="knowu-engine-")
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.clock = MutableClock()
        self.engine = make_engine(self.root, clock=self.clock)
        self.addCleanup(self.engine.close)
        self.actor = user_actor()

    def test_node_insert_roundtrip_all_fields_and_defaults(self):
        ctx = context(self.engine, "op:full", self.actor)
        record = self.engine.nodes.insert(
            NodeCreate(
                id="node:full",
                title="完整节点",
                body="正文内容，不是原文",
                source_kind="user",
                source_refs=[{"kind": "event", "event_id": "evt-1"}],
                evidence=[
                    {"kind": "observation", "note": "用户明确表述"},
                    {"kind": "reference_text"},
                    {"kind": "citation", "source_ref": {"kind": "uri", "uri": "doc://1"}},
                ],
                reference_text="参考原文片段",
                reference_pointers=[pointer()],
                original_index_refs=["idx-1"],
                type="自定义内容标签",
            ),
            ctx,
        )
        self.assertEqual(record.revision, 1)
        self.assertEqual(record.status, "active")
        self.assertEqual(record.created_at, "2026-12-30T00:00:00.000Z")
        self.assertEqual(record.updated_at, record.created_at)
        self.assertEqual(record.type, "自定义内容标签")
        self.assertEqual(record.reference_text, "参考原文片段")
        self.assertEqual(record.reference_pointers, (pointer(),))
        self.assertEqual(record.original_index_refs, ("idx-1",))
        self.assertEqual(record.source_refs, ({"kind": "event", "event_id": "evt-1"},))
        fetched = self.engine.nodes.get("node:full")
        self.assertEqual(fetched, record)
        meta = self.engine.sidecar.read_node_meta("node:full")
        self.assertEqual((meta.meta_version, meta.scope, meta.polarity), (0, "general", "none"))
        self.assertIsNone(meta.valid_from)
        self.assertIsNone(meta.valid_until)
        self.assertIsNone(meta.anchor)
        self.assertEqual(meta.warnings, ())
        conn = sqlite3.connect(str(self.engine.db_path))
        try:
            self.assertEqual(conn.execute("PRAGMA journal_mode").fetchone()[0], "wal")
        finally:
            conn.close()

    def test_empty_body_word_node_rules_and_node_validation(self):
        ctx = context(self.engine, "op:word", self.actor)
        word = self.engine.nodes.insert(
            NodeCreate(
                title="检索词",
                body="",
                source_kind="retrieval_event",
                source_refs=[{"kind": "event", "event_id": "retrieval-1"}],
                evidence=observation_evidence(),
            ),
            ctx,
        )
        self.assertEqual(word.body, "")
        with self.assertRaises(StorageError) as err:
            make_node(self.engine, title="空正文", body="", source_kind="user")
        self.assertEqual(err.exception.code, "E_NODE_VALIDATION")
        with self.assertRaises(StorageError) as err:
            self.engine.nodes.insert(
                NodeCreate(
                    title="无事件来源",
                    body="",
                    source_kind="retrieval_event",
                    source_refs=uri_source(),
                    evidence=observation_evidence(),
                ),
                context(self.engine, "op:word-bad", self.actor),
            )
        self.assertEqual(err.exception.code, "E_NODE_VALIDATION")
        bad_cases = [
            dict(title=" ", body="正文"),
            dict(title="x" * 33, body="正文"),
            dict(title="标题", body="x" * 501),
            dict(title="缺来源", body="正文", source_refs=[]),
            dict(title="缺证据", body="正文", evidence=[]),
            dict(title="坏来源", body="正文", source_refs=[{"kind": "bogus"}]),
            dict(title="坏证据", body="正文", evidence=[{"kind": "observation", "note": ""}]),
            dict(title="无原文引用证据", body="正文", evidence=[{"kind": "reference_text"}]),
            dict(title="原文缺指针", body="正文", reference_text="原文"),
        ]
        for index, overrides in enumerate(bad_cases):
            with self.subTest(overrides=overrides):
                kwargs = {
                    "title": "标题",
                    "body": "正文",
                    "source_kind": "user",
                    "source_refs": uri_source(),
                    "evidence": observation_evidence(),
                }
                kwargs.update(overrides)
                with self.assertRaises(StorageError) as err:
                    self.engine.nodes.insert(
                        NodeCreate(**kwargs), context(self.engine, f"op:bad-{index}", self.actor)
                    )
                self.assertIn(err.exception.code, ("E_NODE_VALIDATION", "E_ANCHOR_INVALID"))
        with self.assertRaises(StorageError):
            self.engine.nodes.insert(
                NodeCreate(
                    title="原文等于正文",
                    body="同一段",
                    source_kind="user",
                    source_refs=uri_source(),
                    evidence=observation_evidence(),
                    reference_text="同一段",
                    reference_pointers=[pointer()],
                ),
                context(self.engine, "op:ref-eq", self.actor),
            )
        with self.assertRaises(StorageError):
            self.engine.nodes.insert(
                NodeCreate(
                    title="坏锚点",
                    body="锚点正文",
                    source_kind="system",
                    source_refs=uri_source(),
                    evidence=observation_evidence(),
                    id="anchor:v1:scene:" + "a" * 32,
                    type="不能带标签",
                ),
                context(self.engine, "op:anchor-type", self.actor),
            )
        with self.assertRaises(StorageError):
            self.engine.nodes.insert(
                NodeCreate(
                    title="错标题锚点",
                    body="锚点正文",
                    source_kind="system",
                    source_refs=uri_source(),
                    evidence=observation_evidence(),
                    id="anchor:v1:scene:" + "b" * 32,
                ),
                context(self.engine, "op:anchor-title", self.actor),
            )

    def test_reference_attach_is_independent_from_body_and_revision_checked(self):
        node = make_node(self.engine, title="引用节点", body="可写正文")
        ctx = context(self.engine, "op:attach-1", self.actor)
        attached = self.engine.nodes.attach_reference_text(
            node.id, "系统挂载的原文片段", [pointer()], ["idx:1"], node.revision, ctx
        )
        self.assertEqual(attached.body, "可写正文")
        self.assertEqual(attached.reference_text, "系统挂载的原文片段")
        self.assertEqual(attached.revision, 2)
        with self.assertRaises(StorageError) as err:
            self.engine.nodes.attach_reference_text(
                node.id, "可写正文", [pointer()], [], attached.revision, context(self.engine, "op:a2", self.actor)
            )
        self.assertEqual(err.exception.code, "E_NODE_VALIDATION")
        with self.assertRaises(StorageError) as err:
            self.engine.nodes.attach_reference_text(
                node.id, "新原文", [], [], attached.revision, context(self.engine, "op:a3", self.actor)
            )
        self.assertEqual(err.exception.code, "E_NODE_VALIDATION")
        with self.assertRaises(StorageError) as err:
            self.engine.nodes.attach_reference_text(
                node.id, "新原文", [pointer()], [], 1, context(self.engine, "op:a4", self.actor)
            )
        self.assertEqual(err.exception.code, "E_NODE_REVISION_CONFLICT")
        self.assertEqual(self.engine.nodes.get(node.id).revision, 2)
        second = self.engine.nodes.attach_reference_text(
            node.id, "第二段原文", [pointer("b" * 64)], ["idx:2"], 2, context(self.engine, "op:a5", self.actor)
        )
        self.assertEqual(second.revision, 3)
        self.assertEqual(second.body, "可写正文")
        log_entries = list(self.engine.store_log.read_all())
        attach_entries = [item for item in log_entries if item.event_type == "reference_attach"]
        self.assertGreaterEqual(len(attach_entries), 2)
        self.assertNotIn("系统挂载的原文片段", self.engine.store_log.segment_paths()[0].read_text(encoding="utf-8"))

    def test_node_update_revision_conflict_and_content_tag_does_not_change_strength(self):
        first = make_node(self.engine, title="节点甲", body="正文甲", type="项目")
        second = make_node(self.engine, title="节点乙", body="正文乙")
        edge = self.engine.edges.get_or_create_related(
            first.id, second.id, self.actor, context(self.engine, "op:edge", self.actor)
        )
        self.engine.edges.append_related_delta(
            edge.id,
            "U",
            "+",
            0.5,
            [],
            self.actor,
            self.engine.edge_params,
            context(self.engine, "op:delta", self.actor),
        )
        before_strength = self.engine.edges.related_strength(edge.id, self.engine.edge_params)
        before_snapshot = self.engine.edges.get_snapshot(edge.id)
        updated = self.engine.nodes.update(
            first.id,
            NodePatch(title="节点甲改", body="正文甲改", type="规范"),
            first.revision,
            context(self.engine, "op:update", self.actor),
        )
        self.assertEqual(updated.revision, 2)
        self.assertEqual(updated.title, "节点甲改")
        self.assertEqual(updated.type, "规范")
        self.assertEqual(updated.created_at, first.created_at)
        self.assertEqual(updated.updated_at, first.updated_at)
        self.assertEqual(self.engine.edges.related_strength(edge.id, self.engine.edge_params), before_strength)
        self.assertEqual(self.engine.edges.get_snapshot(edge.id).weight, before_snapshot.weight)
        self.assertEqual(self.engine.edges.get(edge.id).status, "active")
        with self.assertRaises(StorageError) as err:
            self.engine.nodes.update(
                first.id, NodePatch(title="冲突"), 1, context(self.engine, "op:conflict", self.actor)
            )
        self.assertEqual(err.exception.code, "E_NODE_REVISION_CONFLICT")
        self.assertEqual(self.engine.nodes.get(first.id).title, "节点甲改")
        cleared = self.engine.nodes.update(
            first.id, NodePatch(type=None), updated.revision, context(self.engine, "op:clear-tag", self.actor)
        )
        self.assertIsNone(cleared.type)
        with self.assertRaises(StorageError):
            self.engine.nodes.update(
                first.id, NodePatch(), cleared.revision, context(self.engine, "op:empty-patch", self.actor)
            )

    def test_scene_binding_is_idempotent_deterministic_and_one_anchor_per_scene(self):
        scene_a = self.engine.scenes.bind_workspace(
            "C:\\Work\\Proj\\", context(self.engine, "op:bind-1", self.actor)
        )
        again = self.engine.scenes.bind_workspace(
            "c:/work//proj/./", context(self.engine, "op:bind-2", self.actor)
        )
        self.assertEqual(scene_a.scene_id, again.scene_id)
        self.assertEqual(scene_a.scene_anchor_id, again.scene_anchor_id)
        self.assertEqual(scene_a.workspace_path, "C:/work/proj")
        self.assertRegex(scene_a.scene_anchor_id, r"^anchor:v1:scene:[0-9a-f]{32}$")
        anchor = self.engine.nodes.get(scene_a.scene_anchor_id)
        self.assertEqual(anchor.title, "场景锚点")
        self.assertIsNone(anchor.type)
        self.assertEqual(anchor.scene_id, scene_a.scene_id)
        self.assertEqual(len(self.engine.nodes.list()), 1)
        meta = self.engine.sidecar.read_node_meta(scene_a.scene_anchor_id)
        self.assertEqual(meta.anchor["kind"], "scene")
        self.assertEqual(meta.anchor["bind_key"], "C:/work/proj")
        self.assertEqual(meta.anchor["binding"]["scene_id"], scene_a.scene_id)
        self.assertIn("bind_key", self.engine.sidecar.node_meta_path.read_text(encoding="utf-8"))
        scene_b = self.engine.scenes.bind_workspace(
            "/other/project", context(self.engine, "op:bind-3", self.actor)
        )
        self.assertNotEqual(scene_a.scene_id, scene_b.scene_id)
        self.assertNotEqual(scene_a.scene_anchor_id, scene_b.scene_anchor_id)
        self.assertEqual(len(self.engine.scenes.list()), 2)
        with self.assertRaises(StorageError) as err:
            self.engine.scenes.bind_workspace("relative/path", context(self.engine, "op:bind-bad", self.actor))
        self.assertEqual(err.exception.code, "E_SCENE_INVALID_PATH")
        # Archive anchor: scenes binding row and anchor id remain unchanged.
        before_scene = self.engine.scenes.get(scene_a.scene_id)
        audit = ArchiveAudit(
            batch_id="b-anchor",
            operation_id="op:anchor-archive",
            confirmation_ref={
                "preview_id": "preview:x",
                "confirmed_by": "user:alice",
                "confirmed_at": "2026-12-30T00:00:00.000Z",
                "token_ref": "confirm:x",
            },
        )
        archived = self.engine.nodes.archive(
            scene_a.scene_anchor_id, context(self.engine, "op:anchor-archive", self.actor), audit
        )
        self.assertEqual(archived.status, "archived")
        self.assertEqual(self.engine.scenes.get(scene_a.scene_id), before_scene)
        rebound = self.engine.scenes.bind_workspace(
            "C:\\Work\\Proj", context(self.engine, "op:bind-4", self.actor)
        )
        self.assertEqual(rebound, before_scene)
        restored = self.engine.nodes.restore(
            scene_a.scene_anchor_id, context(self.engine, "op:anchor-restore", self.actor)
        )
        self.assertEqual(restored.status, "active")
        self.assertEqual(restored.id, scene_a.scene_anchor_id)
        self.assertEqual(len(self.engine.scenes.list()), 2)

    def test_multi_scene_coexistence_and_query_filters(self):
        scene1 = self.engine.scenes.bind_workspace("/w/one", context(self.engine, "op:s1", self.actor))
        scene2 = self.engine.scenes.bind_workspace("/w/two", context(self.engine, "op:s2", self.actor))
        make_node(self.engine, title="一甲", body="正文一甲", scene_id=scene1.scene_id)
        make_node(self.engine, title="一乙", body="正文一乙", scene_id=scene1.scene_id, type="项目")
        make_node(self.engine, title="二甲", body="正文二甲", scene_id=scene2.scene_id)
        make_node(self.engine, title="通用", body="库级通用", scene_id=None)
        self.assertEqual(len(self.engine.nodes.list()), 6)  # includes 2 anchors
        self.assertEqual(len(self.engine.nodes.list(scene_id=scene1.scene_id)), 3)
        self.assertEqual(len(self.engine.nodes.list(scene_id=scene2.scene_id)), 2)
        self.assertEqual(len(self.engine.nodes.list(content_tag="项目")), 1)
        self.assertEqual(len(self.engine.nodes.list(exclude_anchors=True)), 4)
        self.assertEqual(
            [item.title for item in self.engine.nodes.list_by_title("一甲")], ["一甲"]
        )
        self.assertEqual(len(list(self.engine.bank_dir.glob("*.db"))), 1)

    def test_node_archive_restore_guards_idempotency_and_audit_chain(self):
        node = make_node(self.engine, title="可归档", body="正文")
        with self.assertRaises(StorageError) as err:
            self.engine.nodes.archive(node.id, context(self.engine, "op:a-no-confirm", self.actor))
        self.assertEqual(err.exception.code, "E_ARCHIVE_CONFIRMATION_REQUIRED")
        with self.assertRaises(StorageError) as err:
            self.engine.nodes.archive(
                node.id, context(self.engine, "op:a-program", program_actor())
            )
        self.assertEqual(err.exception.code, "E_ARCHIVE_FORBIDDEN")
        audit = ArchiveAudit(
            batch_id="b1",
            operation_id="op:a1",
            confirmation_ref={
                "preview_id": "preview:1",
                "confirmed_by": "user:alice",
                "confirmed_at": "2026-12-30T00:00:00.000Z",
                "token_ref": "confirm:1",
            },
        )
        archived = self.engine.nodes.archive(node.id, context(self.engine, "op:a1", self.actor), audit)
        self.assertEqual(archived.status, "archived")
        self.assertEqual(archived.revision, node.revision + 1)
        entries_after_first = len(list(self.engine.store_log.read_all()))
        noop = self.engine.nodes.archive(
            node.id, context(self.engine, "op:a2", self.actor), ArchiveAudit("b2", "op:a2", confirmation_ref=audit.confirmation_ref)
        )
        self.assertEqual(noop, archived)
        self.assertEqual(len(list(self.engine.store_log.read_all())), entries_after_first)
        restored = self.engine.nodes.restore(
            node.id, context(self.engine, "op:r1", Actor("agent", "agent:demo"))
        )
        self.assertEqual(restored.status, "active")
        self.assertEqual(restored.revision, archived.revision + 1)
        entries_after_restore = len(list(self.engine.store_log.read_all()))
        noop_restore = self.engine.nodes.restore(
            node.id, context(self.engine, "op:r2", self.actor)
        )
        self.assertEqual(noop_restore, restored)
        self.assertEqual(len(list(self.engine.store_log.read_all())), entries_after_restore)
        rejected = self.engine.nodes.insert(
            NodeCreate(
                title="拒绝节点",
                body="正文",
                source_kind="user",
                source_refs=uri_source(),
                evidence=observation_evidence(),
                status="rejected",
            ),
            context(self.engine, "op:rej", self.actor),
        )
        for action in (
            lambda: self.engine.nodes.archive(
                rejected.id, context(self.engine, "op:rej-a", self.actor), audit
            ),
            lambda: self.engine.nodes.restore(rejected.id, context(self.engine, "op:rej-r", self.actor)),
        ):
            with self.assertRaises(StorageError) as err:
                action()
            self.assertEqual(err.exception.code, "E_NODE_STATUS_CONFLICT")
        self.assertEqual(self.engine.nodes.get(rejected.id).status, "rejected")
        report = self.engine.store_log.verify_chain()
        self.assertTrue(report.ok, report.issues)
        event_types = [entry.event_type for entry in self.engine.store_log.read_all()]
        self.assertIn("node_archive", event_types)
        self.assertIn("node_restore", event_types)
        archive_entries = [
            entry
            for entry in self.engine.store_log.read_all()
            if entry.event_type == "node_archive"
        ]
        self.assertEqual(archive_entries[0].extra["archive"]["batch_id"], "b1")
        self.assertEqual(archive_entries[0].extra["archive"]["confirmation"]["token_ref"], "confirm:1")
        self.assertNotIn("正文", self.engine.store_log.segment_paths()[0].read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()
