"""Checks for .github/workflows/publish.yml (GitHub Release -> npm Trusted Publishing).

不需要第三方依赖：直接按 workflow 文本取出各 step 进行结构断言（环境里有 PyYAML 时再额外做一次
YAML 解析检查），抽出“校验 tag / package.json”步骤里的 Node 代码在临时 git 仓库上实测，并用假的
fetch 实测“校验 npm 发布终态”步骤的传播等待、provenance、dist-tags、完整性字段、幂等重跑和网络重试。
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
        self.assertIn("VERIFY_EXISTING: ${{ steps.npmcheck.outputs.exists == 'true' }}", self.text)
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
        verify = _step_block("Verify npm publication state")
        self.assertIn("VERIFY_EXISTING: ${{ steps.npmcheck.outputs.exists == 'true' }}", verify)
        self.assertIn("VER: ${{ steps.target.outputs.version }}", verify)
        self.assertIn("480000", verify)
        self.assertIn("dist-tags", verify)
        self.assertIn("dist.attestations", verify)
        self.assertIn("process.exit(1)", verify)
        self.assertNotIn("if:", verify)
        self.assertNotIn("::warning::", self.text)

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
        self.assertEqual(job["timeout-minutes"], 25)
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


MOCK_FETCH_JS = """
import fs from "node:fs";

const scenario = JSON.parse(fs.readFileSync(process.env.MOCK_SCENARIO_FILE, "utf8"));
let index = 0;

globalThis.fetch = async () => {
  const item = scenario[Math.min(index, scenario.length - 1)];
  index += 1;
  if (item.error) throw new Error(item.error);
  if (item.badJson) {
    return {
      ok: true,
      status: 200,
      async json() { throw new SyntaxError("invalid json"); },
    };
  }
  return {
    ok: item.status >= 200 && item.status < 300,
    status: item.status,
    async json() { return item.doc; },
  };
};
"""


class PublishRegistryVerificationTests(unittest.TestCase):
    """Execute the exact verification step against a fake npm registry fetch."""

    @classmethod
    def setUpClass(cls):
        if shutil.which("node") is None:
            raise unittest.SkipTest("node 不可用")
        cls.node = shutil.which("node")
        cls.code = _node_script(_step_run("Verify npm publication state"))

    @staticmethod
    def _doc(
        *,
        version="1.2.3",
        latest="1.2.3",
        provenance=True,
        integrity=True,
        shasum=True,
        extras=(),
    ):
        dist = {}
        if provenance:
            dist["attestations"] = {
                "url": f"https://registry.npmjs.org/-/npm/v1/attestations/dsh-knowu@{version}",
                "provenance": {"predicateType": "https://slsa.dev/provenance/v1"},
            }
        if integrity:
            dist["integrity"] = "sha512-AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA="
        if shasum:
            dist["shasum"] = "a" * 40
        versions = {
            version: {"name": "dsh-knowu", "version": version, "dist": dist},
        }
        for extra in extras:
            versions[extra] = {
                "name": "dsh-knowu",
                "version": extra,
                "dist": {"integrity": f"sha512-{extra}", "shasum": "b" * 40},
            }
        tags = {} if latest is None else {"latest": latest}
        return {"name": "dsh-knowu", "dist-tags": tags, "versions": versions}

    def _run_verify(self, scenario, *, existing, window_ms=1000, poll_ms=15):
        with tempfile.TemporaryDirectory(prefix="publish-registry-test-") as temp:
            root = Path(temp)
            scenario_path = root / "scenario.json"
            scenario_path.write_text(json.dumps(scenario), encoding="utf-8")
            preload = root / "mock-fetch.mjs"
            preload.write_text(MOCK_FETCH_JS, encoding="utf-8")
            env = dict(os.environ)
            env.update(
                {
                    "PKG": "dsh-knowu",
                    "VER": "1.2.3",
                    "VERIFY_EXISTING": "true" if existing else "false",
                    "VERIFY_WINDOW_MS": str(window_ms),
                    "VERIFY_POLL_MS": str(poll_ms),
                    "VERIFY_REQUEST_TIMEOUT_MS": "1000",
                    "MOCK_SCENARIO_FILE": str(scenario_path),
                }
            )
            return subprocess.run(
                [self.node, "--import", preload.as_uri(), "--input-type=module", "-"],
                input=self.code,
                cwd=root,
                env=env,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=20,
            )

    @staticmethod
    def _out(completed):
        return completed.stdout + completed.stderr

    def test_published_waits_for_propagation_and_retries_transient_errors(self):
        completed = self._run_verify(
            [
                {"error": "connect ECONNREFUSED"},
                {"status": 503},
                {"status": 404},
                {"status": 200, "doc": self._doc()},
            ],
            existing=False,
        )
        self.assertEqual(completed.returncode, 0, self._out(completed))
        self.assertIn("新发布终态一致", completed.stdout)
        self.assertIn("attempts=4", completed.stdout)

    def test_published_retries_until_terminal_metadata_is_complete(self):
        completed = self._run_verify(
            [
                {"status": 200, "doc": self._doc(provenance=False)},
                {"status": 200, "doc": self._doc()},
            ],
            existing=False,
        )
        self.assertEqual(completed.returncode, 0, self._out(completed))
        self.assertIn("缺少 provenance", completed.stdout)
        self.assertIn("attempts=2", completed.stdout)

    def test_published_window_exhaustion_fails_without_duplicate_publish_advice(self):
        completed = self._run_verify([{"status": 404}], existing=False, window_ms=80)
        output = self._out(completed)
        self.assertNotEqual(completed.returncode, 0, output)
        self.assertIn("npm registry 终态核验失败", output)
        self.assertIn("禁止手工重复 npm publish", output)
        self.assertIn("重新运行本 workflow", output)
        self.assertNotIn("::warning::", output)

    def test_published_rejects_missing_provenance(self):
        completed = self._run_verify(
            [{"status": 200, "doc": self._doc(provenance=False)}],
            existing=False,
            window_ms=80,
        )
        output = self._out(completed)
        self.assertNotEqual(completed.returncode, 0, output)
        self.assertIn("缺少 provenance", output)
        self.assertIn("dist.attestations", output)

    def test_published_accepts_shasum_when_integrity_is_absent_but_rejects_both_absent(self):
        shasum_only = self._run_verify(
            [{"status": 200, "doc": self._doc(integrity=False)}],
            existing=False,
        )
        self.assertEqual(shasum_only.returncode, 0, self._out(shasum_only))
        self.assertIn("新发布终态一致", shasum_only.stdout)

        missing_both = self._run_verify(
            [{"status": 200, "doc": self._doc(integrity=False, shasum=False)}],
            existing=False,
            window_ms=80,
        )
        self.assertNotEqual(missing_both.returncode, 0, self._out(missing_both))
        self.assertIn("缺少完整性字段", self._out(missing_both))

    def test_published_rejects_latest_mismatch_even_for_newer_successor(self):
        completed = self._run_verify(
            [{"status": 200, "doc": self._doc(latest="1.2.4", extras=("1.2.4",))}],
            existing=False,
            window_ms=80,
        )
        output = self._out(completed)
        self.assertNotEqual(completed.returncode, 0, output)
        self.assertIn("dist-tags.latest=1.2.4，期望 1.2.3", output)
        self.assertIn("新发布路径不接受更高的 latest", output)

    def test_existing_version_with_current_latest_passes_idempotently(self):
        completed = self._run_verify(
            [{"status": 200, "doc": self._doc()}],
            existing=True,
        )
        self.assertEqual(completed.returncode, 0, self._out(completed))
        self.assertIn("既有版本幂等确认，未重新发布", completed.stdout)

    def test_existing_version_superseded_by_higher_stable_latest_passes(self):
        completed = self._run_verify(
            [
                {
                    "status": 200,
                    "doc": self._doc(latest="1.10.0", extras=("1.10.0",)),
                }
            ],
            existing=True,
        )
        self.assertEqual(completed.returncode, 0, self._out(completed))
        self.assertIn("更高的正式稳定后继版本", completed.stdout)
        self.assertIn("幂等跳过且未重新发布", completed.stdout)

    def test_existing_version_rejects_lower_or_missing_latest(self):
        for latest, extras, expected in (
            ("1.2.2", ("1.2.2",), "dist-tags.latest=1.2.2，期望 1.2.3"),
            (None, (), "dist-tags.latest 缺失"),
        ):
            with self.subTest(latest=latest):
                completed = self._run_verify(
                    [{"status": 200, "doc": self._doc(latest=latest, extras=extras)}],
                    existing=True,
                    window_ms=80,
                )
                output = self._out(completed)
                self.assertNotEqual(completed.returncode, 0, output)
                self.assertIn(expected, output)
                self.assertIn("本 workflow 未重新发布", output)

    def test_existing_version_rejects_missing_provenance_or_nonexistent_successor(self):
        no_provenance = self._run_verify(
            [{"status": 200, "doc": self._doc(provenance=False)}],
            existing=True,
            window_ms=80,
        )
        self.assertNotEqual(no_provenance.returncode, 0, self._out(no_provenance))
        self.assertIn("缺少 provenance", self._out(no_provenance))

        dangling_successor = self._run_verify(
            [{"status": 200, "doc": self._doc(latest="1.3.0")}],
            existing=True,
            window_ms=80,
        )
        output = self._out(dangling_successor)
        self.assertNotEqual(dangling_successor.returncode, 0, output)
        self.assertIn("registry 文档中没有该版本", output)

    def test_existing_version_retries_transient_network_errors_then_passes(self):
        completed = self._run_verify(
            [
                {"error": "temporary network failure"},
                {"status": 500},
                {"status": 200, "doc": self._doc()},
            ],
            existing=True,
        )
        self.assertEqual(completed.returncode, 0, self._out(completed))
        self.assertIn("attempts=3", completed.stdout)


if __name__ == "__main__":
    unittest.main()
