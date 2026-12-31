"""Checks for .github/workflows/publish.yml (GitHub Release -> npm Trusted Publishing).

不需要第三方依赖：直接按 workflow 文本取出各 step 进行结构断言（环境里有 PyYAML 时再额外做一次
YAML 解析检查），并抽出“校验 tag / package.json”步骤里的 Node 代码，在临时 git 仓库上实测
成功与失败用例（版本不一致、轻量 tag、预发布 tag、仓库地址大小写、HEAD 不是 tag 提交等）。
"""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
WORKFLOW_PATH = ROOT / ".github" / "workflows" / "publish.yml"
NODE_HEREDOC = re.compile(r"node\b[^\n]*<<'NODE'\n(.*?)\nNODE(?:\n|\Z)", re.S)
STEP_HEADER = re.compile(r"^      - name: (.+)$", re.M)

try:
    import yaml
except ImportError:  # pragma: no cover - 取决于运行环境是否预装 PyYAML
    yaml = None


def _workflow_text() -> str:
    return WORKFLOW_PATH.read_text(encoding="utf-8")


def _step_block(step_name: str) -> str:
    lines = _workflow_text().splitlines()
    header = f"      - name: {step_name}"
    if header not in lines:
        raise AssertionError(f"missing workflow step: {step_name}")
    start = lines.index(header)
    block = []
    for line in lines[start + 1 :]:
        if line.startswith("      - name: ") or (line.strip() and not line.startswith("        ")):
            break
        block.append(line)
    return "\n".join(block)


def _step_run(step_name: str) -> str:
    block = _step_block(step_name)
    lines = block.splitlines()
    run_index = next(i for i, line in enumerate(lines) if line.startswith("        run: "))
    first = lines[run_index]
    if first.strip() != "run: |":
        return first.split("run: ", 1)[1]
    content = []
    for line in lines[run_index + 1 :]:
        if line.strip() == "" or line.startswith("          "):
            content.append(line[10:] if len(line) >= 10 else "")
            continue
        break
    return "\n".join(content)


def _node_script(script: str) -> str:
    match = NODE_HEREDOC.search(script)
    assert match, "no node heredoc found in step"
    return match.group(1)


class PublishWorkflowTextTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.text = _workflow_text()

    def test_uses_are_pinned_to_40_char_commit_shas(self):
        uses = re.findall(r"^\s*(?:-\s*)?uses:\s*([^\s#]+)", self.text, re.M)
        self.assertEqual(len(uses), 2, uses)
        for ref in uses:
            self.assertRegex(ref, r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+@[0-9a-f]{40}$")
        self.assertTrue(any(ref.startswith("actions/checkout@") for ref in uses))
        self.assertTrue(any(ref.startswith("actions/setup-node@") for ref in uses))

    def test_no_long_lived_tokens_or_write_permissions(self):
        for forbidden in (
            "secrets.",
            "NPM_TOKEN",
            "NODE_AUTH_TOKEN",
            "contents: write",
            "packages: write",
            "actions: write",
        ):
            self.assertNotIn(forbidden, self.text)
        self.assertNotRegex(self.text, r"(?m)^[ \t]*run:.*npm[ \t]+dist-tag\b")

    def test_publish_command_is_guarded_and_explicit(self):
        self.assertIn("run: npm publish --provenance --access public --tag latest", self.text)
        self.assertIn("if: steps.npmcheck.outputs.exists != 'true'", self.text)
        self.assertIn("if: steps.npmcheck.outputs.exists == 'true'", self.text)
        # Trusted Publishing 需要 npm >= 11.5.1；固定到 package.json 的 packageManager 版本。
        self.assertIn("npm@11.16.0", self.text)
        self.assertIn("11.5.1", self.text)

    def test_only_npm_publish_no_release_asset_or_other_channel_mutation(self):
        for forbidden in ("gh release", "upload-release-asset", "ModelScope", "modelscope"):
            self.assertNotIn(forbidden, self.text)

    def test_trigger_is_release_published_plus_manual_backfill(self):
        self.assertTrue(self.text.startswith("name: publish\n"))
        self.assertRegex(self.text, r"(?m)^on:\n  release:\n    types: \[published\]\n  workflow_dispatch:\n")
        self.assertRegex(
            self.text,
            r"(?ms)^      release_tag:\n        description: .+\n        required: true\n        type: string\n",
        )

    def test_permissions_are_minimal_and_top_level_only(self):
        self.assertIn("permissions:\n  contents: read\n  id-token: write\n", self.text)
        self.assertEqual(len(re.findall(r"(?m)^[ \t]+permissions:", self.text)), 0)
        self.assertEqual(len(re.findall(r"(?m)^permissions:", self.text)), 1)

    def test_only_stable_published_releases_auto_publish(self):
        self.assertIn(
            "if: ${{ github.event_name == 'workflow_dispatch' || "
            "(github.event.release.draft == false && github.event.release.prerelease == false) }}",
            self.text,
        )

    def test_no_environment_block(self):
        self.assertNotRegex(self.text, r"(?m)^[ \t]+environment:")
        self.assertNotIn("NPM_TOKEN", self.text)
        self.assertNotIn("secrets.", self.text)

    def test_checkout_checks_out_release_tag_with_full_history(self):
        block = _step_block("Checkout release tag")
        self.assertRegex(block, r"uses: actions/checkout@[0-9a-f]{40}")
        self.assertIn(
            "ref: ${{ github.event_name == 'release' && github.event.release.tag_name || inputs.release_tag }}",
            block,
        )
        self.assertIn("fetch-depth: 0", block)
        self.assertIn("persist-credentials: false", block)

    def test_setup_node_uses_node_24_and_public_registry(self):
        block = _step_block("Set up Node.js")
        self.assertRegex(block, r"uses: actions/setup-node@[0-9a-f]{40}")
        self.assertIn('node-version: "24"', block)
        self.assertIn("registry-url: https://registry.npmjs.org", block)
        self.assertNotIn("cache:", block)

    def test_registry_check_publish_and_verification_are_wired(self):
        self.assertIn("id: npmcheck", _step_block("Check npm registry for existing version"))
        publish = _step_block("Publish to npm (Trusted Publishing + provenance)")
        self.assertIn("if: steps.npmcheck.outputs.exists != 'true'", publish)
        self.assertIn("run: npm publish --provenance --access public --tag latest", publish)
        skip = _step_block("Report existing version (idempotent skip, never overwrite)")
        self.assertIn("if: steps.npmcheck.outputs.exists == 'true'", skip)
        verify = _step_block("Verify npm registry after publish")
        self.assertIn("if: steps.npmcheck.outputs.exists != 'true'", verify)
        self.assertIn("VER: ${{ steps.target.outputs.version }}", verify)
        self.assertIn("dist.attestations", verify)
        self.assertIn("::warning::", verify)

    def test_validation_step_checks_tag_release_and_package(self):
        code = _node_script(_step_run("Validate release tag and package.json"))
        for needle in (
            "refs/tags/",
            "annotated tag",
            "releases/tags/",
            "package.json",
            "repository.url",
            "GITHUB_OUTPUT",
            "prerelease",
            "dsh-knowu",
        ):
            self.assertIn(needle, code)

    def test_step_names_are_unique(self):
        names = STEP_HEADER.findall(self.text)
        self.assertEqual(len(names), len(set(names)), names)


@unittest.skipIf(yaml is None, "PyYAML 不可用，跳过 YAML 解析检查")
class PublishWorkflowYamlTests(unittest.TestCase):
    def test_yaml_parses_with_expected_triggers_and_permissions(self):
        data = yaml.safe_load(_workflow_text())
        triggers = data["on"] if "on" in data else data[True]
        self.assertEqual(triggers["release"], {"types": ["published"]})
        self.assertIn("workflow_dispatch", triggers)
        self.assertEqual(data["permissions"], {"contents": "read", "id-token": "write"})
        job = data["jobs"]["publish"]
        self.assertNotIn("environment", job)
        self.assertNotIn("permissions", job)
        self.assertIn("github.event.release.prerelease == false", job["if"])
        self.assertEqual(len(job["steps"]), len(STEP_HEADER.findall(_workflow_text())))


class PublishTagValidationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        if shutil.which("git") is None or shutil.which("node") is None:
            raise unittest.SkipTest("git / node 不可用")
        cls.node = shutil.which("node")
        cls.code = _node_script(_step_run("Validate release tag and package.json"))

    def _git(self, repo, *args):
        subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True, text=True)

    def _make_repo(
        self,
        *,
        pkg_version="1.2.3",
        pkg_name="dsh-knowu",
        repository="https://github.com/sc-Mars/dsh-KnowU.git",
        tag="v1.2.3",
        annotated=True,
        extra_commit=False,
        private=False,
    ):
        tmp = tempfile.TemporaryDirectory(prefix="publish-ci-test-")
        self.addCleanup(tmp.cleanup)
        repo = Path(tmp.name)
        self._git(repo, "init", "-q")
        self._git(repo, "config", "user.email", "ci@example.invalid")
        self._git(repo, "config", "user.name", "CI")
        pkg = {
            "name": pkg_name,
            "version": pkg_version,
            "repository": {"type": "git", "url": repository},
        }
        if private:
            pkg["private"] = True
        (repo / "package.json").write_text(json.dumps(pkg), encoding="utf-8")
        self._git(repo, "add", "package.json")
        self._git(repo, "commit", "-q", "-m", "fixture")
        if annotated:
            self._git(repo, "tag", "-a", tag, "-m", "release")
        else:
            self._git(repo, "tag", tag)
        if extra_commit:
            (repo / "extra.txt").write_text("newer than tag", encoding="utf-8")
            self._git(repo, "add", "extra.txt")
            self._git(repo, "commit", "-q", "-m", "after tag")
        return repo

    def _run(self, repo, **overrides):
        output_path = repo / "github-output.txt"
        output_path.write_text("", encoding="utf-8")
        env = dict(os.environ)
        env.update(
            {
                "EVENT_NAME": "release",
                "EVENT_TAG": "v1.2.3",
                "INPUT_TAG": "",
                "GITHUB_OUTPUT": str(output_path),
                "GITHUB_REPOSITORY": "sc-Mars/dsh-KnowU",
                "GITHUB_TOKEN": "",
            }
        )
        env.update(overrides)
        completed = subprocess.run(
            [self.node, "-"],
            input=self.code,
            cwd=repo,
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=60,
        )
        return completed, output_path.read_text(encoding="utf-8")

    def test_accepts_release_tag_matching_package_version(self):
        repo = self._make_repo()
        completed, output = self._run(repo)
        self.assertEqual(completed.returncode, 0, completed.stderr + completed.stdout)
        self.assertIn("version=1.2.3", output)
        self.assertIn("tag=v1.2.3", output)

    def test_rejects_package_version_mismatch(self):
        repo = self._make_repo(pkg_version="1.2.4")
        completed, output = self._run(repo)
        self.assertNotEqual(completed.returncode, 0)
        self.assertIn("不一致", completed.stderr + completed.stdout)
        self.assertEqual(output, "")

    def test_rejects_lightweight_tag(self):
        repo = self._make_repo(annotated=False)
        completed, _ = self._run(repo)
        self.assertNotEqual(completed.returncode, 0)
        self.assertIn("annotated tag", completed.stderr + completed.stdout)

    def test_rejects_prerelease_tag(self):
        repo = self._make_repo()
        completed, _ = self._run(repo, EVENT_TAG="v1.2.3-rc.1")
        self.assertNotEqual(completed.returncode, 0)
        self.assertIn("不支持的 tag", completed.stderr + completed.stdout)

    def test_rejects_repository_url_case_mismatch(self):
        repo = self._make_repo(repository="https://github.com/sc-Mars/dsh-knowu.git")
        completed, _ = self._run(repo)
        self.assertNotEqual(completed.returncode, 0)
        self.assertIn("repository.url", completed.stderr + completed.stdout)

    def test_rejects_head_not_at_tag_commit(self):
        repo = self._make_repo(extra_commit=True)
        completed, _ = self._run(repo)
        self.assertNotEqual(completed.returncode, 0)
        self.assertIn("不是 tag", completed.stderr + completed.stdout)

    def test_rejects_private_package(self):
        repo = self._make_repo(private=True)
        completed, _ = self._run(repo)
        self.assertNotEqual(completed.returncode, 0)
        self.assertIn("private", completed.stderr + completed.stdout)

    def test_workflow_dispatch_requires_input_tag(self):
        repo = self._make_repo()
        completed, _ = self._run(repo, EVENT_NAME="workflow_dispatch", EVENT_TAG="", INPUT_TAG="")
        self.assertNotEqual(completed.returncode, 0)
        self.assertIn("缺少 release tag", completed.stderr + completed.stdout)


if __name__ == "__main__":
    unittest.main()
