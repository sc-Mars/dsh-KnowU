import unittest
from pathlib import Path

from m2_memory_policy.parameters import load_registry_document, render_parameter_reference

ROOT = Path(__file__).resolve().parents[2]
REFERENCE_PATH = ROOT / "docs" / "reference" / "parameters.md"


class ReferenceRendererTests(unittest.TestCase):
    def test_render_is_deterministic_and_lists_every_key(self):
        first = render_parameter_reference()
        second = render_parameter_reference()
        self.assertEqual(first, second)
        self.assertIn("自动生成，请勿手改", first)
        self.assertIn("原始行 167", first)
        for spec in load_registry_document()["keys"]:
            self.assertIn(f"`{spec['key']}`", first)

    def test_committed_reference_is_fresh(self):
        self.assertTrue(REFERENCE_PATH.is_file(), "run python -m scripts.generate_parameter_reference")
        committed = REFERENCE_PATH.read_text(encoding="utf-8")
        self.assertEqual(committed, render_parameter_reference())
