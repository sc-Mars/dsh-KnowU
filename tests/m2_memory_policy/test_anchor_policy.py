"""Tests for anchor governance and explicit/automatic structural edge maintenance (5715/5737/5738)."""

from __future__ import annotations

import json
import os
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

from m1_memory_core.storage import (
    Actor,
    StorageError,
    anchor_id,
    normalize_workspace_path,
)
from m2_memory_policy.anchor_policy import (
    AnchorAuditLog,
    AnchorBindingStore,
    AnchorPolicyError,
    AnchorPolicyService,
    StructuralEdgeError,
    StructuralEdgeService,
    anchor_id_for,
    is_temporary_or_test_workspace,
)
from m2_memory_policy.parameters import ParameterStore
from tests.m1_memory_core.storage_test_support import (
    MutableClock,
    SeqIdFactory,
    context,
    make_engine,
    make_node,
    user_actor,
)

WORKSPACE_A = "D:/KnowU-Fixtures/WS-Alpha"
WORKSPACE_B = "D:/KnowU-Fixtures/WS-Beta"


class AnchorPolicyTestBase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="knowu-anchor-")
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.clock = MutableClock()
        self.engine = make_engine(self.root / "bank", clock=self.clock, id_factory=SeqIdFactory())
        self.addCleanup(self.engine.close)
        self.overrides = self.root / "parameters.json"
        self.overrides.write_text(
            json.dumps({"schema_version": 1, "overrides": {}}), encoding="utf-8"
        )
        self.store = ParameterStore(self.overrides)

    def set_params(self, **values):
        self.overrides.write_text(
            json.dumps({"schema_version": 1, "overrides": values}), encoding="utf-8"
        )
        diagnostics = self.store.reload()
        self.assertEqual(
            [item for item in diagnostics if item.severity == "error"], []
        )

    def policy(self, **kwargs):
        return AnchorPolicyService(self.engine, parameters=self.store, **kwargs)


class SceneAnchorTests(AnchorPolicyTestBase):
    def test_scene_anchor_canonical_workspace_is_idempotent_and_deterministic(self):
        policy = self.policy()
        first = policy.ensure_scene_anchor("D:\\KnowU-Fixtures\\WS-Alpha\\")
        second = policy.ensure_scene_anchor("d:/knowu-fixtures/ws-alpha")
        normalized = normalize_workspace_path("D:/KnowU-Fixtures/WS-Alpha")
        self.assertEqual(normalized, "D:/knowu-fixtures/ws-alpha")
        self.assertEqual(first["anchor_id"], anchor_id("scene", normalized))
        self.assertEqual(first["anchor_id"], second["anchor_id"])
        self.assertTrue(first["created"])
        self.assertFalse(second["created"])
        self.assertTrue(second["reused"])
        self.assertTrue(first["binding_written"])
        self.assertFalse(first["degraded"])
        self.assertEqual(len(self.engine.scenes.list()), 1)
        nodes = self.engine.nodes.list()
        self.assertEqual(len(nodes), 1)
        self.assertEqual(nodes[0].id, first["anchor_id"])
        self.assertEqual(nodes[0].title, "场景锚点")
        bindings = policy.list_bindings(kind="scene")
        self.assertEqual(len(bindings), 1)
        binding = bindings[0]
        self.assertEqual(binding["scope_key"], normalized)
        self.assertEqual(binding["created_at"], nodes[0].created_at)
        self.assertEqual(binding["last_activated_at"], "2026-12-30T00:00:00.000Z")
        self.assertIsNone(binding["parent_anchor_id"])
        self.assertEqual(binding["node_status"], "active")
        self.assertEqual(policy.count_anchors("scene"), 1)
        self.assertEqual(policy.scene_anchor_for("d:/knowu-fixtures/ws-alpha"), first["anchor_id"])

    def test_temp_and_test_paths_never_create_anchors(self):
        policy = self.policy()
        temp_path = os.path.join(tempfile.gettempdir(), "knowu-anchor-should-skip")
        results = [policy.ensure_scene_anchor(temp_path) for _ in range(10)]
        for result in results:
            self.assertTrue(result["skipped"])
            self.assertEqual(result["skip_reason"], "temp_test_path")
            self.assertIsNone(result["anchor_id"])
        other_paths = [
            "C:/Users/someone/pytest-of-abc/ws",
            "C:/work/repo/.pytest_cache/ws",
            "D:/work/repo/tmp/ws",
            "D:/work/repo/Temp/ws",
            "/tmp/some-workspace",
            "/var/tmp/another",
        ]
        for path in other_paths:
            result = policy.ensure_scene_anchor(path)
            self.assertTrue(result["skipped"], path)
            self.assertEqual(result["skip_reason"], "temp_test_path", path)
        self.assertTrue(is_temporary_or_test_workspace(normalize_workspace_path(temp_path)))
        self.assertEqual(self.engine.nodes.count(), 0)
        self.assertEqual(self.engine.scenes.list(), ())
        self.assertEqual(policy.list_bindings(), [])
        self.assertFalse(self.engine.nodes.exists(anchor_id_for("scene", temp_path)))

    def test_existing_scene_anchor_is_reused_and_binding_repaired(self):
        actor = user_actor()
        scene = self.engine.scenes.bind_workspace(
            "D:/KnowU-Fixtures/existing", context(self.engine, "op:existing-bind", actor)
        )
        self.assertEqual(AnchorBindingStore(self.engine).list(), [])
        policy = self.policy()
        result = policy.ensure_scene_anchor("d:/knowu-fixtures/existing")
        self.assertFalse(result["created"])
        self.assertTrue(result["reused"])
        self.assertFalse(result["restored"])
        self.assertEqual(result["anchor_id"], scene.scene_anchor_id)
        self.assertEqual(result["scene_id"], scene.scene_id)
        self.assertEqual(len(self.engine.scenes.list()), 1)
        self.assertEqual(self.engine.nodes.count(), 1)
        bindings = policy.list_bindings(kind="scene")
        self.assertEqual(len(bindings), 1)
        node = self.engine.nodes.get(scene.scene_anchor_id)
        self.assertEqual(bindings[0]["created_at"], node.created_at)

    def test_scene_bind_hook_records_binding_and_store_log(self):
        policy = self.policy()
        self.engine.register_scene_bind_hook(policy.scene_bind_hook)
        scene = self.engine.scenes.bind_workspace(
            WORKSPACE_A, context(self.engine, "op:hook-bind", user_actor())
        )
        bindings = policy.list_bindings(kind="scene")
        self.assertEqual(len(bindings), 1)
        self.assertEqual(bindings[0]["anchor_id"], scene.scene_anchor_id)
        self.assertEqual(bindings[0]["scope_key"], normalize_workspace_path(WORKSPACE_A))
        entries, issues = self.engine.store_log.scan()
        self.assertEqual(issues, [])
        anchor_logs = [item for item in entries if item.event_type == "anchor_bind"]
        self.assertEqual(len(anchor_logs), 1)
        self.assertEqual(anchor_logs[0].object_id, scene.scene_anchor_id)
        self.assertTrue(anchor_logs[0].extra["binding_created"])
        self.assertEqual(anchor_logs[0].extra["scene_id"], scene.scene_id)
        # A later policy ensure reuses the same binding row (no duplicate anchors).
        again = policy.ensure_scene_anchor(WORKSPACE_A)
        self.assertEqual(again["anchor_id"], scene.scene_anchor_id)
        self.assertEqual(len(policy.list_bindings(kind="scene")), 1)
        self.assertEqual(self.engine.nodes.count(), 1)

    def test_scene_bind_hook_failure_degrades_then_policy_repairs_binding(self):
        policy = self.policy()
        self.engine.register_scene_bind_hook(policy.scene_bind_hook)
        with mock.patch(
            "m2_memory_policy.anchor_policy._upsert_binding_row",
            side_effect=RuntimeError("injected binding failure"),
        ):
            scene = self.engine.scenes.bind_workspace(
                "D:/KnowU-Fixtures/hook-fault", context(self.engine, "op:hook-fault", user_actor())
            )
        # Binding still succeeded; the hook degraded silently with a store-log draft.
        self.assertEqual(len(self.engine.scenes.list()), 1)
        self.assertTrue(self.engine.nodes.exists(scene.scene_anchor_id))
        self.assertEqual(policy.list_bindings(), [])
        entries, _ = self.engine.store_log.scan()
        degraded = [item for item in entries if item.event_type == "anchor_bind_degraded"]
        self.assertEqual(len(degraded), 1)
        self.assertEqual(degraded[0].extra["reason"], "RuntimeError")
        repaired = policy.ensure_scene_anchor("d:/knowu-fixtures/hook-fault")
        self.assertTrue(repaired["reused"])
        self.assertTrue(repaired["binding_written"])
        self.assertEqual(len(policy.list_bindings(kind="scene")), 1)

    def test_scene_bind_hook_helper_reuses_in_tx_structural_ensure(self):
        policy = self.policy()
        child = make_node(self.engine, title="下位", body="下位正文", node_id="node:tx-child")
        parent = make_node(self.engine, title="上位", body="上位正文", node_id="node:tx-parent")
        calls = []

        def hook(env, scene, anchor):
            edge, drafts = policy.ensure_parent_edge_in_tx(
                env, child_anchor_id=child.id, parent_anchor_id=parent.id
            )
            calls.append(edge.id)
            return drafts

        self.engine.register_scene_bind_hook(hook)
        self.engine.scenes.bind_workspace(
            "D:/KnowU-Fixtures/in-tx-1", context(self.engine, "op:in-tx-1", user_actor())
        )
        edges = self.engine.edges.list(edge_type="structural")
        self.assertEqual(len(edges), 1)
        edge = edges[0]
        self.assertEqual(edge.src_id, child.id)
        self.assertEqual(edge.dst_id, parent.id)
        self.assertEqual(edge.created_by, "program:anchor-policy")
        self.assertEqual(
            [dict(item) for item in edge.evidence],
            [
                {
                    "kind": "event",
                    "event_id": f"program:anchor_bind:{child.id}->{parent.id}",
                }
            ],
        )
        entries, _ = self.engine.store_log.scan()
        self.assertTrue(
            any(
                item.event_type == "edge_create" and item.object_id == edge.id
                for item in entries
            )
        )
        # A second in-transaction ensure returns the same row (idempotent, no new event).
        self.engine.scenes.bind_workspace(
            "D:/KnowU-Fixtures/in-tx-2", context(self.engine, "op:in-tx-2", user_actor())
        )
        self.assertEqual(calls, [edge.id, edge.id])
        self.assertEqual(len(self.engine.edges.list(edge_type="structural")), 1)
        self.assertEqual(len(self.engine.ledger.read_events(edge.id)), 1)

    def test_binding_write_failure_degrades_anchor_creation_then_repairs(self):
        policy = self.policy()
        with mock.patch.object(policy, "_write_binding", side_effect=OSError("injected")):
            result = policy.ensure_scene_anchor(WORKSPACE_B)
        self.assertTrue(result["created"])
        self.assertFalse(result["binding_written"])
        self.assertTrue(result["degraded"])
        self.assertEqual(result["warnings"][0]["code"], "anchor_binding_degraded")
        self.assertEqual(policy.list_bindings(), [])
        self.assertTrue(self.engine.nodes.exists(result["anchor_id"]))
        audit = policy.audit_records()
        self.assertTrue(any(item["kind"] == "anchor_binding_degraded" for item in audit))
        repaired = policy.ensure_scene_anchor(WORKSPACE_B)
        self.assertFalse(repaired["created"])
        self.assertTrue(repaired["binding_written"])
        self.assertFalse(repaired["degraded"])
        self.assertEqual(len(policy.list_bindings(kind="scene")), 1)


class LayeredAnchorTests(AnchorPolicyTestBase):
    def _session(self, policy, key, workspace=WORKSPACE_A):
        return policy.ensure_session_anchor(key, workspace_path=workspace)

    def test_session_anchor_auto_structural_edge_idempotent_and_traceable(self):
        policy = self.policy()
        first = self._session(policy, "session-abc")
        self.assertTrue(first["created"])
        self.assertTrue(first["edge_created"])
        self.assertIsNotNone(first["edge_id"])
        session_node = self.engine.nodes.get(first["anchor_id"])
        scene_node = self.engine.nodes.get(first["parent_anchor_id"])
        self.assertEqual(session_node.title, "会话锚点")
        self.assertEqual(scene_node.title, "场景锚点")
        self.assertEqual(first["anchor_id"], anchor_id("session", "session-abc"))
        self.assertEqual(first["parent_anchor_id"], scene_node.id)
        edges = self.engine.edges.list(edge_type="structural")
        self.assertEqual(len(edges), 1)
        edge = edges[0]
        self.assertEqual(edge.src_id, session_node.id)
        self.assertEqual(edge.dst_id, scene_node.id)
        self.assertEqual(edge.created_by, "program:anchor-policy")
        expected_evidence = [
            {
                "kind": "event",
                "event_id": f"program:anchor_bind:{session_node.id}->{scene_node.id}",
            }
        ]
        self.assertEqual([dict(item) for item in edge.evidence], expected_evidence)
        events = self.engine.ledger.read_events(edge.id)
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0].kind, "edge_created")
        self.assertEqual([dict(item) for item in events[0].evidence], expected_evidence)
        self.assertEqual(events[0].direction, "none")
        self.assertEqual(events[0].magnitude, 0.0)
        self.assertIsNone(self.engine.edges.get_snapshot(edge.id))
        import sqlite3

        conn = sqlite3.connect(str(self.engine.db_path))
        try:
            snapshot_count = conn.execute(
                "SELECT COUNT(*) FROM edge_snapshot WHERE edge_id = ?", (edge.id,)
            ).fetchone()[0]
            structural_count = conn.execute(
                "SELECT COUNT(*) FROM edges WHERE type = 'structural'"
            ).fetchone()[0]
            related_count = conn.execute(
                "SELECT COUNT(*) FROM edges WHERE type IN ('related','supersede')"
            ).fetchone()[0]
        finally:
            conn.close()
        self.assertEqual(snapshot_count, 0)
        self.assertEqual(structural_count, 1)
        self.assertEqual(related_count, 0)

        binding = policy.get_binding(first["anchor_id"])
        self.assertEqual(binding["anchor_kind"], "session")
        self.assertEqual(binding["scope_key"], "session-abc")
        self.assertEqual(binding["parent_anchor_id"], scene_node.id)
        self.assertEqual(binding["created_at"], "2026-12-30T00:00:00.000Z")
        created_at = binding["created_at"]

        # Three ensures (clock advances) still yield exactly one anchor, one edge, one event.
        self.clock.advance(seconds=5)
        second = self._session(policy, "session-abc")
        self.assertFalse(second["created"])
        self.assertTrue(second["reused"])
        self.assertEqual(second["edge_id"], edge.id)
        self.assertFalse(second["edge_created"])
        self.assertFalse(second["edge_restored"])
        self.clock.advance(seconds=5)
        third = self._session(policy, "session-abc")
        self.assertEqual(third["edge_id"], edge.id)
        self.assertEqual(len(self.engine.edges.list(edge_type="structural")), 1)
        self.assertEqual(len(self.engine.ledger.read_events(edge.id)), 1)
        self.assertEqual(self.engine.scenes.list().__len__(), 1)
        self.assertEqual(
            len([n for n in self.engine.nodes.list() if n.id.startswith("anchor:v1:session:")]),
            1,
        )
        self.assertEqual(len(policy.list_bindings()), 2)
        updated = policy.get_binding(first["anchor_id"])
        self.assertEqual(updated["created_at"], created_at)
        self.assertEqual(updated["last_activated_at"], "2026-12-30T00:00:10.000Z")

    def test_edge_write_failure_degrades_and_later_ensure_repairs(self):
        def failing_writer(**kwargs):
            raise StorageError("E_STORAGE_CONSTRAINT", "injected structural failure")

        policy = self.policy(edge_writer=failing_writer)
        result = self._session(policy, "session-fault")
        self.assertTrue(result["created"])
        self.assertTrue(result["edge_degraded"])
        self.assertIsNone(result["edge_id"])
        self.assertEqual(result["edge_skipped"], None)
        self.assertEqual(self.engine.edges.list(edge_type="structural"), ())
        self.assertTrue(self.engine.nodes.exists(result["anchor_id"]))
        self.assertEqual(policy.get_binding(result["anchor_id"])["anchor_kind"], "session")
        audit = policy.audit_records()
        self.assertTrue(any(item["kind"] == "anchor_edge_degraded" for item in audit))
        self.assertTrue(any(item["kind"] == "anchor_created" for item in audit))

        policy._edge_writer = None
        repaired = self._session(policy, "session-fault")
        self.assertFalse(repaired["created"])
        self.assertTrue(repaired["reused"])
        self.assertTrue(repaired["edge_created"])
        self.assertFalse(repaired["edge_degraded"])
        self.assertIsNotNone(repaired["edge_id"])
        self.assertEqual(len(self.engine.edges.list(edge_type="structural")), 1)
        events = self.engine.ledger.read_events(repaired["edge_id"])
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0].kind, "edge_created")

    def test_restore_after_archived_edge_repairs_structural_edge(self):
        policy = self.policy()
        first = self._session(policy, "session-restore-edge")
        edge = self.engine.edges.get(first["edge_id"])
        ctx = self.engine.issue_context(
            operation_id="op:archive-auto-edge", actor=Actor("program", "program:maintenance")
        )
        archived = self.engine.edges.archive_edge(
            edge.id, [{"kind": "observation", "note": "test archive"}], ctx
        )
        self.assertEqual(archived.status, "archived")
        again = self._session(policy, "session-restore-edge")
        self.assertTrue(again["edge_restored"])
        self.assertFalse(again["edge_created"])
        active_edges = self.engine.edges.list(edge_type="structural", status="active")
        self.assertEqual([e.id for e in active_edges], [edge.id])
        kinds = [ev.kind for ev in self.engine.ledger.read_events(edge.id)]
        self.assertEqual(kinds, ["edge_created", "edge_archive", "edge_restore"])

    def test_auto_maintain_disabled_skips_edge_but_allows_anchor(self):
        self.set_params(**{"edge.structural.auto_maintain_enabled": False})
        policy = self.policy()
        result = self._session(policy, "session-disabled")
        self.assertTrue(result["created"])
        self.assertEqual(result["edge_skipped"], "auto_maintain_disabled")
        self.assertIsNone(result["edge_id"])
        self.assertEqual(self.engine.edges.list(edge_type="structural"), ())
        self.assertTrue(self.engine.nodes.exists(result["anchor_id"]))
        self.assertIsNotNone(policy.get_binding(result["anchor_id"]))
        self.set_params(**{"edge.structural.auto_maintain_enabled": True})
        enabled = self._session(policy, "session-disabled")
        self.assertTrue(enabled["edge_created"])
        self.assertEqual(len(self.engine.edges.list(edge_type="structural")), 1)

    def test_layer_limits_archive_lru_is_recoverable_and_zero_delete(self):
        self.set_params(
            **{"anchor.max_per_session": 2, "anchor.create_rate_per_day": 1000}
        )
        policy = self.policy()
        regular = make_node(self.engine, title="普通知识", body="普通正文")
        self.clock.advance(seconds=1)
        s1 = self._session(policy, "s1")
        self.clock.advance(seconds=1)
        s2 = self._session(policy, "s2")
        self.clock.advance(seconds=1)
        s3 = self._session(policy, "s3")
        self.assertEqual(s3["evicted_anchor_id"], s1["anchor_id"])
        session_bindings = policy.list_bindings(kind="session")
        self.assertEqual(len(session_bindings), 3)  # rows are never deleted
        session_nodes = [n for n in self.engine.nodes.list() if n.id.startswith("anchor:v1:session:")]
        self.assertEqual(len(session_nodes), 3)
        statuses = {n.id: n.status for n in session_nodes}
        self.assertEqual(statuses[s1["anchor_id"]], "archived")
        self.assertEqual(statuses[s2["anchor_id"]], "active")
        self.assertEqual(statuses[s3["anchor_id"]], "active")
        self.assertEqual(policy.count_anchors("session", active_only=True), 2)
        self.assertEqual(self.engine.nodes.get(regular.id).status, "active")
        audit = policy.audit_records()
        evictions = [item for item in audit if item["kind"] == "anchor_archived_lru"]
        self.assertEqual(len(evictions), 1)
        self.assertEqual(evictions[0]["details"]["archived_anchor_id"], s1["anchor_id"])
        self.assertEqual(evictions[0]["details"]["rows_deleted"], 0)
        self.assertTrue(evictions[0]["details"]["recoverable"])
        self.assertEqual(evictions[0]["details"]["limit"], 2)
        # Touch s2 so s3 becomes the least-recently-activated active anchor.
        self.clock.advance(seconds=1)
        self._session(policy, "s2")
        self.clock.advance(seconds=1)
        s4 = self._session(policy, "s4")
        self.assertEqual(s4["evicted_anchor_id"], s3["anchor_id"])
        self.assertEqual(self.engine.nodes.get(s3["anchor_id"]).status, "archived")
        # Restore is zero-delete and returns to active.
        restored = policy.restore_anchor(s1["anchor_id"])
        self.assertTrue(restored["restored"])
        self.assertEqual(restored["anchor_status"], "active")
        self.assertEqual(self.engine.nodes.get(s1["anchor_id"]).status, "active")
        self.assertEqual(len(policy.list_bindings(kind="session")), 4)
        self.assertTrue(any(item["kind"] == "anchor_restored" for item in policy.audit_records()))
        self.assertEqual(self.engine.nodes.get(regular.id).status, "active")

    def test_legacy_reject_new_maps_to_archive_lru_without_raising(self):
        class LegacyOverflowParams:
            """Simulates a runtime object still handing out the retired policy value."""

            def __init__(self, inner):
                self._inner = inner

            def get_int(self, key):
                return self._inner.get_int(key)

            def get_bool(self, key):
                return self._inner.get_bool(key)

            def get_str(self, key):
                if key == "anchor.overflow_policy":
                    return "reject_new"
                return self._inner.get_str(key)

        self.set_params(
            **{
                "anchor.max_per_session": 1,
                "anchor.create_rate_per_day": 100,
            }
        )
        policy = AnchorPolicyService(self.engine, parameters=LegacyOverflowParams(self.store))
        first = self._session(policy, "one")
        self.assertTrue(first["created"])
        second = self._session(policy, "two")
        self.assertTrue(second["created"])
        self.assertFalse(second["degraded"])
        self.assertEqual(second["evicted_anchor_ids"], [first["anchor_id"]])
        self.assertEqual(self.engine.nodes.get(first["anchor_id"]).status, "archived")
        self.assertEqual(self.engine.nodes.get(second["anchor_id"]).status, "active")
        # zero delete: every row (node + binding) is still present and restorable
        self.assertEqual(len(policy.list_bindings(kind="session")), 2)
        self.assertEqual(policy.count_anchors("session", active_only=True), 1)
        audit = policy.audit_records()
        mapped = [item for item in audit if item["kind"] == "anchor_overflow_policy_legacy_mapped"]
        self.assertEqual(len(mapped), 1)
        self.assertEqual(mapped[0]["severity"], "warning")
        self.assertEqual(mapped[0]["details"]["effective"], "archive_lru")
        self.assertFalse(any(item["kind"] == "anchor_limit_rejected" for item in audit))
        # a third ensure does not repeat the legacy mapping warning
        third = self._session(policy, "one")
        self.assertTrue(third["restored"])
        mapped = [
            item
            for item in policy.audit_records()
            if item["kind"] == "anchor_overflow_policy_legacy_mapped"
        ]
        self.assertEqual(len(mapped), 1)

    def test_daily_threshold_warns_allows_and_resets_next_day(self):
        self.set_params(**{"anchor.create_rate_per_day": 2})
        policy = self.policy()
        scene = policy.ensure_scene_anchor(WORKSPACE_A)
        self.assertTrue(scene["created"])
        first = self._session(policy, "s1")
        self.assertTrue(first["created"])

        def warnings():
            return [
                item
                for item in policy.audit_records()
                if item["kind"] == "anchor_create_threshold_warning"
            ]

        # limit=2: the first two actual creations of the UTC day do not warn.
        self.assertEqual(warnings(), [])
        # Third creation still succeeds, with a warning audit (used_today=3).
        third = self._session(policy, "s2")
        self.assertTrue(third["created"])
        self.assertEqual(len(warnings()), 1)
        record = warnings()[0]
        self.assertEqual(record["severity"], "warning")
        self.assertEqual(record["details"]["limit_key"], "anchor.create_rate_per_day")
        self.assertEqual(record["details"]["limit"], 2)
        self.assertEqual(record["details"]["used_today"], 3)
        self.assertEqual(record["details"]["anchor_kind"], "session")
        self.assertEqual(record["details"]["anchor_id"], third["anchor_id"])
        self.assertTrue(record["details"]["created"])
        self.assertTrue(record["details"]["warned"])
        self.assertEqual(record["details"]["day_start"], "2026-12-30T00:00:00.000Z")
        self.assertEqual(record["details"]["day_end"], "2026-12-31T00:00:00.000Z")
        # Fourth creation still succeeds and warns again (no rate limiting).
        fourth = self._session(policy, "s3")
        self.assertTrue(fourth["created"])
        self.assertEqual(len(warnings()), 2)
        self.assertEqual(warnings()[1]["details"]["used_today"], 4)
        self.assertEqual(len(policy.list_bindings(kind="session")), 3)
        self.assertFalse(
            any("rate_limited" in str(item.get("kind")) for item in policy.audit_records())
        )
        # Next UTC day: the counter starts from zero, no warning for the first creation.
        self.clock.advance(seconds=24 * 3600)
        next_day = self._session(policy, "s4")
        self.assertTrue(next_day["created"])
        self.assertEqual(len(warnings()), 2)
        self.assertEqual(len(policy.list_bindings(kind="session")), 4)

    def test_ide_and_global_layers_bind_parent_edges(self):
        policy = self.policy()
        global_anchor = policy.ensure_global_anchor("global")
        self.assertTrue(global_anchor["created"])
        self.assertEqual(global_anchor["anchor_kind"], "global")
        self.assertEqual(global_anchor["anchor_id"], anchor_id("global", "global"))
        ide = policy.ensure_ide_anchor("dsh", parent_anchor_id=global_anchor["anchor_id"])
        self.assertTrue(ide["created"])
        self.assertTrue(ide["edge_created"])
        edge = self.engine.edges.get(ide["edge_id"])
        self.assertEqual(edge.src_id, ide["anchor_id"])
        self.assertEqual(edge.dst_id, global_anchor["anchor_id"])
        self.assertEqual(edge.created_by, "program:anchor-policy")
        self.assertEqual(self.engine.nodes.get(ide["anchor_id"]).title, "IDE 锚点")
        self.assertEqual(self.engine.nodes.get(global_anchor["anchor_id"]).title, "全局锚点")
        self.assertEqual(policy.count_anchors("global", active_only=True), 1)
        self.assertEqual(policy.count_anchors("ide", active_only=True), 1)
        ide_bindings = policy.list_bindings(kind="ide")
        self.assertEqual(len(ide_bindings), 1)
        self.assertEqual(ide_bindings[0]["parent_anchor_id"], global_anchor["anchor_id"])
        self.assertEqual(ide_bindings[0]["scope_key"], "dsh")
        self.assertEqual(len(policy.list_bindings()), 2)

    def test_safe_ensure_degrades_silently_on_host_failure(self):
        class BrokenParams:
            def get_int(self, key):
                raise RuntimeError("parameter backend unavailable")

            def get_bool(self, key):
                raise RuntimeError("parameter backend unavailable")

            def get_str(self, key):
                raise RuntimeError("parameter backend unavailable")

        policy = AnchorPolicyService(self.engine, parameters=BrokenParams())
        result = policy.safe_ensure_session_anchor("broken", workspace_path=WORKSPACE_A)
        self.assertFalse(result["ok"])
        self.assertTrue(result["degraded"])
        self.assertTrue(result["skipped"])
        self.assertEqual(result["skip_reason"], "degraded")
        self.assertEqual(result["error"]["code"], "E_ANCHOR_POLICY_UNAVAILABLE")
        self.assertTrue(any(item["kind"] == "anchor_ensure_degraded" for item in policy.audit_records()))
        # The explicit ensure raises a structured error instead of leaking a raw failure.
        with self.assertRaises(Exception) as caught:
            policy.ensure_session_anchor("broken", workspace_path=WORKSPACE_A)
        self.assertEqual(getattr(caught.exception, "code", None), "E_ANCHOR_POLICY_UNAVAILABLE")

    def test_parameters_are_external_and_no_cap8_product_rule(self):
        policy = self.policy()
        self.assertEqual(self.store.get_int("anchor.max_per_session"), 256)
        self.assertEqual(self.store.get_int("anchor.max_per_ide"), 16)
        self.assertEqual(self.store.get_int("anchor.max_per_global"), 8)
        self.assertEqual(self.store.get_int("anchor.create_rate_per_day"), 50)
        self.assertEqual(self.store.get_str("anchor.overflow_policy"), "archive_lru")
        self.assertTrue(self.store.get_bool("anchor.host_auto_create_enabled"))
        source = Path("m2_memory_policy/anchor_policy.py").read_text(encoding="utf-8")
        self.assertNotIn("cap=8", source)
        self.assertNotIn("cap = 8", source)
        self.assertNotIn("max_per_session = 8", source)
        self.assertNotRegex(source, r"max_per_session[^\n]*\b8\b")
        # Changing the registered limit changes behaviour (2 -> 1 evicts/rejects).
        self.set_params(**{"anchor.max_per_session": 2, "anchor.create_rate_per_day": 100})
        self._session(policy, "a")
        self._session(policy, "b")
        self.clock.advance(seconds=1)
        third = self._session(policy, "c")
        # Same activation timestamp: tie-break is ascending anchor_id
        # (sha256("b") < sha256("a")), so "b" is the LRU victim.
        self.assertEqual(third["evicted_anchor_id"], anchor_id_for("session", "b"))
        self.set_params(**{"anchor.max_per_session": 1, "anchor.create_rate_per_day": 100})
        self.clock.advance(seconds=1)
        fourth = self._session(policy, "d")
        self.assertEqual(policy.count_anchors("session", active_only=True), 1)
        # Hot-lowered cap: evictions repeat until the layer is under limit (a then c).
        self.assertEqual(
            fourth["evicted_anchor_ids"],
            [anchor_id_for("session", "a"), third["anchor_id"]],
        )


class AnchorCapacityAndThresholdTests(AnchorPolicyTestBase):
    def _session(self, policy, key, workspace=WORKSPACE_A):
        return policy.ensure_session_anchor(key, workspace_path=workspace)

    def _threshold_warnings(self, policy):
        return [
            item
            for item in policy.audit_records()
            if item["kind"] == "anchor_create_threshold_warning"
        ]

    def test_lowering_default_does_not_archive_existing_until_next_create(self):
        self.set_params(**{"anchor.max_per_session": 5, "anchor.create_rate_per_day": 1000})
        policy = self.policy()
        created = []
        for index in range(5):
            self.clock.advance(seconds=1)
            result = self._session(policy, f"old-{index}")
            self.assertTrue(result["created"])
            created.append(result["anchor_id"])
        nodes_before = self.engine.nodes.count()
        bindings_before = len(policy.list_bindings())

        # Hot reload lowers the cap (what an upgrade to the new 256/16/8 defaults does).
        self.set_params(**{"anchor.max_per_session": 2, "anchor.create_rate_per_day": 1000})
        policy2 = self.policy()  # fresh service instance simulates a restart
        reconcile = policy2.reconcile_anchor_bindings()
        self.assertEqual(reconcile["bindings_created"], 0)
        # Reusing an existing anchor must not trigger cleanup either.
        reused = self._session(policy2, "old-4")
        self.assertFalse(reused["created"])
        self.assertTrue(reused["reused"])
        audit = policy2.audit_records()
        self.assertFalse(any(item["kind"] == "anchor_archived_lru" for item in audit))
        for anchor_id_value in created:
            self.assertEqual(self.engine.nodes.get(anchor_id_value).status, "active")
        self.assertEqual(self.engine.nodes.count(), nodes_before)
        self.assertEqual(len(policy2.list_bindings()), bindings_before)
        self.assertEqual(policy2.count_anchors("session", active_only=True), 5)

        # Only the next real creation archives (LRU, possibly several at once) to the cap.
        self.clock.advance(seconds=1)
        new = self._session(policy2, "new")
        self.assertTrue(new["created"])
        self.assertEqual(new["evicted_anchor_ids"], created[:4])
        self.assertEqual(policy2.count_anchors("session", active_only=True), 2)
        self.assertEqual(len(policy2.list_bindings(kind="session")), 6)  # zero delete
        self.assertEqual(self.engine.nodes.count(), nodes_before + 1)
        evictions = [item for item in policy2.audit_records() if item["kind"] == "anchor_archived_lru"]
        self.assertEqual(len(evictions), 4)
        self.assertTrue(all(item["details"]["rows_deleted"] == 0 for item in evictions))
        self.assertTrue(all(item["details"]["recoverable"] for item in evictions))

    def test_archive_failure_keeps_new_anchor_warns_and_retries_next_ensure(self):
        self.set_params(**{"anchor.max_per_session": 1, "anchor.create_rate_per_day": 1000})
        policy = self.policy()
        self.clock.advance(seconds=1)
        first = self._session(policy, "keep-old")
        self.assertTrue(first["created"])
        self.clock.advance(seconds=1)
        with mock.patch.object(
            self.engine.nodes, "archive", side_effect=RuntimeError("injected archive failure")
        ):
            second = self._session(policy, "new-one")
        self.assertTrue(second["created"])  # new anchor survives
        self.assertTrue(second["degraded"])
        self.assertTrue(second["capacity_degraded"])
        self.assertEqual(second["evicted_anchor_ids"], [])
        codes = [warning["code"] for warning in second["warnings"]]
        self.assertIn("anchor_evict_failed", codes)
        self.assertEqual(self.engine.nodes.get(first["anchor_id"]).status, "active")
        self.assertEqual(self.engine.nodes.get(second["anchor_id"]).status, "active")
        self.assertEqual(len(policy.list_bindings(kind="session")), 2)
        self.assertTrue(policy.get_binding(second["anchor_id"]) is not None)
        failed = [
            item for item in policy.audit_records() if item["kind"] == "anchor_evict_failed"
        ]
        self.assertEqual(len(failed), 1)
        self.assertEqual(failed[0]["severity"], "warning")
        self.assertEqual(failed[0]["details"]["anchor_kind"], "session")
        self.assertEqual(failed[0]["details"]["archived_anchor_id"], first["anchor_id"])
        self.assertFalse(
            any(item["kind"] == "anchor_archived_lru" for item in policy.audit_records())
        )

        # The next ensure retries the failed eviction and converges to the cap.
        self.clock.advance(seconds=1)
        retried = self._session(policy, "new-one")
        self.assertFalse(retried["created"])
        self.assertEqual(retried["evicted_anchor_ids"], [first["anchor_id"]])
        self.assertEqual(self.engine.nodes.get(first["anchor_id"]).status, "archived")
        self.assertEqual(self.engine.nodes.get(second["anchor_id"]).status, "active")
        self.assertEqual(policy.count_anchors("session", active_only=True), 1)
        archived_audit = [
            item for item in policy.audit_records() if item["kind"] == "anchor_archived_lru"
        ]
        self.assertEqual(len(archived_audit), 1)
        self.assertEqual(archived_audit[0]["details"]["rows_deleted"], 0)
        self.assertTrue(archived_audit[0]["details"]["recoverable"])
        self.assertEqual(len(policy.list_bindings(kind="session")), 2)
        self.assertEqual(
            len([n for n in self.engine.nodes.list() if n.id.startswith("anchor:v1:session:")]),
            2,
        )

    def test_daily_threshold_counts_all_kinds_across_scenes_and_utc_day_switch(self):
        self.set_params(**{"anchor.create_rate_per_day": 2})
        policy = self.policy()
        scene_a = policy.ensure_scene_anchor(WORKSPACE_A)
        self.assertTrue(scene_a["created"])
        session_a = policy.ensure_session_anchor("s-a", workspace_path=WORKSPACE_A)
        self.assertTrue(session_a["created"])
        self.assertEqual(self._threshold_warnings(policy), [])
        global_anchor = policy.ensure_global_anchor()
        self.assertTrue(global_anchor["created"])
        ide = policy.ensure_ide_anchor("dsh:00a37488931e1c48", parent_anchor_id=global_anchor["anchor_id"])
        self.assertTrue(ide["created"])
        scene_b = policy.ensure_scene_anchor(WORKSPACE_B)
        self.assertTrue(scene_b["created"])
        session_b = policy.ensure_session_anchor("s-b", workspace_path=WORKSPACE_B)
        self.assertTrue(session_b["created"])
        warnings = self._threshold_warnings(policy)
        self.assertEqual([w["details"]["used_today"] for w in warnings], [3, 4, 5, 6])
        self.assertEqual(
            [w["details"]["anchor_kind"] for w in warnings],
            ["global", "ide", "scene", "session"],
        )
        for warning in warnings:
            self.assertEqual(warning["severity"], "warning")
            self.assertEqual(warning["details"]["limit"], 2)
            self.assertTrue(warning["details"]["created"])
            self.assertEqual(warning["details"]["day_start"], "2026-12-30T00:00:00.000Z")
            self.assertEqual(warning["details"]["day_end"], "2026-12-31T00:00:00.000Z")
        # Daily threshold is bank-wide across scenes, never per-scene.
        self.assertEqual(warnings[2]["details"]["anchor_id"], scene_b["anchor_id"])
        self.assertEqual(warnings[3]["details"]["anchor_id"], session_b["anchor_id"])

        # Reuse/restore/reconcile never count as new and add no warnings.
        self.clock.advance(seconds=1)
        self.assertFalse(policy.ensure_scene_anchor(WORKSPACE_A)["created"])
        self.assertFalse(policy.ensure_session_anchor("s-a", workspace_path=WORKSPACE_A)["created"])
        self.assertFalse(policy.ensure_global_anchor()["created"])
        self.assertFalse(
            policy.ensure_ide_anchor(
                "dsh:00a37488931e1c48", parent_anchor_id=global_anchor["anchor_id"]
            )["created"]
        )
        policy.reconcile_anchor_bindings()
        self.assertEqual(len(self._threshold_warnings(policy)), 4)

        # UTC day switch: today's counter starts from zero again.
        self.clock.advance(seconds=24 * 3600)
        next_day = policy.ensure_scene_anchor("D:/KnowU-Fixtures/WS-Gamma")
        self.assertTrue(next_day["created"])
        self.assertEqual(len(self._threshold_warnings(policy)), 4)
        self.assertEqual(
            len(policy.list_bindings()),
            7,  # scene A/B/Gamma + session a/b + global + ide
        )

    def test_daily_threshold_utc_midnight_boundary(self):
        self.clock.advance(seconds=86399, milliseconds=999)  # 2026-12-30T23:59:59.999Z
        self.set_params(**{"anchor.create_rate_per_day": 1})
        policy = self.policy()
        late = policy.ensure_scene_anchor(WORKSPACE_A)
        self.assertTrue(late["created"])
        self.assertEqual(self._threshold_warnings(policy), [])
        self.clock.advance(milliseconds=1)  # 2026-12-31T00:00:00.000Z
        early = policy.ensure_scene_anchor(WORKSPACE_B)
        self.assertTrue(early["created"])
        self.assertEqual(self._threshold_warnings(policy), [])
        third = policy.ensure_scene_anchor("D:/KnowU-Fixtures/WS-Delta")
        self.assertTrue(third["created"])
        warnings = self._threshold_warnings(policy)
        self.assertEqual(len(warnings), 1)
        self.assertEqual(warnings[0]["details"]["used_today"], 2)
        self.assertEqual(warnings[0]["details"]["day_start"], "2026-12-31T00:00:00.000Z")
        self.assertEqual(warnings[0]["details"]["day_end"], "2027-01-01T00:00:00.000Z")
        self.assertEqual(warnings[0]["details"]["anchor_kind"], "scene")

    def test_reuse_restore_and_reconcile_are_not_counted_as_new(self):
        self.set_params(**{"anchor.create_rate_per_day": 1, "anchor.max_per_session": 1})
        policy = self.policy()
        scene = policy.ensure_scene_anchor(WORKSPACE_A)  # day count 1 -> no warning
        self.assertTrue(scene["created"])
        self.clock.advance(seconds=1)
        s1 = policy.ensure_session_anchor("s1", workspace_path=WORKSPACE_A)
        self.assertTrue(s1["created"])
        self.clock.advance(seconds=1)
        s2 = policy.ensure_session_anchor("s2", workspace_path=WORKSPACE_A)
        self.assertTrue(s2["created"])
        self.assertEqual(s2["evicted_anchor_ids"], [s1["anchor_id"]])
        created_at_s1 = self.engine.nodes.get(s1["anchor_id"]).created_at
        self.assertEqual(len(self._threshold_warnings(policy)), 2)

        # Reuse (same scene / same session) adds nothing.
        self.clock.advance(seconds=1)
        self.assertFalse(policy.ensure_scene_anchor(WORKSPACE_A)["created"])
        self.assertFalse(policy.ensure_session_anchor("s2", workspace_path=WORKSPACE_A)["created"])
        # Restore of an archived anchor keeps id/created_at and is not a new creation.
        restored = policy.restore_anchor(s1["anchor_id"])
        self.assertTrue(restored["restored"])
        node = self.engine.nodes.get(s1["anchor_id"])
        self.assertEqual(node.status, "active")
        self.assertEqual(node.created_at, created_at_s1)
        # Restore does not archive immediately even though the layer is over its cap.
        self.assertEqual(policy.count_anchors("session", active_only=True), 2)
        # Reconcile repairs derived rows only, never counts or warns.
        summary = policy.reconcile_anchor_bindings()
        self.assertEqual(summary["bindings_created"], 0)
        self.assertEqual(summary["edges_created"], 0)
        self.assertEqual(len(self._threshold_warnings(policy)), 2)
        self.assertEqual(len(policy.list_bindings(kind="session")), 2)
        self.assertEqual(
            len([n for n in self.engine.nodes.list() if n.id.startswith("anchor:v1:session:")]),
            2,
        )
        self.assertEqual(
            len(self._threshold_warnings(policy)),
            2,
            "reuse/restore/reconcile must not append threshold warnings",
        )

    def test_scene_anchors_do_not_consume_layer_capacity_but_count_for_daily_warning(self):
        self.set_params(
            **{
                "anchor.max_per_session": 1,
                "anchor.max_per_ide": 1,
                "anchor.max_per_global": 1,
                "anchor.create_rate_per_day": 1,
            }
        )
        policy = self.policy()
        scene_a = policy.ensure_scene_anchor(WORKSPACE_A)
        self.assertTrue(scene_a["created"])
        self.clock.advance(seconds=1)
        scene_b = policy.ensure_scene_anchor(WORKSPACE_B)
        self.assertTrue(scene_b["created"])
        self.clock.advance(seconds=1)
        session = policy.ensure_session_anchor("s1", workspace_path=WORKSPACE_A)
        self.assertTrue(session["created"])
        global_anchor = policy.ensure_global_anchor()
        self.assertTrue(global_anchor["created"])
        ide = policy.ensure_ide_anchor(
            "dsh:00a37488931e1c48", parent_anchor_id=global_anchor["anchor_id"]
        )
        self.assertTrue(ide["created"])
        # scene anchors are exempt from the three layer caps and stay active
        scene_nodes = [n for n in self.engine.nodes.list() if n.id.startswith("anchor:v1:scene:")]
        self.assertEqual(len(scene_nodes), 2)
        self.assertTrue(all(n.status == "active" for n in scene_nodes))
        self.assertEqual(policy.count_anchors("session", active_only=True), 1)
        self.assertEqual(policy.count_anchors("ide", active_only=True), 1)
        self.assertEqual(policy.count_anchors("global", active_only=True), 1)
        warnings = self._threshold_warnings(policy)
        self.assertEqual(
            [w["details"]["anchor_kind"] for w in warnings],
            ["scene", "session", "global", "ide"],
        )
        self.assertEqual([w["details"]["used_today"] for w in warnings], [2, 3, 4, 5])
        self.assertFalse(
            any(item["kind"] == "anchor_archived_lru" for item in policy.audit_records())
        )


class AnchorConcurrencyTests(AnchorPolicyTestBase):
    def _run(self, funcs):
        barrier = threading.Barrier(len(funcs))
        results = [None] * len(funcs)
        errors = []

        def runner(index, fn):
            try:
                barrier.wait(timeout=10)
                results[index] = fn()
            except Exception as exc:  # noqa: BLE001 - surfaced via assertion below
                errors.append(exc)

        threads = [
            threading.Thread(target=runner, args=(index, fn), daemon=True)
            for index, fn in enumerate(funcs)
        ]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=60)
        self.assertFalse(any(thread.is_alive() for thread in threads), "worker did not finish")
        self.assertEqual(errors, [])
        return results

    def test_concurrent_same_key_ensures_dedup_across_service_instances(self):
        self.set_params(
            **{
                "anchor.max_per_session": 1,
                "anchor.max_per_ide": 1,
                "anchor.max_per_global": 1,
                "anchor.create_rate_per_day": 1000,
            }
        )
        services = [self.policy(), self.policy()]
        results = self._run(
            [
                (lambda policy=services[i % 2]: policy.ensure_session_anchor(
                    "same-session", workspace_path=WORKSPACE_A
                ))
                for i in range(8)
            ]
        )
        self.assertTrue(all(result["ok"] for result in results))
        self.assertEqual(sum(1 for result in results if result["created"]), 1)
        self.assertTrue(all(result["reused"] for result in results if not result["created"]))
        session_nodes = [
            n for n in self.engine.nodes.list() if n.id.startswith("anchor:v1:session:")
        ]
        scene_nodes = [n for n in self.engine.nodes.list() if n.id.startswith("anchor:v1:scene:")]
        self.assertEqual(len(session_nodes), 1)
        self.assertEqual(len(scene_nodes), 1)
        session_bindings = services[0].list_bindings(kind="session")
        self.assertEqual(len(session_bindings), 1)
        edges = self.engine.edges.list(edge_type="structural", status="active")
        self.assertEqual(
            {(edge.src_id, edge.dst_id) for edge in edges},
            {(session_nodes[0].id, scene_nodes[0].id)},
        )
        self.assertFalse(
            any(item["kind"] == "anchor_archived_lru" for item in services[0].audit_records())
        )

        scene = self.engine.scenes.list()[0]
        host_results = self._run(
            [
                (lambda policy=services[i % 2]: policy.safe_ensure_host_anchors(
                    "dsh", "00a37488931e1c48", scene_id=scene.scene_id
                ))
                for i in range(8)
            ]
        )
        self.assertTrue(all(result["ok"] for result in host_results))
        self.assertEqual(sum(1 for result in host_results if result["global"]["created"]), 1)
        self.assertEqual(sum(1 for result in host_results if result["ide"]["created"]), 1)
        global_bindings = services[0].list_bindings(kind="global")
        ide_bindings = services[0].list_bindings(kind="ide")
        self.assertEqual(len(global_bindings), 1)
        self.assertEqual(len(ide_bindings), 1)
        self.assertEqual(global_bindings[0]["scope_key"], "global")
        self.assertEqual(global_bindings[0]["anchor_id"], anchor_id("global", "global"))
        self.assertEqual(ide_bindings[0]["scope_key"], "dsh:00a37488931e1c48")
        self.assertEqual(ide_bindings[0]["parent_anchor_id"], global_bindings[0]["anchor_id"])
        edges = self.engine.edges.list(edge_type="structural", status="active")
        self.assertEqual(len(edges), 2)
        self.assertEqual(
            {(edge.src_id, edge.dst_id) for edge in edges},
            {
                (session_nodes[0].id, scene_nodes[0].id),
                (ide_bindings[0]["anchor_id"], global_bindings[0]["anchor_id"]),
            },
        )
        self.assertEqual(len(services[0].list_bindings(kind="ide")), 1)
        self.assertEqual(len(services[0].list_bindings(kind="global")), 1)

    def test_concurrent_different_keys_keep_rows_and_converge(self):
        self.set_params(**{"anchor.max_per_session": 2, "anchor.create_rate_per_day": 1000})
        services = [self.policy(), self.policy()]
        regular = make_node(self.engine, title="普通知识", body="普通正文")
        self.clock.advance(seconds=1)
        services[0].ensure_session_anchor("pre-0", workspace_path=WORKSPACE_A)
        self.clock.advance(seconds=1)
        services[0].ensure_session_anchor("pre-1", workspace_path=WORKSPACE_A)
        keys = [f"key-{i}" for i in range(6)]
        results = self._run(
            [
                (lambda key=key, policy=services[i % 2]: policy.ensure_session_anchor(
                    key, workspace_path=WORKSPACE_A
                ))
                for i, key in enumerate(keys)
            ]
        )
        self.assertTrue(all(result["created"] for result in results))
        session_nodes = [
            n for n in self.engine.nodes.list() if n.id.startswith("anchor:v1:session:")
        ]
        self.assertEqual(len(session_nodes), 8)  # zero delete under concurrency
        self.assertEqual(len(services[0].list_bindings(kind="session")), 8)
        self.clock.advance(seconds=1)
        tail = services[1].ensure_session_anchor("key-tail", workspace_path=WORKSPACE_A)
        self.assertTrue(tail["created"])
        self.assertLessEqual(services[0].count_anchors("session", active_only=True), 2)
        self.assertEqual(
            len([n for n in self.engine.nodes.list() if n.id.startswith("anchor:v1:session:")]),
            9,
        )
        self.assertEqual(self.engine.nodes.get(regular.id).status, "active")
        archived = [n for n in session_nodes if self.engine.nodes.get(n.id).status == "archived"]
        self.assertGreater(len(archived), 0)
        restored = services[0].restore_anchor(archived[0].id)
        self.assertTrue(restored["restored"])
        self.assertEqual(self.engine.nodes.get(archived[0].id).status, "active")
        self.assertTrue(
            any(item["kind"] == "anchor_archived_lru" for item in services[0].audit_records())
        )


class StructuralEdgeServiceTests(AnchorPolicyTestBase):
    def setUp(self):
        super().setUp()
        self.child = make_node(self.engine, title="下位节点", body="下位正文", node_id="node:child")
        self.parent = make_node(self.engine, title="上位节点", body="上位正文", node_id="node:parent")
        self.other = make_node(self.engine, title="另一下位", body="另一下位正文", node_id="node:other")
        self.service = StructuralEdgeService(self.engine, parameters=self.store)
        self.evidence = [{"kind": "observation", "note": "人工确认的结构依据"}]

    def _edge_count(self):
        return len(self.engine.edges.list(edge_type="structural"))

    def test_manual_creation_requires_evidence_and_explicit_confirmation(self):
        with self.assertRaises(StructuralEdgeError) as caught:
            self.service.preview_create(self.child.id, self.parent.id, [])
        self.assertEqual(caught.exception.code, "E_EDGE_VALIDATION")
        preview = self.service.preview_create(self.child.id, self.parent.id, self.evidence)
        self.assertTrue(preview["ok"])
        self.assertEqual(preview["status"], "preview")
        self.assertIn(".", preview["confirm_token"])
        self.assertEqual(self._edge_count(), 0)
        token = preview["confirm_token"]
        with self.assertRaises(StructuralEdgeError) as caught:
            self.service.apply_create(token)
        self.assertEqual(caught.exception.code, "E_STRUCTURAL_CONFIRMATION_REQUIRED")
        with self.assertRaises(StructuralEdgeError) as caught:
            self.service.apply_create(token, confirm=True, confirmed_by="agent:bot")
        self.assertEqual(caught.exception.code, "E_STRUCTURAL_CONFIRMATION_REQUIRED")
        with self.assertRaises(StructuralEdgeError) as caught:
            self.service.apply_create(token + "tampered", confirm=True, confirmed_by="user:alice")
        self.assertEqual(caught.exception.code, "E_STRUCTURAL_TOKEN_INVALID")
        self.assertEqual(self._edge_count(), 0)
        applied = self.service.apply_create(token, confirm=True, confirmed_by="user:alice")
        self.assertTrue(applied["ok"])
        self.assertEqual(applied["status"], "applied")
        self.assertEqual(self._edge_count(), 1)
        edge = self.engine.edges.get(applied["edge_id"])
        self.assertEqual(edge.type, "structural")
        self.assertEqual(edge.src_id, self.child.id)
        self.assertEqual(edge.dst_id, self.parent.id)
        self.assertEqual(edge.created_by, "user:alice")
        self.assertEqual([dict(item) for item in edge.evidence], self.evidence)
        self.assertIsNone(self.engine.edges.get_snapshot(edge.id))
        events = self.engine.ledger.read_events(edge.id)
        self.assertEqual([ev.kind for ev in events], ["edge_created"])
        self.assertEqual([dict(item) for item in events[0].evidence], self.evidence)
        # Idempotent replay returns the first receipt; another user conflicts.
        replayed = self.service.apply_create(token, confirm=True, confirmed_by="user:alice")
        self.assertTrue(replayed["replayed"])
        self.assertEqual(replayed["edge_id"], applied["edge_id"])
        self.assertEqual(self._edge_count(), 1)
        with self.assertRaises(StructuralEdgeError) as caught:
            self.service.apply_create(token, confirm=True, confirmed_by="user:bob")
        self.assertEqual(caught.exception.code, "E_STRUCTURAL_CONFIRMATION_CONFLICT")
        # A fresh preview for the same pair reuses the existing edge (no duplicate).
        second_preview = self.service.preview_create(self.child.id, self.parent.id, self.evidence)
        self.assertEqual(second_preview["preview"]["existing_edge_id"], edge.id)
        reused = self.service.apply_create(
            second_preview["confirm_token"], confirm=True, confirmed_by="user:alice"
        )
        self.assertEqual(reused["status"], "reused")
        self.assertEqual(reused["edge_id"], edge.id)
        self.assertEqual(self._edge_count(), 1)

    def test_programmatic_creation_requires_evidence_and_is_idempotent(self):
        with self.assertRaises(StructuralEdgeError) as caught:
            self.service.create_programmatic(self.child.id, self.other.id, [])
        self.assertEqual(caught.exception.code, "E_EDGE_VALIDATION")
        first = self.service.create_programmatic(
            self.child.id, self.other.id, [{"kind": "event", "event_id": "program:test:1"}]
        )
        self.assertEqual(first["status"], "created")
        self.assertEqual(first["edge"]["created_by"], "program:anchor-policy")
        self.assertEqual(self._edge_count(), 1)
        again = self.service.create_programmatic(
            self.child.id, self.other.id, [{"kind": "event", "event_id": "program:test:1"}]
        )
        self.assertEqual(again["status"], "reused")
        self.assertEqual(again["edge"]["id"], first["edge"]["id"])
        self.assertEqual(self._edge_count(), 1)


if __name__ == "__main__":
    unittest.main()
