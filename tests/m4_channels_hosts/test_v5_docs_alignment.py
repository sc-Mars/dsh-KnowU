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
            "delete_scene",
            "export_memory",
            "import_memory",
            "promote_memory",
            "reject_memory",
            "rename_scene",
            "set_scene_archived",
            "rename_project",
            "delete_project",
            "set_project_archived",
        }
        for name in unwired:
            self.assertIn("未接线占位", self.catalog.get(name).description, name)
        for name in (
            "consolidate",
            "label_confirm",
            "label_pending",
            "label_submit",
            "maintenance_preview",
            "maintenance_apply",
            "maintenance_rollback",
            "memory_merge",
            "memory_split",
            "memory_duplicate_check",
            "log_search",
        ):
            self.assertNotIn("未接线占位", self.catalog.get(name).description, name)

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

    def test_release_status_matches_public_release_and_verified_first_run(self) -> None:
        readme = (ROOT / "README.md").read_text(encoding="utf-8")
        for needle in (
            "**v5.1.1 已于 2027-01-01 正式发布**",
            "https://github.com/sc-Mars/dsh-KnowU/releases/tag/v5.1.1",
            "当前 npm latest 为 `dsh-knowu@5.1.1`",
            "15 个资产正式发布",
            "53083819192",
            "53086886277",
            "原定 v5.1.0 因 Windows CI 失败未发布",
            "`v5.1.0` tag 保留历史、不发布",
            "活动 `index.json` 已撤回 5.1.0 条目",
            "用户已明确选择方案 A",
            "不等同于 v5.1.1 最终包重验",
            "ModelScope 运行时数据集 `scMars/knowu-runtime` 已上传",
            "v5.0.1 的 runtime manifest 主源已修正为 `scMars`",
            "v5.0.0 已发布清单仍是旧地址",
            "GitHub Release 保底源",
            "真实公网/无缓存首启验证已完成（v5.1.0 实现的工作树候选包、隔离环境）",
            "首条真实 headless 会话消息在 runtime 尚未下载时即时回复",
            "约 10 秒",
            "约 21 分钟",
            "超过 5 分钟预热阈值仍保持 `warming`",
            "网页界面“下载中发送+停止按钮”未直接实测",
            "候选包/隔离环境验证不等同于最终 Release 制品在干净 VM 实测",
            "工具 32",
            "真实 dev Web 完成 3 个会话、30 次记忆工具调用与 3 次真实用户停止",
            "5.0.0 对照",
            "npm 包名 `dsh-knowu` 可直接填",
            "v5.1.1 已知限制",
        ):
            self.assertIn(needle, readme, needle)
        for stale in (
            "真实公网安装与干净机首次启动尚未验证",
            "v5.0.1 尚未发布",
            "v5.1.1 尚未发布",
            "当前 npm latest 为 `dsh-knowu@5.0.1`",
            "dsh-knowu@5.0.1",
            "待发布后回填",
            "待后续流程",
            "v5.1.1 已发布",
            "v5.1.1 为当前版本",
            "v5.1.0 已发布",
            "v5.1.0 为当前版本",
            "dsh-knowu-5.1.0.tgz",
            "User-Agent: dsh-knowu/5.1.0",
            "v5.0.1 已发布",
            "v5.0.1 为当前补丁版本",
            "`dsh-knowu@5.0.0` 已发布到 npm（latest）",
            "当前 npm latest 为 `dsh-knowu@5.0.0`",
            "插件尚未发布到 npm",
            "当前请使用上面的仓库地址",
            "本次未更新",
            "本次未更新其中的 source.commit/tag",
        ):
            self.assertNotIn(stale, readme, stale)
        changelog = (ROOT / "CHANGELOG.md").read_text(encoding="utf-8")
        self.assertRegex(changelog, re.compile(r"^## 5\.1\.1 – 2027-01-01$", re.M))
        self.assertRegex(changelog, re.compile(r"^## 5\.1\.0 – 2027-01-01$", re.M))
        self.assertRegex(changelog, re.compile(r"^## 5\.0\.1 – 2026-12-31$", re.M))
        self.assertRegex(changelog, re.compile(r"^## 5\.0\.0 – 2026-12-31$", re.M))
        self.assertLess(changelog.index("## 5.1.1"), changelog.index("## 5.1.0"))
        self.assertLess(changelog.index("## 5.1.0"), changelog.index("## 5.0.1"))
        self.assertLess(changelog.index("## 5.0.1"), changelog.index("## 5.0.0"))
        for needle in (
            "**v5.1.1 已于 2027-01-01 正式发布**",
            "https://github.com/sc-Mars/dsh-KnowU/releases/tag/v5.1.1",
            "当前 npm latest 为 `dsh-knowu@5.1.1`",
            "15 个资产正式发布",
            "53083819192",
            "53086886277",
            "V2 完整记忆范围",
            "替代（supersede）",
            "原子回滚",
            "零删除",
            "反馈账本",
            "T1–T7",
            "静默归零/恢复",
            "候选队列与持久巩固",
            "四类检索",
            "L0–L3",
            "已知限制与验证边界",
            "46 PASS / 9 PASS_WITH_EXCEPTION / 0 FAIL",
            "973 项 OK（skipped=1）",
            "295 个成员",
            "首条真实 headless 会话消息即时回复",
            "约 10 秒",
            "约 21 分钟",
            "warming",
            "网页界面“下载中发送+停止按钮”未直接实测",
            "候选包/隔离环境验证不等同于最终 Release 制品在干净 VM 实测",
            "原定 v5.1.0 因 Windows CI 失败未发布",
            "保留历史、不发布",
            "已撤回 5.1.0 条目",
            "方案 A",
            "完整 V2",
            "`.gitattributes`",
            "test_assoc_damping.py",
            "9 条 PASS_WITH_EXCEPTION",
            "不等同于 v5.1.1 最终包重验",
        ):
            self.assertIn(needle, changelog, needle)
        self.assertNotIn("真实无缓存首次启动 E2E 尚未完成", changelog)
        self.assertNotIn("## 5.1.0 – 未发布", changelog)
        self.assertNotIn("## 5.1.1 – 未发布", changelog)
        for stale in (
            "待发布流程实际完成并回填",
            "按发布流程完成后回填",
            "待发布后回填",
            "v5.1.1 尚未发布",
            "npm latest 5.0.1",
            "当前 npm latest 为 `dsh-knowu@5.0.1`",
        ):
            self.assertNotIn(stale, changelog, stale)
        common_status = (
            "**v5.1.1 已于 2027-01-01 正式发布**",
            "https://github.com/sc-Mars/dsh-KnowU/releases/tag/v5.1.1",
            "当前 npm latest 为 `dsh-knowu@5.1.1`",
            "15 个资产正式发布",
            "53083819192",
            "53086886277",
            "原定 v5.1.0 因 Windows CI 失败未发布",
            "`v5.1.0` tag 保留历史、不发布",
            "用户已明确选择方案 A",
            "ModelScope 运行时数据集 `scMars/knowu-runtime` 已上传",
            "v5.0.1 的 runtime manifest 主源已修正为 `scMars`",
            "v5.0.0 已发布清单仍是旧地址",
            "GitHub Release 保底源",
            "真实公网/无缓存首启验证已完成（v5.1.0 实现的工作树候选包、隔离环境）",
            "首条真实 headless 会话消息在 runtime 尚未下载时即时回复",
            "约 10 秒",
            "约 21 分钟",
            "超过 5 分钟预热阈值仍保持 `warming`",
            "网页界面“下载中发送+停止按钮”未直接实测",
            "候选包/隔离环境验证不等同于最终 Release 制品在干净 VM 实测",
            "工具 32",
            "真实 dev Web 完成 3 个会话、30 次记忆工具调用与 3 次真实用户停止",
            "不等同于 v5.1.1 最终包重验",
        )
        for rel in ("README.md", "docs/install.md", "docs/agent-install.md"):
            text = (ROOT / rel).read_text(encoding="utf-8")
            for needle in common_status:
                self.assertIn(needle, text, f"{rel}: {needle}")
        for rel in ("docs/install.md", "docs/agent-install.md"):
            text = (ROOT / rel).read_text(encoding="utf-8")
            self.assertIn("当前 npm latest 为 `dsh-knowu@5.1.1`", text, rel)
            self.assertIn("v5.1.1 已于 2027-01-01 正式发布", text, rel)
            for stale in (
                "真实公网安装与干净机首次启动尚未验证",
                "v5.0.1 尚未发布",
                "v5.1.1 尚未发布",
                "当前 npm latest 为 `dsh-knowu@5.0.1`",
                "dsh-knowu@5.0.1",
                "v5.1.1 已发布",
                "v5.1.0 已发布",
                "v5.0.1 为当前补丁版本",
                "v5.0.1 已发布",
                "当前 npm latest 为 `dsh-knowu@5.0.0`",
                "npm 尚未发布",
                "npm 包尚未发布",
                "插件尚未发布到 npm",
                "当前请使用仓库地址",
                "当前请使用上面的仓库地址",
            ):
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
            for stale in (
                "待发布后验证",
                "待发布上传后验证",
                "待发布后回填",
                "v5.0.1 尚未发布",
                "v5.1.1 尚未发布",
                "v5.1.1 已发布",
                "v5.1.0 已发布",
                "当前 npm latest 为 `dsh-knowu@5.0.0`",
                "npm 尚未发布",
                "npm 包尚未发布",
                "插件尚未发布到 npm",
                "ModelScope 运行时数据集尚未上传",
                "主源待就绪",
                "许可再分发口径仍待用户确认",
                "尚未实测",
                "待完成真实公网下载验证后更新",
                "待完成真实公网/干净机首次运行时下载验证后更新",
                "真实无缓存首次启动 E2E 尚未完成",
                "真实公网安装与干净机首次启动尚未验证",
                "v5.0.1 为当前补丁版本",
            ):
                self.assertNotIn(stale, text, f"{rel}: {stale}")
        for rel in ("README.md", "docs/install.md", "docs/configuration.md", "docs/user-guide.md", "plugin/user-guide.md"):
            text = (ROOT / rel).read_text(encoding="utf-8")
            for needle in ("约 10 秒", "约 21 分钟", "warming", "未直接实测", "候选包", "隔离环境"):
                self.assertIn(needle, text, f"{rel}: {needle}")
        m5_readme = (ROOT / "m5_platform" / "README.md").read_text(encoding="utf-8")
        for needle in ("约 21 分钟", "12/12 校验", "warming", "未逐一实测"):
            self.assertIn(needle, m5_readme, needle)
        notice = (ROOT / "THIRD_PARTY_NOTICES.md").read_text(encoding="utf-8")
        self.assertNotIn("before any public distribution", notice)
        for rel in ("README.md", "CHANGELOG.md", "docs/user-guide.md", "plugin/user-guide.md"):
            text = (ROOT / rel).read_text(encoding="utf-8")
            for needle in (
                "capture.log_layer=true",
                "合并/拆分",
                "L1",
                "两事务",
                "多指针",
                "8 个连续无标点",
            ):
                self.assertIn(needle, text, f"{rel}: {needle}")
        for rel in ("README.md", "docs/user-guide.md", "plugin/user-guide.md"):
            text = (ROOT / rel).read_text(encoding="utf-8")
            self.assertIn("5 类", text, rel)

    def test_current_version_is_consistent_across_package_and_public_docs(self) -> None:
        version = "5.1.1"
        package = json.loads((ROOT / "package.json").read_text(encoding="utf-8"))
        lock = json.loads((ROOT / "package-lock.json").read_text(encoding="utf-8"))
        self.assertEqual(package["version"], version)
        self.assertEqual(lock["version"], version)
        self.assertEqual(lock["packages"][""]["version"], version)
        pyproject = (ROOT / "pyproject.toml").read_text(encoding="utf-8")
        self.assertRegex(pyproject, re.compile(r'^version = "5\.1\.1"$', re.M))
        uv_lock = (ROOT / "uv.lock").read_text(encoding="utf-8")
        self.assertRegex(
            uv_lock,
            re.compile(r'\[\[package\]\]\nname = "dsh-knowu"\nversion = "5\.1\.1"'),
        )
        policy = (ROOT / "m5_platform" / "download" / "policy.py").read_text(encoding="utf-8")
        self.assertIn(f'DOWNLOAD_USER_AGENT = "dsh-knowu/{version}"', policy)
        bootstrap = (ROOT / "plugin" / "lib" / "runtime-bootstrap.mjs").read_text(encoding="utf-8")
        self.assertIn(f'RUNTIME_DOWNLOAD_USER_AGENT = "dsh-knowu/{version}"', bootstrap)
        for rel, needle in (
            ("README.md", "**v5.1.1 已于 2027-01-01 正式发布**"),
            ("docs/install.md", "本文适用于 `dsh-knowu` `5.1.1`"),
            ("docs/user-guide.md", "# KnowU v5.1.1 用户指南"),
            ("plugin/user-guide.md", "# KnowU 用户手册（v5.1.1）"),
            ("docs/design.md", "KnowU v5.1.1 是本地优先"),
            ("THIRD_PARTY_NOTICES.md", "- Package: `dsh-knowu` version `5.1.1`"),
            ("NOTICE", "KnowU v5.1.1 (DSH plugin package: dsh-knowu)"),
        ):
            text = (ROOT / rel).read_text(encoding="utf-8")
            self.assertIn(needle, text, rel)

    def test_modelscope_runtime_namespace_is_scmars_and_github_owner_is_unchanged(self) -> None:
        manifest = json.loads((ROOT / "config" / "runtime_manifest.json").read_text(encoding="utf-8"))
        archive = manifest["targets"]["win-x64"]["archive"]
        self.assertEqual(
            archive["urls"],
            [
                "https://www.modelscope.cn/datasets/scMars/knowu-runtime/resolve/master/knowu-runtime-5.0.0-win-x64.zip",
            ],
        )
        self.assertEqual(
            archive["mirrors"],
            [
                "https://github.com/sc-Mars/dsh-KnowU/releases/download/v5.0.0/knowu-runtime-5.0.0-win-x64.zip",
            ],
        )
        for rel in ("README.md", "docs/install.md"):
            text = (ROOT / rel).read_text(encoding="utf-8")
            self.assertIn("https://www.modelscope.cn/datasets/scMars/knowu-runtime/", text, rel)
            self.assertNotIn("datasets/sc-Mars", text, rel)

    def test_bge_m3_mit_attribution_and_no_bundling_statement(self) -> None:
        third = (ROOT / "THIRD_PARTY_NOTICES.md").read_text(encoding="utf-8")
        for needle in (
            "BAAI/bge-m3",
            "MIT",
            "Beijing Academy of Artificial Intelligence",
            "北京智源人工智能研究院",
            "https://huggingface.co/BAAI/bge-m3",
            "https://www.modelscope.cn/models/BAAI/bge-m3",
            "npm package",
            "wheel",
            "portable runtime archive",
            "dataset",
            "no standalone LICENSE file",
        ):
            self.assertIn(needle, third, needle)
        for stale in (
            "still requires confirmation",
            "redistribution posture",
            "remaining verification boundary",
            "before any public distribution",
        ):
            self.assertNotIn(stale, third, stale)
        notice = (ROOT / "NOTICE").read_text(encoding="utf-8")
        for needle in (
            "MIT",
            "BAAI",
            "Beijing Academy of Artificial Intelligence",
            "北京智源人工智能研究院",
            "wheel",
            "dataset",
            "https://huggingface.co/BAAI/bge-m3",
            "https://www.modelscope.cn/models/BAAI/bge-m3",
        ):
            self.assertIn(needle, notice, needle)
        for stale in ("remaining verification boundary", "license redistribution posture", "still requires confirmation"):
            self.assertNotIn(stale, notice, stale)
        readme = (ROOT / "README.md").read_text(encoding="utf-8")
        for needle in (
            "不随 npm 包、wheel、便携运行时归档或数据集分发",
            "上游模型卡与元数据标注 MIT",
            "北京智源人工智能研究院",
            "https://huggingface.co/BAAI/bge-m3",
            "https://www.modelscope.cn/models/BAAI/bge-m3",
            "保留 MIT 许可与版权声明",
        ):
            self.assertIn(needle, readme, needle)
        for stale in ("许可再分发口径仍待用户确认", "许可再分发口径仍待确认"):
            self.assertNotIn(stale, readme, stale)
        for rel in ("docs/install.md", "docs/user-guide.md", "plugin/user-guide.md"):
            text = (ROOT / rel).read_text(encoding="utf-8")
            self.assertIn("不随 npm 包、wheel、便携运行时归档或数据集分发", text, rel)
            self.assertIn("MIT", text, rel)
            self.assertIn("北京智源人工智能研究院", text, rel)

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
        self.assertEqual(count, 233)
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
