"""M1 TermUpsertOp + TermKeyStore atomic ordinary-node reuse (5767)."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from m1_memory_core.storage import (
    Actor,
    NodeCreate,
    StorageError,
    TermUpsertOp,
)

from .storage_test_support import context, make_engine, uri_source


EVENT = {"kind": "event", "event_id": "retr-t1828"}


class TermUpsertStorageTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="knowu-term-op-")
        self.addCleanup(self._tmp.cleanup)
        self.engine = make_engine(Path(self._tmp.name))
        self.addCleanup(self.engine.close)
        self.actor = Actor("agent", "agent:test-terms")
        scene = self.engine.scenes.bind_workspace(
            "C:/work/term-op", context(self.engine, "op:scene")
        )
        self.scene_id = scene.scene_id

    def _node(self, *, title: str = "空壳词", source_refs=None, node_id=None, body: str = "") -> NodeCreate:
        return NodeCreate(
            title=title,
            body=body,
            source_kind="retrieval_event",
            source_refs=[EVENT] if source_refs is None else source_refs,
            evidence=[EVENT],
            scene_id=self.scene_id,
            id=node_id,
            type=None,
        )

    def _submit(self, op: TermUpsertOp, operation_id: str):
        return self.engine.submit(
            op,
            context(self.engine, operation_id, self.actor),
        ).first

    def test_get_or_create_is_atomic_and_reuses_same_node(self) -> None:
        first = self._submit(
            TermUpsertOp(
                scene_id=self.scene_id,
                normalized_title="空壳词",
                node=self._node(),
            ),
            "op:term-1",
        )
        self.assertTrue(first["created"])
        self.assertFalse(first["reused"])
        self.assertEqual(first["via"], "created")
        node_id = first["node_id"]
        node = self.engine.nodes.get(node_id)
        self.assertEqual(node.body, "")
        self.assertEqual(node.source_kind, "retrieval_event")
        self.assertIsNone(node.type)
        self.assertEqual(self.engine.term_keys.node_id_for(self.scene_id, "空壳词"), node_id)
        self.assertEqual(self.engine.term_keys.count(), 1)

        event2 = {"kind": "event", "event_id": "retr-t1828-2"}
        second = self._submit(
            TermUpsertOp(
                scene_id=self.scene_id,
                normalized_title="空壳词",
                node=NodeCreate(
                    title="空壳词",
                    body="",
                    source_kind="retrieval_event",
                    source_refs=[event2],
                    evidence=[event2],
                    scene_id=self.scene_id,
                    type=None,
                ),
            ),
            "op:term-2",
        )
        self.assertFalse(second["created"])
        self.assertTrue(second["reused"])
        self.assertEqual(second["node_id"], node_id)
        self.assertEqual(second["via"], "term_keys")
        self.assertEqual(second["source_refs_added"], 1)
        node_after = self.engine.nodes.get(node_id)
        self.assertEqual(len(node_after.source_refs), 2)
        self.assertEqual(self.engine.term_keys.count(), 1)

    def test_existing_ordinary_node_is_reused_without_body_overwrite(self) -> None:
        existing = self.engine.nodes.insert(
            NodeCreate(
                title="已有标题",
                body="这是已有普通节点的正文内容。",
                source_kind="agent",
                source_refs=[{"kind": "uri", "uri": "test://existing"}],
                evidence=[{"kind": "citation", "source_ref": {"kind": "uri", "uri": "test://existing"}}],
                scene_id=self.scene_id,
                type=None,
            ),
            context(self.engine, "op:existing", self.actor),
        )
        before = self.engine.nodes.count()
        result = self._submit(
            TermUpsertOp(
                scene_id=self.scene_id,
                normalized_title="已有标题",
                node=self._node(title="已有标题"),
                preferred_node_id=existing.id,
            ),
            "op:term-preferred",
        )
        self.assertEqual(result["node_id"], existing.id)
        self.assertFalse(result["created"])
        self.assertTrue(result["reused"])
        self.assertEqual(result["via"], "preferred")
        self.assertEqual(self.engine.nodes.count(), before)
        node = self.engine.nodes.get(existing.id)
        self.assertEqual(node.title, "已有标题")
        self.assertEqual(node.body, "这是已有普通节点的正文内容。")
        self.assertEqual(node.source_kind, "agent")
        # v5.1.2 KU-PRD-C-6030: substantive reuse only binds term_keys; the
        # knowledge card revision/source_refs must stay untouched.
        self.assertEqual(node.revision, 1)
        self.assertNotIn(EVENT, list(node.source_refs))
        self.assertEqual(result["source_refs_added"], 0)
        self.assertEqual(
            self.engine.term_keys.node_id_for(self.scene_id, "已有标题"), existing.id
        )
        self.assertEqual(self.engine.edges.list(edge_type="supersede"), ())

    def test_empty_shell_without_event_source_is_rejected(self) -> None:
        before = self.engine.nodes.count()
        with self.assertRaises(StorageError) as ctx:
            self._submit(
                TermUpsertOp(
                    scene_id=self.scene_id,
                    normalized_title="无源词",
                    node=NodeCreate(
                        title="无源词",
                        body="",
                        source_kind="retrieval_event",
                        source_refs=[{"kind": "uri", "uri": "test://not-an-event"}],
                        evidence=[{"kind": "observation", "note": "x"}],
                        scene_id=self.scene_id,
                        type=None,
                    ),
                ),
                "op:term-no-source",
            )
        self.assertEqual(ctx.exception.code, "E_NODE_VALIDATION")
        self.assertEqual(self.engine.nodes.count(), before)
        self.assertEqual(self.engine.term_keys.count(), 0)

    def test_uri_sourced_ordinary_node_is_still_allowed_by_storage(self) -> None:
        # Regression: non-term ordinary writes keep using the normal NodeCreate path.
        saved = self.engine.nodes.insert(
            NodeCreate(
                title="普通节点",
                body="普通节点正文。",
                source_kind="agent",
                source_refs=uri_source("test://ordinary"),
                evidence=[{"kind": "citation", "source_ref": {"kind": "uri", "uri": "test://ordinary"}}],
                scene_id=self.scene_id,
            ),
            context(self.engine, "op:ordinary", self.actor),
        )
        self.assertEqual(saved.body, "普通节点正文。")
        self.assertEqual(self.engine.term_keys.count(), 0)
        # term_keys is only a derived index for words/concepts.
        op = TermUpsertOp(
            scene_id=self.scene_id,
            normalized_title="普通节点",
            node=self._node(title="普通节点"),
            preferred_node_id=saved.id,
        )
        result = self._submit(op, "op:term-bind")
        self.assertEqual(result["node_id"], saved.id)
        # substantive reuse must not rewrite source_refs/revision (v5.1.2)
        self.assertEqual(result["source_refs_added"], 0)
        node_after = self.engine.nodes.get(saved.id)
        self.assertEqual(node_after.revision, 1)
        self.assertEqual(list(node_after.source_refs), list(saved.source_refs))
        self.assertEqual(
            self.engine.term_keys.node_id_for(self.scene_id, "普通节点"), saved.id
        )


if __name__ == "__main__":
    unittest.main()
