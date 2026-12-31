import re
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


class SupplyChainHygieneTests(unittest.TestCase):
    def test_workflow_actions_are_pinned_to_full_commit_shas(self):
        workflow = (ROOT / ".github" / "workflows" / "quality-gates.yml").read_text(encoding="utf-8")
        uses = re.findall(r"^\s*uses:\s*(\S+)", workflow, flags=re.MULTILINE)
        self.assertGreaterEqual(len(uses), 4)
        for ref in uses:
            self.assertRegex(ref, r"^[^@]+@[0-9a-f]{40}$", f"action is not pinned to a full commit SHA: {ref}")
        self.assertIn("# v4", workflow)
        dependabot = (ROOT / ".github" / "dependabot.yml").read_text(encoding="utf-8")
        self.assertIn("package-ecosystem: github-actions", dependabot)

    def test_security_policy_and_pack_ignores_exist(self):
        security = (ROOT / "SECURITY.md").read_text(encoding="utf-8")
        self.assertIn("Report a vulnerability", security)
        self.assertIn("5.0.x", security)
        gitignore = (ROOT / ".gitignore").read_text(encoding="utf-8")
        self.assertIn("*.tgz", gitignore)
        self.assertIn("pack.json", gitignore)


if __name__ == "__main__":
    unittest.main()
