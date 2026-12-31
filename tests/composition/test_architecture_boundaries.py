"""Architecture regression: composition root stays wiring-only; tool logic lives in M4."""

from __future__ import annotations

import ast
import importlib.util
import unittest
from pathlib import Path

from composition import CompositionEngineFacade
from m4_channels_hosts.engine import EngineFacade, SettingsService

ROOT = Path(__file__).resolve().parents[2]


class CompositionBoundaryTests(unittest.TestCase):
    def test_composition_defines_no_mcp_tool_handlers_or_business_services(self):
        offenders: list[str] = []
        for path in sorted((ROOT / "composition").glob("*.py")):
            tree = ast.parse(path.read_text(encoding="utf-8"))
            for node in ast.walk(tree):
                if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name.startswith("_tool_"):
                    offenders.append(f"{path.name}:{node.name}")
                if isinstance(node, ast.ClassDef) and node.name in {"SettingsService", "EngineFacade"}:
                    offenders.append(f"{path.name}:class {node.name}")
        self.assertEqual(offenders, [])
        self.assertIsNone(importlib.util.find_spec("composition.settings"))
        self.assertIsNone(importlib.util.find_spec("composition.host_reader"))

    def test_composition_facade_only_wires_the_m4_engine_facade(self):
        self.assertTrue(issubclass(CompositionEngineFacade, EngineFacade))
        self.assertEqual(EngineFacade.__module__, "m4_channels_hosts.engine.facade")
        self.assertEqual(SettingsService.__module__, "m4_channels_hosts.engine.settings_channel")
        tree = ast.parse((ROOT / "composition" / "engine.py").read_text(encoding="utf-8"))
        classes = {
            node.name: node for node in tree.body if isinstance(node, ast.ClassDef)
        }
        facade = classes["CompositionEngineFacade"]
        methods = [
            node.name
            for node in facade.body
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
        ]
        self.assertEqual(methods, ["__init__"])
        self.assertFalse(
            any(
                isinstance(node, ast.FunctionDef) and node.name.startswith("_tool_")
                for node in ast.walk(tree)
            )
        )

    def test_frozen_tool_handlers_are_registered_in_the_m4_facade(self):
        source = (ROOT / "m4_channels_hosts" / "engine" / "facade.py").read_text(encoding="utf-8")
        for name in (
            "list_scenes",
            "create_scene",
            "settings_list",
            "settings_get",
            "settings_history",
            "settings_set",
            "settings_confirm",
            "settings_reset",
            "list_memory",
            "memory_status",
            "save_memory",
            "update_memory",
            "restore_memory",
            "archive_memory",
        ):
            self.assertIn(f'"{name}"', source)
        self.assertIn("def handled_tools", source)


if __name__ == "__main__":
    unittest.main()
