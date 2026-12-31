import json
import tomllib
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
PRODUCTION_ROOTS = (
    "common",
    "composition",
    "m1_memory_core",
    "m2_memory_policy",
    "m3_data_governance",
    "m4_channels_hosts",
    "m5_platform",
)


class PackagingMetadataTests(unittest.TestCase):
    def setUp(self):
        self.pyproject = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
        self.package = json.loads((ROOT / "package.json").read_text(encoding="utf-8"))

    def test_every_python_package_is_declared_for_the_wheel(self):
        declared = set(self.pyproject["tool"]["setuptools"]["packages"])
        actual = set()
        for root in PRODUCTION_ROOTS:
            for init in (ROOT / root).rglob("__init__.py"):
                if "__pycache__" in init.parts:
                    continue
                actual.add(".".join(init.parent.relative_to(ROOT).parts))
        self.assertEqual(sorted(actual - declared), [], "packages missing from pyproject.toml")
        self.assertEqual(sorted(declared - actual), [], "pyproject.toml packages without a directory")

    def test_declared_package_data_patterns_match_real_files(self):
        package_data = self.pyproject["tool"]["setuptools"]["package-data"]
        self.assertGreater(len(package_data), 0)
        for package, patterns in package_data.items():
            directory = ROOT.joinpath(*package.split("."))
            for pattern in patterns:
                self.assertTrue(list(directory.glob(pattern)), f"{package}: {pattern}")

    def test_release_versions_are_aligned(self):
        self.assertEqual(self.package["version"], self.pyproject["project"]["version"])


if __name__ == "__main__":
    unittest.main()
