import contextlib
import io
import json
import os
import shutil
import tempfile
import threading
import unittest
from dataclasses import replace
from datetime import datetime
from pathlib import Path
import uuid

from m2_memory_policy.parameters import ParameterStore
from m4_channels_hosts.http import InternalTokenStore, build_http_application
from m4_channels_hosts.loopback import LoopbackEndpoint
from m4_channels_hosts.runtime import (
    EngineState,
    HttpResponse,
    RuntimeServer,
    RuntimeStatus,
    WarmupState,
    write_port_file_atomic,
)
from m4_channels_hosts.selfcheck import (
    DshHostProbe,
    HostState,
    SelfcheckSettings,
    evaluate_selfcheck,
    run_selfcheck,
    write_selfcheck_report,
)
from m4_channels_hosts.selfcheck import cli as selfcheck_cli
from m4_channels_hosts.selfcheck.checks import CONTRACT_VERSION, SCHEMA_VERSION
from tests.m4_channels_hosts.support import build_dispatcher, free_port, write_parameters


class SelfcheckTestBase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="knowu-selfcheck-")
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        workspace_root = Path(__file__).resolve().parents[2] / ".knowu-test-workspaces"
        workspace_root.mkdir(parents=True, exist_ok=True)
        self.probe_workspace = workspace_root / f"selfcheck-{uuid.uuid4().hex}"
        self.probe_workspace.mkdir(parents=True, exist_ok=True)
        self._previous_probe_workspace = os.environ.get("KNOWU_SELFCHECK_WORKSPACE")
        os.environ["KNOWU_SELFCHECK_WORKSPACE"] = str(self.probe_workspace)
        self.addCleanup(self._restore_probe_workspace)
        self.dispatcher, self.fake, _dispatcher_params, _ledger = build_dispatcher(self.root / "stack")
        self.status = RuntimeStatus()
        self.token_store = InternalTokenStore(self.root / "internal_token")
        self.app = build_http_application(
            dispatcher=self.dispatcher, status=self.status, token_store=self.token_store
        )
        self.app.prepare()
        base = free_port()
        self.server = RuntimeServer(
            endpoint=LoopbackEndpoint("127.0.0.1", base, base + 4),
            port_file=self.root / "engine_port",
            handler=self.app.handle,
            status=self.status,
        )
        self.port = self.server.start()
        self.addCleanup(self.server.stop)
        self.params_path = write_parameters(
            self.root / "selfcheck_params",
            {
                "selfcheck.step_timeout_ms": 800,
                "engine.connect_timeout_ms": 200,
                "engine.request_timeout_ms": 500,
            },
        )
        self.params = ParameterStore(self.params_path)
        self.settings = SelfcheckSettings.from_parameters(self.params, self.root)
        self.active_host = HostState("dsh", installed=True, configured=True)

    def _restore_probe_workspace(self):
        if self._previous_probe_workspace is None:
            os.environ.pop("KNOWU_SELFCHECK_WORKSPACE", None)
        else:
            os.environ["KNOWU_SELFCHECK_WORKSPACE"] = self._previous_probe_workspace
        shutil.rmtree(self.probe_workspace, ignore_errors=True)

    def _assert_check_shape(self, check):
        for field in ("layer", "name", "status", "checked_at", "duration_ms", "reason_code", "message", "hint"):
            self.assertIn(field, check)
        self.assertIn(check["layer"], ("L1", "L2", "L3"))
        self.assertIn(check["status"], ("ok", "degraded", "absent", "skipped"))
        self.assertIsInstance(check["duration_ms"], int)
        self.assertGreaterEqual(check["duration_ms"], 0)
        datetime.fromisoformat(check["checked_at"].replace("Z", "+00:00"))
        if check["status"] != "ok":
            self.assertTrue(check["hint"])
        self.assertNotIn(check["reason_code"], ("unknown", ""))


class SelfcheckHappyAndDegradedTests(SelfcheckTestBase):
    def test_ok_only_when_l1_l2_l3_pass_and_model_ready(self):
        self.status.set_warmup(WarmupState.READY)
        calls_before = len(self.fake.calls)
        report = evaluate_selfcheck(self.settings, hosts=[self.active_host])
        self.assertEqual(report["schema_version"], SCHEMA_VERSION)
        self.assertEqual(report["contract_version"], CONTRACT_VERSION)
        self.assertEqual(report["status"], "ok")
        self.assertEqual(report["reasons"], [])
        self.assertEqual(report["engine"], {"state": "running", "port": self.port, "model_ready": True, "warmup": "ready"})
        host = report["hosts"][0]
        self.assertEqual(host["host"], "dsh")
        self.assertTrue(host["installed"])
        self.assertTrue(host["configured"])
        self.assertEqual(host["status"], "ok")
        self.assertEqual(host["reasons"], [])
        self.assertEqual([check["layer"] for check in host["checks"]], ["L1", "L2", "L3"])
        self.assertEqual([check["name"] for check in host["checks"]], ["port_reachable", "protocol_handshake", "capability_probe"])
        for check in host["checks"]:
            self._assert_check_shape(check)
            self.assertEqual(check["status"], "ok")
            self.assertEqual(check["reason_code"], "ok")
        # L3 executed a read-only query probe; no write / feedback happened
        new_calls = self.fake.calls[calls_before:]
        self.assertEqual([call[0] for call in new_calls], ["query"])
        self.assertEqual(new_calls[0][1]["query"], "knowu-selfcheck")
        self.assertEqual(self.fake.feedback_events, [])

    def test_warming_and_failed_models_are_degraded_never_ok(self):
        warming = evaluate_selfcheck(self.settings, hosts=[self.active_host])
        self.assertEqual(warming["status"], "degraded")
        self.assertEqual(warming["engine"]["state"], "running")
        self.assertEqual(warming["engine"]["warmup"], "warming")
        self.assertFalse(warming["engine"]["model_ready"])
        checks = warming["hosts"][0]["checks"]
        self.assertEqual([c["status"] for c in checks], ["ok", "ok", "degraded"])
        self.assertEqual(checks[2]["reason_code"], "model_warming")
        self.assertTrue(warming["reasons"])
        self.assertEqual(warming["reasons"][0]["code"], "model_warming")
        self.assertTrue(warming["reasons"][0]["hint"])
        self.status.set_warmup(WarmupState.FAILED)
        failed = evaluate_selfcheck(self.settings, hosts=[self.active_host])
        self.assertEqual(failed["status"], "degraded")
        self.assertEqual(failed["engine"]["warmup"], "failed")
        self.assertFalse(failed["engine"]["model_ready"])
        self.assertEqual(failed["hosts"][0]["checks"][2]["reason_code"], "model_failed")
        self.assertEqual(failed["hosts"][0]["status"], "degraded")

    def test_engine_state_not_running_is_degraded_even_if_health_claims_ready(self):
        self.status.set_warmup(WarmupState.READY)
        self.status.set_engine_state(EngineState.RESTARTING)
        report = evaluate_selfcheck(self.settings, hosts=[self.active_host])
        self.assertEqual(report["status"], "degraded")
        self.assertEqual(report["engine"]["state"], "restarting")
        self.assertTrue(report["engine"]["model_ready"])
        self.assertEqual(report["hosts"][0]["checks"][2]["reason_code"], "engine_restarting")
        self.status.set_engine_state(EngineState.UNAVAILABLE)
        report2 = evaluate_selfcheck(self.settings, hosts=[self.active_host])
        self.assertEqual(report2["status"], "degraded")
        self.assertEqual(report2["hosts"][0]["checks"][2]["reason_code"], "engine_unavailable")

    def test_absent_and_workspace_scoped_states(self):
        calls_before = len(self.fake.calls)
        not_installed = evaluate_selfcheck(self.settings, hosts=[HostState("dsh", installed=False, configured=False)])
        self.assertEqual(not_installed["status"], "absent")
        host = not_installed["hosts"][0]
        self.assertEqual(host["status"], "absent")
        self.assertTrue(all(check["status"] == "absent" for check in host["checks"]))
        self.assertTrue(all(check["reason_code"] == "not_installed" for check in host["checks"]))
        self.assertTrue(not_installed["reasons"])
        self.assertEqual(not_installed["reasons"][0]["code"], "not_installed")
        for check in host["checks"]:
            self._assert_check_shape(check)
        not_configured = evaluate_selfcheck(self.settings, hosts=[HostState("dsh", installed=True, configured=False)])
        self.assertEqual(not_configured["status"], "absent")
        self.assertEqual(not_configured["reasons"][0]["code"], "not_configured")
        scoped = evaluate_selfcheck(
            self.settings, hosts=[HostState("dsh", installed=True, configured=True, workspace_scoped=True)]
        )
        self.assertEqual(scoped["status"], "workspace-scoped")
        self.assertEqual(scoped["hosts"][0]["status"], "workspace-scoped")
        self.assertEqual(scoped["reasons"][0]["code"], "workspace_scoped_only")
        # absent hosts do not trigger engine probes
        self.assertEqual(len(self.fake.calls), calls_before)

    def test_run_selfcheck_writes_file_and_exit_codes(self):
        self.status.set_warmup(WarmupState.READY)
        report, exit_code, error_message = run_selfcheck(self.settings, self.params, hosts=[self.active_host])
        self.assertEqual(exit_code, 0)
        self.assertIsNone(error_message)
        stored = json.loads(self.settings.selfcheck_file.read_text(encoding="utf-8"))
        self.assertEqual(stored, report)
        self.assertEqual(stored["status"], "ok")
        self.assertEqual(self.settings.selfcheck_file, self.root / "connect" / "selfcheck.json")
        self.status.set_warmup(WarmupState.WARMING)
        report, exit_code, _ = run_selfcheck(self.settings, self.params, hosts=[self.active_host])
        self.assertEqual(report["status"], "degraded")
        self.assertEqual(exit_code, 0)  # default: degraded still exits 0 for orchestration
        hard_settings = replace(self.settings, hard_fail=True)
        report, exit_code, _ = run_selfcheck(hard_settings, self.params, hosts=[self.active_host])
        self.assertEqual(exit_code, 1)
        self.status.set_warmup(WarmupState.READY)
        report, exit_code, _ = run_selfcheck(hard_settings, self.params, hosts=[self.active_host])
        self.assertEqual(exit_code, 0)

    def test_write_failure_returns_exit_2_and_never_fakes_success(self):
        self.status.set_warmup(WarmupState.READY)
        blocked_dir = self.root / "connect" / "selfcheck.json"
        blocked_dir.mkdir(parents=True, exist_ok=True)  # target is a directory -> write fails
        settings = replace(self.settings, selfcheck_file=blocked_dir)
        report, exit_code, error_message = run_selfcheck(settings, self.params, hosts=[self.active_host])
        self.assertEqual(exit_code, 2)
        self.assertEqual(report["status"], "ok")
        self.assertIsNotNone(error_message)
        self.assertIn("selfcheck_write_failed", "selfcheck_write_failed " + error_message)
        self.assertIn("<selfcheck_file>", error_message)
        self.assertNotIn(str(self.root), error_message)


class SelfcheckLayerFailureTests(SelfcheckTestBase):
    def test_l1_missing_invalid_and_refused(self):
        missing = replace(self.settings, port_file=self.root / "no_such_port_file")
        report = evaluate_selfcheck(missing, hosts=[self.active_host])
        self.assertEqual(report["status"], "degraded")
        checks = report["hosts"][0]["checks"]
        self.assertEqual(checks[0]["reason_code"], "port_file_missing")
        self.assertEqual(checks[1]["status"], "skipped")
        self.assertEqual(checks[1]["reason_code"], "blocked_by_L1")
        self.assertEqual(checks[2]["status"], "skipped")
        self.assertEqual(checks[2]["reason_code"], "blocked_by_L1")
        self.assertEqual(report["engine"]["port"], None)
        self.assertFalse(report["engine"]["model_ready"])
        self.assertNotIn(str(self.root), json.dumps(report, ensure_ascii=False))
        invalid = replace(self.settings, port_file=self.root / "invalid_port_file")
        invalid.port_file.write_text("not-a-port", encoding="ascii")
        report_invalid = evaluate_selfcheck(invalid, hosts=[self.active_host])
        self.assertEqual(report_invalid["hosts"][0]["checks"][0]["reason_code"], "port_file_invalid")
        refused = replace(self.settings, port_file=self.root / "refused_port_file")
        unused_port = free_port()
        write_port_file_atomic(refused.port_file, unused_port)
        refused_slow = replace(refused, step_timeout_ms=3000)
        report_refused = evaluate_selfcheck(refused_slow, hosts=[self.active_host])
        self.assertEqual(report_refused["hosts"][0]["checks"][0]["reason_code"], "tcp_refused")
        self.assertEqual(report_refused["hosts"][0]["checks"][1]["reason_code"], "blocked_by_L1")
        self.assertEqual(report_refused["engine"]["state"], "unavailable")

    def _fault_server(self, handler):
        base = free_port()
        port_file = self.root / f"fault_port_{base}"
        server = RuntimeServer(
            endpoint=LoopbackEndpoint("127.0.0.1", base, base + 2),
            port_file=port_file,
            handler=handler,
            status=RuntimeStatus(),
        )
        server.start()
        self.addCleanup(server.stop)
        return replace(self.settings, port_file=port_file)

    def test_l2_http_status_invalid_json_and_protocol_mismatch(self):
        settings_500 = self._fault_server(
            lambda request: HttpResponse.json(500, {"status": "error"}, headers={"Content-Type": "application/json"})
        )
        report = evaluate_selfcheck(settings_500, hosts=[self.active_host])
        checks = report["hosts"][0]["checks"]
        self.assertEqual(checks[0]["status"], "ok")
        self.assertEqual(checks[1]["status"], "degraded")
        self.assertEqual(checks[1]["reason_code"], "health_http_status")
        self.assertIn("500", checks[1]["message"])
        self.assertEqual(checks[2]["reason_code"], "blocked_by_L2")
        self.assertEqual(report["status"], "degraded")
        settings_bad_json = self._fault_server(
            lambda request: HttpResponse(status=200, body=b"not-json", headers={"Content-Type": "application/json"})
        )
        report_bad = evaluate_selfcheck(settings_bad_json, hosts=[self.active_host])
        self.assertEqual(report_bad["hosts"][0]["checks"][1]["reason_code"], "health_invalid_json")
        good_payload = {
            "status": "ok",
            "model_ready": False,
            "warmup": "warming",
            "embedder": {"state": "warming"},
            "port": 1,
            "engine_state": "starting",
            "protocol_version": 1,
        }
        settings_missing = self._fault_server(lambda request: HttpResponse.json(200, {"status": "ok"}))
        report_missing = evaluate_selfcheck(settings_missing, hosts=[self.active_host])
        self.assertEqual(report_missing["hosts"][0]["checks"][1]["reason_code"], "health_invalid_json")
        mismatch_payload = dict(good_payload, protocol_version=2)
        settings_mismatch = self._fault_server(lambda request: HttpResponse.json(200, mismatch_payload))
        report_mismatch = evaluate_selfcheck(settings_mismatch, hosts=[self.active_host])
        self.assertEqual(report_mismatch["hosts"][0]["checks"][1]["reason_code"], "protocol_version_mismatch")
        self.assertTrue(report_mismatch["hosts"][0]["checks"][1]["hint"])

    def test_mcp_handshake_mode_compares_tool_surface(self):
        mcp_params_path = write_parameters(
            self.root / "mcp_params",
            {"selfcheck.handshake": "mcp", "selfcheck.step_timeout_ms": 800},
        )
        mcp_params = ParameterStore(mcp_params_path)
        mcp_settings = SelfcheckSettings.from_parameters(mcp_params, self.root)
        self.status.set_warmup(WarmupState.READY)
        from m4_channels_hosts.mcp import ToolCatalog

        expected = ToolCatalog.load(mcp_params).list_tools()
        report, exit_code, _ = run_selfcheck(
            mcp_settings, mcp_params, hosts=[self.active_host], write=True
        )
        self.assertEqual(report["status"], "ok")
        self.assertEqual(exit_code, 0)
        # mutate expected surface -> L2 must fail with mcp_handshake_failed and skip L3
        mutated = list(expected) + [{"name": "phantom_tool", "description": "", "inputSchema": {}, "outputSchema": {}}]
        report_mismatch = evaluate_selfcheck(mcp_settings, hosts=[self.active_host], expected_tools=mutated)
        checks = report_mismatch["hosts"][0]["checks"]
        self.assertEqual(checks[0]["status"], "ok")
        self.assertEqual(checks[1]["status"], "degraded")
        self.assertEqual(checks[1]["reason_code"], "mcp_handshake_failed")
        self.assertIn("工具集合不一致", checks[1]["message"])
        self.assertEqual(checks[2]["reason_code"], "blocked_by_L2")
        self.assertEqual(report_mismatch["status"], "degraded")


class SelfcheckWriteAndCliTests(SelfcheckTestBase):
    def test_atomic_write_under_concurrent_writers(self):
        target = self.root / "connect" / "selfcheck.json"
        reports = [
            {"schema_version": 1, "contract_version": CONTRACT_VERSION, "status": "degraded", "writer": index}
            for index in range(6)
        ]
        errors: list[BaseException] = []

        def writer(report):
            try:
                for _ in range(10):
                    write_selfcheck_report(report, target)
            except BaseException as exc:  # noqa: BLE001
                errors.append(exc)

        threads = [threading.Thread(target=writer, args=(report,)) for report in reports]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self.assertEqual(errors, [])
        final = json.loads(target.read_text(encoding="utf-8"))
        self.assertIn(final, reports)
        leftovers = [path.name for path in target.parent.iterdir() if path.name != "selfcheck.json"]
        self.assertEqual(leftovers, [])

    def test_cli_exit_codes_and_machine_readable_output(self):
        args = [
            "--data-root",
            str(self.root),
            "--parameters",
            str(self.params_path),
            "--host-installed",
            "yes",
            "--host-configured",
            "yes",
            "--json",
        ]
        stdout, stderr = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            code = selfcheck_cli.main(args)  # warming -> degraded, default exit 0
        self.assertEqual(code, 0)
        report = json.loads(stdout.getvalue())
        self.assertEqual(report["status"], "degraded")
        self.assertEqual(report["hosts"][0]["status"], "degraded")
        self.assertTrue((self.root / "connect" / "selfcheck.json").is_file())
        self.status.set_warmup(WarmupState.READY)
        stdout = io.StringIO()
        with contextlib.redirect_stdout(stdout):
            code = selfcheck_cli.main(args)
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(stdout.getvalue())["status"], "ok")
        # hard fail -> non-ok exits 1
        self.status.set_warmup(WarmupState.WARMING)
        stdout = io.StringIO()
        with contextlib.redirect_stdout(stdout):
            code = selfcheck_cli.main(args + ["--hard-fail"])
        self.assertEqual(code, 1)
        self.assertEqual(json.loads(stdout.getvalue())["status"], "degraded")
        # invalid configuration -> exit 2 with actionable stderr JSON
        corrupt = self.root / "corrupt_parameters.json"
        corrupt.write_text("{not-json", encoding="utf-8")
        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr):
            code = selfcheck_cli.main(["--data-root", str(self.root), "--parameters", str(corrupt)])
        self.assertEqual(code, 2)
        self.assertIn("selfcheck_config_invalid", stderr.getvalue())

    def test_report_never_leaks_paths_tokens_or_unknown_reasons(self):
        report = evaluate_selfcheck(self.settings, hosts=[self.active_host])
        text = json.dumps(report, ensure_ascii=False)
        self.assertNotIn("未知原因", text)
        self.assertNotIn("unknown", text)
        self.assertNotIn(str(self.root), text)
        token = self.token_store.ensure_token()
        self.assertNotIn(token, text)
        host = report["hosts"][0]
        self.assertEqual(host["status"], "degraded")
        for check in host["checks"]:
            if check["status"] != "ok":
                self.assertTrue(check["hint"])
        for reason in report["reasons"]:
            self.assertTrue(reason["message"])
            self.assertTrue(reason["hint"])
            self.assertNotEqual(reason["code"], "unknown")

    def test_dsh_host_probe_reports_installed_and_configured_from_files(self):
        home = self.root / "fake_dsh_home"
        probe = DshHostProbe(home)
        state = probe.probe()
        self.assertEqual(state.host, "dsh")
        self.assertFalse(state.installed)
        self.assertFalse(state.configured)
        (home / "profiles" / "desktop").mkdir(parents=True)
        state_installed = probe.probe()
        self.assertTrue(state_installed.installed)
        self.assertFalse(state_installed.configured)
        (home / "profiles" / "desktop" / "cordis.patch.yml").write_text("plugins:\n  - dsh-knowu\n", encoding="utf-8")
        state_configured = probe.probe()
        self.assertTrue(state_configured.installed)
        self.assertTrue(state_configured.configured)


if __name__ == "__main__":
    unittest.main()
