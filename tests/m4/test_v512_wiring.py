"""v5.1.2 W1 wiring tests over the real composition/EngineFacade (isolated temp roots)."""

from __future__ import annotations

import json
import os
import shutil
import tempfile
import unittest
import uuid
from pathlib import Path
from unittest import mock

from composition import CompositionEngineFacade, create_app
from m1_memory_core.retrieval.log_search import fingerprint_parameters_path
from m1_memory_core.storage import Actor, sha256_hex
from m2_memory_policy.anchor_policy import AnchorBindingStore, AnchorPolicyService
from m4_channels_hosts.bridge import DshHostReaderClient, host_reader_from_data_root
from m4_channels_hosts.mcp import (
    CallerContext,
    DangerousToolGate,
    ExposureRegistry,
    FeedbackLedger,
    FeedbackService,
    ToolCatalog,
    ToolDispatcher,
    ToolError,
    default_ledger_path,
)
from m4_channels_hosts.mcp.tools import _WRITE_SCENE_TOOLS
from tests.m4.test_engine_wiring import EngineWiringTestBase
from tests.m4_channels_hosts.support import free_port, test_caller

_REPO_ROOT = Path(__file__).resolve().parents[2]
_WORKSPACE_ROOT = _REPO_ROOT / ".knowu-test-workspaces"
_HOST_KIND = "dsh"
_HOST_INSTANCE = "00a37488931e1c48"


def _canonical_path(path: str | os.PathLike[str]) -> str:
    """Normalize platform path spelling (Windows 8.3 short names, case)."""
    return os.path.normcase(str(Path(path).resolve(strict=False)))


def _new_workspace(prefix: str) -> Path:
    _WORKSPACE_ROOT.mkdir(parents=True, exist_ok=True)
    path = _WORKSPACE_ROOT / f"{prefix}-{uuid.uuid4().hex}"
    path.mkdir(parents=True, exist_ok=True)
    return path


def _write_config(root: Path, *, overrides: dict | None = None, params_name: str = "parameters.json") -> Path:
    base = free_port()
    config = root / "app.json"
    config.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "data_root": "data",
                "parameters_file": params_name,
                "bank_file_name": "main.knowu.db",
                "bank_dir_pattern": "banks/{bank_id}",
                "archive_confirmation_ttl_seconds": 300.0,
            }
        ),
        encoding="utf-8",
    )
    effective = {
        "engine.port.start": base,
        "engine.port.end": base + 4,
        "search.semantic.enabled": False,
        "inject.source_allow": ["user_direct", "user_confirmed", "agent_inferred"],
    }
    effective.update(overrides or {})
    (root / params_name).write_text(
        json.dumps({"schema_version": 1, "overrides": effective}, ensure_ascii=False),
        encoding="utf-8",
    )
    return config


class _GatedHostReader:
    """Minimal HostOriginalReader double exposing the plugin capture gate."""

    def __init__(self, texts: dict | None = None, *, enabled: bool = True, generation: int = 7, cause=None):
        self.texts = dict(texts or {})
        self.enabled = enabled
        self.generation = generation
        self.cause = cause
        self.read_calls = 0

    def capture_state(self) -> dict:
        return {"enabled": self.enabled, "generation": self.generation, "cause": self.cause}

    def read_slice(self, pointer: dict) -> str:
        self.read_calls += 1
        key = (pointer["host"], pointer["session"], pointer["turn"])
        text = self.texts.get(key, "")
        offset = pointer["offset"]
        return text[offset["start"] : offset["end"]]


def _host_caller(workspace: Path, *, session: str, host_kind: str = _HOST_KIND, host_instance: str = _HOST_INSTANCE) -> CallerContext:
    base = test_caller(workspace, session=session)
    return CallerContext(
        agent_id=base.agent_id,
        session_id=base.session_id,
        workspace_roots=base.workspace_roots,
        current_workspace=base.current_workspace,
        host_kind=host_kind,
        host_instance=host_instance,
    )


class LogLayerWiringTests(EngineWiringTestBase):
    def _descriptor(self, *, enabled: bool = True, generation: int = 3) -> Path:
        path = self.app.config.data_root / "connect" / "host-reader.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            json.dumps(
                {
                    "url": "http://127.0.0.1:9/",
                    "token": "w1-test-token",
                    "originals": {"enabled": enabled, "generation": generation, "cause": None},
                }
            ),
            encoding="utf-8",
        )
        return path

    def test_status_sync_purge_delegate_with_fingerprint_and_shared_reader(self) -> None:
        text = "宿主原文日志切片 v512-wiring"
        reader = _GatedHostReader({("dsh", "log-sess", "1"): text}, enabled=True, generation=7)
        facade = CompositionEngineFacade(self.app, host_reader=reader)

        service = facade._log_tools.service
        self.assertIsNotNone(service)
        self.assertIs(service._host_reader, reader)
        self.assertIs(facade._retrieval._reference._host_reader, reader)
        self.assertIs(facade._provenance_tools._service._host_reader, reader)

        status = facade.log_layer_status_view()
        self.assertTrue(status["enabled"])
        self.assertTrue(status["available"])
        self.assertEqual(status["host"], "dsh")
        self.assertEqual(status["generation"], 7)
        self.assertTrue(status["host_reader_ready"])
        self.assertEqual(status["index"]["schema_version"], 2)
        self.assertEqual(status["index"]["path_kind"], "bank_derived")
        self.assertNotIn("legacy_source", status)

        fingerprint = fingerprint_parameters_path(self.app.parameters.source_path)
        confirmed = facade.log_layer_status_view(candidate_parameters_fingerprint=fingerprint)
        self.assertEqual(confirmed["legacy_source"], {"parameters_file_confirmed": True})
        wrong = facade.log_layer_status_view(candidate_parameters_fingerprint="0" * 64)
        self.assertEqual(wrong["legacy_source"], {"parameters_file_confirmed": False})
        absent = facade.log_layer_status_view()
        self.assertNotIn("legacy_source", absent)

        pointer = {
            "host": "dsh",
            "session": "log-sess",
            "turn": "1",
            "offset": {"start": 0, "end": len(text)},
            "sha256": sha256_hex(text),
        }
        synced = facade.sync_log_turns(
            host="dsh",
            generation=7,
            session="log-sess",
            cwd=str(self.workspace),
            turns=[{"turn": "1", "ts": 1700000000.0, "pointers": [pointer]}],
        )
        self.assertTrue(synced["ok"])
        self.assertEqual(synced["host"], "dsh")
        self.assertEqual(synced["session"], "log-sess")
        self.assertEqual(synced["scene_id"], self.scene_id)
        self.assertEqual(synced["turns"][0]["status"], "indexed")
        self.assertEqual(synced["turns"][0]["failed"], [])
        self.assertGreaterEqual(reader.read_calls, 1)

        after_sync = facade.log_layer_status_view()
        self.assertEqual(after_sync["index"]["turns"], 1)
        self.assertEqual(after_sync["index"]["sessions"], 1)
        self.assertEqual(after_sync["index"]["segments"], 1)

        purged = facade.purge_log_session(host="dsh", session="log-sess")
        self.assertTrue(purged["ok"])
        self.assertEqual(purged["session"], "log-sess")
        self.assertEqual(purged["removed_turns"], 1)
        self.assertGreaterEqual(purged["removed_segments"], 1)
        again = facade.purge_log_session(host="dsh", session="log-sess")
        self.assertEqual(again["removed_turns"], 0)
        after_purge = facade.log_layer_status_view()
        self.assertEqual(after_purge["index"]["turns"], 0)
        self.assertEqual(after_purge["index"]["sessions"], 0)

        reader.enabled = False
        reader.cause = "user"
        closed = facade.log_layer_status_view()
        self.assertFalse(closed["enabled"])
        self.assertEqual(closed["reason"], "log_layer_disabled")
        self.assertEqual(closed["disabled_cause"], "user")

    def test_status_uses_real_dsh_host_reader_client_gate(self) -> None:
        self._descriptor(enabled=True, generation=3)
        reader = host_reader_from_data_root(self.app.config.data_root, timeout_ms=1000)
        self.assertIsInstance(reader, DshHostReaderClient)
        facade = CompositionEngineFacade(self.app, host_reader=reader)

        service = facade._log_tools.service
        self.assertIs(service._host_reader, reader)
        self.assertIs(facade._retrieval._reference._host_reader, reader)
        status = facade.log_layer_status_view()
        self.assertTrue(status["enabled"])
        self.assertTrue(status["available"])
        self.assertTrue(status["host_reader_ready"])
        self.assertEqual(status["generation"], 3)
        self.assertIsNone(status["disabled_cause"])
        self.assertIsNone(status["reason"])

        self._descriptor(enabled=False, generation=3)
        closed = facade.log_layer_status_view()
        self.assertFalse(closed["enabled"])
        self.assertEqual(closed["reason"], "log_layer_disabled")


class LogParametersPathTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="knowu-v512-params-")
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.config_path = _write_config(self.root)

    def test_default_parameters_file_fingerprint_matches_engine_source_path(self) -> None:
        app = create_app(self.config_path)
        self.addCleanup(app.stop)
        facade = CompositionEngineFacade(app, host_reader=_GatedHostReader(generation=1))
        expected = self.root / "parameters.json"
        self.assertEqual(
            _canonical_path(app.parameters.source_path), _canonical_path(expected)
        )
        # Confirm the engine accepts the fingerprint of the file this test
        # actually created, and rejects a wrong fingerprint.
        fingerprint = fingerprint_parameters_path(expected)
        self.assertEqual(
            fingerprint, fingerprint_parameters_path(app.parameters.source_path)
        )
        confirmed = facade.log_layer_status_view(candidate_parameters_fingerprint=fingerprint)
        self.assertTrue(confirmed["legacy_source"]["parameters_file_confirmed"])
        wrong = facade.log_layer_status_view(candidate_parameters_fingerprint="f" * 64)
        self.assertFalse(wrong["legacy_source"]["parameters_file_confirmed"])
        self.assertNotIn("legacy_source", facade.log_layer_status_view())

    def test_environment_parameters_file_fingerprint_matches_engine_source_path(self) -> None:
        env_params = self.root / "env-parameters.json"
        env_params.write_text(
            json.dumps(
                {
                    "schema_version": 1,
                    "overrides": {
                        "search.semantic.enabled": False,
                        "inject.source_allow": [
                            "user_direct",
                            "user_confirmed",
                            "agent_inferred",
                        ],
                    },
                }
            ),
            encoding="utf-8",
        )
        with mock.patch.dict(os.environ, {"KNOWU_PARAMETERS_FILE": str(env_params)}):
            app = create_app(self.config_path)
            self.addCleanup(app.stop)
            facade = CompositionEngineFacade(app, host_reader=_GatedHostReader(generation=2))
            self.assertEqual(
                _canonical_path(app.parameters.source_path),
                _canonical_path(env_params),
            )
            env_fingerprint = fingerprint_parameters_path(app.parameters.source_path)
            self.assertEqual(
                env_fingerprint,
                fingerprint_parameters_path(env_params),
            )
            status = facade.log_layer_status_view(
                candidate_parameters_fingerprint=env_fingerprint
            )
            self.assertTrue(status["legacy_source"]["parameters_file_confirmed"])
            default_fingerprint = fingerprint_parameters_path(self.root / "parameters.json")
            self.assertNotEqual(env_fingerprint, default_fingerprint)
            stale = facade.log_layer_status_view(
                candidate_parameters_fingerprint=default_fingerprint
            )
            self.assertFalse(stale["legacy_source"]["parameters_file_confirmed"])


class HostAnchorWiringTests(EngineWiringTestBase):
    def test_query_with_trusted_host_identity_auto_creates_global_then_ide(self) -> None:
        caller = _host_caller(self.workspace, session="anchor-host-session")
        is_error, hit = self.rpc.call("query_memory", {"query": "hostanchor"}, caller=caller)
        self.assertFalse(is_error, hit)

        policy = self.facade._anchor_policy
        bindings = policy.list_bindings()
        global_bindings = [item for item in bindings if item["anchor_kind"] == "global"]
        ide_bindings = [item for item in bindings if item["anchor_kind"] == "ide"]
        self.assertEqual(len(global_bindings), 1)
        self.assertEqual(len(ide_bindings), 1)
        global_id = global_bindings[0]["anchor_id"]
        ide_id = ide_bindings[0]["anchor_id"]
        self.assertEqual(ide_bindings[0]["scope_key"], f"{_HOST_KIND}:{_HOST_INSTANCE}")
        self.assertEqual(ide_bindings[0]["parent_anchor_id"], global_id)
        engine = self.facade.engine
        global_node = engine.nodes.get(global_id)
        ide_node = engine.nodes.get(ide_id)
        self.assertIsNotNone(global_node)
        self.assertIsNotNone(ide_node)
        self.assertEqual(global_node.status, "active")
        self.assertEqual(ide_node.status, "active")
        self.assertEqual(global_node.scene_id, self.scene_id)
        self.assertEqual(ide_node.scene_id, self.scene_id)
        edges = engine.edges.list(
            edge_type="structural", status="active", src_id=ide_id, dst_id=global_id
        )
        self.assertEqual(len(edges), 1)

        before = (len(policy.list_bindings(kind="global")), len(policy.list_bindings(kind="ide")))
        plain = test_caller(self.workspace, session="anchor-plain-session")
        is_error, plain_hit = self.rpc.call("query_memory", {"query": "hostanchor"}, caller=plain)
        self.assertFalse(is_error, plain_hit)
        after = (len(policy.list_bindings(kind="global")), len(policy.list_bindings(kind="ide")))
        self.assertEqual(before, after)


class HostAnchorSwitchTests(EngineWiringTestBase):
    overrides = {"anchor.host_auto_create_enabled": False}

    def test_host_auto_create_switch_blocks_then_hot_enables(self) -> None:
        caller = _host_caller(self.workspace, session="anchor-switch-off")
        is_error, hit = self.rpc.call("query_memory", {"query": "hostanchor"}, caller=caller)
        self.assertFalse(is_error, hit)
        policy = self.facade._anchor_policy
        self.assertEqual(policy.list_bindings(kind="global"), [])
        self.assertEqual(policy.list_bindings(kind="ide"), [])

        params_path = self.root / "parameters.json"
        document = json.loads(params_path.read_text(encoding="utf-8"))
        document["overrides"]["anchor.host_auto_create_enabled"] = True
        params_path.write_text(json.dumps(document, ensure_ascii=False), encoding="utf-8")
        self.app.parameters.reload()

        caller_on = _host_caller(self.workspace, session="anchor-switch-on")
        is_error, hit_on = self.rpc.call("query_memory", {"query": "hostanchor"}, caller=caller_on)
        self.assertFalse(is_error, hit_on)
        self.assertEqual(len(policy.list_bindings(kind="global")), 1)
        self.assertEqual(len(policy.list_bindings(kind="ide")), 1)
        ide = policy.list_bindings(kind="ide")[0]
        self.assertEqual(ide["parent_anchor_id"], policy.list_bindings(kind="global")[0]["anchor_id"])


class EnsureScenePolicyPathTests(EngineWiringTestBase):
    def test_temp_test_workspace_is_skipped_without_bypassing_policy(self) -> None:
        temp_dir = tempfile.TemporaryDirectory(prefix="knowu-w1-temp-ws-")
        self.addCleanup(temp_dir.cleanup)
        engine = self.facade.engine
        scenes_before = len(engine.scenes.list())
        nodes_before = engine.nodes.count()
        result = self.facade.ensure_scene(temp_dir.name)
        self.assertTrue(result.get("skipped"))
        self.assertEqual(result.get("skip_reason"), "temp_test_path")
        self.assertIsNone(result.get("scene_id"))
        self.assertEqual(len(engine.scenes.list()), scenes_before)
        self.assertEqual(engine.nodes.count(), nodes_before)

    def test_missing_policy_keeps_legacy_bind_fallback(self) -> None:
        workspace = _new_workspace("w1-no-policy")
        self.addCleanup(shutil.rmtree, workspace, True)
        engine = self.facade.engine
        scenes_before = len(engine.scenes.list())
        with mock.patch.object(self.facade, "_anchor_policy", None):
            result = self.facade.ensure_scene(str(workspace))
        self.assertTrue(result["scene_id"])
        self.assertEqual(len(engine.scenes.list()), scenes_before + 1)
        self.assertIsNotNone(engine.scenes.get(result["scene_id"]))


class ConceptPromotionWiringTests(EngineWiringTestBase):
    def _two_cards(self, prefix: str) -> list[str]:
        ids: list[str] = []
        for index, suffix in enumerate(("甲", "乙"), start=1):
            is_error, saved = self._save(
                title=f"{prefix}引用卡{suffix}",
                content=self.body + f" {prefix}-{index}",
                source_ref=f"ref:{prefix}:{index}",
            )
            self.assertFalse(is_error, saved)
            ids.append(saved["card_id"])
        return ids

    def test_promote_concept_in_handlers_and_direct_invoke_without_schema(self) -> None:
        self.assertIn("promote_concept", _WRITE_SCENE_TOOLS)
        self.assertIn("promote_concept", self.facade.handled_tools)
        self.assertTrue(callable(self.facade._handlers["promote_concept"]))
        cards = self._two_cards("直调升格")
        result = self.facade.invoke(
            "promote_concept",
            {
                "name": "直调概念",
                "scene_id": self.scene_id,
                "referenced_node_ids": cards,
            },
        )
        self.assertTrue(result["promoted"])
        self.assertEqual(result["edge_type"], "related")
        self.assertEqual(result["edges_written"], 2)
        node = self.facade.engine.nodes.get(result["node_id"])
        self.assertIsNotNone(node)
        self.assertEqual(node.scene_id, self.scene_id)

    def test_promote_concept_dispatcher_validates_schema_before_scene_injection(self) -> None:
        cards = self._two_cards("调度升格")
        document = json.loads(
            (_REPO_ROOT / "m4_channels_hosts" / "mcp" / "tool_specs.json").read_text(
                encoding="utf-8"
            )
        )
        if "promote_concept" not in {tool["name"] for tool in document["tools"]}:
            document["tools"].append(
                {
                    "name": "promote_concept",
                    "tier": "controlled-write",
                    "registration": "always",
                    "condition": None,
                    "alias_of": None,
                    "deprecated": False,
                    "summary": "W1 测试内存态 schema（不改 tool_specs.json）",
                    "when_to_use": "显式概念升格",
                    "when_not_to_use": "自动触发",
                    "confirmation_boundary": None,
                    "stable_core_sections": [],
                    "input": {
                        "type": "object",
                        "additionalProperties": False,
                        "properties": {
                            "name": {"type": "string", "minLength": 1},
                            "referenced_node_ids": {
                                "type": "array",
                                "items": {"type": "string", "minLength": 1},
                            },
                        },
                        "required": ["name"],
                    },
                    "output": {"type": "object"},
                }
            )
        catalog = ToolCatalog(document, self.app.parameters)
        exposures = ExposureRegistry(self.app.parameters)
        ledger_path = default_ledger_path(self.root / "dispatcher-ledger")
        feedback = FeedbackService(
            params=self.app.parameters,
            facade=self.facade,
            exposures=exposures,
            ledger=FeedbackLedger(ledger_path),
        )
        dispatcher = ToolDispatcher(
            catalog=catalog,
            facade=self.facade,
            feedback=feedback,
            exposures=exposures,
            gate=DangerousToolGate(),
        )
        caller = test_caller(self.workspace, session="promote-schema")
        with self.assertRaises(ToolError) as ctx:
            dispatcher.dispatch(
                "promote_concept",
                {"name": "注入概念", "scene_id": self.scene_id},
                session_id="promote-schema",
                caller=caller,
            )
        self.assertEqual(ctx.exception.code, "invalid_argument")

        result = dispatcher.dispatch(
            "promote_concept",
            {"name": "注入概念", "referenced_node_ids": cards},
            session_id="promote-schema",
            caller=caller,
        )
        self.assertTrue(result["promoted"])
        self.assertEqual(result["edge_type"], "related")
        self.assertEqual(result["edges_written"], 2)
        self.assertEqual(result["scene_id"], self.scene_id)
        node = self.facade.engine.nodes.get(result["node_id"])
        self.assertEqual(node.scene_id, self.scene_id)


class StartupMaintenanceWiringTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="knowu-v512-startup-")
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)

    def test_startup_reconciles_missing_scene_anchor_binding(self) -> None:
        config_path = _write_config(self.root)
        app = create_app(config_path)
        self.addCleanup(app.stop)
        workspace = _new_workspace("w1-reconcile")
        self.addCleanup(shutil.rmtree, workspace, True)
        engine = app.open_bank("main")
        ctx = engine.issue_context(
            operation_id=engine.id_factory.new("op"),
            actor=Actor("user", "user:w1-reconcile"),
        )
        scene = engine.scenes.bind_workspace(str(workspace), ctx)
        self.assertEqual(AnchorBindingStore(engine).list(), [])
        before_nodes = engine.nodes.count()

        facade = CompositionEngineFacade(app)
        bindings = facade._anchor_policy.list_bindings(kind="scene")
        self.assertEqual(len(bindings), 1)
        self.assertEqual(bindings[0]["anchor_id"], scene.scene_anchor_id)
        self.assertEqual(bindings[0]["scope_key"], scene.workspace_path)
        self.assertEqual(engine.nodes.count(), before_nodes)

    def test_startup_migrates_legacy_anchor_overflow_once(self) -> None:
        config_path = _write_config(
            self.root, overrides={"anchor.overflow_policy": "reject_new"}
        )
        app = create_app(config_path)
        self.addCleanup(app.stop)
        params_path = self.root / "parameters.json"
        original_bytes = params_path.read_bytes()
        before = json.loads(original_bytes.decode("utf-8"))
        self.assertEqual(before["overrides"]["anchor.overflow_policy"], "reject_new")
        self.assertEqual(app.parameters.get("anchor.overflow_policy"), "archive_lru")

        facade = CompositionEngineFacade(app)
        self.assertIsNotNone(facade)
        after = json.loads(params_path.read_text(encoding="utf-8"))
        self.assertEqual(after["overrides"]["anchor.overflow_policy"], "archive_lru")
        self.assertEqual(app.parameters.get("anchor.overflow_policy"), "archive_lru")
        backups = list(self.root.glob("parameters.json.bak_knowu_*"))
        self.assertEqual(len(backups), 1)
        self.assertEqual(backups[0].read_bytes(), original_bytes)
        audit_path = app.config.data_root / "connect" / "settings-audit.jsonl"
        audit_lines = [
            json.loads(line)
            for line in audit_path.read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]
        self.assertTrue(
            any(
                item.get("action") == "migrate:legacy"
                and item.get("result") == "applied"
                and item.get("old") == "reject_new"
                and item.get("new") == "archive_lru"
                for item in audit_lines
            )
        )

        CompositionEngineFacade(app)
        self.assertEqual(len(list(self.root.glob("parameters.json.bak_knowu_*"))), 1)

    def test_startup_maintenance_failures_do_not_block_facade(self) -> None:
        config_path = _write_config(self.root)
        app = create_app(config_path)
        self.addCleanup(app.stop)
        with (
            mock.patch(
                "composition.engine.migrate_legacy_anchor_overflow",
                side_effect=RuntimeError("boom-migrate"),
            ) as migrate,
            mock.patch.object(
                AnchorPolicyService,
                "reconcile_anchor_bindings",
                side_effect=RuntimeError("boom-reconcile"),
            ) as reconcile,
        ):
            facade = CompositionEngineFacade(app)
        self.assertIsNotNone(facade)
        migrate.assert_called_once()
        reconcile.assert_called_once()
        listing = facade.invoke("list_scenes", {})
        self.assertIn("projects", listing)
        self.assertTrue(callable(facade.invoke))


if __name__ == "__main__":
    unittest.main()
