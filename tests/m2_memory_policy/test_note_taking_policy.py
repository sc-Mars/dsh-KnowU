"""KU-PRD-C-6000: note_taking.* M2 parameters, deterministic dynamic rule rendering and same-source injection."""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

from m2_memory_policy.parameters import ParameterError, ParameterStore, load_registry_document
from m4_channels_hosts.mcp import ToolCatalog
from m4_channels_hosts.mcp.stable_core import (
    NOTE_TAKING_DEFAULTS,
    NOTE_TAKING_RULES,
    STABLE_CORE_RENDER_SHA256,
    render_note_taking_rules,
    render_stable_core,
)

ROOT = Path(__file__).resolve().parents[2]
NODE = shutil.which("node") or "node"

EXPECTED_DEFAULTS = {
    "note_taking.enabled": True,
    "note_taking.proactivity": "balanced",
    "note_taking.trigger_mode": "implicit_and_explicit",
    "note_taking.scope": ["preferences", "rules", "facts", "decisions", "pitfalls", "task_context", "feedback"],
    "note_taking.min_confidence": 0.6,
    "note_taking.require_source": True,
    "note_taking.max_writes_per_turn": 3,
    "note_taking.max_writes_per_session": 20,
    "note_taking.default_retention": "long_term",
    "note_taking.sensitive_capture": "deny",
    "note_taking.rule_version": 1,
    "note_taking.prompt_template_version": "note-rules-v1",
}


def write_overrides(root: Path, overrides: dict) -> Path:
    path = root / "parameters.json"
    path.write_text(json.dumps({"schema_version": 1, "overrides": overrides}, ensure_ascii=False), encoding="utf-8")
    return path


class NoteTakingRegistryTests(unittest.TestCase):
    def test_registry_defaults_and_metadata_are_the_prd_values(self):
        registry = load_registry_document()
        specs = {spec["key"]: spec for spec in registry["keys"]}
        self.assertEqual(set(NOTE_TAKING_DEFAULTS), set(EXPECTED_DEFAULTS))
        for key, expected in EXPECTED_DEFAULTS.items():
            self.assertIn(key, specs)
            spec = specs[key]
            self.assertEqual(spec["default"], expected, key)
            self.assertEqual(spec["group"], "note_taking", key)
            self.assertEqual(spec["owner"], "m2_memory_policy", key)
            self.assertEqual(spec["reloadable"], "hot", key)
            self.assertTrue(spec["v1_active"], key)
            self.assertTrue(spec["overridable"], key)
            self.assertEqual(spec["origin"], "write-policy", key)
            self.assertTrue(spec["description"], key)
            self.assertTrue(spec["contract_constraints"], key)

    def test_overrides_validate_type_range_enum_and_scope(self):
        temp = tempfile.TemporaryDirectory(prefix="knowu-note-params-")
        self.addCleanup(temp.cleanup)
        cases = [
            ({"note_taking.enabled": "yes"}, "PARAM_INVALID_TYPE"),
            ({"note_taking.proactivity": "extreme"}, "PARAM_INVALID_VALUE"),
            ({"note_taking.trigger_mode": "sometimes"}, "PARAM_INVALID_VALUE"),
            ({"note_taking.scope": []}, "PARAM_INVALID_VALUE"),
            ({"note_taking.scope": ["bogus"]}, "PARAM_INVALID_VALUE"),
            ({"note_taking.scope": ["facts", "facts"]}, "PARAM_INVALID_VALUE"),
            ({"note_taking.min_confidence": 1.2}, "PARAM_INVALID_VALUE"),
            ({"note_taking.min_confidence": -0.1}, "PARAM_INVALID_VALUE"),
            ({"note_taking.require_source": "true"}, "PARAM_INVALID_TYPE"),
            ({"note_taking.max_writes_per_turn": 0}, "PARAM_INVALID_VALUE"),
            ({"note_taking.max_writes_per_turn": 101}, "PARAM_INVALID_VALUE"),
            ({"note_taking.max_writes_per_session": 0}, "PARAM_INVALID_VALUE"),
            ({"note_taking.max_writes_per_session": 501}, "PARAM_INVALID_VALUE"),
            ({"note_taking.default_retention": "forever"}, "PARAM_INVALID_VALUE"),
            ({"note_taking.sensitive_capture": "allow"}, "PARAM_INVALID_VALUE"),
            ({"note_taking.rule_version": 0}, "PARAM_INVALID_VALUE"),
            ({"note_taking.max_writes_per_turn": 2.5}, "PARAM_INVALID_TYPE"),
        ]
        for overrides, expected in cases:
            with self.subTest(overrides=overrides):
                path = write_overrides(Path(temp.name), overrides)
                with self.assertRaises(ParameterError) as ctx:
                    ParameterStore(path)
                self.assertEqual(ctx.exception.code, expected)


class NoteTakingRenderTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="knowu-note-render-")
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)

    def test_default_render_is_byte_stable_and_matches_ct03(self):
        ct03 = json.loads((ROOT / "spec" / "ct03_prompt_block.json").read_text(encoding="utf-8"))
        store = ParameterStore()
        self.addCleanup(store.close)
        first = render_stable_core(store)
        second = render_stable_core(store)
        self.assertEqual(first, second)
        self.assertEqual(hashlib.sha256(first.encode("utf-8")).hexdigest(), STABLE_CORE_RENDER_SHA256)
        self.assertEqual(hashlib.sha256(first.encode("utf-8")).hexdigest(), ct03["block_render"]["stable_core_sha256"])
        self.assertEqual(len(first), ct03["block_render"]["chars"])
        self.assertLessEqual(len(first), 1600)
        self.assertIn("rule_version=1", first)
        self.assertIn("template=note-rules-v1", first)
        self.assertIn("主动记笔记（动态规则", first)
        self.assertIn("最新用户消息", first)
        self.assertNotIn("时间线任务计划", first)
        self.assertNotIn("当前任务名或每步下一步描述", first)
        self.assertNotIn("用户明确说「记住」或采纳", first)
        self.assertNotIn("跨步骤、跨压缩后仍需遵守", first)

    def test_parameter_changes_render_changed_rules_and_same_params_stay_stable(self):
        base = render_stable_core(ParameterStore(write_overrides(self.root, {})))
        changed_path = write_overrides(
            self.root,
            {
                "note_taking.proactivity": "high",
                "note_taking.scope": ["preferences", "facts"],
                "note_taking.min_confidence": 0.75,
                "note_taking.require_source": False,
                "note_taking.max_writes_per_turn": 7,
                "note_taking.max_writes_per_session": 42,
                "note_taking.default_retention": "session",
                "note_taking.rule_version": 2,
            },
        )
        store_a = ParameterStore(changed_path)
        store_b = ParameterStore(changed_path)
        changed_a = render_stable_core(store_a)
        changed_b = render_stable_core(store_b)
        self.assertNotEqual(base, changed_a)
        self.assertEqual(changed_a, changed_b)
        for token in (
            "rule_version=2",
            "proactivity=high",
            "min_confidence=0.75",
            "require_source=false",
            "scope：偏好、事实",
            "每轮≤7条",
            "每会话≤42条",
            "default_retention=session",
        ):
            self.assertIn(token, changed_a)
        self.assertIn("scope：偏好、事实。", changed_a)  # scope list shrinks accordingly
        self.assertNotIn("scope：偏好、规则/纠正", changed_a)

    def test_enabled_false_omits_dynamic_rule_section(self):
        path = write_overrides(self.root, {"note_taking.enabled": False})
        store = ParameterStore(path)
        self.addCleanup(store.close)
        note = render_note_taking_rules(store)
        self.assertFalse(note["enabled"])
        self.assertEqual(note["text"], "")
        core = render_stable_core(store)
        self.assertNotIn("主动记笔记", core)
        self.assertNotIn("rule_version=", core)
        self.assertNotIn("最新用户消息", core)
        self.assertIn("## KnowU 本地记忆（稳定规则）", core)
        self.assertIn("用完回写", core)

    def test_render_failure_falls_back_to_safe_default_with_warning(self):
        store = ParameterStore()

        class BrokenSource:
            def __init__(self):
                self._store = ParameterStore()

            def __getattr__(self, name):
                return getattr(self._store, name)

            def get(self, key):
                if key == "note_taking.min_confidence":
                    return 9.9  # invalid -> renderer must fall back, not raise
                return self._store.get(key)

        warnings = []
        result = render_note_taking_rules(BrokenSource(), warnings.append)
        self.assertTrue(result["fallback"])
        self.assertEqual(result["rule_version"], "fallback")
        self.assertIn("安全默认", result["text"])
        self.assertIn("凭据", result["text"])
        self.assertEqual(len(warnings), 1)
        self.assertEqual(warnings[0]["code"], "note_rules_render_fallback")
        with self.assertLogs("knowu.mcp.note_rules", level="WARNING"):
            core = render_stable_core(BrokenSource())
        self.assertIn("安全默认", core)
        self.assertIn("## KnowU 本地记忆（稳定规则）", core)
        catalog = ToolCatalog.load(BrokenSource())
        with self.assertLogs("knowu.mcp.note_rules", level="WARNING"):
            instructions = catalog.instructions()
        self.assertIn("安全默认", instructions)
        self.assertIn("save_memory", {tool["name"] for tool in catalog.list_tools()})
        store.close()

    def test_mcp_instructions_follow_parameter_source_and_clean_old_wording(self):
        base_dir = self.root / "base"
        changed_dir = self.root / "changed"
        base_dir.mkdir(parents=True, exist_ok=True)
        changed_dir.mkdir(parents=True, exist_ok=True)
        base_path = write_overrides(base_dir, {})
        store = ParameterStore(base_path)
        self.addCleanup(store.close)
        catalog = ToolCatalog.load(store)
        before = catalog.instructions()
        self.assertIn("主动记笔记（动态规则", before)
        self.assertIn("rule_version=1", before)
        save_tool = {tool["name"]: tool for tool in catalog.list_tools()}["save_memory"]
        description = save_tool["description"]
        self.assertIn("主动识别到值得日后复用", description)
        self.assertIn("动态渲染", description)
        self.assertIn("confidence", save_tool["inputSchema"]["properties"])
        self.assertIn("note_scope", save_tool["inputSchema"]["properties"])
        self.assertNotIn("用户明确说“记住/采纳”某规则，或判断信息跨步骤、跨会话仍需遵守", description)
        self.assertNotIn("用户明确说「记住」或采纳", before)

        changed_path = write_overrides(
            changed_dir,
            {
                "note_taking.proactivity": "low",
                "note_taking.max_writes_per_turn": 5,
                "note_taking.rule_version": 3,
            },
        )
        # same file path is hot-reloaded by settings_set; ParameterStore.reload keeps the checker honest
        changed_store = ParameterStore(changed_path)
        self.addCleanup(changed_store.close)
        changed_catalog = ToolCatalog.load(changed_store)
        after = changed_catalog.instructions()
        self.assertNotEqual(before, after)
        self.assertIn("proactivity=low", after)
        self.assertIn("每轮≤5条", after)
        self.assertIn("rule_version=3", after)
        self.assertEqual(after, render_stable_core(changed_store))

        # Hot reload on the same store changes the next inject boundary (and the
        # instructions() boundary also re-reads hot overrides itself).
        base_store = ParameterStore(base_path)
        self.addCleanup(base_store.close)
        catalog2 = ToolCatalog.load(base_store)
        self.assertEqual(catalog2.instructions(), before)
        base_path.write_text(changed_path.read_text(encoding="utf-8"), encoding="utf-8")
        self.assertEqual(catalog2.instructions(), after)

    def test_instructions_enabled_false_omits_note_rules(self):
        path = write_overrides(self.root, {"note_taking.enabled": False})
        store = ParameterStore(path)
        self.addCleanup(store.close)
        catalog = ToolCatalog.load(store)
        instructions = catalog.instructions()
        self.assertNotIn("主动记笔记", instructions)
        self.assertNotIn("rule_version=", instructions)
        self.assertIn("save_memory", {tool["name"] for tool in catalog.list_tools()})

    def test_python_and_js_renderers_are_byte_identical(self):
        override_sets = [
            {},
            {
                "note_taking.proactivity": "high",
                "note_taking.scope": ["preferences", "facts"],
                "note_taking.min_confidence": 0.75,
                "note_taking.require_source": False,
                "note_taking.max_writes_per_turn": 7,
                "note_taking.rule_version": 2,
            },
            {"note_taking.enabled": False},
        ]
        script = (
            "import {createParams} from './plugin/lib/params.mjs';"
            "import {renderStableCore} from './plugin/generated/stable-core.mjs';"
            "const params = createParams({overridesFile: process.env.KNOWU_TMP_PARAMS});"
            "process.stdout.write(JSON.stringify({text: renderStableCore(params, {silent: true})}));"
        )
        for index, overrides in enumerate(override_sets):
            with self.subTest(index=index, overrides=overrides):
                case_dir = self.root / f"cross-{index}"
                case_dir.mkdir(parents=True, exist_ok=True)
                path = write_overrides(case_dir, overrides)
                env = dict(os.environ)
                env["KNOWU_TMP_PARAMS"] = str(path)
                completed = subprocess.run(
                    [NODE, "--input-type=module", "-e", script],
                    cwd=str(ROOT),
                    env=env,
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    timeout=30,
                )
                self.assertEqual(completed.returncode, 0, completed.stderr)
                node_text = json.loads(completed.stdout)["text"]
                store = ParameterStore(path)
                try:
                    python_text = render_stable_core(store)
                finally:
                    store.close()
                self.assertEqual(node_text, python_text)


if __name__ == "__main__":
    unittest.main()
