import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from composition import App, StartupError, create_app, load_app_config
from composition.app import _build
from m4_channels_hosts.loopback import LoopbackEndpoint

ROOT = Path(__file__).resolve().parents[2]


class CompositionRootTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="knowu-composition-")
        self.addCleanup(self._tmp.cleanup)
        self.dir = Path(self._tmp.name)
        self.config_path = self.dir / "app.json"
        self.params_path = self.dir / "parameters.json"
        self.write_config()
        self.write_parameters({})

    def write_config(self, **overrides):
        document = {
            "schema_version": 1,
            "data_root": "data",
            "parameters_file": "parameters.json",
            "bank_file_name": "main.knowu.db",
            "bank_dir_pattern": "banks/{bank_id}",
        }
        document.update(overrides)
        self.config_path.write_text(json.dumps(document), encoding="utf-8")

    def write_parameters(self, overrides):
        self.params_path.write_text(
            json.dumps({"schema_version": 1, "overrides": overrides}), encoding="utf-8"
        )

    def test_relative_paths_resolve_against_config_directory(self):
        config = load_app_config(self.config_path)
        self.assertEqual(config.data_root, (self.dir / "data").resolve())
        self.assertEqual(config.parameters_file, self.params_path.resolve())
        self.assertEqual(config.bank_file_name, "main.knowu.db")
        self.assertEqual(config.bank_dir_pattern, "banks/{bank_id}")

    def test_builds_wires_and_runs_lifecycle(self):
        app = create_app(self.config_path)
        self.assertIsInstance(app, App)
        self.assertFalse(app.started)
        summary = app.selfcheck_summary()
        self.assertTrue(summary["ok"])
        self.assertEqual(
            summary["wired_components"],
            [
                "m2_memory_policy.parameters",
                "m3_data_governance.migration",
                "m4_channels_hosts.loopback",
                "m5_platform.artifacts",
            ],
        )
        self.assertEqual(summary["endpoint"], {"host": "127.0.0.1", "port_start": 8765, "port_end": 8790})
        self.assertEqual(summary["migration_batch_rows"], 1000)
        self.assertEqual(summary["warnings"], [])
        app.start()
        self.assertTrue(app.started)
        app.start()  # idempotent
        app.stop()
        self.assertFalse(app.started)
        app.stop()  # idempotent
        with self.assertRaises(RuntimeError):
            app.parameters.get("inject.max_titles")

    def test_context_manager_starts_and_stops(self):
        with create_app(self.config_path) as app:
            self.assertTrue(app.started)
            self.assertEqual(app.parameters.get_int("inject.max_titles"), 20)
        self.assertFalse(app.started)
        with self.assertRaises(RuntimeError):
            app.start()

    def test_missing_override_file_is_a_warning_and_defaults_apply(self):
        self.params_path.unlink()
        app = create_app(self.config_path)
        summary = app.selfcheck_summary()
        self.assertEqual([warning["code"] for warning in summary["warnings"]], ["PARAM_FILE_MISSING"])
        self.assertEqual(app.parameters.get_int("inject.max_titles"), 20)

    def test_parameter_overrides_change_wired_values_without_code_changes(self):
        self.write_parameters(
            {
                "storage.migration.batch_rows": 7,
                "engine.port.start": 8800,
                "engine.port.end": 8810,
                "inject.max_titles": 5,
                "search.fusion.keyword_weight": 0.6,
            }
        )
        app = create_app(self.config_path)
        self.assertEqual(app.migration.batch_rows, 7)
        self.assertEqual((app.endpoint.port_start, app.endpoint.port_end), (8800, 8810))
        self.assertEqual(app.endpoint.base_url(8805), "http://127.0.0.1:8805")
        self.assertEqual(app.parameters.get_int("inject.max_titles"), 5)
        self.assertAlmostEqual(app.parameters.get("search.fusion.keyword_weight"), 0.6)

    def test_environment_parameters_file_overrides_app_config_for_engine(self):
        env_params = self.dir / "env-parameters.json"
        env_params.write_text(
            json.dumps(
                {
                    "schema_version": 1,
                    "overrides": {
                        "inject.max_titles": 7,
                        "note_taking.rule_version": 3,
                    },
                }
            ),
            encoding="utf-8",
        )
        with mock.patch.dict(os.environ, {"KNOWU_PARAMETERS_FILE": str(env_params)}):
            app = create_app(self.config_path)
            try:
                self.assertEqual(Path(app.parameters.source_path), env_params)
                self.assertEqual(app.parameters.get_int("inject.max_titles"), 7)
                self.assertEqual(app.parameters.get_int("note_taking.rule_version"), 3)
            finally:
                app.stop()

    def test_parameter_failure_is_attributed_to_component_and_dependency(self):
        self.write_parameters({"no.such.key": 1})
        with self.assertRaises(StartupError) as ctx:
            create_app(self.config_path)
        error = ctx.exception
        self.assertEqual(error.code, "STARTUP_FAILED")
        self.assertEqual(error.component_id, "m2_memory_policy.parameters")
        self.assertEqual(error.dependencies, ("common.diagnostics", "external:parameters_file"))
        self.assertEqual(error.cause_code, "PARAM_UNKNOWN_KEY")
        self.assertIn("m2_memory_policy.parameters", str(error))
        self.assertIn("no.such.key", str(error))
        self.assertEqual(error.details["cause_code"], "PARAM_UNKNOWN_KEY")
        self.assertEqual(error.details["cause_details"]["action"], "fail")

    def test_read_only_bind_host_override_fails_before_wiring(self):
        self.write_parameters({"engine.bind_host": "0.0.0.0"})
        with self.assertRaises(StartupError) as ctx:
            create_app(self.config_path)
        self.assertEqual(ctx.exception.component_id, "m2_memory_policy.parameters")
        self.assertEqual(ctx.exception.cause_code, "PARAM_READ_ONLY")

    def test_config_failures_are_attributed_to_config_component(self):
        with self.assertRaises(StartupError) as ctx:
            create_app(self.dir / "missing.json")
        self.assertEqual(ctx.exception.component_id, "composition.config")
        self.assertEqual(ctx.exception.cause_code, "COMPOSITION_CONFIG_INVALID")
        self.write_config(bank_dir_pattern="banks/fixed")
        with self.assertRaises(StartupError) as ctx:
            create_app(self.config_path)
        self.assertEqual(ctx.exception.component_id, "composition.config")

    def test_constructor_failure_names_component_dependency_and_root_cause(self):
        with self.assertRaises(StartupError) as ctx:
            _build(
                "m4_channels_hosts.loopback",
                ("m2_memory_policy.parameters",),
                lambda: LoopbackEndpoint("0.0.0.0", 8765, 8790),
            )
        error = ctx.exception
        self.assertEqual(error.component_id, "m4_channels_hosts.loopback")
        self.assertEqual(error.dependencies, ("m2_memory_policy.parameters",))
        self.assertEqual(error.cause_code, "ENDPOINT_INVALID_HOST")
        self.assertIn("m4_channels_hosts.loopback", str(error))
        self.assertIn("m2_memory_policy.parameters", str(error))

    def test_thin_cli_selfcheck_success(self):
        result = subprocess.run(
            [sys.executable, "-m", "composition", "--config", str(self.config_path), "--selfcheck"],
            cwd=str(ROOT),
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=60,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        payload = json.loads(result.stdout)
        self.assertTrue(payload["ok"])
        self.assertIn("m2_memory_policy.parameters", payload["wired_components"])
        self.assertEqual(result.stderr, "")

    def test_thin_cli_reports_attributed_failure(self):
        self.config_path.write_text("{}", encoding="utf-8")
        result = subprocess.run(
            [sys.executable, "-m", "composition", "--config", str(self.config_path), "--selfcheck"],
            cwd=str(ROOT),
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=60,
        )
        self.assertEqual(result.returncode, 2)
        payload = json.loads(result.stderr)
        self.assertFalse(payload["ok"])
        self.assertEqual(payload["error"]["details"]["component_id"], "composition.config")
        self.assertEqual(payload["error"]["details"]["cause_code"], "COMPOSITION_CONFIG_INVALID")
