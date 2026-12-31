import tempfile
import unittest
from pathlib import Path

from m1_memory_core.storage import (
    Actor,
    ArchiveRequest,
    ConfirmationRef,
    NodeCreate,
    StorageError,
)
from m3_data_governance.archive import ArchiveService, ConfirmationAuthority
from tests.m1_memory_core.storage_test_support import (
    MutableClock,
    context,
    make_engine,
    make_node,
    observation_evidence,
    program_actor,
    user_actor,
)


class ArchiveServiceTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="knowu-archive-")
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.clock = MutableClock()
        self.engine = make_engine(self.root, clock=self.clock)
        self.addCleanup(self.engine.close)
        self.confirmations = ConfirmationAuthority(
            self.engine.bank_dir, ttl_seconds=60.0, clock=self.clock
        )
        self.service = ArchiveService(self.engine, self.confirmations, clock=self.clock)
        self.alice = user_actor("user:alice")

    def _preview_and_confirm(self, target_kind, target_ids, user="user:alice"):
        request = ArchiveRequest(
            target_kind=target_kind,
            target_ids=target_ids,
            operation_id="op:preview",
            batch_id="b-preview",
        )
        preview = self.service.preview_archive(request)
        ref = self.service.confirm_preview(
            preview.preview_id, preview.confirmation_token, confirmed_by=user
        )
        return preview, ref

    def _archive_user(self, target_kind, target_ids, *, operation_id, batch_id, user="user:alice"):
        _, ref = self._preview_and_confirm(target_kind, target_ids, user)
        request = ArchiveRequest(
            target_kind=target_kind,
            target_ids=target_ids,
            operation_id=operation_id,
            batch_id=batch_id,
            confirmation=ref,
        )
        return self.service.archive(
            request, context(self.engine, operation_id, user_actor(user), batch_id)
        )

    def test_preview_confirmation_archive_audit_and_idempotency(self):
        node = make_node(self.engine, title="确认节点", body="正文")
        preview = self.service.preview_archive(
            ArchiveRequest(target_kind="node", target_ids=[node.id], operation_id="op:p", batch_id="b1")
        )
        self.assertEqual(self.engine.nodes.get(node.id).status, "active")
        self.assertEqual(preview.action, "archive")
        self.assertEqual(preview.target_ids, (node.id,))
        self.assertTrue(preview.reversible)
        self.assertTrue(preview.effects)
        self.assertTrue(preview.restore_hint)
        self.assertTrue(preview.unchanged)
        self.assertTrue(preview.expires_at)
        self.assertTrue(preview.confirmation_token)
        self.assertNotIn(
            preview.confirmation_token, self.confirmations.ledger_path.read_text(encoding="utf-8")
        )
        with self.assertRaises(StorageError) as err:
            self.service.archive(
                ArchiveRequest("node", [node.id], "op:agent", "b1"),
                context(self.engine, "op:agent", Actor("agent", "agent:x")),
            )
        self.assertEqual(err.exception.code, "E_ARCHIVE_FORBIDDEN")
        with self.assertRaises(StorageError) as err:
            self.service.archive(
                ArchiveRequest("node", [node.id], "op:no-confirm", "b1"),
                context(self.engine, "op:no-confirm", self.alice),
            )
        self.assertEqual(err.exception.code, "E_ARCHIVE_CONFIRMATION_REQUIRED")
        with self.assertRaises(StorageError) as err:
            self.service.archive(
                ArchiveRequest(
                    "node",
                    [node.id],
                    "op:forged",
                    "b1",
                    confirmation=ConfirmationRef(
                        "preview:x", "user:alice", "2026-12-30T00:00:00.000Z", "confirm:forged"
                    ),
                ),
                context(self.engine, "op:forged", self.alice),
            )
        self.assertEqual(err.exception.code, "E_ARCHIVE_CONFIRMATION_INVALID")
        with self.assertRaises(StorageError) as err:
            self.confirmations.confirm(preview.preview_id, "wrong-token", "user:alice")
        self.assertEqual(err.exception.code, "E_ARCHIVE_CONFIRMATION_INVALID")
        with self.assertRaises(StorageError) as err:
            self.confirmations.confirm(preview.preview_id, preview.confirmation_token, "agent:x")
        self.assertEqual(err.exception.code, "E_ARCHIVE_FORBIDDEN")
        self.assertEqual(self.engine.nodes.get(node.id).status, "active")
        ref = self.confirmations.confirm(preview.preview_id, preview.confirmation_token, "user:alice")
        request = ArchiveRequest("node", [node.id], "op:archive", "b1", confirmation=ref)
        receipt = self.service.archive(request, context(self.engine, "op:archive", self.alice, "b1"))
        self.assertEqual(receipt.status, "archived")
        self.assertFalse(receipt.idempotent)
        self.assertEqual(receipt.object_id, node.id)
        self.assertEqual(receipt.batch_id, "b1")
        self.assertEqual(self.engine.nodes.get(node.id).status, "archived")
        self.assertEqual(self.engine.nodes.get(node.id).revision, node.revision + 1)
        entries = [
            entry
            for entry in self.engine.store_log.read_all()
            if entry.event_type == "node_archive" and entry.object_id == node.id
        ]
        self.assertEqual(len(entries), 1)
        archive_extra = entries[0].extra["archive"]
        self.assertEqual(archive_extra["batch_id"], "b1")
        self.assertEqual(archive_extra["confirmation"]["token_ref"], ref.token_ref)
        self.assertEqual(archive_extra["confirmation"]["confirmed_by"], "user:alice")
        for log_path in (self.engine.bank_dir / "logs").glob("*.jsonl"):
            self.assertNotIn(preview.confirmation_token, log_path.read_text(encoding="utf-8"))
        # Same operation_id + same payload returns the stored receipt and does not re-apply.
        replay = self.service.archive(
            request, context(self.engine, "op:archive", self.alice, "b1")
        )
        self.assertTrue(replay.idempotent)
        self.assertEqual(self.engine.nodes.get(node.id).revision, node.revision + 1)
        self.assertEqual(
            len(
                [
                    entry
                    for entry in self.engine.store_log.read_all()
                    if entry.event_type == "node_archive" and entry.object_id == node.id
                ]
            ),
            1,
        )
        other = make_node(self.engine, title="另一节点", body="正文")
        with self.assertRaises(StorageError) as err:
            self.service.archive(
                ArchiveRequest("node", [other.id], "op:archive", "b2"),
                context(self.engine, "op:archive", self.alice, "b2"),
            )
        self.assertEqual(err.exception.code, "E_ARCHIVE_IDEMPOTENCY_CONFLICT")
        self.assertEqual(self.engine.nodes.get(other.id).status, "active")
        with self.assertRaises(StorageError) as err:
            self.service.archive(
                ArchiveRequest("node", [node.id], "op:reuse", "b3", confirmation=ref),
                context(self.engine, "op:reuse", self.alice),
            )
        self.assertEqual(err.exception.code, "E_ARCHIVE_CONFIRMATION_INVALID")
        # Expiry and target-set binding.
        expiring = make_node(self.engine, title="过期节点", body="正文")
        exp_preview, _ = self._preview_and_confirm("node", [expiring.id])
        self.clock.advance(seconds=61)
        with self.assertRaises(StorageError) as err:
            self.service.archive(
                ArchiveRequest(
                    "node", [expiring.id], "op:expired", "b-exp",
                    confirmation=ConfirmationRef(
                        exp_preview.preview_id,
                        "user:alice",
                        "2026-12-30T00:00:00.000Z",
                        "confirm:x",
                    ),
                ),
                context(self.engine, "op:expired", self.alice),
            )
        self.assertEqual(err.exception.code, "E_ARCHIVE_CONFIRMATION_INVALID")
        self.assertEqual(self.engine.nodes.get(expiring.id).status, "active")
        n3 = make_node(self.engine, title="目标三", body="正文")
        n4 = make_node(self.engine, title="目标四", body="正文")
        preview_multi, ref_multi = self._preview_and_confirm("node", [n3.id, n4.id])
        with self.assertRaises(StorageError) as err:
            self.service.archive(
                ArchiveRequest("node", [n3.id], "op:mismatch", "b-mis", confirmation=ref_multi),
                context(self.engine, "op:mismatch", self.alice),
            )
        self.assertEqual(err.exception.code, "E_ARCHIVE_CONFIRMATION_INVALID")
        self.assertEqual(self.engine.nodes.get(n3.id).status, "active")
        multi = self.service.archive(
            ArchiveRequest("node", [n3.id, n4.id], "op:multi", "b-multi", confirmation=ref_multi),
            context(self.engine, "op:multi", self.alice, "b-multi"),
        )
        self.assertIsNone(multi.object_id)
        self.assertIsNone(multi.status)
        self.assertEqual(len(multi.items), 2)
        self.assertTrue(all(item.status == "archived" for item in multi.items))
        self.assertEqual(self.engine.nodes.get(n3.id).status, "archived")
        self.assertEqual(self.engine.nodes.get(n4.id).status, "archived")
        # Rejected nodes cannot be archived or restored.
        rejected = self.engine.nodes.insert(
            NodeCreate(
                title="拒绝归档",
                body="正文",
                source_kind="user",
                source_refs=[{"kind": "uri", "uri": "u"}],
                evidence=observation_evidence(),
                status="rejected",
            ),
            context(self.engine, "op:rejected-create", self.alice),
        )
        with self.assertRaises(StorageError) as err:
            self._archive_user("node", [rejected.id], operation_id="op:rej-a", batch_id="b-rej")
        self.assertEqual(err.exception.code, "E_NODE_STATUS_CONFLICT")
        with self.assertRaises(StorageError) as err:
            self.service.restore(
                "node", [rejected.id], "op:rej-r", "b-rej",
                context(self.engine, "op:rej-r", self.alice),
            )
        self.assertEqual(err.exception.code, "E_NODE_STATUS_CONFLICT")
        # Controlled restore is allowed for agents, idempotent and revision-safe.
        restored = self.service.restore(
            "node", [node.id], "op:restore", "b-restore",
            context(self.engine, "op:restore", Actor("agent", "agent:demo")),
        )
        self.assertEqual(restored.status, "active")
        self.assertFalse(restored.idempotent)
        revision = self.engine.nodes.get(node.id).revision
        restored_again = self.service.restore(
            "node", [node.id], "op:restore-2", "b-restore",
            context(self.engine, "op:restore-2", self.alice),
        )
        self.assertTrue(restored_again.idempotent)
        self.assertEqual(self.engine.nodes.get(node.id).revision, revision)
        # Migration cleanup archive requires a reason and carries no user confirmation.
        cleanup = make_node(self.engine, title="迁移清理", body="正文")
        migration_receipt = self.service.archive(
            ArchiveRequest(
                "node", [cleanup.id], "op:mig-archive", "b-mig", reason_code="redundant_anchor_cleanup"
            ),
            context(self.engine, "op:mig-archive", Actor("migration", "migration:t4"), "b-mig"),
        )
        self.assertEqual(migration_receipt.status, "archived")
        with self.assertRaises(StorageError) as err:
            self.service.archive(
                ArchiveRequest("node", [make_node(self.engine, title="迁移无因", body="正文").id], "op:mig-bad", "b-m"),
                context(self.engine, "op:mig-bad", Actor("migration", "migration:t4")),
            )
        self.assertEqual(err.exception.code, "E_ARCHIVE_FORBIDDEN")
        # A fresh authority re-reads the append-only confirmation ledger.
        fresh = ConfirmationAuthority(self.engine.bank_dir, ttl_seconds=60.0, clock=self.clock)
        with self.assertRaises(StorageError) as err:
            fresh.verify_and_consume(
                ref, action="archive", target_kind="node", target_ids=[node.id], actor=self.alice
            )
        self.assertEqual(err.exception.code, "E_ARCHIVE_CONFIRMATION_INVALID")

    def test_node_archive_does_not_touch_edges_superseded_or_anchor_binding(self):
        scene = self.engine.scenes.bind_workspace(
            "/work/archive", context(self.engine, "op:scene", self.alice)
        )
        old = make_node(self.engine, title="旧节点", body="旧正文", scene_id=scene.scene_id)
        new = make_node(self.engine, title="新节点", body="新正文", scene_id=scene.scene_id)
        evidence = observation_evidence("supersede")
        supersede = self.engine.edges.create_supersede(
            old.id, new.id, evidence, self.alice, context(self.engine, "op:sup", self.alice)
        )
        structural = self.engine.edges.create_structural(
            old.id, new.id, evidence, self.alice, context(self.engine, "op:struct", self.alice)
        )
        self.assertEqual(self.engine.nodes.effective_status(old.id), "superseded")
        edges_before = self.engine.edges.list()
        archived = self._archive_user("node", [old.id], operation_id="op:arch-old", batch_id="b-old")
        self.assertEqual(archived.status, "archived")
        self.assertEqual(self.engine.nodes.get(old.id).status, "archived")
        # v5.1 priority: explicit archived > derived superseded.
        self.assertEqual(self.engine.nodes.effective_status(old.id), "archived")
        self.assertEqual(self.engine.nodes.get(new.id).status, "active")
        self.assertEqual(self.engine.edges.list(), edges_before)
        self.assertEqual(self.engine.edges.get(supersede.id).status, "active")
        self.assertEqual(self.engine.edges.get(structural.id).status, "active")
        scene_before = self.engine.scenes.get(scene.scene_id)
        anchor_receipt = self._archive_user(
            "anchor", [scene.scene_anchor_id], operation_id="op:arch-anchor", batch_id="b-anchor"
        )
        self.assertEqual(anchor_receipt.status, "archived")
        self.assertEqual(self.engine.nodes.get(scene.scene_anchor_id).status, "archived")
        self.assertEqual(self.engine.scenes.get(scene.scene_id), scene_before)
        self.assertEqual(len(self.engine.scenes.list()), 1)
        self.assertEqual(self.engine.edges.list(), edges_before)
        restored = self.service.restore(
            "anchor", [scene.scene_anchor_id], "op:restore-anchor", "b-anchor-r",
            context(self.engine, "op:restore-anchor", Actor("agent", "agent:demo")),
        )
        self.assertEqual(restored.status, "active")
        self.assertEqual(self.engine.nodes.get(scene.scene_anchor_id).id, scene.scene_anchor_id)
        self.assertEqual(self.engine.scenes.get(scene.scene_id), scene_before)

    def test_edge_and_segment_rollback_batch(self):
        a = make_node(self.engine, title="边回滚甲", body="正文")
        b = make_node(self.engine, title="边回滚乙", body="正文")
        c = make_node(self.engine, title="边回滚丙", body="正文")
        edge = self.engine.edges.get_or_create_related(
            a.id, b.id, self.alice, context(self.engine, "op:e", self.alice)
        )
        for channel, magnitude in (("U", 0.5), ("A", 0.2), ("P", 0.1)):
            self.engine.edges.append_related_delta(
                edge.id, channel, "+", magnitude, [], self.alice, self.engine.edge_params,
                context(self.engine, f"op:d-{channel}", self.alice),
            )
        evidence = observation_evidence("edge archive")
        self.engine.edges.archive_edge(
            edge.id, evidence, context(self.engine, "op:edge-arch", program_actor(), "b-edge")
        )
        self.assertEqual(self.engine.edges.get(edge.id).status, "archived")
        rollback = self.service.rollback_batch(
            "b-edge", "rb-edge", context(self.engine, "op:rb-edge", program_actor(), "rb-edge")
        )
        self.assertEqual(rollback.counts["restored"], 1)
        self.assertEqual(rollback.items[0].object_kind, "edge")
        self.assertEqual(rollback.items[0].result, "restored")
        self.assertEqual(self.engine.edges.get(edge.id).status, "active")
        snapshot = self.engine.edges.get_snapshot(edge.id)
        self.assertAlmostEqual(snapshot.u, 0.5, places=9)
        self.assertAlmostEqual(snapshot.weight, 0.576, places=9)
        event_count = len(self.engine.ledger.read_events(edge.id))
        repeated = self.service.rollback_batch(
            "b-edge", "rb-edge", context(self.engine, "op:rb-edge-2", program_actor(), "rb-edge")
        )
        self.assertEqual(repeated.counts["skipped"], 1)
        self.assertEqual(repeated.items[0].result, "skipped")
        self.assertEqual(len(self.engine.ledger.read_events(edge.id)), event_count)
        self.assertTrue(list((self.engine.reports_dir).glob("archive-rollback-*.json")))
        # Conflict is reported and skipped when another batch changed the object afterwards.
        edge2 = self.engine.edges.get_or_create_related(
            a.id, c.id, self.alice, context(self.engine, "op:e2", self.alice)
        )
        edge3 = self.engine.edges.get_or_create_related(
            b.id, c.id, self.alice, context(self.engine, "op:e3", self.alice)
        )
        for edge_id, op_id in ((edge2.id, "op:c2a"), (edge3.id, "op:c3a")):
            self.engine.edges.archive_edge(
                edge_id, evidence, context(self.engine, op_id, program_actor(), "b-conf")
            )
        self.engine.edges.restore_edge(
            edge2.id, evidence, context(self.engine, "op:other-restore", self.alice, "b-other")
        )
        conflict = self.service.rollback_batch(
            "b-conf", "rb-conf", context(self.engine, "op:rb-conf", program_actor(), "rb-conf")
        )
        self.assertEqual(conflict.counts["restored"], 1)
        self.assertEqual(conflict.counts["conflict"], 1)
        self.assertEqual({item.object_id: item.result for item in conflict.items}[edge2.id], "conflict")
        self.assertEqual({item.object_id: item.result for item in conflict.items}[edge3.id], "restored")
        with self.assertRaises(StorageError) as err:
            self.service.rollback_batch(
                "b-missing", "rb-missing", context(self.engine, "op:rb-missing", program_actor())
            )
        self.assertEqual(err.exception.code, "E_ARCHIVE_BATCH_NOT_FOUND")
        # Segment archive + batch rollback restores main ledger visibility.
        d = make_node(self.engine, title="线段节点", body="正文")
        edge4 = self.engine.edges.get_or_create_related(
            a.id, d.id, self.alice, context(self.engine, "op:e4", self.alice)
        )
        for channel in ("U", "A"):
            self.engine.edges.append_related_delta(
                edge4.id, channel, "+", 0.1, [], self.alice, self.engine.edge_params,
                context(self.engine, f"op:e4-{channel}", self.alice),
            )
        events = self.engine.ledger.read_events(edge4.id)
        seq_from, seq_to = events[1].seq, events[2].seq
        segment = self.engine.ledger.archive_event_segment(
            seq_from, seq_to, "b-seg", "op:seg", program_actor(),
            context(self.engine, "op:seg", program_actor(), "b-seg"),
        )
        self.assertEqual(
            [event.seq for event in self.engine.ledger.read_events(edge4.id, view="main")],
            [events[0].seq],
        )
        seg_rollback = self.service.rollback_batch(
            "b-seg", "rb-seg", context(self.engine, "op:rb-seg", program_actor(), "rb-seg")
        )
        self.assertEqual(seg_rollback.counts["restored"], 1)
        self.assertEqual(seg_rollback.items[0].object_kind, "edge_event_segment")
        restored_records = [
            record
            for record in self.engine.ledger.event_segments()
            if record.segment_id == segment.segment_id and record.record_kind == "restore"
        ]
        self.assertEqual(len(restored_records), 1)
        self.assertEqual(restored_records[0].rollback_of_batch_id, "b-seg")
        self.assertEqual(
            [event.seq for event in self.engine.ledger.read_events(edge4.id, view="main")],
            [event.seq for event in events],
        )
        seg_repeat = self.service.rollback_batch(
            "b-seg", "rb-seg", context(self.engine, "op:rb-seg-2", program_actor(), "rb-seg")
        )
        self.assertEqual(seg_repeat.counts["skipped"], 1)

    def test_restore_batch_rollback_requires_confirmation_for_nodes(self):
        node = make_node(self.engine, title="恢复批节点", body="正文")
        archived = self._archive_user(
            "node", [node.id], operation_id="op:na", batch_id="b-node"
        )
        self.assertEqual(archived.status, "archived")
        restored = self.service.restore(
            "node", [node.id], "op:nr", "b-restore",
            context(self.engine, "op:nr", self.alice, "b-restore"),
        )
        self.assertEqual(restored.status, "active")
        with self.assertRaises(StorageError) as err:
            self.service.rollback_batch(
                "b-restore", "rb-node", context(self.engine, "op:rb-node", self.alice, "rb-node")
            )
        self.assertEqual(err.exception.code, "E_ARCHIVE_CONFIRMATION_REQUIRED")
        self.assertEqual(self.engine.nodes.get(node.id).status, "active")
        _, ref = self._preview_and_confirm("node", [node.id])
        result = self.service.rollback_batch(
            "b-restore", "rb-node",
            context(self.engine, "op:rb-node", self.alice, "rb-node"),
            confirmation=ref,
        )
        self.assertEqual(result.counts["rearchived"], 1)
        self.assertEqual(result.items[0].result, "rearchived")
        self.assertEqual(self.engine.nodes.get(node.id).status, "archived")
        entries = [
            entry
            for entry in self.engine.store_log.read_all()
            if entry.event_type == "node_archive" and entry.object_id == node.id
        ]
        self.assertEqual(entries[-1].extra["archive"]["rollback_of_batch_id"], "b-restore")
        repeated = self.service.rollback_batch(
            "b-restore", "rb-node", context(self.engine, "op:rb-node-2", self.alice, "rb-node")
        )
        self.assertEqual(repeated.counts["skipped"], 1)
        self.assertEqual(self.engine.nodes.get(node.id).status, "archived")


class ConfirmationRegressionTests(unittest.TestCase):
    """Duplicate confirm must be idempotent/rejected without AttributeError or side effects."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="knowu-confirm-")
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.clock = MutableClock()
        self.authority = ConfirmationAuthority(self.root, ttl_seconds=60.0, clock=self.clock)

    def _preview(self, authority=None, target_ids=("node:1",)):
        chosen = authority or self.authority
        preview_id, raw_token, _ = chosen.create_preview(
            action="archive", target_kind="node", target_ids=list(target_ids)
        )
        return preview_id, raw_token

    def test_same_process_duplicate_confirm_is_idempotent_and_zero_side_effect(self):
        preview_id, raw_token = self._preview()
        first = self.authority.confirm(preview_id, raw_token, "user:alice")
        ledger_after_first = self.authority.ledger_path.read_bytes()
        second = self.authority.confirm(preview_id, raw_token, "user:alice")
        self.assertIsInstance(second, ConfirmationRef)
        self.assertEqual(second, first)
        self.assertEqual(self.authority.ledger_path.read_bytes(), ledger_after_first)
        # A legacy/in-memory dict entry must normalize to the exact same ConfirmationRef.
        self.authority._previews[preview_id]["confirmation_ref"] = first.to_dict()
        third = self.authority.confirm(preview_id, raw_token, "user:alice")
        self.assertEqual(third, first)
        self.assertEqual(self.authority.ledger_path.read_bytes(), ledger_after_first)
        # A different user must be rejected without changing the ledger or existing confirmation.
        with self.assertRaises(StorageError) as err:
            self.authority.confirm(preview_id, raw_token, "user:bob")
        self.assertEqual(err.exception.code, "E_ARCHIVE_CONFIRMATION_INVALID")
        self.assertEqual(self.authority.ledger_path.read_bytes(), ledger_after_first)
        # A wrong token is rejected before the duplicate branch and stays side-effect free.
        with self.assertRaises(StorageError) as err:
            self.authority.confirm(preview_id, "wrong-token", "user:alice")
        self.assertEqual(err.exception.code, "E_ARCHIVE_CONFIRMATION_INVALID")
        self.assertEqual(self.authority.ledger_path.read_bytes(), ledger_after_first)
        self.assertEqual(
            self.authority.confirm(preview_id, raw_token, "user:alice"), first
        )
        self.assertNotIn(raw_token, self.authority.ledger_path.read_text(encoding="utf-8"))
        # A malformed stored reference is an explicit structured rejection, not AttributeError.
        other_preview, other_token = self._preview(target_ids=("node:2",))
        ledger_with_other_preview = self.authority.ledger_path.read_bytes()
        self.authority._previews[other_preview]["confirmation_ref"] = {"preview_id": other_preview}
        with self.assertRaises(StorageError) as err:
            self.authority.confirm(other_preview, other_token, "user:alice")
        self.assertEqual(err.exception.code, "E_ARCHIVE_CONFIRMATION_INVALID")
        self.assertEqual(self.authority.ledger_path.read_bytes(), ledger_with_other_preview)

    def test_reloaded_authority_duplicate_confirm_matches_in_process_path(self):
        preview_id, raw_token = self._preview(target_ids=("node:1", "node:2"))
        first = self.authority.confirm(preview_id, raw_token, "user:alice")
        ledger_after_first = self.authority.ledger_path.read_bytes()
        reloaded = ConfirmationAuthority(self.root, ttl_seconds=60.0, clock=self.clock)
        self.assertEqual(
            reloaded._previews[preview_id]["confirmation_ref"],
            first,
        )
        repeated = reloaded.confirm(preview_id, raw_token, "user:alice")
        self.assertIsInstance(repeated, ConfirmationRef)
        self.assertEqual(repeated, first)
        self.assertEqual(reloaded.ledger_path.read_bytes(), ledger_after_first)
        with self.assertRaises(StorageError) as err:
            reloaded.confirm(preview_id, raw_token, "user:bob")
        self.assertEqual(err.exception.code, "E_ARCHIVE_CONFIRMATION_INVALID")
        with self.assertRaises(StorageError) as err:
            reloaded.confirm(preview_id, "wrong-token", "user:alice")
        self.assertEqual(err.exception.code, "E_ARCHIVE_CONFIRMATION_INVALID")
        self.assertEqual(reloaded.ledger_path.read_bytes(), ledger_after_first)

    def test_token_replay_and_mismatches_leave_state_unchanged(self):
        preview_id, raw_token = self._preview(target_ids=("node:1", "node:2"))
        ref = self.authority.confirm(preview_id, raw_token, "user:alice")
        ledger_before = self.authority.ledger_path.read_bytes()
        alice = Actor("user", "user:alice")
        mismatches = [
            (
                ConfirmationRef("preview:wrong", ref.confirmed_by, ref.confirmed_at, ref.token_ref),
                dict(action="archive", target_kind="node", target_ids=["node:1", "node:2"], actor=alice),
                "E_ARCHIVE_CONFIRMATION_INVALID",
            ),
            (
                ConfirmationRef(ref.preview_id, "user:bob", ref.confirmed_at, ref.token_ref),
                dict(action="archive", target_kind="node", target_ids=["node:1", "node:2"], actor=alice),
                "E_ARCHIVE_CONFIRMATION_INVALID",
            ),
            (
                ConfirmationRef(ref.preview_id, ref.confirmed_by, "2026-12-30T00:00:01.000Z", ref.token_ref),
                dict(action="archive", target_kind="node", target_ids=["node:1", "node:2"], actor=alice),
                "E_ARCHIVE_CONFIRMATION_INVALID",
            ),
            (
                ref,
                dict(action="restore", target_kind="node", target_ids=["node:1", "node:2"], actor=alice),
                "E_ARCHIVE_CONFIRMATION_INVALID",
            ),
            (
                ref,
                dict(action="archive", target_kind="anchor", target_ids=["node:1", "node:2"], actor=alice),
                "E_ARCHIVE_CONFIRMATION_INVALID",
            ),
            (
                ref,
                dict(action="archive", target_kind="node", target_ids=["node:1"], actor=alice),
                "E_ARCHIVE_CONFIRMATION_INVALID",
            ),
            (
                ref,
                dict(
                    action="archive",
                    target_kind="node",
                    target_ids=["node:1", "node:2"],
                    actor=Actor("agent", "agent:demo"),
                ),
                "E_ARCHIVE_FORBIDDEN",
            ),
            (
                ref,
                dict(
                    action="archive",
                    target_kind="node",
                    target_ids=["node:1", "node:2"],
                    actor=Actor("user", "user:bob"),
                ),
                "E_ARCHIVE_CONFIRMATION_INVALID",
            ),
        ]
        for candidate_ref, kwargs, code in mismatches:
            with self.subTest(code=code, ref=candidate_ref, kwargs=kwargs):
                with self.assertRaises(StorageError) as err:
                    self.authority.verify_and_consume(candidate_ref, **kwargs)
                self.assertEqual(err.exception.code, code)
                self.assertEqual(self.authority.ledger_path.read_bytes(), ledger_before)
        consumed = self.authority.verify_and_consume(
            ref,
            action="archive",
            target_kind="node",
            target_ids=["node:2", "node:1"],
            actor=alice,
        )
        self.assertEqual(consumed["token_ref"], ref.token_ref)
        ledger_after_consume = self.authority.ledger_path.read_bytes()
        # Replaying the consumed token and re-confirming the already consumed preview are
        # deterministic no-side-effect results; the token still cannot be consumed twice.
        with self.assertRaises(StorageError) as err:
            self.authority.verify_and_consume(
                ref,
                action="archive",
                target_kind="node",
                target_ids=["node:1", "node:2"],
                actor=alice,
            )
        self.assertEqual(err.exception.code, "E_ARCHIVE_CONFIRMATION_INVALID")
        self.assertEqual(self.authority.ledger_path.read_bytes(), ledger_after_consume)
        self.assertEqual(
            self.authority.confirm(preview_id, raw_token, "user:alice"), ref
        )
        self.assertEqual(self.authority.ledger_path.read_bytes(), ledger_after_consume)
        reloaded = ConfirmationAuthority(self.root, ttl_seconds=60.0, clock=self.clock)
        self.assertEqual(reloaded.confirm(preview_id, raw_token, "user:alice"), ref)
        with self.assertRaises(StorageError) as err:
            reloaded.verify_and_consume(
                ref,
                action="archive",
                target_kind="node",
                target_ids=["node:1", "node:2"],
                actor=alice,
            )
        self.assertEqual(err.exception.code, "E_ARCHIVE_CONFIRMATION_INVALID")
        self.assertEqual(self.authority.ledger_path.read_bytes(), ledger_after_consume)

    def test_user_only_and_ttl_semantics_are_preserved(self):
        preview_id, raw_token = self._preview()
        ledger_before = self.authority.ledger_path.read_bytes()
        for bad_user in ("agent:bot", "user:", "alice", "program:x"):
            with self.subTest(bad_user=bad_user):
                with self.assertRaises(StorageError) as err:
                    self.authority.confirm(preview_id, raw_token, bad_user)
                self.assertEqual(err.exception.code, "E_ARCHIVE_FORBIDDEN")
                self.assertEqual(self.authority.ledger_path.read_bytes(), ledger_before)
        ref = self.authority.confirm(preview_id, raw_token, "user:alice")
        ledger_after = self.authority.ledger_path.read_bytes()
        self.clock.advance(seconds=61)
        with self.assertRaises(StorageError) as err:
            self.authority.confirm(preview_id, raw_token, "user:alice")
        self.assertEqual(err.exception.code, "E_ARCHIVE_CONFIRMATION_INVALID")
        self.assertEqual(self.authority.ledger_path.read_bytes(), ledger_after)
        with self.assertRaises(StorageError) as err:
            self.authority.verify_and_consume(
                ref,
                action="archive",
                target_kind="node",
                target_ids=["node:1"],
                actor=Actor("user", "user:alice"),
            )
        self.assertEqual(err.exception.code, "E_ARCHIVE_CONFIRMATION_INVALID")
        self.assertEqual(self.authority.ledger_path.read_bytes(), ledger_after)


if __name__ == "__main__":
    unittest.main()
