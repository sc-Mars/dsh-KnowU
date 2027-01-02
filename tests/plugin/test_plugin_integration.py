import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
import urllib.request
import uuid
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
NODE = shutil.which("node") or "node"
CLI = ROOT / "bin" / "dsh-knowu-access.mjs"


def write_json(path: Path, document):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(document, ensure_ascii=False), encoding="utf-8")


class EngineProcess:
    def __init__(self, temp: Path):
        self.temp = temp
        self.data_root = temp / "data"
        self.config = temp / "app.json"
        self.proc = None
        write_json(self.data_root.parent / "params.json", {"schema_version": 1, "overrides": {}})
        write_json(
            self.config,
            {
                "schema_version": 1,
                "data_root": str(self.data_root),
                "parameters_file": str(self.data_root.parent / "params.json"),
                "bank_file_name": "main.knowu.db",
                "bank_dir_pattern": "banks/{bank_id}",
                "archive_confirmation_ttl_seconds": 300.0,
            },
        )

    def start(self):
        env = dict(os.environ)
        env["PYTHONUTF8"] = "1"
        model_root = self.temp / "model-runtime"
        write_json(model_root / ".knowu-state" / "preferences.json", {"schema_version": 1, "auto_download": False})
        env["KNOWU_MODEL_INSTALL_ROOT"] = str(model_root)
        env["KNOWU_MODEL_MANIFEST"] = str(ROOT / "model_manifest.json")
        self.proc = subprocess.Popen(
            [sys.executable, "-m", "composition.engine_server", "--config", str(self.config)],
            cwd=str(ROOT),
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        try:
            port_file = self.data_root / "engine_port"
            deadline = time.time() + 20
            while time.time() < deadline:
                if self.proc.poll() is not None:
                    raise AssertionError(f"engine exited early: {self.proc.stderr.read().decode('utf-8', 'replace')}")
                try:
                    port = int(port_file.read_text().strip())
                    if port > 0:
                        return port
                except (OSError, ValueError):
                    # The port file may be mid-publish (locked/partially written) on Windows.
                    pass
                time.sleep(0.05)
            raise AssertionError("engine did not publish engine_port in time")
        except BaseException:
            self.stop()
            raise

    def stop(self):
        if self.proc is not None and self.proc.poll() is None:
            self.proc.terminate()
            try:
                self.proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                self.proc.kill()
                self.proc.wait(timeout=5)


class NodeCliMixin:
    def run_cli(self, args, env=None):
        full_env = dict(os.environ)
        full_env.update(env or {})
        completed = subprocess.run(
            [NODE, str(CLI), *args],
            cwd=str(ROOT),
            env=full_env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=60,
        )
        return completed


class StableCoreSameSourceTests(unittest.TestCase):
    def test_plugin_generated_matches_ct3_and_python_stable_core(self):
        from m4_channels_hosts.mcp import ToolCatalog
        from m4_channels_hosts.mcp.stable_core import render_stable_core
        from m2_memory_policy.parameters import ParameterStore

        ct3 = json.loads((ROOT / "spec" / "ct03_prompt_block.json").read_text(encoding="utf-8"))
        node = subprocess.run(
            [NODE, "--input-type=module", "-e",
             "import {STABLE_CORE_TEXT,STABLE_CORE_VERSION,renderManagedBlock,STABLE_CORE_SHA256,BLOCK_SHA256} from './plugin/generated/stable-core.mjs';"
             "console.log(JSON.stringify({text:STABLE_CORE_TEXT,version:STABLE_CORE_VERSION,block:renderManagedBlock(),coreSha:STABLE_CORE_SHA256,blockSha:BLOCK_SHA256}));"],
            cwd=str(ROOT), capture_output=True, text=True, encoding="utf-8", timeout=30,
        )
        self.assertEqual(node.returncode, 0, node.stderr)
        doc = json.loads(node.stdout)
        self.assertEqual(doc["version"], ct3["markers"]["version"])
        self.assertEqual(doc["text"], render_stable_core())
        self.assertEqual(doc["coreSha"], ct3["block_render"]["stable_core_sha256"])
        self.assertEqual(doc["blockSha"], ct3["block_render"]["block_sha256"])
        self.assertEqual(len(list(doc["text"])), ct3["block_render"]["chars"])
        catalog = ToolCatalog.load(ParameterStore(None))
        self.assertEqual(catalog.instructions(), doc["text"])

    def test_generated_check_script(self):
        completed = subprocess.run([NODE, "scripts/generate_plugin_generated.mjs", "--check"], cwd=str(ROOT), capture_output=True, text=True, timeout=30)
        self.assertEqual(completed.returncode, 0, completed.stderr)


class HostReaderAdapterTests(unittest.TestCase):
    def test_fail_closed_without_descriptor_and_loopback_success(self):
        import threading
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

        from common.diagnostics import KnowUError
        from m4_channels_hosts.bridge import DshHostReaderClient

        temp = Path(tempfile.mkdtemp(prefix="knowu-hostreader-"))
        try:
            client = DshHostReaderClient(temp, timeout_ms=1000)
            with self.assertRaises(KnowUError) as missing:
                client.read_slice({"host": "dsh", "session": "s", "turn": "1", "offset": {"start": 0, "end": 1}, "sha256": "x"})
            self.assertEqual(missing.exception.code, "reference_host_unavailable")

            class Handler(BaseHTTPRequestHandler):
                def log_message(self, *args):
                    return

                def do_POST(self):
                    length = int(self.headers.get("Content-Length") or 0)
                    body = json.loads(self.rfile.read(length).decode("utf-8"))
                    if self.headers.get("Authorization") != "Bearer secret-token":
                        payload = {"ok": False, "error": {"code": "reference_host_unavailable", "message": "auth"}}
                    elif body.get("offset", {}).get("end") == 999:
                        payload = {"ok": False, "error": {"code": "reference_pointer_out_of_range", "message": "range"}}
                    else:
                        payload = {"ok": True, "text": "甲\n乙😀"}
                    raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(raw)))
                    self.end_headers()
                    self.wfile.write(raw)

            server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                connect = temp / "connect"
                connect.mkdir(parents=True, exist_ok=True)
                (connect / "host-reader.json").write_text(
                    json.dumps({"url": f"http://127.0.0.1:{server.server_port}", "token": "secret-token"}),
                    encoding="utf-8",
                )
                pointer = {"host": "dsh", "session": "s", "turn": "1", "offset": {"start": 0, "end": 4}, "sha256": "x"}
                self.assertEqual(client.read_slice(pointer), "甲\n乙😀")
                with self.assertRaises(KnowUError) as out_of_range:
                    client.read_slice({**pointer, "offset": {"start": 0, "end": 999}})
                self.assertEqual(out_of_range.exception.code, "reference_pointer_out_of_range")
                (connect / "host-reader.json").write_text(
                    json.dumps({"url": "http://192.0.2.10:1234", "token": "secret-token"}),
                    encoding="utf-8",
                )
                with self.assertRaises(KnowUError) as non_loopback:
                    client.read_slice(pointer)
                self.assertEqual(non_loopback.exception.code, "reference_host_unavailable")
            finally:
                server.shutdown()
                server.server_close()
        finally:
            shutil.rmtree(temp, ignore_errors=True)

class EngineEndToEndTests(NodeCliMixin, unittest.TestCase):
    def setUp(self):
        self.temp = Path(tempfile.mkdtemp(prefix="knowu-plugin-"))
        self.engine = EngineProcess(self.temp)
        self.addCleanup(shutil.rmtree, self.temp, True)
        self.addCleanup(self.engine.stop)
        self.port = self.engine.start()
        self.data_root = self.engine.data_root
        self.dsh_home = self.temp / "dsh"
        self.profile_dir = self.dsh_home / "profiles" / "desktop"
        write_json(
            self.profile_dir / "package.json",
            {
                "name": "test-profile",
                "private": True,
                "dependencies": {"dsh-knowu": "link:."},
                "dsh": {"profile": {"bundles": ["dsh-knowu"]}},
            },
        )
        (self.profile_dir / "cordis.patch.yml").write_text("# empty profile patch\n", encoding="utf-8")

    def tearDown(self):
        self.engine.stop()
        shutil.rmtree(self.temp, ignore_errors=True)

    def write_plugin_state(self, **overrides):
        now = datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")
        state = {
            "plugin": "dsh-knowu",
            "plugin_version": "5.1.2",
            "host_instance_id": f"dsh-{os.getpid()}",
            "host_pid": os.getpid(),
            "instance": f"dsh-{os.getpid()}",
            "state": "active",
            "activated_at": now,
            "heartbeat_at": now,
            "heartbeat_interval_ms": 5000,
        }
        state.update(overrides)
        write_json(self.data_root / "connect" / "plugin-state.json", state)

    def test_engine_runtime_record_health_and_cli_stop(self):
        record_path = self.data_root / "connect" / "engine-runtime.json"
        deadline = time.time() + 5
        while time.time() < deadline and not record_path.exists():
            time.sleep(0.05)
        self.assertTrue(record_path.exists(), "engine runtime record was not written after /health became reachable")
        record = json.loads(record_path.read_text(encoding="utf-8"))
        self.assertEqual(record["pid"], self.engine.proc.pid)
        self.assertEqual(record["port"], self.port)
        self.assertEqual(record["protocol_version"], 1)
        with urllib.request.urlopen(f"http://127.0.0.1:{self.port}/health", timeout=3) as response:
            health = json.loads(response.read().decode("utf-8"))
        # U-12: engine is running as soon as the loopback HTTP service listens,
        # even though the model is not ready (tests disable auto download).
        self.assertEqual(health["engine_state"], "running")
        self.assertFalse(health["model_ready"])
        self.assertEqual(health["pid"], self.engine.proc.pid)
        completed = self.run_cli(
            [
                "stop", "--json",
                "--dsh-home", str(self.dsh_home),
                "--profile-dir", str(self.profile_dir),
                "--data-root", str(self.data_root),
            ]
        )
        self.assertEqual(completed.returncode, 0, completed.stdout + completed.stderr)
        payload = json.loads(completed.stdout)
        self.assertTrue(payload["ok"], payload)
        self.assertEqual(payload["status"], "stopped")
        self.assertTrue(payload["graceful"])
        self.assertEqual(payload["pid"], self.engine.proc.pid)
        self.assertEqual(self.engine.proc.wait(timeout=8), 0)
        self.assertFalse(record_path.exists())
        self.assertFalse((self.data_root / "engine_port").exists())

    def test_selfcheck_four_checks_and_roundtrip_through_stdio_proxy(self):
        self.write_plugin_state()
        applied = self.run_cli(
            ["apply", "--json", "--dsh-home", str(self.dsh_home), "--profile-dir", str(self.profile_dir), "--data-root", str(self.data_root)]
        )
        self.assertEqual(applied.returncode, 0, applied.stdout + applied.stderr)
        workspace_root = ROOT / ".knowu-test-workspaces"
        workspace_root.mkdir(parents=True, exist_ok=True)
        probe_workspace = workspace_root / f"selfcheck-e2e-{uuid.uuid4().hex}"
        self.addCleanup(shutil.rmtree, probe_workspace, True)
        agents_path = self.dsh_home / "AGENTS.md"
        agents_before = agents_path.read_bytes()
        agents_mtime_before = agents_path.stat().st_mtime_ns
        backups_before = sorted(p.name for p in self.dsh_home.glob("AGENTS.md.bak_knowu_*"))
        receipt = self.data_root / "connect" / "apply-receipt.json"
        self.assertTrue(receipt.exists(), "apply receipt is written by apply")
        receipt.unlink()
        completed = self.run_cli(
            ["selfcheck", "--json", "--dsh-home", str(self.dsh_home), "--profile-dir", str(self.profile_dir), "--data-root", str(self.data_root)],
            env={"KNOWU_SELFCHECK_WORKSPACE": str(probe_workspace)},
        )
        self.assertEqual(completed.returncode, 0, completed.stdout + completed.stderr)
        result = json.loads(completed.stdout)
        self.assertEqual(result["status"], "ok", result)
        self.assertEqual(
            [c["id"] for c in result["checks"]],
            ["plugin_loaded", "mcp_endpoint", "memory_roundtrip", "managed_block"],
        )
        self.assertTrue(all(c["status"] == "ok" for c in result["checks"]))
        managed_block = result["checks"][3]
        self.assertEqual(
            set(managed_block),
            {"id", "status", "checked_at", "duration_ms", "reason_code", "message", "hint"},
        )
        self.assertEqual(managed_block["status"], "ok")
        self.assertEqual(managed_block["reason_code"], "ok")
        self.assertEqual(managed_block["hint"], "")
        self.assertTrue(result["memory"]["wrote"] and result["memory"]["read_back"])
        self.assertEqual(result["schema_version"], 1)
        self.assertEqual(result["contract_version"], "KU-PLUGIN-CONTRACT-v5.0.0-1")
        saved = json.loads((self.data_root / "connect" / "access-selfcheck.json").read_text(encoding="utf-8"))
        self.assertEqual(saved["status"], "ok")
        self.assertNotEqual(result["memory"]["scene_id"], "main")
        ledger = (self.data_root / "connect" / "selfcheck-probes.jsonl").read_text(encoding="utf-8").strip().splitlines()
        self.assertEqual(len(ledger), 1)
        entry = json.loads(ledger[0])
        self.assertEqual(entry["probe_id"], result["memory"]["probe_id"])
        self.assertFalse((self.data_root / "connect" / "selfcheck.json").exists())
        # Selfcheck is read-only for AGENTS.md and does not need apply-receipt.json.
        self.assertEqual(agents_path.read_bytes(), agents_before)
        self.assertEqual(agents_path.stat().st_mtime_ns, agents_mtime_before)
        self.assertEqual(sorted(p.name for p in self.dsh_home.glob("AGENTS.md.bak_knowu_*")), backups_before)
        self.assertFalse(receipt.exists(), "selfcheck must not recreate apply-receipt.json")

    def test_selfcheck_hard_fail_and_unsafe_probe_scene(self):
        completed = self.run_cli(
            ["selfcheck", "--json", "--hard-fail", "--dsh-home", str(self.dsh_home), "--profile-dir", str(self.profile_dir), "--data-root", str(self.data_root)],
            env={"KNOWU_USER_SCENE_ID": "knowu-selfcheck"},
        )
        self.assertEqual(completed.returncode, 1, completed.stdout + completed.stderr)
        result = json.loads(completed.stdout)
        self.assertNotEqual(result["status"], "ok")
        self.assertEqual(
            [c["id"] for c in result["checks"]],
            ["plugin_loaded", "mcp_endpoint", "memory_roundtrip", "managed_block"],
        )
        roundtrip = [c for c in result["checks"] if c["id"] == "memory_roundtrip"][0]
        self.assertIn(roundtrip["reason_code"], ("probe_scene_unsafe", "blocked_by_mcp", "plugin_not_loaded"))
        self.assertTrue(roundtrip["hint"])

    def test_selfcheck_compares_instructions_with_effective_hot_parameters(self):
        self.write_plugin_state()
        params_path = self.temp / "params.json"
        document = json.loads(params_path.read_text(encoding="utf-8"))
        document["overrides"].update({"note_taking.enabled": False, "note_taking.rule_version": 9})
        write_json(params_path, document)
        workspace_root = ROOT / ".knowu-test-workspaces"
        workspace_root.mkdir(parents=True, exist_ok=True)
        probe_workspace = workspace_root / f"selfcheck-hot-{uuid.uuid4().hex}"
        self.addCleanup(shutil.rmtree, probe_workspace, True)
        applied = self.run_cli(
            ["apply", "--json", "--dsh-home", str(self.dsh_home), "--profile-dir", str(self.profile_dir), "--data-root", str(self.data_root)],
            env={"KNOWU_PARAMETERS_FILE": str(params_path)},
        )
        self.assertEqual(applied.returncode, 0, applied.stdout + applied.stderr)
        completed = self.run_cli(
            ["selfcheck", "--json", "--dsh-home", str(self.dsh_home), "--profile-dir", str(self.profile_dir), "--data-root", str(self.data_root)],
            env={"KNOWU_SELFCHECK_WORKSPACE": str(probe_workspace), "KNOWU_PARAMETERS_FILE": str(params_path)},
        )
        self.assertEqual(completed.returncode, 0, completed.stdout + completed.stderr)
        result = json.loads(completed.stdout)
        self.assertEqual(result["status"], "ok", result)
        self.assertTrue(all(c["status"] == "ok" for c in result["checks"]))

    def _selfcheck_args(self):
        return [
            "selfcheck", "--json",
            "--dsh-home", str(self.dsh_home),
            "--profile-dir", str(self.profile_dir),
            "--data-root", str(self.data_root),
        ]

    def _new_probe_workspace(self, label):
        workspace_root = ROOT / ".knowu-test-workspaces"
        workspace_root.mkdir(parents=True, exist_ok=True)
        probe_workspace = workspace_root / f"selfcheck-{label}-{uuid.uuid4().hex}"
        self.addCleanup(shutil.rmtree, probe_workspace, True)
        return probe_workspace

    def test_selfcheck_managed_block_missing_without_file_and_with_user_text(self):
        self.write_plugin_state()
        agents_path = self.dsh_home / "AGENTS.md"
        self.assertFalse(agents_path.exists())
        env = {"KNOWU_SELFCHECK_WORKSPACE": str(self._new_probe_workspace("missing"))}
        completed = self.run_cli(self._selfcheck_args(), env=env)
        self.assertEqual(completed.returncode, 0, completed.stdout + completed.stderr)
        result = json.loads(completed.stdout)
        self.assertEqual(result["status"], "degraded", result)
        self.assertEqual(
            [c["id"] for c in result["checks"]],
            ["plugin_loaded", "mcp_endpoint", "memory_roundtrip", "managed_block"],
        )
        self.assertTrue(all(c["status"] == "ok" for c in result["checks"][:3]))
        block = result["checks"][3]
        self.assertEqual(block["status"], "degraded")
        self.assertEqual(block["reason_code"], "managed_block_missing")
        self.assertTrue(block["hint"])
        self.assertIn("apply", block["hint"])
        self.assertIn("managed_block_missing", [reason["code"] for reason in result["reasons"]])
        self.assertFalse(agents_path.exists(), "selfcheck must not create AGENTS.md")

        hard = self.run_cli(self._selfcheck_args() + ["--hard-fail"], env=env)
        self.assertEqual(hard.returncode, 1, hard.stdout + hard.stderr)
        self.assertEqual(json.loads(hard.stdout)["status"], "degraded")

        user_bytes = "只有用户文本\r\n保留空白  \r\n".encode("utf-8")
        agents_path.write_bytes(user_bytes)
        mtime_before = agents_path.stat().st_mtime_ns
        again = self.run_cli(self._selfcheck_args(), env=env)
        self.assertEqual(again.returncode, 0, again.stdout + again.stderr)
        again_result = json.loads(again.stdout)
        self.assertEqual(again_result["status"], "degraded")
        self.assertEqual(again_result["checks"][3]["reason_code"], "managed_block_missing")
        self.assertEqual(agents_path.read_bytes(), user_bytes)
        self.assertEqual(agents_path.stat().st_mtime_ns, mtime_before)

    def test_selfcheck_managed_block_stale_after_hot_params_and_ok_after_apply(self):
        self.write_plugin_state()
        flags = [
            "--dsh-home", str(self.dsh_home),
            "--profile-dir", str(self.profile_dir),
            "--data-root", str(self.data_root),
        ]
        applied = self.run_cli(["apply", "--json", *flags])
        self.assertEqual(applied.returncode, 0, applied.stdout + applied.stderr)
        params_path = self.temp / "params.json"
        document = json.loads(params_path.read_text(encoding="utf-8"))
        document["overrides"].update({"note_taking.enabled": False, "note_taking.rule_version": 9})
        write_json(params_path, document)
        env = {
            "KNOWU_PARAMETERS_FILE": str(params_path),
            "KNOWU_SELFCHECK_WORKSPACE": str(self._new_probe_workspace("stale")),
        }
        agents_path = self.dsh_home / "AGENTS.md"
        bytes_before = agents_path.read_bytes()
        mtime_before = agents_path.stat().st_mtime_ns
        stale = self.run_cli(self._selfcheck_args(), env=env)
        self.assertEqual(stale.returncode, 0, stale.stdout + stale.stderr)
        result = json.loads(stale.stdout)
        self.assertEqual(result["status"], "degraded", result)
        self.assertTrue(all(c["status"] == "ok" for c in result["checks"][:3]))
        block = result["checks"][3]
        self.assertEqual(block["status"], "degraded")
        self.assertEqual(block["reason_code"], "managed_block_stale")
        self.assertIn("step 1", block["hint"])
        self.assertEqual(agents_path.read_bytes(), bytes_before, "stale selfcheck is read-only")
        self.assertEqual(agents_path.stat().st_mtime_ns, mtime_before)
        hard = self.run_cli(self._selfcheck_args() + ["--hard-fail"], env=env)
        self.assertEqual(hard.returncode, 1, hard.stdout + hard.stderr)

        reapplied = self.run_cli(["apply", "--json", *flags], env={"KNOWU_PARAMETERS_FILE": str(params_path)})
        self.assertEqual(reapplied.returncode, 0, reapplied.stdout + reapplied.stderr)
        ok = self.run_cli(self._selfcheck_args(), env=env)
        self.assertEqual(ok.returncode, 0, ok.stdout + ok.stderr)
        ok_result = json.loads(ok.stdout)
        self.assertEqual(ok_result["status"], "ok", ok_result)
        self.assertTrue(all(c["status"] == "ok" for c in ok_result["checks"]))

    def test_selfcheck_managed_block_malformed_duplicate_unreadable(self):
        self.write_plugin_state()
        old = (
            "<!-- knowu:begin -->\n"
            "<!-- knowu:version:2026-12-30.5 -->\n"
            "old\n"
            "<!-- knowu:end -->\n"
        ).encode("utf-8")
        cases = [
            ("malformed-inline", b"user\n\n" + old + b"inline <!-- knowu:begin --> tail\n", "managed_block_malformed"),
            ("malformed-version", b"user\n<!-- knowu:begin -->\n<!-- knowu:version:garbage -->\nbody\n<!-- knowu:end -->\n", "managed_block_malformed"),
            ("duplicate", old + b"\n" + old, "managed_block_duplicate"),
            ("unreadable", b"\xff\xfe\x00\x80", "prompt_file_unreadable"),
        ]
        agents_path = self.dsh_home / "AGENTS.md"
        for label, payload, code in cases:
            agents_path.write_bytes(payload)
            mtime_before = agents_path.stat().st_mtime_ns
            env = {"KNOWU_SELFCHECK_WORKSPACE": str(self._new_probe_workspace(label))}
            completed = self.run_cli(self._selfcheck_args(), env=env)
            self.assertEqual(completed.returncode, 0, f"{label}: {completed.stdout}{completed.stderr}")
            result = json.loads(completed.stdout)
            self.assertEqual(result["status"], "degraded", label)
            self.assertEqual(
                [c["id"] for c in result["checks"]],
                ["plugin_loaded", "mcp_endpoint", "memory_roundtrip", "managed_block"],
                label,
            )
            block = result["checks"][3]
            self.assertEqual(block["status"], "degraded", label)
            self.assertEqual(block["reason_code"], code, label)
            self.assertTrue(block["hint"], label)
            self.assertIn(code, [reason["code"] for reason in result["reasons"]], label)
            if label == "malformed-inline":
                self.assertNotEqual(block["reason_code"], "managed_block_duplicate")
            self.assertEqual(agents_path.read_bytes(), payload, f"{label}: bytes preserved")
            self.assertEqual(agents_path.stat().st_mtime_ns, mtime_before, f"{label}: mtime preserved")
            self.assertEqual(list(self.dsh_home.glob("AGENTS.md.bak_knowu_*")), [], f"{label}: no backup")
            if label == "duplicate":
                hard = self.run_cli(self._selfcheck_args() + ["--hard-fail"], env=env)
                self.assertEqual(hard.returncode, 1, hard.stdout + hard.stderr)

    def test_selfcheck_write_failure_exit_code_2(self):
        self.write_plugin_state()
        connect = self.data_root / "connect"
        target = connect / "access-selfcheck.json"
        target.mkdir(parents=True, exist_ok=True)
        completed = self.run_cli(
            self._selfcheck_args(),
            env={"KNOWU_SELFCHECK_WORKSPACE": str(self._new_probe_workspace("write-failure"))},
        )
        self.assertEqual(completed.returncode, 2, completed.stdout + completed.stderr)
        self.assertIn("selfcheck_write_failed", completed.stderr)

    def test_selfcheck_absent_when_plugin_not_installed(self):
        write_json(self.profile_dir / "package.json", {"name": "test-profile", "private": True, "dependencies": {}, "dsh": {"profile": {"bundles": []}}})
        completed = self.run_cli(
            ["selfcheck", "--json", "--dsh-home", str(self.dsh_home), "--profile-dir", str(self.profile_dir), "--data-root", str(self.data_root)]
        )
        self.assertEqual(completed.returncode, 0, completed.stdout + completed.stderr)
        result = json.loads(completed.stdout)
        self.assertEqual(result["status"], "absent")
        self.assertEqual(
            [c["id"] for c in result["checks"]],
            ["plugin_loaded", "mcp_endpoint", "memory_roundtrip", "managed_block"],
        )
        self.assertEqual(result["checks"][0]["status"], "absent")
        for skipped in result["checks"][1:]:
            self.assertEqual(skipped["status"], "skipped")
            self.assertEqual(skipped["reason_code"], "blocked_by_plugin_not_installed")
        self.assertEqual(result["reasons"][0]["code"], "plugin_not_installed")

    def test_mcp_proxy_missing_port_file_fails_fast(self):
        completed = subprocess.run(
            [NODE, str(ROOT / "bin" / "knowu-mcp.mjs")],
            cwd=str(ROOT), capture_output=True, text=True, encoding="utf-8", timeout=30,
        )
        self.assertEqual(completed.returncode, 2)
        self.assertIn("port_file_required", completed.stderr)

    def test_settings_flow_via_mcp_engine(self):
        from composition.app import create_app
        from composition.engine import CompositionEngineFacade
        from m4_channels_hosts.engine import SettingsService
        from m2_memory_policy.parameters import ParameterStore

        app = create_app(str(self.engine.config))
        try:
            # use the live engine's runtime through a fresh facade sharing the same data_root
            params = ParameterStore(str(self.temp / "params.json"))
            service = SettingsService(params, audit_path=self.temp / "settings-audit.jsonl")
            listed = service.list({})
            self.assertGreater(listed["total"], 50)
            item = service.get({"key": "inject.max_titles"})
            self.assertEqual(item["current"], 20)
            receipt = service.set({"key": "inject.max_titles", "value": 12, "expected_current": 20})
            self.assertTrue(receipt["ok"])
            self.assertEqual(receipt["effective_current"], 12)
            self.assertTrue(receipt["backups"])
            from m4_channels_hosts.mcp import ToolError

            with self.assertRaises(ToolError) as rejected:
                service.set({"key": "inject.max_titles", "value": 100000})
            self.assertIn(rejected.exception.code, ("SETTINGS_INVALID_VALUE",))
            with self.assertRaises(ToolError) as challenge:
                service.set({"key": "reference.readback.verify_host", "value": False})
            self.assertEqual(challenge.exception.code, "confirmation_required")
            token = challenge.exception.details["confirm_token"]
            confirmed = service.confirm({"confirm_token": token, "value": False})
            self.assertTrue(confirmed["ok"])
            self.assertEqual(confirmed["effective_current"], False)
            reset = service.reset({"key": "reference.readback.verify_host", "to": "default"})
            self.assertEqual(reset["effective_current"], True)
            history = service.history({"key": "inject.max_titles", "limit": 10})
            self.assertGreaterEqual(history["total"], 1)
        finally:
            app.stop()

    def test_engine_facade_adds_source_category_and_create_scene(self):
        from composition.app import create_app
        from composition.engine import CompositionEngineFacade

        app = create_app(str(self.engine.config))
        try:
            facade = CompositionEngineFacade(app)
            workspace_root = ROOT / ".knowu-test-workspaces"
            workspace_root.mkdir(parents=True, exist_ok=True)
            workspace = workspace_root / f"unit-scene-{uuid.uuid4().hex}"
            workspace.mkdir(parents=True, exist_ok=True)
            self.addCleanup(shutil.rmtree, workspace, True)
            created = facade.ensure_scene(str(workspace))
            self.assertTrue(created["scene_id"])
            again = facade.ensure_scene(str(workspace))
            self.assertEqual(again["scene_id"], created["scene_id"])
            saved = facade.invoke(
                "save_memory",
                {
                    "scene_id": created["scene_id"],
                    "title": "来源分类测试",
                    "content": "用于验证 source_category 附加字段的正文内容",
                    "source_ref": "test:unit:1",
                },
            )
            self.assertTrue(saved.get("node_id") or saved.get("card_id"))
            envelope = facade.query({"scene_id": created["scene_id"], "query": "来源分类测试"})
            self.assertTrue(envelope["matches"])
            self.assertIn("source_category", envelope["matches"][0])
        finally:
            app.stop()

    def test_plugin_injection_regressions_d02_d03_d07_gate_order(self):
        """D-02 batch title dedupe, D-03 identity line, D-07 hidden summary + gate-before-truncate via real plugin path."""
        from composition.app import create_app
        from composition.engine import CompositionEngineFacade

        app = create_app(str(self.engine.config))
        temp = self.temp / "inj-reg"
        temp.mkdir(parents=True, exist_ok=True)
        try:
            facade = CompositionEngineFacade(app)
            workspace_root = ROOT / ".knowu-test-workspaces"
            workspace_root.mkdir(parents=True, exist_ok=True)
            workspace_path = workspace_root / f"inj-reg-{uuid.uuid4().hex}"
            workspace_path.mkdir(parents=True, exist_ok=True)
            self.addCleanup(shutil.rmtree, workspace_path, True)
            created = facade.ensure_scene(str(workspace_path))
            scene = created["scene_id"]
            # ``workspace_path`` is the normalized scene key (case-folded); the
            # plugin receives the host's real workspace path, which on a
            # case-sensitive filesystem keeps its original case.
            workspace = created["workspace_path"]

            def save(title, body, kind="user", evidence=None, duplicate_decision=None):
                request = {
                    "scene_id": scene,
                    "title": title,
                    "body": body,
                    "source_kind": kind,
                    "source_refs": [{"kind": "uri", "uri": f"test:inj:{title}"}],
                    "evidence": evidence or [{"kind": "observation", "note": "注入验证合成条目"}],
                }
                if duplicate_decision is not None:
                    request["duplicate_decision"] = duplicate_decision
                receipt = facade.write_service.save(request, actor=facade.actor)
                if receipt.get("decision") == "blocked" or not receipt.get("node_id"):
                    raise AssertionError(f"seed blocked: {receipt.get('error')}")
                return receipt["node_id"]

            long_title = "注入验证超长标题不得被截断" * 2
            save("注入验证直接条", "注入验证 正文一")
            save("注入验证确认条", "注入验证 正文二", kind="user_confirmed")
            save("注入验证覆盖确认", "注入验证 正文三", kind="agent", evidence=[{"kind": "event", "event_id": "user_confirmed:verify-1"}])
            dup_first = save("注入验证重复标题", "注入验证 重复正文一")
            save(
                "注入验证重复标题",
                "注入验证 重复正文二",
                duplicate_decision={"action": "keep", "candidate_card_id": dup_first, "reason": "verify batch duplicate title"},
            )
            save(long_title, "注入验证 长标题正文")
            save("注入验证推断条", "注入验证 推断正文", kind="agent")

            script = temp / "plugin_inj_runner.mjs"
            script.write_text(
                "\n".join([
                    'import fs from "node:fs";',
                    'import { pathToFileURL } from "node:url";',
                    'const cfg = JSON.parse(fs.readFileSync(process.argv[2], "utf8"));',
                    'const inj = await import(pathToFileURL(cfg.repo + "/plugin/lib/injection.mjs").href);',
                    'const paramsMod = await import(pathToFileURL(cfg.repo + "/plugin/lib/params.mjs").href);',
                    'const paths = { portFile: cfg.portFile, tokenFile: cfg.tokenFile, serverSessionId: cfg.session };',
                    'const make = (overrides, session) => {',
                    '  let params;',
                    '  if (overrides) { const f = cfg.tmp + "/p-" + session + ".json"; fs.writeFileSync(f, JSON.stringify({ schema_version: 1, overrides })); params = paramsMod.createParams({ overridesFile: f }); }',
                    '  else { params = paramsMod.createParams({ overridesFile: null }); }',
                    '  return inj.createInjectionController({ paths, params });',
                    '};',
                    'const out = {};',
                    'const base = { workspacePath: cfg.workspace, seed: "注入验证", turn: 1 };',
                    'out.default = await make(null, "default").injectForStep({ sessionId: "s-default", ...base });',
                    'out.small = await make({ "inject.max_titles": 2 }, "small").injectForStep({ sessionId: "s-small", ...base });',
                    'const hidden = make({ "inject.visible_enabled": false }, "hidden");',
                    'out.visible_off_step = await hidden.injectForStep({ sessionId: "s-hidden", ...base });',
                    'out.visible_off_line = hidden.finishSession("s-hidden");',
                    'out.visible_off_line_again = hidden.finishSession("s-hidden");',
                    'out.hidden_counts = hidden.sessionCounts("s-hidden");',
                    'const off = make({ "inject.visible_enabled": false, "inject.session_summary.enabled": false }, "off");',
                    'out.summary_off_step = await off.injectForStep({ sessionId: "s-off", ...base });',
                    'out.summary_off_line = off.finishSession("s-off");',
                    'process.stdout.write("T1773_JSON:" + JSON.stringify(out) + "\\n");',
                    "",
                ]),
                encoding="utf-8",
            )
            cfg_path = temp / "plugin_inj_cfg.json"
            write_json(
                cfg_path,
                {
                    "repo": str(ROOT).replace("\\", "/"),
                    "portFile": str(self.data_root / "engine_port"),
                    "tokenFile": str(self.data_root / "internal_token"),
                    "session": "dsh-python-inj",
                    "workspace": str(workspace_path).replace("\\", "/"),
                    "tmp": str(temp).replace("\\", "/"),
                },
            )
            completed = subprocess.run(
                [NODE, str(script), str(cfg_path)],
                cwd=str(ROOT),
                capture_output=True,
                text=True,
                encoding="utf-8",
                timeout=60,
            )
            self.assertEqual(completed.returncode, 0, completed.stdout + completed.stderr)
            payload = None
            for line in completed.stdout.splitlines():
                if line.startswith("T1773_JSON:"):
                    payload = json.loads(line[len("T1773_JSON:"):])
            self.assertIsNotNone(payload, completed.stdout)

            default = payload["default"]
            self.assertIsNotNone(default, "default plugin injection expected entries")
            titles = [entry["title"] for entry in default["entries"]]
            self.assertEqual(len(titles), len(set(titles)), titles)
            # v5.1 same-title keep requires a distinguishable title, so both
            # duplicate-title nodes are injectable under distinct normalized titles.
            self.assertEqual(default["count"], 6, titles)
            self.assertIn("注入验证重复标题", titles)
            self.assertIn("注入验证重复标题（区分1）", titles)
            self.assertNotIn("注入验证推断条", titles)
            self.assertNotIn("注入验证重复标题", titles[titles.index("注入验证重复标题") + 1:] if "注入验证重复标题" in titles else [])
            self.assertTrue(all(cat in ("user_direct", "user_confirmed") for cat in [entry["source_category"] for entry in default["entries"]]))
            self.assertEqual(default["identity_line"], f"当前定位：{workspace}")
            lines = default["text"].splitlines()
            self.assertEqual(lines[0], f"当前定位：{workspace}")
            self.assertEqual(len(lines), 1 + default["count"] + 1)
            self.assertTrue(lines[-1].startswith("按 id 显式取详情（钻取）｜rcpt: "))
            self.assertEqual(default["deduped"], 0)

            small = payload["small"]
            self.assertIsNotNone(small)
            self.assertEqual(small["count"], 2)
            self.assertEqual(small["text"].splitlines()[0], f"当前定位：{workspace}")

            self.assertIsNone(payload["visible_off_step"])
            self.assertEqual(payload["visible_off_line"], "记忆注入统计：注入标题 0 条｜来源门控跳过 2 条｜去重跳过 0 条")
            self.assertEqual(payload["visible_off_line_again"], payload["visible_off_line"])
            self.assertEqual(len(payload["visible_off_line"].splitlines()), 1)
            self.assertEqual(payload["hidden_counts"]["injected"], 0)
            self.assertEqual(payload["hidden_counts"]["sourceSkipped"], 2)
            self.assertEqual(payload["hidden_counts"]["dedupeSkipped"], 0)
            self.assertIsNone(payload["summary_off_step"])
            self.assertIsNone(payload["summary_off_line"])
        finally:
            app.stop()


if __name__ == "__main__":
    unittest.main()
