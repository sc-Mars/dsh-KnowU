"""Tests for the README / docs sync gate (scripts/check_readme_sync.py)."""

from __future__ import annotations

import io
import json
import subprocess
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path

from scripts import check_readme_sync as guard

ROOT = Path(__file__).resolve().parents[1]

README = """# demo

## 文档

- [指南](docs/guide.md)
- [更新日志](CHANGELOG.md)
- [契约](spec/README.md)
- [随包手册](plugin/user-guide.md)
"""


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _git(root: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", "-C", str(root), *args],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        check=True,
        text=True,
        encoding="utf-8",
    )
    return proc.stdout.strip()


def _init_repo(root: Path) -> str:
    _git(root, "init", "-q")
    _git(root, "config", "core.autocrlf", "false")
    _git(root, "config", "user.name", "Docs Sync Test")
    _git(root, "config", "user.email", "docs-sync@example.invalid")
    _write(root / "README.md", README)
    _write(root / "docs" / "guide.md", "# 指南\n")
    _write(root / "CHANGELOG.md", "# Changelog\n")
    _write(root / "spec" / "README.md", "# 契约\n")
    _write(root / "plugin" / "user-guide.md", "# 用户手册\n")
    _write(root / "plugin" / "feature.mjs", "export const value = 1;\n")
    _write(root / "tests" / "test_feature.py", "def test_value():\n    assert True\n")
    _write(root / ".github" / "workflows" / "ci.yml", "name: ci\n")
    _write(root / "scripts" / "tool.py", "print('tool')\n")
    _git(root, "add", "-A")
    _git(root, "commit", "-q", "--no-verify", "-m", "base")
    return _git(root, "rev-parse", "HEAD")


def _commit(root: Path, message: str) -> str:
    _git(root, "add", "-A")
    _git(root, "commit", "-q", "--no-verify", "-m", message)
    return _git(root, "rev-parse", "HEAD")


def _run_main(*args: str) -> tuple[int, str]:
    buffer = io.StringIO()
    with redirect_stdout(buffer):
        code = guard.main(list(args))
    return code, buffer.getvalue()


class ClassificationTests(unittest.TestCase):
    def test_user_facing_groups_docs_and_exempt_paths(self) -> None:
        changes = guard.classify_paths(
            [
                "plugin/lib/feature.mjs",
                "config/app.example.json",
                "m1_memory_core/retrieval/search.py",
                "m2_memory_policy/parameters/registry.json",
                "spec/ct01_engine_mcp_tools.json",
                "package.json",
                "index.json",
                "README.md",
                "docs/install.md",
                "plugin/user-guide.md",
                "CHANGELOG.md",
                ".github/workflows/quality-gates.yml",
                "tests/plugin/feature.test.mjs",
                "scripts/check_readme_sync.py",
                "package-lock.json",
                "common/README.md",
                "AGENTS.md",
            ]
        )
        group_names = [name for name, _hint, _paths in changes.surface_groups]
        self.assertEqual(
            group_names,
            [
                "DSH 插件 / CLI / 安装与配置",
                "工具面 / 参数 / 契约",
                "引擎行为",
                "包元数据 / 发布清单",
            ],
        )
        self.assertIn("docs/install.md", changes.doc_files)
        self.assertIn("plugin/lib/feature.mjs", changes.surface_groups[0][2])
        self.assertIn("m1_memory_core/retrieval/search.py", changes.surface_groups[2][2])
        self.assertIn("index.json", changes.surface_groups[3][2])
        self.assertIn("tests/plugin/feature.test.mjs", changes.ignored)
        self.assertIn("AGENTS.md", changes.ignored)
        self.assertIn("common/README.md", changes.ignored)

    def test_unknown_non_markdown_path_falls_back_to_other_group(self) -> None:
        changes = guard.classify_paths(["new_top_level.bin"])
        self.assertEqual([name for name, _hint, _paths in changes.surface_groups], ["其他（未分类路径）"])

    def test_docs_only_paths_are_not_surface_changes(self) -> None:
        changes = guard.classify_paths(["README.md", "docs/user-guide.md", "CHANGELOG.md"])
        self.assertEqual(changes.surface_groups, [])
        self.assertEqual(len(changes.doc_files), 3)

    def test_public_docs_include_third_party_notices_and_markdown_only_in_docs(self) -> None:
        changes = guard.classify_paths(["package.json", "THIRD_PARTY_NOTICES.md"])
        self.assertEqual(changes.doc_files, ["THIRD_PARTY_NOTICES.md"])
        self.assertIn("package.json", changes.surface_groups[0][2])

        changes = guard.classify_paths(["plugin/feature.mjs", "docs/diagram.png"])
        self.assertEqual(changes.doc_files, [])
        self.assertIn("plugin/feature.mjs", changes.surface_groups[0][2])
        self.assertIn("docs/diagram.png", changes.ignored)

        changes = guard.classify_paths(["docs/diagram.png"])
        self.assertEqual(changes.doc_files, [])
        self.assertEqual(changes.surface_groups, [])
        self.assertIn("docs/diagram.png", changes.ignored)

    def test_override_line_requires_reason_and_rejects_placeholders(self) -> None:
        for line in (
            "Docs-Impact: none — 仅内部重构，无用户可见变化",
            "docs-impact: NONE - internal refactor only",
            "- Docs-Impact: none — 仅格式化处理",
        ):
            hit = guard.find_override([("abc1234", f"refactor: x\n\n{line}\n")])
            self.assertIsNotNone(hit, line)
            self.assertEqual(hit.source, "最终提交 abc1234")
            self.assertTrue(hit.reason)
        for line in (
            "Docs-Impact: none",
            "Docs-Impact: none —",
            "Docs-Impact: none — ",
            "Docs-Impact: none : 仅内部重构",
            "Docs-Impact: none — ab",
            "Docs-Impact: none — 原因",
            "Docs-Impact: none — 一句话原因",
            "Docs-Impact: none — 具体原因",
            "Docs-Impact: none — <至少 4 个字的具体原因>",
            "Docs-Impact: none at all?",
            "Docs-Impact: nope",
            "My Docs-Impact: none — internal refactor",
            "see Docs-Impact: none — internal refactor only",
            "Docs-Impact：none — 仅内部重构",
        ):
            self.assertIsNone(guard.find_override([("abc", line)]), line)
        self.assertIsNone(guard.find_override([("abc", "no trailer here")]))
        self.assertIsNone(guard.find_override([]))


class RepositoryReadmeTests(unittest.TestCase):
    def test_repository_readme_static_checks_pass(self) -> None:
        code, output = _run_main("--root", str(ROOT), "--static-only")
        self.assertEqual(code, 0, output)
        self.assertIn("文档索引已覆盖", output)
        self.assertIn("相对链接全部有效", output)

    def test_repository_public_docs_use_current_release_wording(self) -> None:
        """当前版本 5.1.3 的包内文档反映正式发布真实事实，保留 v5.1.2/v5.1.1 历史事实，不含候选/未发布草稿或过期当前口径。"""
        package = json.loads((ROOT / "package.json").read_text(encoding="utf-8"))
        version = package["version"]
        self.assertRegex(version, r"^\d+\.\d+\.\d+$")
        readme = (ROOT / "README.md").read_text(encoding="utf-8")
        self.assertIn(f"**当前版本**：`dsh-knowu@{version}`", readme)
        self.assertIn(f"安装请使用 `dsh-knowu@{version}`", readme)
        self.assertIn("**正式发布**：**v5.1.3 已于 2027-01-02 正式发布**", readme)
        self.assertIn("https://github.com/sc-Mars/dsh-KnowU/releases/tag/v5.1.3", readme)
        self.assertIn("2027-01-02T11:27:07Z", readme)
        self.assertIn("npm latest 为 `dsh-knowu@5.1.3`", readme)
        self.assertIn("2027-01-02T11:31:34Z", readme)
        self.assertIn(
            "integrity `sha512-jtt2uuie2GvOzxL5kbK/Sc2pbBUcX0vJKap+Y1At2fDOVkhprw8Ovoqhs4/NHYqPsmzEtXdvp3WNkSc/cPQiXg==`",
            readme,
        )
        self.assertIn("shasum `b6cdb6664aa912b54f6a8ac9799f0d2b300c0849`", readme)
        self.assertIn("53278781729", readme)
        self.assertIn("53280265831", readme)
        self.assertIn("53290847517", readme)
        self.assertIn("**先前正式发布版本 v5.1.2**：**v5.1.2 已于 2027-01-02 正式发布**", readme)
        self.assertIn("https://github.com/sc-Mars/dsh-KnowU/releases/tag/v5.1.2", readme)
        self.assertIn("v5.1.2 发布时 npm 上该版本为 `dsh-knowu@5.1.2`", readme)
        self.assertNotIn("**最近一次正式发布**", readme)
        self.assertNotIn("**上一个已正式发布版本**", readme)
        self.assertNotIn("**上一正式发布版本**", readme)
        self.assertNotIn("以 npm registry 实际可用版本为准", readme)
        for needle in (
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
            "首次会话一次性提示词接入通知",
            "首次会话提示与 selfcheck 边界",
            "不静默写 `AGENTS.md`",
            "Node 214/214",
        ):
            self.assertNotIn(stale, readme, stale)
        for stale in (
            "尚未正式发布",
            "本候选文档",
            "候选文档生成时",
            "未发布（目标",
            "## 未发布",
            "Release notes 草稿",
            "目标版本",
            "目标 v5.1.3",
            "v5.1.3 未发布",
            "v5.1.3 尚未",
            "**正式发布**：**v5.1.2",
            "v5.1.2 已知限制与验证边界",
        ):
            self.assertNotIn(stale, readme, stale)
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
            "m4_channels_hosts/README.md",
        ):
            text = (ROOT / rel).read_text(encoding="utf-8")
            # CHANGELOG 历史段（v5.1.2 及更早）逐字保留，旧口径扫描只看 5.1.3 当前段。
            if rel == "CHANGELOG.md":
                text = text[: text.index("## 5.1.2 – ")]
            for stale in (
                "尚未正式发布",
                f"v{version} 尚未",
                f"v{version} 未发布",
                "待发布",
                "目标版本",
                f"目标 v{version}",
                "Release notes 草稿",
                "## 未发布",
                "未发布（目标",
                "本候选文档",
                "候选文档生成时",
                "User-Agent: dsh-knowu/5.1.2",
                "User-Agent: dsh-knowu/5.1.1",
                "**上一正式发布版本**",
                "以 npm registry 实际可用版本为准",
            ):
                self.assertNotIn(stale, text, f"{rel}: {stale}")
            if rel == "CHANGELOG.md":
                self.assertNotIn("草稿", text, rel)
            self.assertNotIn("（233 个文件", text, rel)
        changelog = (ROOT / "CHANGELOG.md").read_text(encoding="utf-8")
        marker = "## 5.1.2 – "
        current_changelog = changelog[: changelog.index(marker)]
        history_changelog = changelog[changelog.index(marker) :]
        self.assertTrue(current_changelog.startswith("# Changelog\n\n## 5.1.3 – 2027-01-02\n"), current_changelog[:60])
        for needle in (
            "https://github.com/sc-Mars/dsh-KnowU/releases/tag/v5.1.3",
            "2027-01-02T11:27:07Z",
            "2027-01-02T11:31:34Z",
            "npm latest 为 `dsh-knowu@5.1.3`",
            "integrity `sha512-jtt2uuie2GvOzxL5kbK/Sc2pbBUcX0vJKap+Y1At2fDOVkhprw8Ovoqhs4/NHYqPsmzEtXdvp3WNkSc/cPQiXg==`",
            "shasum `b6cdb6664aa912b54f6a8ac9799f0d2b300c0849`",
            "53278781729",
            "53280265831",
            "53290847517",
            "986ae35574c4ce885e2ae43837ddab2a14c86d31",
            "321fb328f6924d72e7b05f9d589570b043e3c2d1",
            "15 个资产",
            "304 个文件",
            "absent",
            "不是 `degraded`",
            "包括 `absent`",
            "提示词接入的一次性通知（#5）",
            "任意真实用户会话的下一步（`agent/pre-step` step 1）",
            "每 `data_root` × 缺失周期 × `notice_id` 只提示一次",
            "缺块或结构异常时不会静默创建/修复",
            "已有合法托管块（包括合法但 stale 的块）仍按既有行为自动刷新跟随当前参数",
            "Linux quality-gates：Python 1235 项 OK、skip 1，Node 214 pass / 0 skip / 0 fail",
            "Windows Python 3.11：Python 1235 项 OK、skip 1，Node 214 pass / 0 skip / 0 fail",
            "213 pass / 1 skip / 0 fail",
        ):
            self.assertIn(needle, current_changelog, needle)
        for stale in (
            "首次会话",
            "Node 214/214",
            "不静默写 `AGENTS.md`",
            "不自动修改 AGENTS.md",
        ):
            self.assertNotIn(stale, current_changelog, stale)
        self.assertIn("## 5.1.2 – 2027-01-02", history_changelog)
        self.assertIn("https://github.com/sc-Mars/dsh-KnowU/releases/tag/v5.1.2", history_changelog)
        self.assertIn("npm latest 为 `dsh-knowu@5.1.2`", history_changelog)
        self.assertIn("## 5.1.1 – 2027-01-01", history_changelog)
        for rel in ("docs/install.md", "docs/agent-install.md"):
            text = (ROOT / rel).read_text(encoding="utf-8")
            self.assertIn("**正式发布（2027-01-02）**：v5.1.3 已正式发布", text, rel)
            self.assertIn("**先前正式发布版本 v5.1.2**：**v5.1.2 已于 2027-01-02 正式发布**", text, rel)
            self.assertIn("https://github.com/sc-Mars/dsh-KnowU/releases/tag/v5.1.3", text, rel)
            self.assertIn("npm latest 为 `dsh-knowu@5.1.3`", text, rel)
            self.assertIn("2027-01-02T11:31:34Z", text, rel)
            self.assertIn("integrity `sha512-jtt2uuie…`", text, rel)
            self.assertIn(f"当前版本为 **v{version}**，安装请使用 `dsh-knowu@{version}`", text, rel)
        user_guide = (ROOT / "docs" / "user-guide.md").read_text(encoding="utf-8")
        self.assertIn("https://github.com/sc-Mars/dsh-KnowU/releases/tag/v5.1.3", user_guide)
        self.assertIn("npm latest 为 `dsh-knowu@5.1.3`", user_guide)
        self.assertIn("2027-01-02T11:31:34Z", user_guide)
        plugin_guide = (ROOT / "plugin" / "user-guide.md").read_text(encoding="utf-8")
        self.assertIn("2027-01-02 已正式发布，npm latest 为 `dsh-knowu@5.1.3`", plugin_guide)
        for rel in ("THIRD_PARTY_NOTICES.md", "NOTICE"):
            text = (ROOT / rel).read_text(encoding="utf-8")
            self.assertIn(f"v{version}", text, rel)
        self.assertIn(f"KnowU v{version} 交付所用", (ROOT / "spec" / "README.md").read_text(encoding="utf-8"))
        self.assertIn(
            f"User-Agent: dsh-knowu/{version}",
            (ROOT / "m5_platform" / "README.md").read_text(encoding="utf-8"),
        )
        self.assertIn(
            f"当前 v{version}",
            (ROOT / "m4_channels_hosts" / "README.md").read_text(encoding="utf-8"),
        )

    def test_workflow_does_not_pass_pr_body_to_the_gate(self) -> None:
        workflow = (ROOT / ".github" / "workflows" / "quality-gates.yml").read_text(encoding="utf-8")
        self.assertNotIn("PR_BODY", workflow)
        self.assertNotIn("--override-text-file", workflow)
        self.assertIn('--head "$PR_HEAD_SHA"', workflow)
        self.assertIn("github.event.pull_request.head.sha", workflow)


class ChangeGateIntegrationTests(unittest.TestCase):
    def test_plugin_change_without_docs_fails_with_fix_instructions(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            base = _init_repo(root)
            _write(root / "plugin" / "feature.mjs", "export const value = 2;\n")
            head = _commit(root, "feat: change plugin")
            code, output = _run_main("--root", str(root), "--base", base, "--head", head)
            self.assertEqual(code, 1, output)
            for needle in (
                "plugin/feature.mjs",
                "DSH 插件 / CLI / 安装与配置",
                "README「安装」",
                "README.md、CHANGELOG.md、docs/**/*.md",
                "THIRD_PARTY_NOTICES.md",
                "Docs-Impact: none — <至少 4 个字的具体原因>",
            ):
                self.assertIn(needle, output)

    def test_same_commit_docs_update_passes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            base = _init_repo(root)
            _write(root / "plugin" / "feature.mjs", "export const value = 2;\n")
            _write(root / "docs" / "guide.md", "# 指南\n\n补充用法说明。\n")
            head = _commit(root, "feat: change plugin and document it")
            code, output = _run_main("--root", str(root), "--base", base, "--head", head)
            self.assertEqual(code, 0, output)
            self.assertIn("已同步公开文档", output)
            self.assertIn("docs/guide.md", output)

    def test_tests_ci_and_scripts_are_exempt(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            base = _init_repo(root)
            _write(root / "tests" / "test_feature.py", "def test_value():\n    assert 1 == 1\n")
            _write(root / ".github" / "workflows" / "ci.yml", "name: ci\non: push\n")
            _write(root / "scripts" / "tool.py", "print('tool changed')\n")
            head = _commit(root, "test: tweak tests and ci")
            code, output = _run_main("--root", str(root), "--base", base, "--head", head)
            self.assertEqual(code, 0, output)
            self.assertIn("豁免范围", output)

    def test_docs_only_change_passes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            base = _init_repo(root)
            _write(root / "README.md", README + "\n补充说明。\n")
            head = _commit(root, "docs: tweak readme")
            code, output = _run_main("--root", str(root), "--base", base, "--head", head)
            self.assertEqual(code, 0, output)
            self.assertIn("仅涉及公开文档", output)

    def test_commit_message_trailer_exempts_source_only_change(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            base = _init_repo(root)
            _write(root / "plugin" / "feature.mjs", "export const value = 3;\n")
            head = _commit(
                root,
                "refactor: internal only\n\nDocs-Impact: none — 纯内部重构，无用户可见变化\n",
            )
            code, output = _run_main("--root", str(root), "--base", base, "--head", head)
            self.assertEqual(code, 0, output)
            self.assertIn("显式声明无文档影响", output)
            self.assertIn("提交", output)
            self.assertIn("纯内部重构", output)

    def test_exemption_in_old_commit_does_not_cover_later_change(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            base = _init_repo(root)
            _write(root / "tests" / "test_feature.py", "def test_value():\n    assert 2 == 2\n")
            first = _commit(root, "test: internal cleanup\n\nDocs-Impact: none — 仅测试内部清理\n")
            _write(root / "plugin" / "feature.mjs", "export const value = 8;\n")
            second = _commit(root, "feat: change plugin without docs")
            code, output = _run_main("--root", str(root), "--base", base, "--head", second)
            self.assertEqual(code, 1, output)
            self.assertIn("plugin/feature.mjs", output)
            self.assertNotIn("显式声明无文档影响", output)
            self.assertNotEqual(first, second)

    def test_final_merge_commit_message_can_exempt(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _init_repo(root)
            _git(root, "switch", "-q", "-c", "feature")
            _write(root / "plugin" / "feature.mjs", "export const value = 9;\n")
            feature_commit = _commit(root, "refactor: internal only")
            _git(root, "switch", "-q", "-")
            _write(root / "tests" / "test_feature.py", "def test_value():\n    assert 9 == 9\n")
            main_tip = _commit(root, "test: main advances independently")
            _git(
                root,
                "merge",
                "-q",
                "--no-ff",
                "feature",
                "-m",
                "Merge feature\n\nDocs-Impact: none — 合并仅内部改动，无用户可见变化",
            )
            merge_commit = _git(root, "rev-parse", "HEAD")
            code, output = _run_main("--root", str(root), "--base", main_tip, "--head", merge_commit)
            self.assertEqual(code, 0, output)
            self.assertIn("显式声明无文档影响", output)
            # The feature commit itself has no trailer; only the final merge commit may exempt.
            code, output = _run_main("--root", str(root), "--base", main_tip, "--head", feature_commit)
            self.assertEqual(code, 1, output)

    def test_pr_description_text_cannot_exempt(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _init_repo(root)
            with redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as caught:
                guard.main(
                    [
                        "--root",
                        str(root),
                        "--static-only",
                        "--override-text-file",
                        "pr-body.txt",
                    ]
                )
            self.assertEqual(caught.exception.code, 2)

    def test_rename_from_surface_into_exempt_dir_still_triggers(self) -> None:
        for target in ("tests/feature.mjs", "scripts/feature.mjs"):
            with self.subTest(target=target), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                base = _init_repo(root)
                _git(root, "mv", "plugin/feature.mjs", target)
                head = _commit(root, f"refactor: move plugin/feature.mjs to {target}")
                code, output = _run_main("--root", str(root), "--base", base, "--head", head)
                self.assertEqual(code, 1, output)
                self.assertIn("plugin/feature.mjs", output)

    def test_rename_within_exempt_dirs_passes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            base = _init_repo(root)
            _git(root, "mv", "tests/test_feature.py", "tests/test_renamed.py")
            head = _commit(root, "test: rename test file")
            code, output = _run_main("--root", str(root), "--base", base, "--head", head)
            self.assertEqual(code, 0, output)
            self.assertIn("豁免范围", output)

    def test_rename_tests_into_docs_with_readme_index_passes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            base = _init_repo(root)
            _git(root, "mv", "tests/test_feature.py", "docs/renamed-test.md")
            _write(root / "README.md", README + "- [重命名说明](docs/renamed-test.md)\n")
            head = _commit(root, "docs: move test notes into docs")
            code, output = _run_main("--root", str(root), "--base", base, "--head", head)
            self.assertEqual(code, 0, output)
            self.assertIn("仅涉及公开文档", output)
            self.assertIn("docs/renamed-test.md", output)

    def test_zero_or_unknown_base_skips_change_gate(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            base = _init_repo(root)
            _write(root / "plugin" / "feature.mjs", "export const value = 5;\n")
            head = _commit(root, "feat: change plugin")
            for candidate in ("0" * 40, "f" * 40):
                code, output = _run_main("--root", str(root), "--base", candidate, "--head", head)
                self.assertEqual(code, 0, output)
                self.assertIn("跳过变更区间检查", output)
            self.assertNotEqual(base, head)

    def test_working_tree_mode_requires_docs_for_dirty_surface(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _init_repo(root)
            # HEAD's commit message carries a valid trailer, but the working tree has no
            # final commit message yet: it must not exempt uncommitted surface changes.
            _write(root / "tests" / "test_feature.py", "def test_value():\n    assert True  # cleanup\n")
            _commit(root, "test: cleanup\n\nDocs-Impact: none — 仅测试内部清理\n")
            _write(root / "plugin" / "feature.mjs", "export const value = 6;\n")
            code, output = _run_main("--root", str(root))
            self.assertEqual(code, 1, output)
            self.assertIn("工作区 vs HEAD", output)
            _write(root / "docs" / "guide.md", "# 指南\n\n补充说明。\n")
            code, output = _run_main("--root", str(root))
            self.assertEqual(code, 0, output)
            self.assertIn("docs/guide.md", output)

    def test_unknown_top_level_file_requires_docs_or_override(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            base = _init_repo(root)
            _write(root / "new_top_level.bin", "binary-ish\n")
            head = _commit(root, "feat: add unknown file")
            code, output = _run_main("--root", str(root), "--base", base, "--head", head)
            self.assertEqual(code, 1, output)
            self.assertIn("其他（未分类路径）", output)

    def test_pull_request_merge_base_semantics(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _init_repo(root)
            _git(root, "switch", "-q", "-c", "feature")
            _write(root / "plugin" / "feature.mjs", "export const value = 7;\n")
            feature_commit = _commit(root, "feat: plugin change without docs")
            _git(root, "switch", "-q", "-")
            _write(root / "tests" / "test_feature.py", "def test_value():\n    assert 7 == 7\n")
            main_tip = _commit(root, "test: main advances independently")
            _git(root, "merge", "-q", "--no-ff", "feature", "-m", "merge feature")
            merge_commit = _git(root, "rev-parse", "HEAD")

            # PR checkout runs on the merge commit: the diff must still be PR-scoped,
            # not include the base branch's own changes.
            code, output = _run_main("--root", str(root), "--base", main_tip, "--head", merge_commit)
            self.assertEqual(code, 1, output)
            self.assertIn("plugin/feature.mjs", output)
            self.assertNotIn("tests/test_feature.py", output)

            # Base is not an ancestor of the feature commit: diff from merge-base.
            code, output = _run_main("--root", str(root), "--base", main_tip, "--head", feature_commit)
            self.assertEqual(code, 1, output)
            self.assertIn("merge-base", output)
            self.assertIn("plugin/feature.mjs", output)
            self.assertNotIn("tests/test_feature.py", output)

    def test_static_check_reports_missing_index_and_broken_link(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _init_repo(root)
            _write(root / "docs" / "new-page.md", "# 新页面\n")
            code, output = _run_main("--root", str(root), "--static-only")
            self.assertEqual(code, 1, output)
            self.assertIn("docs/new-page.md", output)
            self.assertIn("文档索引未链接", output)

            _write(
                root / "README.md",
                README + "- [新页面](docs/new-page.md)\n- [坏链接](docs/missing.md)\n",
            )
            code, output = _run_main("--root", str(root), "--static-only")
            self.assertEqual(code, 1, output)
            self.assertIn("docs/missing.md", output)
            self.assertNotIn("docs/new-page.md", output)


if __name__ == "__main__":
    unittest.main()
