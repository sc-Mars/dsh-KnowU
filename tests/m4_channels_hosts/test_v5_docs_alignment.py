"""Consistency checks for the public v5 documents, prompt block and tool surface."""

from __future__ import annotations

import json
import os
import re
import unittest
from pathlib import Path

from m2_memory_policy.parameters import ParameterStore
from m4_channels_hosts.mcp import ToolCatalog
from m4_channels_hosts.mcp.schema import SchemaViolation, validate_instance

ROOT = Path(__file__).resolve().parents[2]

# Mirrors plugin/lib/engine-sync.mjs collectEngineFiles(): the engine sources
# bundled into the plugin package and synced into engine_src/ at first launch.
ENGINE_PACKAGES = (
    "common",
    "composition",
    "m1_memory_core",
    "m2_memory_policy",
    "m3_data_governance",
    "m4_channels_hosts",
    "m5_platform",
    "m6_experience",
)
ENGINE_SKIP_DIRS = {
    "__pycache__",
    ".git",
    "node_modules",
    "tests",
    "test",
    "evidence",
    ".venv",
    ".pytest_cache",
    ".mypy_cache",
    ".ruff_cache",
    "dist",
    "build",
}
ENGINE_SKIP_SUFFIXES = (".pyc", ".pyo", ".md")


def bundled_engine_files() -> list[Path]:
    files: list[Path] = []
    for package in ENGINE_PACKAGES:
        package_root = ROOT / package
        if not package_root.is_dir():
            continue
        for current, dirs, names in os.walk(package_root):
            dirs[:] = sorted(name for name in dirs if name not in ENGINE_SKIP_DIRS)
            for name in sorted(names):
                path = Path(current) / name
                if not path.is_file() or path.is_symlink():
                    continue
                if name.lower().endswith(ENGINE_SKIP_SUFFIXES):
                    continue
                if re.match(r"^(test_.*\.py|.*_test\.py)$", name):
                    continue
                files.append(path)
    return files


class V5DocsAlignmentTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.catalog = ToolCatalog.load(ParameterStore())

    def test_node_length_schema_is_soft16_hard32_and_body_hard500(self) -> None:
        for name in ("save_memory", "update_memory"):
            props = self.catalog.get(name).input["properties"]
            self.assertEqual(props["title"]["maxLength"], 32, name)
            self.assertEqual(props["content"]["maxLength"], 500, name)
            self.assertIn("16", props["title"]["description"], name)
            self.assertIn("32", props["title"]["description"], name)
            self.assertIn("500", props["content"]["description"], name)
        update_props = self.catalog.get("update_memory").input["properties"]
        self.assertIn("source_ref", update_props)
        save_schema = self.catalog.get("save_memory").input
        validate_instance(save_schema, {"title": "题" * 32, "content": "文" * 500})
        with self.assertRaises(SchemaViolation):
            validate_instance(save_schema, {"title": "题" * 33, "content": "文" * 500})
        with self.assertRaises(SchemaViolation):
            validate_instance(save_schema, {"title": "题" * 16, "content": "文" * 501})

    def test_tool_descriptions_do_not_use_legacy_v4_terms(self) -> None:
        for spec in self.catalog.list_tools():
            for forbidden in (
                "卡片",
                "单卡",
                "源卡",
                "目标卡",
                "新卡标识",
                "卡数",
                "冷档",
                "提取管线",
                "整卡替换",
                "建卡前查重",
            ):
                self.assertNotIn(forbidden, spec["description"], spec["name"])
            self.assertIn("何时该用", spec["description"], spec["name"])
            self.assertIn("何时不该用", spec["description"], spec["name"])
        save_schema = self.catalog.get("save_memory").input
        self.assertNotIn("enum", save_schema["properties"]["type"], "type must stay a free string")
        self.assertNotIn("maxLength", save_schema["properties"]["content"].get("properties", {}))
        unwired = {
            "add_relation",
            "clear_memory",
            "consolidate",
            "delete_scene",
            "export_memory",
            "import_memory",
            "label_confirm",
            "label_pending",
            "label_submit",
            "promote_memory",
            "reject_memory",
            "rename_scene",
            "set_scene_archived",
            "maintenance_preview",
            "maintenance_apply",
            "maintenance_rollback",
            "memory_merge",
            "memory_split",
            "memory_duplicate_check",
            "rename_project",
            "delete_project",
            "set_project_archived",
        }
        for name in unwired:
            self.assertIn("未接线占位", self.catalog.get(name).description, name)

    def test_public_docs_have_no_legacy_promises_or_stale_defaults(self) -> None:
        doc_paths = [
            ROOT / "README.md",
            ROOT / "CHANGELOG.md",
            ROOT / "THIRD_PARTY_NOTICES.md",
            ROOT / "docs" / "install.md",
            ROOT / "docs" / "agent-install.md",
            ROOT / "docs" / "configuration.md",
            ROOT / "docs" / "design.md",
            ROOT / "docs" / "user-guide.md",
            ROOT / "docs" / "reference" / "parameters.md",
            ROOT / "plugin" / "user-guide.md",
        ]
        for path in doc_paths:
            text = path.read_text(encoding="utf-8")
            self.assertNotIn("无遥测", text, path.name)
            self.assertIsNone(re.search(r"\bT-\d{3,4}\b", text), path.name)
            for stale in ("18765", "18864", "2026-12-30.3", "注册表 93 项"):
                self.assertNotIn(stale, text, f"{path.name}: {stale}")
            self.assertNotIn("不下发正文", text, path.name)
            self.assertNotIn("不发正文", text, path.name)
            # The old wording invented a consent gate for a capture channel that
            # does not exist while hiding the automatic seed read and note taking.
            self.assertNotIn("未经你明确授权", text, path.name)
            self.assertNotIn("自动采集对话原话", text, path.name)
            self.assertNotIn("不上传外部服务", text, path.name)
            self.assertNotIn("始终拒绝", text, path.name)
            self.assertNotIn("一律拒绝", text, path.name)

    def test_release_status_matches_public_release_and_flags_pending_validation(self) -> None:
        readme = (ROOT / "README.md").read_text(encoding="utf-8")
        self.assertIn("`dsh-knowu@5.0.0` 已发布到 npm（latest）", readme)
        self.assertIn("GitHub Release v5.0.0 已上线", readme)
        self.assertIn("ModelScope 运行时数据集（`sc-Mars/knowu-runtime`）尚未上传", readme)
        self.assertIn("GitHub Release 保底源", readme)
        self.assertIn("真实公网安装与干净机首次启动尚未验证", readme)
        self.assertIn("`dsh-knowu@5.0.0`（latest）已发布，可直接填包名 `dsh-knowu`", readme)
        self.assertIn("bge-m3 许可再分发口径仍待用户确认", readme)
        self.assertNotIn("插件尚未发布到 npm", readme)
        self.assertNotIn("当前请使用上面的仓库地址", readme)
        self.assertNotIn("本次未更新", readme)
        self.assertNotIn("本次未更新其中的 source.commit/tag", readme)
        changelog = (ROOT / "CHANGELOG.md").read_text(encoding="utf-8")
        self.assertRegex(changelog, re.compile(r"^## 5\.0\.0 – 2026-12-31$", re.M))
        for rel in ("docs/install.md", "docs/agent-install.md"):
            text = (ROOT / rel).read_text(encoding="utf-8")
            for needle in (
                "`dsh-knowu@5.0.0` 已发布到 npm（latest）",
                "GitHub Release v5.0.0 已上线",
                "ModelScope 运行时数据集尚未上传",
                "真实公网/干净机首启尚未验证",
            ):
                self.assertIn(needle, text, f"{rel}: {needle}")
            for stale in ("npm 尚未发布", "npm 包尚未发布", "当前请使用仓库地址", "当前请使用上面的仓库地址"):
                self.assertNotIn(stale, text, f"{rel}: {stale}")
        for rel in (
            "README.md",
            "docs/install.md",
            "docs/agent-install.md",
            "docs/configuration.md",
            "docs/user-guide.md",
            "plugin/user-guide.md",
        ):
            text = (ROOT / rel).read_text(encoding="utf-8")
            for stale in ("待发布后验证", "待发布上传后验证", "npm 尚未发布", "npm 包尚未发布", "插件尚未发布到 npm"):
                self.assertNotIn(stale, text, f"{rel}: {stale}")
        for rel in ("README.md", "docs/install.md", "docs/configuration.md", "docs/user-guide.md", "plugin/user-guide.md"):
            text = (ROOT / rel).read_text(encoding="utf-8")
            self.assertIn("尚未实测", text, rel)
        notice = (ROOT / "THIRD_PARTY_NOTICES.md").read_text(encoding="utf-8")
        self.assertNotIn("before any public distribution", notice)

    def test_clarifications_and_limits_are_documented(self) -> None:
        user_guide = (ROOT / "docs" / "user-guide.md").read_text(encoding="utf-8")
        for needle in (
            "保留旧版可回溯",
            "来源过滤",
            "不注入正文",
            "竞争 MCP 条目",
            "硬上限 32 字",
            "硬上限 500 字",
            "2026-12-30.5",
            "1599",
        ):
            self.assertIn(needle, user_guide)
        install = (ROOT / "docs" / "install.md").read_text(encoding="utf-8")
        for needle in ("竞争性 MCP 条目", "E_SCENE_UNRESOLVED", "不含正文", "最新一条用户消息"):
            self.assertIn(needle, install)
        design = (ROOT / "docs" / "design.md").read_text(encoding="utf-8")
        for needle in ("来源门控", "不注入正文", "替代边", "host-config.mjs"):
            self.assertIn(needle, design)
        config = (ROOT / "docs" / "configuration.md").read_text(encoding="utf-8")
        self.assertIn("8765", config)
        self.assertIn("8790", config)
        self.assertIn("node.title.max_chars", config)
        self.assertIn("node.body.max_chars", config)
        query_desc = self.catalog.get("query_memory").description
        for needle in ("简单档简短预览", "预览即全文", "不保证不下发全文", "不默认强制下发完整正文"):
            self.assertIn(needle, query_desc)
        for doc in (user_guide, design):
            for needle in ("预览即全文", "不保证不下发全文"):
                self.assertIn(needle, doc)
        for needle in ("本机检索种子", "不会把整段对话原话自动入库"):
            self.assertIn(needle, user_guide)
        for needle in ("模型提供方会收到", "不是宿主认证", "非完整 DLP", "流程令牌"):
            self.assertIn(needle, user_guide)

    def test_public_docs_engine_source_count_matches_bundled_files(self) -> None:
        count = len(bundled_engine_files())
        self.assertEqual(count, 174)
        for rel in ("README.md", "docs/install.md", "docs/agent-install.md"):
            text = (ROOT / rel).read_text(encoding="utf-8")
            self.assertIn(f"{count} 个文件", text, rel)
            self.assertNotIn("170 个文件", text, rel)

    def test_stable_core_states_title_soft_and_hard_limits(self) -> None:
        ct03 = json.loads((ROOT / "spec" / "ct03_prompt_block.json").read_text(encoding="utf-8"))
        tools = next(item for item in ct03["stable_core"]["sections"] if item["id"] == "tools")["text"]
        self.assertIn("建议≤16字", tools)
        self.assertIn("硬上限32字", tools)
        self.assertLessEqual(ct03["block_render"]["chars"], ct03["stable_core"]["max_chars"])
        self.assertNotIn("六类", tools)

    def test_managed_block_auto_refresh_timing_is_documented(self) -> None:
        for rel in (
            "README.md",
            "docs/configuration.md",
            "docs/design.md",
            "docs/user-guide.md",
            "plugin/user-guide.md",
        ):
            text = (ROOT / rel).read_text(encoding="utf-8")
            normalized = re.sub(r"\s+", " ", text)
            for needle in (
                "下一次 `initialize`",
                "agent/created",
                "step 1",
                "写前备份、锁内原子替换",
                "不会创建或修复缺失/结构异常的托管块",
                "dsh-knowu-access apply",
            ):
                self.assertIn(needle, normalized, f"{rel}: {needle}")
            for stale in (
                "下一次 MCP 会话或下一次 `dsh-knowu-access apply` 生效",
                "下一次注入边界",
            ):
                self.assertNotIn(stale, normalized, f"{rel}: {stale}")

    def test_dsh_session_access_commands_and_index_source_are_copyable(self) -> None:
        for rel in (
            "README.md",
            "docs/install.md",
            "docs/agent-install.md",
            "docs/user-guide.md",
            "plugin/user-guide.md",
        ):
            text = (ROOT / rel).read_text(encoding="utf-8")
            self.assertIn("DSH_NODE_EXECUTABLE", text, rel)
            self.assertIn("ELECTRON_RUN_AS_NODE", text, rel)
            self.assertIn(r"node_modules\dsh-knowu\bin\dsh-knowu-access.mjs", text, rel)
            in_fence = False
            for line in text.splitlines():
                if line.strip().startswith("```"):
                    in_fence = not in_fence
                    continue
                if in_fence:
                    self.assertFalse(
                        line.strip().startswith("dsh-knowu-access "),
                        f"{rel}: PATH-style command inside code fence: {line.strip()}",
                    )
        for rel in ("README.md", "docs/install.md", "docs/agent-install.md"):
            text = (ROOT / rel).read_text(encoding="utf-8")
            self.assertIn("git+https://github.com/sc-Mars/dsh-KnowU.git", text, rel)
        for rel in ("docs/install.md", "docs/agent-install.md"):
            text = (ROOT / rel).read_text(encoding="utf-8")
            self.assertNotIn("`https://github.com/sc-Mars/dsh-KnowU`", text, rel)

    def test_tool_specs_and_snapshot_have_no_internal_task_ids(self) -> None:
        for rel in (
            "m4_channels_hosts/mcp/tool_specs.json",
            "spec/ct01_engine_mcp_tools.json",
            "spec/ct03_prompt_block.json",
            "spec/runtime-interface.appendix.json",
        ):
            text = (ROOT / rel).read_text(encoding="utf-8")
            self.assertIsNone(re.search(r"\bT-\d{3,4}\b", text), rel)


if __name__ == "__main__":
    unittest.main()
