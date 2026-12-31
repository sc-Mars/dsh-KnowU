"""Tests for anchor governance and explicit/automatic structural edge maintenance (5715/5737/5738)."""

from __future__ import annotations

import json
import os
import tempfile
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

    def test_reject_new_raises_limit_without_creating(self):
        self.set_params(
            **{
                "anchor.max_per_session": 1,
                "anchor.overflow_policy": "reject_new",
                "anchor.create_rate_per_day": 100,
            }
        )
        policy = self.policy()
        first = self._session(policy, "one")
        self.assertTrue(first["created"])
        with self.assertRaises(AnchorPolicyError) as caught:
            self._session(policy, "two")
        self.assertEqual(caught.exception.code, "E_ANCHOR_LIMIT")
        self.assertEqual(caught.exception.details["policy"], "reject_new")
        self.assertEqual(policy.count_anchors("session", active_only=True), 1)
        self.assertEqual(len(policy.list_bindings(kind="session")), 1)
        self.assertFalse(self.engine.nodes.exists(anchor_id_for("session", "two")))
        self.assertEqual(self.engine.nodes.get(first["anchor_id"]).status, "active")
        rejected = [item for item in policy.audit_records() if item["kind"] == "anchor_limit_rejected"]
        self.assertEqual(len(rejected), 1)
        self.assertEqual(rejected[0]["details"]["policy"], "reject_new")
        self.assertFalse(rejected[0]["details"]["created"])

    def test_daily_rate_limit_alerts_audits_and_resets_next_day(self):
        self.set_params(**{"anchor.create_rate_per_day": 2})
        policy = self.policy()
        scene = policy.ensure_scene_anchor(WORKSPACE_A)
        self.assertTrue(scene["created"])
        first = self._session(policy, "s1")
        self.assertTrue(first["created"])
        with self.assertRaises(AnchorPolicyError) as caught:
            self._session(policy, "s2")
        self.assertEqual(caught.exception.code, "E_ANCHOR_RATE_LIMITED")
        self.assertEqual(caught.exception.details["limit"], 2)
        self.assertEqual(caught.exception.details["used_today"], 2)
        self.assertFalse(self.engine.nodes.exists(anchor_id_for("session", "s2")))
        self.assertEqual(len(policy.list_bindings(kind="session")), 1)
        self.assertEqual(self.engine.scenes.list().__len__(), 1)
        rate_records = [item for item in policy.audit_records() if item["kind"] == "anchor_rate_limited"]
        self.assertEqual(len(rate_records), 1)
        self.assertEqual(rate_records[0]["severity"], "warning")
        self.assertEqual(rate_records[0]["details"]["limit"], 2)
        self.assertEqual(rate_records[0]["details"]["used_today"], 2)
        self.assertFalse(rate_records[0]["details"]["created"])
        # Next UTC day: persisted binding created_at rows no longer count today.
        self.clock.advance(seconds=24 * 3600)
        second = self._session(policy, "s2")
        self.assertTrue(second["created"])
        self.assertEqual(len(policy.list_bindings(kind="session")), 2)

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
        self.assertEqual(self.store.get_int("anchor.max_per_session"), 16)
        self.assertEqual(self.store.get_int("anchor.max_per_ide"), 64)
        self.assertEqual(self.store.get_int("anchor.max_per_global"), 256)
        self.assertEqual(self.store.get_int("anchor.create_rate_per_day"), 50)
        self.assertEqual(self.store.get_str("anchor.overflow_policy"), "archive_lru")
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
