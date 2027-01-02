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
            forbidden = (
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
            )
            if spec["name"] == "promote_concept":
                # v5.1.2 概念升格契约沿用产品条款的“源卡/源卡集”称谓（记录源卡集、不追新引用）。
                forbidden = tuple(term for term in forbidden if term != "源卡")
            for term in forbidden:
                self.assertNotIn(term, spec["description"], spec["name"])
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
            ROOT / "NOTICE",
            ROOT / "spec" / "README.md",
            ROOT / "m5_platform" / "README.md",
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
            "**当前版本**：`dsh-knowu@5.1.3`",
            "安装请使用 `dsh-knowu@5.1.3`",
            "**正式发布**：**v5.1.3 已于 2027-01-02 正式发布**",
            "https://github.com/sc-Mars/dsh-KnowU/releases/tag/v5.1.3",
            "507536702",
            "2027-01-02T11:27:07Z",
            "2027-01-02T11:31:34Z",
            "npm latest 为 `dsh-knowu@5.1.3`",
            "sha512-jtt2uuie2GvOzxL5kbK/Sc2pbBUcX0vJKap+Y1At2fDOVkhprw8Ovoqhs4/NHYqPsmzEtXdvp3WNkSc/cPQiXg==",
            "b6cdb6664aa912b54f6a8ac9799f0d2b300c0849",
            "986ae355…",
            "bffd3f60…",
            "321fb328…",
            "53278781729",
            "53280265831",
            "53290847517",
            "949c86f566761cff3556830d7b47be17a9fba8098f4b14b5c536cb5eb30ef6ad",
            "e5349b03…",
            "304 个文件",
            "**先前正式发布版本 v5.1.2**：**v5.1.2 已于 2027-01-02 正式发布**",
            "https://github.com/sc-Mars/dsh-KnowU/releases/tag/v5.1.2",
            "2027-01-02T04:57:02Z",
            "2027-01-02T05:01:33.316Z",
            "v5.1.2 发布时 npm 上该版本为 `dsh-knowu@5.1.2`",
            "53246220060",
            "53247151809",
            "53251065147",
            "b0f08f114d53b12a586d163822b4559a877da191c52ee9762cca4ff22f6e8347",
            "a881ad02…",
            "9979bced…",
            "303 个文件",
            "**v5.1.1 已于 2027-01-01 正式发布**",
            "https://github.com/sc-Mars/dsh-KnowU/releases/tag/v5.1.1",
            "v5.1.1 发布时 npm 上该版本为 `dsh-knowu@5.1.1`",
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
            "v5.1.3 已知限制与验证边界",
            # v5.1.3 提示词接入通知 / selfcheck 的诚实边界
            "真实 DSH 头宿主（无界面）",
            "本地脚本模型端点",
            "请求对话存储",
            "不保证真实模型必定转达",
            "不保证人类 GUI 直接可见",
            "设置页/斜杠命令不在本版",
            "任意真实用户会话的下一步（step 1）",
            "每 `data_root` × 缺失周期 × `notice_id` 只提示一次",
            "缺块或结构异常时不会静默创建/修复",
            "已有合法托管块（包括合法但 stale 的块）仍按既有行为自动刷新跟随当前参数",
            "Linux quality-gates：Python 1235 项 OK、skip 1，Node 214 pass / 0 skip / 0 fail",
            "Windows Python 3.11：Python 1235 项 OK、skip 1，Node 214 pass / 0 skip / 0 fail",
            "本机 Windows Node 214 项为 213 pass / 1 skip / 0 fail",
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
            # 发布就绪口径：当前版本 5.1.3 的文档不得残留候选/未发布旧句。
            "尚未正式发布",
            "v5.1.2 尚未",
            "npm latest 仍为",
            "发布前 npm latest",
            "截至 v5.1.2 发布前",
            "当前 npm latest 为 `dsh-knowu@5.1.1`",
            "本候选文档",
            "候选文档生成时",
            "**最近一次正式发布**",
            # 发布后：README 已按真实 Release/npm 事实回填，不再保留“上一个已正式发布版本 v5.1.1”旧口径。
            "**上一个已正式发布版本**",
            "**上一正式发布版本**",
            "**v5.1.2 已发布**",
            "由发布通道在真实发生后据实补记",
            "以 npm registry 实际可用版本为准",
            "待发布",
            "Release notes 草稿",
            "目标版本",
            "目标 v5.1.3",
            "## 未发布",
            "未发布（目标",
            "**正式发布**：**v5.1.2",
            "v5.1.2 已知限制与验证边界",
            "模型必然可见",
            "尚未经真实 DSH",
            "后续独立验证",
            "后续独立代理",
            "首次会话一次性提示词接入通知",
            "首次会话提示与 selfcheck 边界",
            "不静默写 `AGENTS.md`",
            "Node 214/214",
        ):
            self.assertNotIn(stale, readme, stale)
        changelog = (ROOT / "CHANGELOG.md").read_text(encoding="utf-8")
        self.assertRegex(changelog, re.compile(r"^## 5\.1\.3 – 2027-01-02$", re.M))
        self.assertNotRegex(changelog, re.compile(r"^## 5\.1\.3$", re.M))
        self.assertRegex(changelog, re.compile(r"^## 5\.1\.2 – 2027-01-02$", re.M))
        self.assertRegex(changelog, re.compile(r"^## 5\.1\.1 – 2027-01-01$", re.M))
        self.assertRegex(changelog, re.compile(r"^## 5\.1\.0 – 2027-01-01$", re.M))
        self.assertRegex(changelog, re.compile(r"^## 5\.0\.1 – 2026-12-31$", re.M))
        self.assertRegex(changelog, re.compile(r"^## 5\.0\.0 – 2026-12-31$", re.M))
        self.assertLess(changelog.index("## 5.1.3"), changelog.index("## 5.1.2"))
        self.assertLess(changelog.index("## 5.1.2"), changelog.index("## 5.1.1"))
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
            # v5.1.3 新段（当前口径）
            "## 5.1.3",
            "## 5.1.3 – 2027-01-02",
            "https://github.com/sc-Mars/dsh-KnowU/releases/tag/v5.1.3",
            "507536702",
            "2027-01-02T11:27:07Z",
            "2027-01-02T11:31:34Z",
            "npm latest 为 `dsh-knowu@5.1.3`",
            "sha512-jtt2uuie2GvOzxL5kbK/Sc2pbBUcX0vJKap+Y1At2fDOVkhprw8Ovoqhs4/NHYqPsmzEtXdvp3WNkSc/cPQiXg==",
            "shasum `b6cdb6664aa912b54f6a8ac9799f0d2b300c0849`",
            "53278781729",
            "53280265831",
            "53290847517",
            "986ae35574c4ce885e2ae43837ddab2a14c86d31",
            "bffd3f604b50d4240bdf6bf0ab5a8cbc5acc2b05",
            "321fb328f6924d72e7b05f9d589570b043e3c2d1",
            "949c86f566761cff3556830d7b47be17a9fba8098f4b14b5c536cb5eb30ef6ad",
            "e5349b039c6d3c900cf02b7f3183f1012d242091884bcf627582d30a6a7a0c02",
            "304 个文件",
            "15 个资产正式发布",
            "整体状态为 `absent`（不是 `degraded`）",
            "默认档（包括 `absent`）写出结果即 exit 0",
            "`--hard-fail` 对任何非 `ok`（含 `absent`）均返回 1",
            "结果写失败返回 2",
            "managed_block",
            "prompt-block-notice.json",
            "prompt_block_missing_v1",
            "prompt_block_abnormal_v1",
            "checks.length === 3",
            "--hard-fail",
            "0→1",
            "4 条 checks",
            "schema_version=1",
            "registry",
            "CT-3",
            "工具面",
            "退出码",
            "真实 DSH 头宿主（无界面）",
            "本地脚本模型端点",
            "请求对话存储",
            "不保证真实模型必定转达",
            "不保证人类 GUI 直接可见",
            "设置页/斜杠命令不在本版",
            "未追加真实模型转达或人类 GUI 测试",
            # v5.1.2 历史段（上一正式发布版本，逐字保留）
            "**版本状态**：本版为当前版本 **v5.1.2**，安装请使用 `dsh-knowu@5.1.2`",
            "https://github.com/sc-Mars/dsh-KnowU/releases/tag/v5.1.2",
            "2027-01-02T04:57:02Z",
            "2027-01-02T05:01:33.316Z",
            "npm latest 为 `dsh-knowu@5.1.2`",
            "53246220060",
            "53247151809",
            "53251065147",
            "b0f08f114d53b12a586d163822b4559a877da191c52ee9762cca4ff22f6e8347",
            "a881ad02ffa2c5fde44e98922d721a299c59e05af9e144cc42fdff940f258051",
            "9979bced324d19fff3a94d6976768c053be4d9fbe5dc4ffdbc2b774511354109",
            "### 自验（2027-01-02，最终 tag 树与正式发布）",
            "DSH 会话原文日志层（默认开启）",
            "dshSourceLogEnabled",
            "SETTINGS_KEY_DEPRECATED",
            "surface 替换",
            "promote_concept",
            "concept.promote_edge_type",
            "快照式",
            "2..20",
            "会话 256 / IDE 16 / 全局 8",
            "archive_lru",
            "anchor.create_rate_per_day",
            "anchor.host_auto_create_enabled",
            "UTC",
            "search.related.max_iters",
            "residual",
            "空词壳",
            "issues[]",
            "sub_reason",
            "evidence_invalid",
            "not_effective_reasons",
            "45 个契约名",
            "33",
            "1.2.0 / 238",
            "236 个",
            "11 条",
        ):
            self.assertIn(needle, changelog, needle)
        self.assertNotIn("真实无缓存首次启动 E2E 尚未完成", changelog)
        self.assertNotIn("## 5.1.0 – 未发布", changelog)
        self.assertNotIn("## 5.1.1 – 未发布", changelog)
        # 旧口径扫描只看 5.1.3 当前段；5.1.2/5.1.1/5.1.0 历史段逐字保留，
        # 其中的真实历史事实（含发布时的 npm latest）不参与现行旧句断言。
        changelog_current = changelog[: changelog.index("## 5.1.2 – ")]
        for stale in (
            "待发布流程实际完成并回填",
            "按发布流程完成后回填",
            "待发布后回填",
            "v5.1.1 尚未发布",
            "npm latest 5.0.1",
            "当前 npm latest 为 `dsh-knowu@5.0.1`",
            # 发布就绪口径：当前版本 5.1.3 段不得残留候选/未发布旧句；
            # 历史 5.1.1/5.1.0 段中的真实历史事实不受此限制。
            "尚未正式发布",
            "v5.1.2 尚未",
            "发布前 npm latest",
            "npm latest 仍是",
            "候选文档",
            "候选工作树",
            "发布前草稿",
            "待真实发布完成后据实回填",
            "本条目写入时为 v5.1.2 候选文档",
            "由发布通道在真实发生后据实补记",
            "发布就绪工作树",
            "未发布",
            "待发布",
            "草稿",
            "目标版本",
            "目标 v5.1.3",
            "Release notes 草稿",
            "## 未发布",
            "模型必然可见",
            "尚未经真实 DSH",
            "后续独立验证",
            "后续独立代理",
            "**上一正式发布版本**",
            "以 npm registry 实际可用版本为准",
            "首次会话",
            "Node 214/214",
            "不静默写 `AGENTS.md`",
            "不自动修改 AGENTS.md",
        ):
            self.assertNotIn(stale, changelog_current, stale)
        changelog_v512 = changelog[changelog.index("## 5.1.2 – ") : changelog.index("## 5.1.1 – ")]
        for needle in (
            "## 5.1.2 – 2027-01-02",
            "**正式发布（2027-01-02）**：v5.1.2 已正式发布",
            "https://github.com/sc-Mars/dsh-KnowU/releases/tag/v5.1.2",
            "npm latest 为 `dsh-knowu@5.1.2`",
            "53246220060",
            "b0f08f114d53b12a586d163822b4559a877da191c52ee9762cca4ff22f6e8347",
        ):
            self.assertIn(needle, changelog_v512, needle)
        common_status = (
            "**v5.1.1 已于 2027-01-01 正式发布**",
            "https://github.com/sc-Mars/dsh-KnowU/releases/tag/v5.1.1",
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
        for rel in ("README.md", "docs/install.md", "docs/agent-install.md"):
            text = (ROOT / rel).read_text(encoding="utf-8")
            self.assertIn("https://github.com/sc-Mars/dsh-KnowU/releases/tag/v5.1.2", text, rel)
            self.assertIn("v5.1.2 发布时 npm 上该版本为 `dsh-knowu@5.1.2`", text, rel)
            self.assertIn("**先前正式发布版本 v5.1.2**：**v5.1.2 已于 2027-01-02 正式发布**", text, rel)
            self.assertIn("2027-01-02T05:01:33.316Z", text, rel)
            self.assertIn("https://github.com/sc-Mars/dsh-KnowU/releases/tag/v5.1.3", text, rel)
            self.assertIn("npm latest 为 `dsh-knowu@5.1.3`", text, rel)
            self.assertIn("2027-01-02T11:31:34Z", text, rel)
            self.assertIn("sha512-jtt2uuie", text, rel)
            self.assertIn("b6cdb666", text, rel)
            self.assertNotIn("**上一正式发布版本**", text, rel)
            self.assertNotIn("以 npm registry 实际可用版本为准", text, rel)
        for rel in ("docs/install.md", "docs/agent-install.md"):
            text = (ROOT / rel).read_text(encoding="utf-8")
            self.assertIn("当前版本为 **v5.1.3**，安装请使用 `dsh-knowu@5.1.3`", text, rel)
            self.assertIn("**正式发布（2027-01-02）**：v5.1.3 已正式发布", text, rel)
            self.assertIn("**先前正式发布版本 v5.1.2**：**v5.1.2 已于 2027-01-02 正式发布**", text, rel)
            self.assertIn("https://github.com/sc-Mars/dsh-KnowU/releases/tag/v5.1.3", text, rel)
            self.assertIn("npm latest 为 `dsh-knowu@5.1.3`", text, rel)
            self.assertIn("2027-01-02T11:31:34Z", text, rel)
            self.assertIn("integrity `sha512-jtt2uuie…`", text, rel)
            self.assertIn("shasum `b6cdb666…`", text, rel)
            self.assertIn("non-draft/non-prerelease", text, rel)
            self.assertIn("v5.1.1 已于 2027-01-01 正式发布", text, rel)
            for stale in (
                "真实公网安装与干净机首次启动尚未验证",
                "v5.0.1 尚未发布",
                "v5.1.1 尚未发布",
                "当前 npm latest 为 `dsh-knowu@5.0.1`",
                "dsh-knowu@5.0.1",
                "当前 npm latest 为 `dsh-knowu@5.1.1`",
                "尚未正式发布",
                "v5.1.2 尚未",
                "本候选文档",
                "候选文档生成时",
                "（233 个文件",
                "dsh-knowu-5.1.1.tgz",
                "User-Agent: dsh-knowu/5.1.1",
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
                "待发布",
                "Release notes 草稿",
                "目标版本",
                "目标 v5.1.3",
                "## 未发布",
                "未发布（目标",
                "当前版本为 **v5.1.2**",
                "安装本版 v5.1.2",
                "dsh-knowu-5.1.2.tgz",
                "User-Agent: dsh-knowu/5.1.2",
                "v5.1.2 已知限制与验证边界",
                "**上一正式发布版本**",
                "以 npm registry 实际可用版本为准",
                "模型必然可见",
                "尚未经真实 DSH",
                "后续独立验证",
                "后续独立代理",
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
                "尚未正式发布",
                "v5.1.2 尚未",
                "npm latest 仍为",
                "发布前 npm latest",
                "当前 npm latest 为 `dsh-knowu@5.1.1`",
                "本候选文档",
                "候选文档生成时",
                "User-Agent: dsh-knowu/5.1.1",
                "本文适用于 `dsh-knowu` `5.1.1`",
                "本版（v5.1.1）",
                "233 个文件",
                "待发布",
                "Release notes 草稿",
                "目标版本",
                "目标 v5.1.3",
                "## 未发布",
                "未发布（目标",
                "User-Agent: dsh-knowu/5.1.2",
                "本版（v5.1.2）",
                "本文适用于 `dsh-knowu` `5.1.2`",
                "当前版本为 **v5.1.2**",
                "当前版本 `5.1.2`",
                "## v5.1.2 当前版本",
                "KnowU v5.1.2 用户指南",
                "KnowU 用户手册（v5.1.2）",
                "KnowU v5.1.2 是本地优先",
                "v5.1.2 当前",
                "v5.1.2 已知限制与验证边界",
                "## 10. v5.1.2",
                "（v5.1.2 当前口径）",
                "检索范围（v5.1.2）",
                "当前 v5.1.2",
                "**上一正式发布版本**",
                "以 npm registry 实际可用版本为准",
                "模型必然可见",
                "尚未经真实 DSH",
                "后续独立验证",
                "后续独立代理",
            ):
                self.assertNotIn(stale, text, f"{rel}: {stale}")
        user_guide = (ROOT / "docs" / "user-guide.md").read_text(encoding="utf-8")
        for needle in (
            "https://github.com/sc-Mars/dsh-KnowU/releases/tag/v5.1.3",
            "npm latest 为 `dsh-knowu@5.1.3`",
            "2027-01-02T11:31:34Z",
        ):
            self.assertIn(needle, user_guide, needle)
        plugin_guide = (ROOT / "plugin" / "user-guide.md").read_text(encoding="utf-8")
        self.assertIn("2027-01-02 已正式发布，npm latest 为 `dsh-knowu@5.1.3`", plugin_guide)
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
                "capture.log_layer",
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
        version = "5.1.3"
        package = json.loads((ROOT / "package.json").read_text(encoding="utf-8"))
        lock = json.loads((ROOT / "package-lock.json").read_text(encoding="utf-8"))
        self.assertEqual(package["version"], version)
        self.assertEqual(lock["version"], version)
        self.assertEqual(lock["packages"][""]["version"], version)
        pyproject = (ROOT / "pyproject.toml").read_text(encoding="utf-8")
        self.assertRegex(pyproject, re.compile(r'^version = "5\.1\.3"$', re.M))
        uv_lock = (ROOT / "uv.lock").read_text(encoding="utf-8")
        self.assertRegex(
            uv_lock,
            re.compile(r'\[\[package\]\]\nname = "dsh-knowu"\nversion = "5\.1\.3"'),
        )
        policy = (ROOT / "m5_platform" / "download" / "policy.py").read_text(encoding="utf-8")
        self.assertIn(f'DOWNLOAD_USER_AGENT = "dsh-knowu/{version}"', policy)
        bootstrap = (ROOT / "plugin" / "lib" / "runtime-bootstrap.mjs").read_text(encoding="utf-8")
        self.assertIn(f'RUNTIME_DOWNLOAD_USER_AGENT = "dsh-knowu/{version}"', bootstrap)
        for rel, needle in (
            ("README.md", "**当前版本**：`dsh-knowu@5.1.3`"),
            ("README.md", "安装请使用 `dsh-knowu@5.1.3`"),
            ("README.md", "**正式发布**：**v5.1.3 已于 2027-01-02 正式发布**"),
            ("README.md", "**先前正式发布版本 v5.1.2**：**v5.1.2 已于 2027-01-02 正式发布**"),
            ("docs/user-guide.md", "# KnowU v5.1.3 用户指南"),
            ("plugin/user-guide.md", "# KnowU 用户手册（v5.1.3）"),
            ("plugin/user-guide.md", "当前版本 `5.1.3`；安装请使用 `dsh-knowu@5.1.3`"),
            ("docs/design.md", "KnowU v5.1.3 是本地优先"),
            ("docs/install.md", "本文适用于 `dsh-knowu` `5.1.3`"),
            ("docs/install.md", "当前版本为 **v5.1.3**，安装请使用 `dsh-knowu@5.1.3`"),
            ("docs/agent-install.md", "当前版本 v5.1.3，安装请使用 `dsh-knowu@5.1.3`"),
            ("docs/agent-install.md", "当前版本为 **v5.1.3**，安装请使用 `dsh-knowu@5.1.3`"),
            ("docs/configuration.md", "本版（v5.1.3）"),
            ("THIRD_PARTY_NOTICES.md", "# Third-Party Notices — dsh-knowu v5.1.3"),
            ("THIRD_PARTY_NOTICES.md", "Package: `dsh-knowu` version `5.1.3`"),
            ("NOTICE", "KnowU v5.1.3"),
            ("spec/README.md", "KnowU v5.1.3 交付所用"),
            ("m5_platform/README.md", "User-Agent: dsh-knowu/5.1.3"),
            ("m4_channels_hosts/README.md", "当前 v5.1.3"),
        ):
            text = (ROOT / rel).read_text(encoding="utf-8")
            self.assertIn(needle, text, rel)
        # 所有随包公开文档/Notice 的当前版本口径统一为 5.1.3；历史 v5.1.2/v5.1.1/v5.1.0
        # 说明与退役键迁移说明保留，但不得残留“尚未正式发布/latest 旧版本”旧口径。
        for rel in (
            "README.md",
            "CHANGELOG.md",
            "docs/install.md",
            "docs/agent-install.md",
            "docs/configuration.md",
            "docs/design.md",
            "docs/user-guide.md",
            "plugin/user-guide.md",
            "THIRD_PARTY_NOTICES.md",
            "NOTICE",
            "spec/README.md",
            "m5_platform/README.md",
            "common/README.md",
            "composition/README.md",
            "m1_memory_core/README.md",
            "m2_memory_policy/README.md",
            "m2_memory_policy/injection/README.md",
            "m3_data_governance/README.md",
            "m4_channels_hosts/README.md",
            "m6_experience/README.md",
        ):
            text = (ROOT / rel).read_text(encoding="utf-8")
            # CHANGELOG 历史段（v5.1.2 及更早）逐字保留，旧口径扫描只看 5.1.3 当前段。
            scanned = text[: text.index("## 5.1.2 – ")] if rel == "CHANGELOG.md" else text
            for stale in (
                "尚未正式发布",
                "v5.1.2 尚未",
                "本候选文档",
                "候选文档生成时",
                "npm latest 仍为",
                "发布前 npm latest",
                "本条目写入时为 v5.1.2 候选文档",
                "发布前草稿可如实标注候选状态",
                "发布就绪工作树",
                "（233 个文件",
                "User-Agent: dsh-knowu/5.1.1",
                "User-Agent: dsh-knowu/5.1.2",
                "待发布",
                "目标版本",
                "目标 v5.1.3",
                "Release notes 草稿",
                "## 未发布",
                "未发布（目标",
                "**上一正式发布版本**",
                "以 npm registry 实际可用版本为准",
                "模型必然可见",
                "尚未经真实 DSH",
                "后续独立验证",
                "后续独立代理",
            ):
                self.assertNotIn(stale, scanned, f"{rel}: {stale}")
        for rel, stale in (
            ("README.md", "**最近一次正式发布**"),
            ("README.md", "**上一个已正式发布版本**"),
            ("README.md", "npm latest 为 `dsh-knowu@5.1.2`"),
            ("README.md", "**正式发布**：**v5.1.2 已于 2027-01-02 正式发布**"),
            ("README.md", "v5.1.2 已知限制与验证边界"),
            ("docs/install.md", "本文适用于 `dsh-knowu` `5.1.2`"),
            ("docs/install.md", "dsh-knowu-5.1.2.tgz"),
            ("docs/install.md", "本版（v5.1.2）"),
            ("docs/install.md", "当前版本为 **v5.1.2**"),
            ("docs/agent-install.md", "当前版本 v5.1.2"),
            ("docs/agent-install.md", "当前版本为 **v5.1.2**"),
            ("docs/configuration.md", "本版（v5.1.2）"),
            ("docs/configuration.md", "User-Agent: dsh-knowu/5.1.2"),
            ("docs/design.md", "KnowU v5.1.2 是本地优先"),
            ("docs/design.md", "v5.1.2 当前"),
            ("docs/user-guide.md", "KnowU v5.1.2 用户指南"),
            ("docs/user-guide.md", "## 10. v5.1.2 已知限制与验证边界"),
            ("docs/user-guide.md", "本版（v5.1.2）"),
            ("docs/user-guide.md", "（v5.1.2 当前口径）"),
            ("docs/user-guide.md", "检索范围（v5.1.2）"),
            ("plugin/user-guide.md", "KnowU 用户手册（v5.1.2）"),
            ("plugin/user-guide.md", "## v5.1.2 当前版本"),
            ("plugin/user-guide.md", "当前版本 `5.1.2`"),
            ("plugin/user-guide.md", "本版（v5.1.2）"),
            ("CHANGELOG.md", "待真实发布完成后据实回填"),
            ("CHANGELOG.md", "发布前草稿可如实标注候选状态"),
            ("THIRD_PARTY_NOTICES.md", "dsh-knowu v5.1.2"),
            ("THIRD_PARTY_NOTICES.md", "version `5.1.2`"),
            ("THIRD_PARTY_NOTICES.md", "in v5.1.2"),
            ("NOTICE", "KnowU v5.1.2"),
            ("spec/README.md", "KnowU v5.1.2"),
            ("m5_platform/README.md", "User-Agent: dsh-knowu/5.1.2"),
            ("m4_channels_hosts/README.md", "当前 v5.1.2"),
        ):
            text = (ROOT / rel).read_text(encoding="utf-8")
            self.assertNotIn(stale, text, f"{rel}: {stale}")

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
        self.assertEqual(count, 236)
        # 当前口径文档（含安装与 Agent 代装指引）统一为随包真实计数 236；
        # 历史 v5.1.0 的 233 仅作为历史证据保留，不作为当前计数。
        for rel in ("README.md", "docs/install.md", "docs/agent-install.md"):
            text = (ROOT / rel).read_text(encoding="utf-8")
            self.assertIn(f"{count} 个文件", text, rel)
            self.assertNotIn("233 个文件", text, rel)
            self.assertNotIn("170 个文件", text, rel)

    def _current_doc_texts(self) -> dict[str, str]:
        """当前口径文档；CHANGELOG 只取 v5.1.3 新段，历史段不参与旧句扫描。"""
        changelog = (ROOT / "CHANGELOG.md").read_text(encoding="utf-8")
        marker = re.search(r"^## 5\.1\.2 – ", changelog, re.M)
        self.assertIsNotNone(marker, "CHANGELOG 历史段 5.1.2 缺失")
        assert marker is not None
        return {
            "README.md": (ROOT / "README.md").read_text(encoding="utf-8"),
            "docs/user-guide.md": (ROOT / "docs" / "user-guide.md").read_text(encoding="utf-8"),
            "docs/design.md": (ROOT / "docs" / "design.md").read_text(encoding="utf-8"),
            "docs/install.md": (ROOT / "docs" / "install.md").read_text(encoding="utf-8"),
            "docs/agent-install.md": (ROOT / "docs" / "agent-install.md").read_text(encoding="utf-8"),
            "docs/configuration.md": (ROOT / "docs" / "configuration.md").read_text(encoding="utf-8"),
            "plugin/user-guide.md": (ROOT / "plugin" / "user-guide.md").read_text(encoding="utf-8"),
            "THIRD_PARTY_NOTICES.md": (ROOT / "THIRD_PARTY_NOTICES.md").read_text(encoding="utf-8"),
            "NOTICE": (ROOT / "NOTICE").read_text(encoding="utf-8"),
            "spec/README.md": (ROOT / "spec" / "README.md").read_text(encoding="utf-8"),
            "m5_platform/README.md": (ROOT / "m5_platform" / "README.md").read_text(encoding="utf-8"),
            "CHANGELOG.md#5.1.3": changelog[: marker.start()],
        }

    def test_v512_current_docs_cover_new_semantics(self) -> None:
        docs = self._current_doc_texts()
        combined = "\n".join(docs.values())
        for needle in (
            # ① DSH 原文日志
            "默认开启",
            "dshSourceLogEnabled",
            "SETTINGS_KEY_DEPRECATED",
            "append",
            "surface",
            "sha256",
            "log_layer_disabled",
            "log_search",
            "脱敏",
            "log_reference_index.py",
            # ② F1/F2
            "promote_concept",
            "concept.promote_edge_type",
            "concept.promote_min_refs",
            "2..20",
            "快照",
            "re-promote",
            "0.3",
            "M-160",
            # ③ 锚点
            "archive_lru",
            "anchor.create_rate_per_day",
            "anchor.host_auto_create_enabled",
            "UTC",
            "reject_new",
            # ④ 体验
            "search.related.max_iters",
            "residual",
            "degraded_level=L0",
            "method=B",
            "空词壳",
            "sub_reason",
            "evidence_invalid",
            "not_an_array",
            "not_effective_reasons",
            "g_t",
            # ⑤ 当前工具/参数/引擎源文件事实
            "45",
            "33",
            "1.2.0",
            "238",
            "236",
            "11 条",
        ):
            self.assertIn(needle, combined, f"当前文档缺少口径: {needle}")
        self.assertTrue(
            "256/16/8" in combined or "会话 256 / IDE 16 / 全局 8" in combined,
            "当前文档缺少锚点默认容量 256/16/8",
        )
        for rel in ("README.md", "docs/user-guide.md", "plugin/user-guide.md"):
            for needle in ("33", "45", "1.2.0", "238"):
                self.assertIn(needle, docs[rel], f"{rel}: {needle}")
        for rel, text in docs.items():
            for stale in (
                "V1 没有设置界面",
                "V1 没有设置页",
                "无设置页",
                "没有设置界面",
                "capture 默认关",
                "capture 默认关闭",
                "capture.log_layer=false 默认",
                "capture.log_layer=false 时",
                "每场景每日创建上限",
                "每场景日限",
                "降速拒绝",
                "M-160 暂定",
                "默认 A 待定",
                "概念升格暂定",
                "部分落实",
                "damping_max_iters=20",
                "max_iters=20",
                "16/64/256",
                "16·64·256",
                "archive_lru 或 reject_new",
                "archive_lru/reject_new",
                "可校准暂定",
                # 发布就绪口径：当前文档不得残留候选/未发布旧句。
                "尚未正式发布",
                "v5.1.2 尚未",
                "本候选文档",
                "候选文档生成时",
                "npm latest 仍为",
                "发布前 npm latest",
                "当前 npm latest 为 `dsh-knowu@5.1.1`",
                "候选工作树",
                "发布前草稿",
                "待发布",
                "Release notes 草稿",
                "目标版本",
                "目标 v5.1.3",
                "## 未发布",
                "未发布（目标",
                "**上一正式发布版本**",
                "以 npm registry 实际可用版本为准",
                "模型必然可见",
                "尚未经真实 DSH",
                "后续独立验证",
                "后续独立代理",
            ):
                self.assertNotIn(stale, text, f"{rel}: 现行旧句 {stale}")
            self.assertIsNone(
                re.search(r"路由[^。\n]{0,20}(?<!\d)36(?!\d)|(?<!\d)36\s*条路由", text),
                f"{rel}: 内部路由旧值 36（当前真实值为 11 条）",
            )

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
                "还差一步提示词接入",
                "prompt-block-notice.json",
                "prompt_block_missing_v1",
                "prompt_block_abnormal_v1",
                "declined",
                "不会建议直接运行 apply",
                "真实 DSH 头宿主（无界面）",
                "本地脚本模型端点",
                "请求对话存储",
                "不保证真实模型必定转达",
                "不保证人类 GUI 直接可见",
                "设置页/斜杠命令不在本版",
            ):
                self.assertIn(needle, normalized, f"{rel}: {needle}")
            for stale in (
                "下一次 MCP 会话或下一次 `dsh-knowu-access apply` 生效",
                "下一次注入边界",
                "模型必然可见",
                "尚未经真实 DSH",
                "后续独立验证",
                "后续独立代理",
            ):
                self.assertNotIn(stale, normalized, f"{rel}: {stale}")

    def test_managed_block_restore_guidance_never_routes_abnormal_blocks_to_apply(self) -> None:
        current_docs = (
            "README.md",
            "docs/install.md",
            "docs/agent-install.md",
            "docs/configuration.md",
            "docs/design.md",
            "docs/user-guide.md",
            "plugin/user-guide.md",
        )
        texts = {rel: re.sub(r"\s+", " ", (ROOT / rel).read_text(encoding="utf-8")) for rel in current_docs}
        changelog = (ROOT / "CHANGELOG.md").read_text(encoding="utf-8")
        marker = re.search(r"^## 5\.1\.2 – ", changelog, re.M)
        self.assertIsNotNone(marker, "CHANGELOG 历史段 5.1.2 缺失")
        assert marker is not None
        texts["CHANGELOG.md#当前段"] = re.sub(r"\s+", " ", changelog[: marker.start()])

        # 裁决口径：只有 missing（初始接入/缺失）经用户同意后显式 apply；
        # 结构异常（malformed/duplicate）时自动刷新与 apply 都会拒绝写入并保留
        # 原字节，必须先备份再人工修复。以下旧句（及同义变体）一律禁止回潮。
        legacy_patterns = (
            re.compile(
                r"初始接入或(?:托管块)?缺失\s*/\s*结构异常\s*必须\s*显式\s*`?(?:执行\s*)?(?:dsh-knowu-access\s+)?apply`?"
            ),
            re.compile(
                r"初始接入或结构异常\s*(?:仍)?\s*(?:必须|需|须|应)\s*(?:显式\s*)?(?:执行\s*)?`?(?:dsh-knowu-access\s+)?apply`?"
            ),
            re.compile(
                r"结构异常\s*(?:[（(][^）)\n]{0,40}[）)])?\s*(?:时)?\s*(?:仍)?\s*(?:必须|需|须|应)\s*(?:显式\s*)?(?:执行\s*)?`?(?:dsh-knowu-access\s+)?apply`?"
            ),
        )
        for rel, text in texts.items():
            for pattern in legacy_patterns:
                match = pattern.search(text)
                self.assertIsNone(
                    match,
                    f"{rel}: 旧口径把结构异常引向 apply: {match.group(0) if match else ''}",
                )

        for rel in current_docs:
            sentences = texts[rel].split("。")
            self.assertTrue(
                any("缺失" in sentence and "显式" in sentence and "apply" in sentence for sentence in sentences),
                f"{rel}: 缺少 缺失→显式 apply 的表述",
            )
            abnormal = [sentence for sentence in sentences if "结构异常" in sentence]
            self.assertTrue(
                any(
                    "apply" in sentence and "拒绝写入" in sentence and "备份" in sentence and "人工修复" in sentence
                    for sentence in abnormal
                ),
                f"{rel}: 缺少 结构异常→自动刷新/apply 拒绝写入、先备份再人工修复 的表述",
            )

    def test_selfcheck_four_checks_and_prompt_integration_are_documented(self) -> None:
        for rel in (
            "README.md",
            "docs/install.md",
            "docs/agent-install.md",
            "docs/user-guide.md",
            "plugin/user-guide.md",
        ):
            text = (ROOT / rel).read_text(encoding="utf-8")
            self.assertIn("managed_block", text, rel)
            self.assertIn("提示词已接入", text, rel)
            self.assertIn("不等于", text, rel)
            for stale in (
                "恰三项",
                "三项自检",
                "三项接入自检",
                "三项全 `ok`",
                "三项 `plugin_loaded`",
            ):
                self.assertNotIn(stale, text, f"{rel}: {stale}")
        for rel in (
            "README.md",
            "docs/configuration.md",
            "docs/design.md",
            "docs/user-guide.md",
            "plugin/user-guide.md",
        ):
            text = (ROOT / rel).read_text(encoding="utf-8")
            for needle in (
                "prompt-block-notice.json",
                "prompt_block_missing_v1",
                "prompt_block_abnormal_v1",
                "schema_version=1",
                "declined",
                "managed_block_stale",
                "prompt_file_unreadable",
            ):
                self.assertIn(needle, text, f"{rel}: {needle}")
        install = (ROOT / "docs" / "install.md").read_text(encoding="utf-8")
        for needle in (
            "managed_block_missing",
            "managed_block_malformed",
            "managed_block_duplicate",
            "managed_block_stale",
            "prompt_file_unreadable",
            "blocked_by_plugin_not_installed",
            "4 条 checks",
            "`--hard-fail` 由 0→1",
        ):
            self.assertIn(needle, install, f"docs/install.md: {needle}")

    def test_v513_changelog_covers_behavior_and_compatibility(self) -> None:
        changelog = (ROOT / "CHANGELOG.md").read_text(encoding="utf-8")
        start = re.search(r"^## 5\.1\.3 – 2027-01-02$", changelog, re.M)
        end = re.search(r"^## 5\.1\.2 – ", changelog, re.M)
        self.assertIsNotNone(start, "CHANGELOG 缺少 v5.1.3 正式条目")
        self.assertIsNotNone(end, "CHANGELOG 缺少 5.1.2 历史段")
        assert start is not None and end is not None
        segment = changelog[start.start():end.start()]
        for needle in (
            "## 5.1.3 – 2027-01-02",
            "https://github.com/sc-Mars/dsh-KnowU/releases/tag/v5.1.3",
            "2027-01-02T11:27:07Z",
            "2027-01-02T11:31:34Z",
            "npm latest 为 `dsh-knowu@5.1.3`",
            "986ae35574c4ce885e2ae43837ddab2a14c86d31",
            "53278781729",
            "53280265831",
            "53290847517",
            "managed_block",
            "prompt-block-notice.json",
            "prompt_block_missing_v1",
            "prompt_block_abnormal_v1",
            "checks.length === 3",
            "--hard-fail",
            "schema_version=1",
            "行为变化",
            "兼容性",
            "0→1",
            "4 条 checks",
            "registry",
            "CT-3",
            "工具面",
            "退出码",
            "真实 DSH 头宿主（无界面）",
            "本地脚本模型端点",
            "请求对话存储",
            "不保证真实模型必定转达",
            "不保证人类 GUI 直接可见",
            "设置页/斜杠命令不在本版",
            # F1：absent 整体状态与退出码
            "整体状态为 `absent`（不是 `degraded`）",
            "默认档（包括 `absent`）写出结果即 exit 0",
            "`--hard-fail` 对任何非 `ok`（含 `absent`）均返回 1",
            "结果写失败返回 2",
        ):
            self.assertIn(needle, segment, f"CHANGELOG v5.1.3: {needle}")
        for stale in ("未发布", "待发布", "草稿", "目标版本", "目标 v5.1.3", "Release notes 草稿"):
            self.assertNotIn(stale, segment, f"CHANGELOG v5.1.3: {stale}")

    def test_v513_notice_timing_write_boundary_and_test_counts_are_accurate(self) -> None:
        """v5.1.3 当前摘要/说明按真实行为与日志写清：任意真实会话 step 1、每 data_root×缺失周期×notice_id 一次、缺块/异常不静默创建或修复、合法块（含 stale）仍自动刷新；Node 计数分平台。"""
        readme = (ROOT / "README.md").read_text(encoding="utf-8")
        changelog = (ROOT / "CHANGELOG.md").read_text(encoding="utf-8")
        marker = re.search(r"^## 5\.1\.2 – ", changelog, re.M)
        self.assertIsNotNone(marker, "CHANGELOG 历史段 5.1.2 缺失")
        assert marker is not None
        current_changelog = changelog[: marker.start()]
        for name, text in (("README.md", readme), ("CHANGELOG.md#5.1.3", current_changelog)):
            for needle in (
                "任意真实用户会话的下一步",
                "每 `data_root` × 缺失周期 × `notice_id` 只提示一次",
                "缺块或结构异常时不会静默创建/修复",
                "已有合法托管块（包括合法但 stale 的块）仍按既有行为自动刷新跟随当前参数",
                "Node 214 pass / 0 skip / 0 fail",
                "213 pass / 1 skip / 0 fail",
                "Linux quality-gates",
                "Windows Python 3.11",
            ):
                self.assertIn(needle, text, f"{name}: {needle}")
            for stale in (
                "首次会话",
                "Node 214/214",
                "不静默写 `AGENTS.md`",
                "不自动修改 AGENTS.md",
            ):
                self.assertNotIn(stale, text, f"{name}: {stale}")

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
