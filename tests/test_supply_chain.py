import re
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
WORKFLOW_DIR = ROOT / ".github" / "workflows"
PINNED_ACTION = re.compile(
    r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+(?:/[A-Za-z0-9_./-]+)?@[0-9a-f]{40}$"
)
USES_LINE = re.compile(r"^\s*(?:-\s*)?uses:\s*['\"]?([^'\"\s#]+)", re.MULTILINE)
EXPECTED_TOP_LEVEL_PERMISSIONS = {
    "quality-gates.yml": {"contents": "read"},
    "publish.yml": {"contents": "read", "id-token": "write"},
}


def workflow_texts():
    return {
        path.name: path.read_text(encoding="utf-8")
        for path in sorted(WORKFLOW_DIR.glob("*.yml"))
    }


def action_refs(text):
    return USES_LINE.findall(text)


def unpinned_action_refs(text):
    return [ref for ref in action_refs(text) if not PINNED_ACTION.match(ref)]


def top_level_block(text, key):
    lines = text.splitlines()
    for index, line in enumerate(lines):
        if line.rstrip() != f"{key}:":
            continue
        block = []
        for following in lines[index + 1 :]:
            if following and not following[0].isspace():
                break
            stripped = following.strip()
            if stripped and not stripped.startswith("#"):
                block.append(stripped)
        return block
    return None


def top_level_permissions(text):
    block = top_level_block(text, "permissions")
    if block is None:
        return None
    permissions = {}
    for line in block:
        key, separator, value = line.partition(":")
        if not separator:
            raise AssertionError(f"invalid permissions entry: {line}")
        permissions[key.strip()] = value.strip()
    return permissions


class SupplyChainHygieneTests(unittest.TestCase):
    def setUp(self):
        self.workflows = workflow_texts()

    def test_all_workflows_are_covered(self):
        self.assertEqual(set(self.workflows), set(EXPECTED_TOP_LEVEL_PERMISSIONS))

    def test_workflow_actions_are_pinned_to_full_commit_shas(self):
        for name, workflow in self.workflows.items():
            refs = action_refs(workflow)
            self.assertGreaterEqual(len(refs), 1, name)
            self.assertEqual(unpinned_action_refs(workflow), [], f"{name}: floating action refs")
            for ref in refs:
                self.assertRegex(ref, PINNED_ACTION, f"{name}: action is not pinned to a full commit SHA: {ref}")
        self.assertIn("# v4", self.workflows["quality-gates.yml"])
        dependabot = (ROOT / ".github" / "dependabot.yml").read_text(encoding="utf-8")
        self.assertIn("package-ecosystem: github-actions", dependabot)

    def test_pin_check_rejects_floating_action_tags(self):
        text = (
            "steps:\n"
            "  - uses: actions/checkout@v4\n"
            "  - uses: actions/checkout@11d5960a326750d5838078e36cf38b85af677262 # v4\n"
        )
        self.assertEqual(unpinned_action_refs(text), ["actions/checkout@v4"])

    def test_workflow_top_level_permissions_are_minimal(self):
        for name, expected in EXPECTED_TOP_LEVEL_PERMISSIONS.items():
            self.assertEqual(top_level_permissions(self.workflows[name]), expected, name)

    def test_permission_check_rejects_missing_or_wider_permissions(self):
        self.assertIsNone(top_level_permissions("name: demo\njobs:\n  demo:\n    runs-on: ubuntu-latest\n"))
        self.assertEqual(top_level_permissions("permissions:\n  contents: write\n"), {"contents": "write"})
        self.assertEqual(
            top_level_permissions("permissions:\n  contents: read\n  id-token: write\n"),
            {"contents": "read", "id-token": "write"},
        )

    def test_quality_gates_cancels_stale_pull_request_runs_only(self):
        text = self.workflows["quality-gates.yml"]
        self.assertIn("concurrency:\n", text)
        self.assertIn("group: quality-gates-${{ github.ref }}", text)
        self.assertIn("cancel-in-progress: ${{ github.event_name == 'pull_request' }}", text)

    def test_checkout_steps_never_persist_credentials(self):
        for name, text in self.workflows.items():
            checkouts = len(re.findall(r"uses:\s*actions/checkout@", text))
            self.assertGreaterEqual(checkouts, 1, name)
            self.assertEqual(text.count("persist-credentials: false"), checkouts, name)
            self.assertNotIn("persist-credentials: true", text, name)

    def test_quality_gates_windows_python311_job_exists(self):
        text = self.workflows["quality-gates.yml"]
        self.assertIn("  windows-python311:\n", text)
        self.assertIn("    runs-on: windows-latest\n", text)
        self.assertIn('          python-version: "3.11"\n', text)
        self.assertIn("--test-timeout=60000", text)

    def test_security_policy_and_pack_ignores_exist(self):
        security = (ROOT / "SECURITY.md").read_text(encoding="utf-8")
        self.assertIn("Report a vulnerability", security)
        self.assertIn("5.0.x", security)
        gitignore = (ROOT / ".gitignore").read_text(encoding="utf-8")
        self.assertIn("*.tgz", gitignore)
        self.assertIn("pack.json", gitignore)


if __name__ == "__main__":
    unittest.main()
