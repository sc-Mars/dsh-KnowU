"""Tests for v5.1.2 host-layer anchor auto-creation, reconcile and exclusion/statistics (T-1861)."""

from __future__ import annotations

import json
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from m1_memory_core.storage import (
    ANCHOR_TITLES,
    Actor,
    ArchiveAudit,
    NodeCreate,
    anchor_id,
    canonical_json,
    normalize_workspace_path,
)
from m2_memory_policy.anchor_policy import (
    GLOBAL_ANCHOR_SCOPE_KEY,
    AnchorPolicyService,
    anchor_id_for,
    host_scope_key,
    normalize_host_identity,
    program_anchor_bind_evidence,
)
from m2_memory_policy.injection.ids import filter_knowledge_node_ids, is_anchor_id
from m2_memory_policy.injection.stats import compute_status_stats, stats_from_active_ids
from m2_memory_policy.parameters import ParameterStore
from m4_channels_hosts.engine.memory_tools import MemoryTools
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
HOST_KIND = "dsh"
HOST_INSTANCE = "00a37488931e1c48"
HOST_SCOPE = "dsh:00a37488931e1c48"
OTHER_INSTANCE = "f68056d50d5c9342"
CANONICAL_GLOBAL_ID = "anchor:v1:global:8001c27439650c5c5a6b4ed94163b5dd"


def _legacy_anchor_node(engine, kind, scope_key, *, parent_anchor_id=None, body=None):
    """Insert an anchor node directly through M1, bypassing policy (old-library fixture)."""

    anchor = anchor_id_for(kind, scope_key)
    payload = canonical_json(
        {"kind": kind, "scope_key": scope_key, "parent_anchor_id": parent_anchor_id}
    )
    node = NodeCreate(
        title=ANCHOR_TITLES[kind],
        body=payload if body is None else body,
        source_kind="system",
        source_refs=({"kind": "uri", "uri": f"knowu-anchor:{kind}:{scope_key}"},),
        evidence=({"kind": "observation", "note": "legacy anchor fixture"},),
        id=anchor,
        type=None,
    )
    ctx = engine.issue_context(
        operation_id=f"op:legacy:{kind}:{scope_key}",
        actor=Actor("program", "program:anchor-fixture"),
    )
    return engine.nodes.insert(node, ctx)


class HostIdentityNormalizationTests(unittest.TestCase):
    def test_valid_identity_is_trimmed_nfc_lowercased_and_forms_scope_key(self):
        self.assertEqual(normalize_host_identity(HOST_KIND, HOST_INSTANCE), (HOST_KIND, HOST_INSTANCE))
        self.assertEqual(
            normalize_host_identity(" DSH ", " 00A37488931E1C48 "), (HOST_KIND, HOST_INSTANCE)
        )
        self.assertEqual(host_scope_key(HOST_KIND, HOST_INSTANCE), HOST_SCOPE)
        self.assertEqual(host_scope_key(HOST_KIND, OTHER_INSTANCE), f"dsh:{OTHER_INSTANCE}")
        self.assertEqual(host_scope_key("dsh", "a" * 64), "dsh:" + "a" * 64)
        self.assertEqual(host_scope_key("desktop-app_1", "0123456789abcdef"), "desktop-app_1:0123456789abcdef")

    def test_missing_partial_or_malformed_identity_returns_none(self):
        cases = [
            (None, None),
            ("dsh", None),
            (None, HOST_INSTANCE),
            ("dsh", ""),
            ("", HOST_INSTANCE),
            ("d", HOST_INSTANCE),  # host_kind too short
            ("Dsh!", HOST_INSTANCE),
            ("1dsh", HOST_INSTANCE),
            ("-dsh", HOST_INSTANCE),
            ("dsh", "00a37488931e1c4"),  # only 15 hex chars
            ("dsh", "00a37488931e1c48zz"),  # non-hex chars
            ("dsh", "A" * 65),  # too long
            (123, HOST_INSTANCE),
            ("dsh", 123),
            (["dsh"], HOST_INSTANCE),
        ]
        for kind, instance in cases:
            with self.subTest(kind=kind, instance=instance):
                self.assertIsNone(normalize_host_identity(kind, instance))
                self.assertIsNone(host_scope_key(kind, instance))


class AnchorHostPolicyTestBase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="knowu-anchor-host-")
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
        self.assertEqual([item for item in diagnostics if item.severity == "error"], [])

    def policy(self, **kwargs):
        return AnchorPolicyService(self.engine, parameters=self.store, **kwargs)


class HostAutoCreateTests(AnchorHostPolicyTestBase):
    def test_safe_ensure_host_anchors_creates_canonical_global_then_ide_with_parent_edge(self):
        policy = self.policy()
        scene = policy.ensure_scene_anchor(WORKSPACE_A)
        result = policy.safe_ensure_host_anchors(HOST_KIND, HOST_INSTANCE, scene_id=scene["scene_id"])
        self.assertTrue(result["ok"])
        self.assertFalse(result["skipped"])
        self.assertTrue(result["created"])
        self.assertFalse(result["degraded"])
        self.assertEqual(result["host_kind"], HOST_KIND)
        self.assertEqual(result["host_instance"], HOST_INSTANCE)
        self.assertEqual(result["host_scope_key"], HOST_SCOPE)
        self.assertTrue(result["global"]["created"])
        self.assertTrue(result["ide"]["created"])

        # canonical global: constant scope key and fixed deterministic id
        self.assertEqual(GLOBAL_ANCHOR_SCOPE_KEY, "global")
        self.assertEqual(anchor_id("global", "global"), CANONICAL_GLOBAL_ID)
        self.assertEqual(result["global"]["anchor_id"], CANONICAL_GLOBAL_ID)
        global_binding = policy.get_binding(CANONICAL_GLOBAL_ID)
        self.assertEqual(global_binding["anchor_kind"], "global")
        self.assertEqual(global_binding["scope_key"], "global")
        self.assertIsNone(global_binding["parent_anchor_id"])

        # IDE: scope key from trusted host identity, parent = canonical global
        ide_id = anchor_id("ide", HOST_SCOPE)
        self.assertEqual(result["ide"]["anchor_id"], ide_id)
        self.assertEqual(result["ide"]["parent_anchor_id"], CANONICAL_GLOBAL_ID)
        ide_binding = policy.get_binding(ide_id)
        self.assertEqual(ide_binding["anchor_kind"], "ide")
        self.assertEqual(ide_binding["scope_key"], HOST_SCOPE)
        self.assertEqual(ide_binding["parent_anchor_id"], CANONICAL_GLOBAL_ID)

        # exactly one directed structural edge ide -> global with program evidence
        structural = self.engine.edges.list(edge_type="structural", status="active")
        self.assertEqual(len(structural), 1)
        edge = structural[0]
        self.assertEqual((edge.src_id, edge.dst_id), (ide_id, CANONICAL_GLOBAL_ID))
        self.assertEqual(edge.created_by, "program:anchor-policy")
        expected_evidence = program_anchor_bind_evidence(ide_id, CANONICAL_GLOBAL_ID)
        self.assertEqual([dict(item) for item in edge.evidence], expected_evidence)
        events = self.engine.ledger.read_events(edge.id)
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0].direction, "none")
        self.assertEqual(events[0].magnitude, 0.0)
        self.assertEqual([dict(item) for item in events[0].evidence], expected_evidence)
        self.assertIsNone(self.engine.edges.get_snapshot(edge.id))
        conn = sqlite3.connect(str(self.engine.db_path))
        try:
            snapshot_count = conn.execute(
                "SELECT COUNT(*) FROM edge_snapshot WHERE edge_id = ?", (edge.id,)
            ).fetchone()[0]
        finally:
            conn.close()
        self.assertEqual(snapshot_count, 0)

        # no reverse/cross-tree/parallel edges
        pairs = {(e.src_id, e.dst_id) for e in self.engine.edges.list(edge_type="structural")}
        self.assertEqual(pairs, {(ide_id, CANONICAL_GLOBAL_ID)})
        self.assertNotIn((CANONICAL_GLOBAL_ID, ide_id), pairs)
        self.assertNotIn((scene["anchor_id"], ide_id), pairs)
        self.assertNotIn((scene["anchor_id"], CANONICAL_GLOBAL_ID), pairs)

        # host anchors are attached to the triggering scene for scoped memory_status
        self.assertEqual(self.engine.nodes.get(CANONICAL_GLOBAL_ID).scene_id, scene["scene_id"])
        self.assertEqual(self.engine.nodes.get(ide_id).scene_id, scene["scene_id"])

        # idempotent repeat: same nodes/bindings/edge, created_at kept, last_activated refreshed
        created_at = global_binding["created_at"]
        self.clock.advance(seconds=5)
        again = policy.safe_ensure_host_anchors(HOST_KIND, HOST_INSTANCE, scene_id=scene["scene_id"])
        self.assertTrue(again["ok"])
        self.assertFalse(again["created"])
        self.assertFalse(again["global"]["created"])
        self.assertFalse(again["ide"]["created"])
        self.assertTrue(again["global"]["reused"])
        self.assertTrue(again["ide"]["reused"])
        self.assertEqual(len(self.engine.edges.list(edge_type="structural")), 1)
        self.assertEqual(policy.get_binding(CANONICAL_GLOBAL_ID)["created_at"], created_at)
        self.assertEqual(
            policy.get_binding(CANONICAL_GLOBAL_ID)["last_activated_at"],
            "2026-12-30T00:00:05.000Z",
        )
        self.assertEqual(policy.get_binding(ide_id)["created_at"], created_at)
        self.assertEqual(len(policy.list_bindings(kind="global")), 1)
        self.assertEqual(len(policy.list_bindings(kind="ide")), 1)

    def test_missing_partial_invalid_identity_or_scene_skips_without_guessing(self):
        policy = self.policy()
        seed = policy.ensure_session_anchor("s-base", workspace_path=WORKSPACE_A)
        scene_id = seed["scene"]["scene_id"]
        cases = [
            (None, None),
            ("dsh", None),
            (None, HOST_INSTANCE),
            ("dsh", "short"),
            ("Dsh!", HOST_INSTANCE),
            ("dsh", "zzzzzzzzzzzzzzzz"),
        ]
        for kind, instance in cases:
            with self.subTest(kind=kind, instance=instance):
                result = policy.safe_ensure_host_anchors(kind, instance, scene_id=scene_id)
                self.assertTrue(result["ok"])  # never raises, never degrades query
                self.assertFalse(result["created"])
                self.assertTrue(result["skipped"])
                if kind is None and instance is None:
                    self.assertEqual(result["skip_reason"], "no_host_identity")
                else:
                    self.assertEqual(result["skip_reason"], "invalid_host_identity")
                self.assertIsNone(result["global"])
                self.assertIsNone(result["ide"])
        self.assertEqual(policy.list_bindings(kind="ide"), [])
        self.assertEqual(policy.list_bindings(kind="global"), [])
        self.assertEqual(
            [n for n in self.engine.nodes.list() if n.id.startswith("anchor:v1:ide:")], []
        )
        self.assertEqual(
            [n for n in self.engine.nodes.list() if n.id.startswith("anchor:v1:global:")], []
        )
        # pure missing identity is silent; invalid identity records a low-noise skip warning
        skips = [a for a in policy.audit_records() if a["kind"] == "anchor_host_skipped"]
        self.assertGreaterEqual(len(skips), 1)
        self.assertTrue(all(a["severity"] == "warning" for a in skips))
        self.assertTrue(
            all(a["details"]["reason"] == "invalid_host_identity" for a in skips)
        )

        # No resolved scene -> skip host layers (never guessed from session/workspace)
        for scene_value in (None, "", "scene:t-missing"):
            result = policy.safe_ensure_host_anchors(
                HOST_KIND, HOST_INSTANCE, scene_id=scene_value
            )
            self.assertTrue(result["ok"])
            self.assertTrue(result["skipped"])
            self.assertEqual(result["skip_reason"], "scene_not_resolved")
        self.assertEqual(policy.list_bindings(kind="ide"), [])
        self.assertEqual(policy.list_bindings(kind="global"), [])
        # session/scene behavior is unaffected by host skips
        other = policy.ensure_session_anchor("s-other", workspace_path=WORKSPACE_B)
        self.assertTrue(other["created"])
        self.assertFalse(other["skipped"])

    def test_same_profile_reuses_ide_other_profile_adds_ide_and_global_stays_unique(self):
        policy = self.policy()
        scene_a = policy.ensure_scene_anchor(WORKSPACE_A)
        first = policy.safe_ensure_host_anchors(
            HOST_KIND, HOST_INSTANCE, scene_id=scene_a["scene_id"]
        )
        global_id = first["global"]["anchor_id"]
        ide_id = anchor_id("ide", HOST_SCOPE)
        self.assertEqual(first["ide"]["anchor_id"], ide_id)
        self.clock.advance(seconds=1)
        again = policy.safe_ensure_host_anchors(
            HOST_KIND, HOST_INSTANCE, scene_id=scene_a["scene_id"]
        )
        self.assertFalse(again["created"])
        self.assertEqual(len(policy.list_bindings(kind="ide")), 1)
        self.assertEqual(len(policy.list_bindings(kind="global")), 1)
        self.assertEqual(policy.get_binding(ide_id)["created_at"], policy.get_binding(ide_id)["created_at"])

        # another non-temp profile -> new IDE anchor parented to the same canonical global
        scene_b = policy.ensure_scene_anchor(WORKSPACE_B)
        self.clock.advance(seconds=1)
        second = policy.safe_ensure_host_anchors(
            HOST_KIND, OTHER_INSTANCE, scene_id=scene_b["scene_id"]
        )
        self.assertTrue(second["ide"]["created"])
        self.assertFalse(second["global"]["created"])
        self.assertEqual(second["global"]["anchor_id"], global_id)
        self.assertEqual(second["ide"]["parent_anchor_id"], global_id)
        self.assertEqual(len(policy.list_bindings(kind="global")), 1)
        ide_bindings = policy.list_bindings(kind="ide")
        self.assertEqual(len(ide_bindings), 2)
        self.assertEqual(
            {binding["scope_key"] for binding in ide_bindings},
            {HOST_SCOPE, f"dsh:{OTHER_INSTANCE}"},
        )
        self.assertTrue(all(binding["parent_anchor_id"] == global_id for binding in ide_bindings))
        structural = {(e.src_id, e.dst_id) for e in self.engine.edges.list(edge_type="structural")}
        self.assertEqual(
            structural,
            {
                (ide_id, global_id),
                (anchor_id("ide", f"dsh:{OTHER_INSTANCE}"), global_id),
            },
        )

    def test_host_switch_is_hot_stops_new_host_layers_and_keeps_existing(self):
        policy = self.policy()
        scene_a = policy.ensure_scene_anchor(WORKSPACE_A)
        first = policy.safe_ensure_host_anchors(
            HOST_KIND, HOST_INSTANCE, scene_id=scene_a["scene_id"]
        )
        global_id = first["global"]["anchor_id"]
        ide_id = first["ide"]["anchor_id"]

        self.set_params(**{"anchor.host_auto_create_enabled": False})
        self.clock.advance(seconds=1)
        scene_b = policy.ensure_scene_anchor(WORKSPACE_B)
        off = policy.safe_ensure_host_anchors(
            HOST_KIND, HOST_INSTANCE, scene_id=scene_b["scene_id"]
        )
        self.assertTrue(off["ok"])
        self.assertTrue(off["skipped"])
        self.assertFalse(off["created"])
        self.assertEqual(off["skip_reason"], "host_auto_create_disabled")
        off_new = policy.safe_ensure_host_anchors(
            HOST_KIND, OTHER_INSTANCE, scene_id=scene_b["scene_id"]
        )
        self.assertTrue(off_new["skipped"])
        self.assertEqual(off_new["skip_reason"], "host_auto_create_disabled")
        # existing anchors are kept, nothing new created in ide/global
        self.assertEqual(policy.count_anchors("ide", active_only=True), 1)
        self.assertEqual(policy.count_anchors("global", active_only=True), 1)
        self.assertEqual(self.engine.nodes.get(ide_id).status, "active")
        self.assertEqual(self.engine.nodes.get(global_id).status, "active")
        self.assertEqual(len(policy.list_bindings(kind="ide")), 1)
        self.assertEqual(len(policy.list_bindings(kind="global")), 1)
        # session/scene continue normally while the host switch is off
        session = policy.ensure_session_anchor("s-switch", workspace_path=WORKSPACE_B)
        self.assertTrue(session["created"])
        self.assertEqual(len(policy.list_bindings(kind="session")), 1)
        self.assertTrue(self.engine.nodes.get(scene_b["anchor_id"]).status == "active")

        # switch back on: the next ensure creates the other profile's IDE, global reused
        self.set_params(**{"anchor.host_auto_create_enabled": True})
        self.clock.advance(seconds=1)
        on = policy.safe_ensure_host_anchors(
            HOST_KIND, OTHER_INSTANCE, scene_id=scene_b["scene_id"]
        )
        self.assertFalse(on["skipped"])
        self.assertTrue(on["ide"]["created"])
        self.assertFalse(on["global"]["created"])
        self.assertEqual(on["global"]["anchor_id"], global_id)
        self.assertEqual(policy.count_anchors("ide", active_only=True), 2)
        self.assertEqual(policy.count_anchors("global", active_only=True), 1)
        # no anchor was ever deleted: archived/active rows all remain
        self.assertEqual(
            len([n for n in self.engine.nodes.list() if n.id.startswith("anchor:v1:ide:")]), 2
        )
        self.assertEqual(
            len([n for n in self.engine.nodes.list() if n.id.startswith("anchor:v1:global:")]), 1
        )

    def test_kill_switch_blocks_new_direct_layer_anchors_but_not_session_or_scene(self):
        self.set_params(**{"anchor.host_auto_create_enabled": False})
        policy = self.policy()
        scene = policy.ensure_scene_anchor(WORKSPACE_A)
        self.assertTrue(scene["created"])
        session = policy.ensure_session_anchor("s-with-switch-off", scene_id=scene["scene_id"])
        self.assertTrue(session["created"])
        global_result = policy.ensure_global_anchor()
        self.assertTrue(global_result["skipped"])
        self.assertEqual(global_result["skip_reason"], "host_auto_create_disabled")
        self.assertFalse(global_result["created"])
        ide_result = policy.ensure_ide_anchor(HOST_SCOPE)
        self.assertTrue(ide_result["skipped"])
        self.assertFalse(ide_result["created"])
        self.assertEqual(policy.list_bindings(kind="global"), [])
        self.assertEqual(policy.list_bindings(kind="ide"), [])
        self.set_params(**{"anchor.host_auto_create_enabled": True})
        created_global = policy.ensure_global_anchor()
        self.assertTrue(created_global["created"])
        self.assertEqual(created_global["anchor_id"], CANONICAL_GLOBAL_ID)

    def test_auto_maintain_switch_restores_edges_and_archived_anchor(self):
        self.set_params(**{"edge.structural.auto_maintain_enabled": False})
        policy = self.policy()
        scene = policy.ensure_scene_anchor(WORKSPACE_A)
        first = policy.safe_ensure_host_anchors(
            HOST_KIND, HOST_INSTANCE, scene_id=scene["scene_id"]
        )
        self.assertTrue(first["global"]["created"])
        self.assertTrue(first["ide"]["created"])
        self.assertEqual(first["ide"]["edge_skipped"], "auto_maintain_disabled")
        self.assertIsNone(first["ide"]["edge_id"])
        self.assertEqual(self.engine.edges.list(edge_type="structural"), ())
        self.assertEqual(len(policy.list_bindings(kind="ide")), 1)

        # switch back on: next ensure repairs the missing ide -> global edge
        self.set_params(**{"edge.structural.auto_maintain_enabled": True})
        repaired = policy.safe_ensure_host_anchors(
            HOST_KIND, HOST_INSTANCE, scene_id=scene["scene_id"]
        )
        self.assertFalse(repaired["created"])
        self.assertTrue(repaired["ide"]["edge_created"])
        edge_id = repaired["ide"]["edge_id"]
        self.assertEqual(
            [dict(item) for item in self.engine.edges.get(edge_id).evidence],
            program_anchor_bind_evidence(repaired["ide"]["anchor_id"], CANONICAL_GLOBAL_ID),
        )
        self.assertEqual(
            len(self.engine.edges.list(edge_type="structural", status="active")), 1
        )

        # archive the edge -> next ensure restores it (one edge, no duplicate)
        ctx = self.engine.issue_context(
            operation_id="op:test-archive-host-edge",
            actor=Actor("migration", "program:anchor-policy"),
        )
        archived_edge = self.engine.edges.archive_edge(
            edge_id, [{"kind": "observation", "note": "test archive"}], ctx
        )
        self.assertEqual(archived_edge.status, "archived")
        restored_edge = policy.safe_ensure_host_anchors(
            HOST_KIND, HOST_INSTANCE, scene_id=scene["scene_id"]
        )
        self.assertTrue(restored_edge["ide"]["edge_restored"])
        self.assertFalse(restored_edge["ide"]["edge_created"])
        self.assertEqual(
            len(self.engine.edges.list(edge_type="structural", status="active")), 1
        )

        # archive the IDE anchor node -> next ensure restores node and keeps/repairs edge
        ide_id = first["ide"]["anchor_id"]
        node_ctx = self.engine.issue_context(
            operation_id="op:test-archive-ide-anchor",
            actor=Actor("migration", "program:anchor-policy"),
        )
        node_audit = ArchiveAudit(
            batch_id=None,
            operation_id=node_ctx.operation_id,
            reason_code="test_archive_ide_anchor",
        )
        self.engine.nodes.archive(ide_id, node_ctx, node_audit)
        self.assertEqual(self.engine.nodes.get(ide_id).status, "archived")
        restored = policy.safe_ensure_host_anchors(
            HOST_KIND, HOST_INSTANCE, scene_id=scene["scene_id"]
        )
        self.assertFalse(restored["created"])
        self.assertTrue(restored["ide"]["restored"])
        self.assertTrue(restored["ide"]["reused"])
        self.assertEqual(self.engine.nodes.get(ide_id).status, "active")
        self.assertEqual(
            len(self.engine.edges.list(edge_type="structural", status="active")), 1
        )
        self.assertEqual(
            len(self.engine.edges.list(edge_type="structural")), 1
        )

    def test_safe_ensure_host_anchors_degrades_without_raising_on_parameter_failure(self):
        class BrokenParams:
            def get_int(self, key):
                raise RuntimeError("parameter backend unavailable")

            def get_bool(self, key):
                raise RuntimeError("parameter backend unavailable")

            def get_str(self, key):
                raise RuntimeError("parameter backend unavailable")

        policy = AnchorPolicyService(self.engine, parameters=BrokenParams())
        scene = policy.ensure_scene_anchor(WORKSPACE_A)
        self.assertTrue(scene["created"])  # scene creation never blocked by parameter hiccup
        result = policy.safe_ensure_host_anchors(
            HOST_KIND, HOST_INSTANCE, scene_id=scene["scene_id"]
        )
        self.assertFalse(result["ok"])
        self.assertTrue(result["degraded"])
        self.assertTrue(result["skipped"])
        self.assertEqual(result["skip_reason"], "degraded")
        self.assertEqual(result["error"]["code"], "E_ANCHOR_POLICY_UNAVAILABLE")
        self.assertTrue(
            any(item["kind"] == "anchor_ensure_degraded" for item in policy.audit_records())
        )
        self.assertEqual(policy.list_bindings(kind="ide"), [])
        self.assertEqual(policy.list_bindings(kind="global"), [])

    def test_safe_ensure_host_anchors_global_first_and_skips_ide_when_global_fails(self):
        policy = self.policy()
        scene = policy.ensure_scene_anchor(WORKSPACE_A)
        calls = []
        original_global = policy.ensure_global_anchor
        original_layer = policy.ensure_layer_anchor

        def spy_global(*args, **kwargs):
            calls.append("global")
            return original_global(*args, **kwargs)

        def spy_layer(kind, *args, **kwargs):
            if kind != "global":
                calls.append(kind)
            return original_layer(kind, *args, **kwargs)

        with mock.patch.object(
            policy, "ensure_global_anchor", side_effect=spy_global
        ), mock.patch.object(policy, "ensure_layer_anchor", side_effect=spy_layer):
            result = policy.safe_ensure_host_anchors(
                HOST_KIND, HOST_INSTANCE, scene_id=scene["scene_id"]
            )
        self.assertTrue(result["created"])
        self.assertEqual(calls, ["global", "ide"])

        # global failure -> IDE is skipped for this call; the next call retries both
        other_scope = f"dsh:{OTHER_INSTANCE}"
        with mock.patch.object(
            policy, "ensure_global_anchor", side_effect=RuntimeError("injected global failure")
        ):
            failed = policy.safe_ensure_host_anchors(
                HOST_KIND, OTHER_INSTANCE, scene_id=scene["scene_id"]
            )
        self.assertFalse(failed["ok"])
        self.assertTrue(failed["degraded"])
        self.assertEqual(failed["skip_reason"], "global_ensure_failed")
        self.assertIsNone(failed["ide"])
        self.assertIsNone(self.engine.nodes.get(anchor_id("ide", other_scope)))
        self.assertEqual(policy.list_bindings(kind="ide")[0]["scope_key"], HOST_SCOPE)
        # the failed global attempt wrote no binding for the other profile either
        self.assertEqual(len(policy.list_bindings(kind="ide")), 1)
        retried = policy.safe_ensure_host_anchors(
            HOST_KIND, OTHER_INSTANCE, scene_id=scene["scene_id"]
        )
        self.assertTrue(retried["global"]["created"] is False)
        self.assertTrue(retried["ide"]["created"])
        self.assertEqual(policy.count_anchors("global", active_only=True), 1)
        self.assertEqual(policy.count_anchors("ide", active_only=True), 2)


class AnchorReconcileTests(AnchorHostPolicyTestBase):
    def test_reconcile_backfills_bindings_and_edges_idempotently_without_creating_anchors(self):
        # Legacy library built directly through M1 (no policy, no scene hook).
        scene = self.engine.scenes.bind_workspace(
            WORKSPACE_A, context(self.engine, "op:legacy-scene", user_actor())
        )
        scene_anchor_id = scene.scene_anchor_id
        self.clock.advance(seconds=30)
        session_anchor = _legacy_anchor_node(
            self.engine, "session", "legacy-session", parent_anchor_id=scene_anchor_id
        )
        global_anchor = _legacy_anchor_node(self.engine, "global", "global")
        ide_anchor = _legacy_anchor_node(
            self.engine, "ide", HOST_SCOPE, parent_anchor_id=global_anchor.id
        )
        # old non-canonical global stays as-is (never merged/deleted/guessed)
        legacy_global = _legacy_anchor_node(self.engine, "global", "legacy-profile")
        # unparsable anchor body -> warning skip, no guessed binding
        broken_anchor = _legacy_anchor_node(
            self.engine, "session", "broken-body", body="not-json"
        )
        # scene B already has a conflicting derived binding (wrong scope): never overwritten
        scene_b = self.engine.scenes.bind_workspace(
            WORKSPACE_B, context(self.engine, "op:legacy-scene-b", user_actor())
        )
        policy = self.policy()
        scene_b_node = self.engine.nodes.get(scene_b.scene_anchor_id)
        policy._bindings.upsert(
            anchor_id_value=scene_b.scene_anchor_id,
            anchor_kind="scene",
            scope_key="D:/KnowU-Fixtures/Other",
            parent_anchor_id=None,
            last_activated_at="2026-12-30T00:00:00.000Z",
            created_at=scene_b_node.created_at,
        )
        self.set_params(**{"anchor.create_rate_per_day": 1})
        nodes_before = self.engine.nodes.count()
        statuses_before = {node.id: node.status for node in self.engine.nodes.list()}

        summary = policy.reconcile_anchor_bindings()
        self.assertTrue(summary["ok"])
        # never creates nodes, never changes node status, never archives/deletes
        self.assertEqual(self.engine.nodes.count(), nodes_before)
        self.assertEqual(
            {node.id: node.status for node in self.engine.nodes.list()}, statuses_before
        )
        self.assertEqual(summary["bindings_created"], 5)  # scene A, session, global, ide, legacy global
        self.assertEqual(summary["bindings_conflict"], 1)
        self.assertEqual(summary["bindings_skipped"], 1)
        self.assertEqual(summary["edges_created"], 2)  # session->scene, ide->global
        self.assertEqual(summary["edges_existing"], 0)
        # binding created_at is the original node created_at (not "today")
        for anchor_id_value in (
            scene_anchor_id,
            session_anchor.id,
            global_anchor.id,
            ide_anchor.id,
            legacy_global.id,
        ):
            node = self.engine.nodes.get(anchor_id_value)
            binding = policy.get_binding(anchor_id_value)
            self.assertIsNotNone(binding)
            self.assertEqual(binding["created_at"], node.created_at)
        self.assertEqual(
            policy.get_binding(scene_anchor_id)["scope_key"],
            normalize_workspace_path(WORKSPACE_A),
        )
        self.assertEqual(
            policy.get_binding(session_anchor.id)["parent_anchor_id"], scene_anchor_id
        )
        self.assertEqual(policy.get_binding(global_anchor.id)["scope_key"], "global")
        self.assertIsNone(policy.get_binding(global_anchor.id)["parent_anchor_id"])
        self.assertEqual(policy.get_binding(ide_anchor.id)["parent_anchor_id"], global_anchor.id)
        self.assertEqual(policy.get_binding(legacy_global.id)["scope_key"], "legacy-profile")
        self.assertIsNone(policy.get_binding(broken_anchor.id))
        # conflicting binding untouched; warning recorded
        self.assertEqual(
            policy.get_binding(scene_b.scene_anchor_id)["scope_key"], "D:/KnowU-Fixtures/Other"
        )
        warning_kinds = [warning["kind"] for warning in summary["warnings"]]
        self.assertIn("anchor_binding_conflict", warning_kinds)
        self.assertIn("anchor_reconcile_skipped", warning_kinds)
        # reconcile never counts as new creation: no threshold warnings, no archive audit
        audit = policy.audit_records()
        self.assertFalse(any(a["kind"] == "anchor_create_threshold_warning" for a in audit))
        self.assertFalse(any(a["kind"] == "anchor_archived_lru" for a in audit))
        # parent edges carry program evidence; approved structural edges only
        structural = self.engine.edges.list(edge_type="structural", status="active")
        self.assertEqual(
            {(edge.src_id, edge.dst_id) for edge in structural},
            {
                (session_anchor.id, scene_anchor_id),
                (ide_anchor.id, global_anchor.id),
            },
        )
        self.assertEqual(len(structural), 2)
        for edge in structural:
            self.assertEqual(
                [dict(item) for item in edge.evidence],
                program_anchor_bind_evidence(edge.src_id, edge.dst_id),
            )
            self.assertEqual(edge.created_by, "program:anchor-policy")
            self.assertIsNone(self.engine.edges.get_snapshot(edge.id))

        # second run: zero new bindings/edges, no node/status change
        again = policy.reconcile_anchor_bindings()
        self.assertEqual(again["bindings_created"], 0)
        self.assertEqual(again["edges_created"], 0)
        self.assertEqual(again["edges_existing"], 2)
        self.assertEqual(self.engine.nodes.count(), nodes_before)
        self.assertEqual(
            {node.id: node.status for node in self.engine.nodes.list()}, statuses_before
        )
        self.assertEqual(len(policy.list_bindings()), 6)  # 5 created + 1 conflicting existing

    def test_reconcile_does_not_invent_host_anchors_but_first_query_creates_them(self):
        scene = self.engine.scenes.bind_workspace(
            WORKSPACE_A, context(self.engine, "op:legacy-only-scene", user_actor())
        )
        self.clock.advance(seconds=60)
        session_anchor = _legacy_anchor_node(
            self.engine, "session", "old-session", parent_anchor_id=scene.scene_anchor_id
        )
        policy = self.policy()
        self.set_params(**{"anchor.create_rate_per_day": 1})
        nodes_before = self.engine.nodes.count()
        statuses_before = {node.id: node.status for node in self.engine.nodes.list()}
        summary = policy.reconcile_anchor_bindings()
        self.assertEqual(summary["bindings_created"], 2)
        self.assertEqual(summary["edges_created"], 1)
        self.assertEqual(self.engine.nodes.count(), nodes_before)
        self.assertEqual(
            {node.id: node.status for node in self.engine.nodes.list()}, statuses_before
        )
        # reconcile does not batch-create historical IDE/global anchors
        self.assertEqual(
            [n for n in self.engine.nodes.list() if n.id.startswith("anchor:v1:ide:")], []
        )
        self.assertEqual(
            [n for n in self.engine.nodes.list() if n.id.startswith("anchor:v1:global:")], []
        )
        self.assertFalse(
            any(
                a["kind"] == "anchor_create_threshold_warning"
                for a in policy.audit_records()
            )
        )

        # first normal host-identified query lazily creates canonical global + current IDE
        self.clock.advance(seconds=86400)  # next UTC day
        result = policy.safe_ensure_host_anchors(
            HOST_KIND, HOST_INSTANCE, scene_id=scene.scene_id
        )
        self.assertTrue(result["global"]["created"])
        self.assertTrue(result["ide"]["created"])
        self.assertEqual(result["global"]["anchor_id"], CANONICAL_GLOBAL_ID)
        self.assertEqual(result["ide"]["parent_anchor_id"], CANONICAL_GLOBAL_ID)
        self.assertEqual(
            len([n for n in self.engine.nodes.list() if n.id.startswith("anchor:v1:global:")]),
            1,
        )
        self.assertEqual(
            len([n for n in self.engine.nodes.list() if n.id.startswith("anchor:v1:ide:")]), 1
        )
        # the legacy session anchor was reused, not duplicated
        self.assertEqual(
            len([n for n in self.engine.nodes.list() if n.id.startswith("anchor:v1:session:")]), 1
        )
        again = policy.reconcile_anchor_bindings()
        self.assertEqual(again["bindings_created"], 0)
        self.assertEqual(again["edges_created"], 0)
        self.assertEqual(again["edges_existing"], 2)
        self.assertEqual(
            len(policy.list_bindings(kind="session")), 1
        )
        self.assertEqual(policy.get_binding(session_anchor.id)["parent_anchor_id"], scene.scene_anchor_id)


class AnchorExclusionAndStatisticsTests(AnchorHostPolicyTestBase):
    def test_auto_anchors_excluded_from_knowledge_filter_and_counted_in_status(self):
        policy = self.policy()
        scene = policy.ensure_scene_anchor(WORKSPACE_A)
        host = policy.safe_ensure_host_anchors(
            HOST_KIND, HOST_INSTANCE, scene_id=scene["scene_id"]
        )
        session = policy.ensure_session_anchor("s-status", scene_id=scene["scene_id"])
        knowledge = make_node(
            self.engine,
            title="普通知识甲",
            body="普通知识正文甲",
            scene_id=scene["scene_id"],
            type="事实",
        )
        anchor_ids = [
            scene["anchor_id"],
            session["anchor_id"],
            host["global"]["anchor_id"],
            host["ide"]["anchor_id"],
        ]
        self.assertTrue(all(is_anchor_id(anchor_id_value) for anchor_id_value in anchor_ids))
        kinds = {anchor_id_value.split(":")[2] for anchor_id_value in anchor_ids}
        self.assertEqual(kinds, {"scene", "session", "ide", "global"})

        tools = MemoryTools(self.engine, None, user_actor(), self.root / "data", self.store, None)
        status = tools.memory_status(
            {"scene_id": scene["scene_id"], "__scene_scope": [scene["scene_id"]]}
        )
        # anchor_count counts all four kinds; knowledge counts exclude anchors
        self.assertEqual(status["anchor_count"], 4)
        self.assertEqual(status["anchor_nodes"], 4)
        self.assertEqual(status["card_count"], 1)
        self.assertEqual(status["knowledge_nodes"], 1)
        self.assertEqual(status["card_count"] + status["anchor_count"], status["active_total"])
        self.assertEqual(status["active_total"], 5)
        self.assertEqual(status["type_counts"], {"事实": 1})
        self.assertFalse(any(key.startswith("anchor:v1:") for key in status["type_counts"]))

        # candidate/injection ids exclude all four anchor kinds via the prefix filter
        active_ids = [
            node.id
            for node in self.engine.nodes.list(
                effective_status="active", scene_id=scene["scene_id"]
            )
        ]
        self.assertEqual(len(active_ids), 5)
        filtered = filter_knowledge_node_ids(active_ids, anchor_exclusion_enabled=True)
        self.assertEqual(filtered, (knowledge.id,))
        self.assertFalse(any(item.startswith("anchor:v1:") for item in filtered))
        self.assertEqual(
            stats_from_active_ids(filtered).to_dict(),
            {"knowledge_nodes": 1, "anchor_nodes": 0, "active_total": 1},
        )
        all_active = self.engine.nodes.list(
            effective_status="active", scene_id=scene["scene_id"]
        )
        stats = compute_status_stats(all_active)
        self.assertEqual(
            (stats.knowledge_nodes, stats.anchor_nodes, stats.active_total), (1, 4, 5)
        )

        # graph propagation keeps anchors: both parent edges stay active and directed
        structural = self.engine.edges.list(edge_type="structural", status="active")
        self.assertEqual(
            {(edge.src_id, edge.dst_id) for edge in structural},
            {
                (session["anchor_id"], scene["anchor_id"]),
                (host["ide"]["anchor_id"], host["global"]["anchor_id"]),
            },
        )
        # existing exclusion switch off returns all active ids (no new filtering branch)
        unfiltered = filter_knowledge_node_ids(active_ids, anchor_exclusion_enabled=False)
        self.assertEqual(len(unfiltered), 5)

    def test_legacy_non_canonical_global_counts_toward_global_capacity_and_can_be_archived(self):
        self.set_params(**{"anchor.max_per_global": 1, "anchor.create_rate_per_day": 1000})
        policy = self.policy()
        legacy = _legacy_anchor_node(self.engine, "global", "legacy-profile")
        self.clock.advance(seconds=1)
        policy.reconcile_anchor_bindings()
        self.assertEqual(policy.get_binding(legacy.id)["scope_key"], "legacy-profile")
        canonical = policy.ensure_global_anchor()
        # creating the canonical global over cap archives the legacy global (recoverable)
        self.assertEqual(canonical["anchor_id"], CANONICAL_GLOBAL_ID)
        self.assertEqual(canonical["evicted_anchor_ids"], [legacy.id])
        self.assertEqual(self.engine.nodes.get(legacy.id).status, "archived")
        self.assertEqual(self.engine.nodes.get(CANONICAL_GLOBAL_ID).status, "active")
        self.assertEqual(policy.get_binding(legacy.id)["scope_key"], "legacy-profile")
        self.assertEqual(len(policy.list_bindings(kind="global")), 2)
        restored = policy.restore_anchor(legacy.id)
        self.assertTrue(restored["restored"])
        self.assertEqual(self.engine.nodes.get(legacy.id).status, "active")
        self.assertEqual(policy.get_binding(legacy.id)["scope_key"], "legacy-profile")


if __name__ == "__main__":
    unittest.main()
