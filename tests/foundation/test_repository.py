import ast
import json
import re
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
BUSINESS_MODULES = (
    "m1_memory_core",
    "m2_memory_policy",
    "m3_data_governance",
    "m4_channels_hosts",
    "m5_platform",
    "m6_experience",
)
PRODUCTION_ROOTS = BUSINESS_MODULES[:-1] + ("common", "composition")
ALLOWED_IMPORTS = {
    "common": set(),
    "m1_memory_core": {"common"},
    "m2_memory_policy": {"common", "m1_memory_core"},
    "m3_data_governance": {"common", "m1_memory_core", "m2_memory_policy"},
    "m4_channels_hosts": {"common", "m1_memory_core", "m2_memory_policy", "m3_data_governance"},
    "m5_platform": {"common", "m1_memory_core", "m2_memory_policy", "m3_data_governance"},
    "composition": {"common", "m1_memory_core", "m2_memory_policy", "m3_data_governance", "m4_channels_hosts", "m5_platform"},
}
FORBIDDEN_TOKENS = (
    "AACode",
    "04_src",
    "knowu_core",
    "bankId",
    "deterministic_enabled",
    "term_edge",
    "register_plugin",
    "ServiceLocator",
    "importlib.import_module",
    "entry_points",
    "0.0.0.0",
)
NETWORK_MODULES = ("urllib.request", "http.client", "requests", "httpx", "aiohttp", "websockets")


def production_python_files():
    for root in PRODUCTION_ROOTS:
        yield from sorted((ROOT / root).rglob("*.py"))


def module_of(path: Path) -> str:
    return path.relative_to(ROOT).parts[0]


def imports_of(path: Path):
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                yield alias.name.split(".")[0], alias.name
        elif isinstance(node, ast.ImportFrom):
            if node.level:
                continue
            module = node.module or ""
            yield module.split(".")[0], module


class DirectorySkeletonTests(unittest.TestCase):
    def test_business_directories_and_no_parallel_business_root(self):
        for name in ("m1_memory_core", "m2_memory_policy", "m3_data_governance", "m4_channels_hosts", "m5_platform", "m6_experience", "common", "composition", "docs", "tests", "scripts"):
            self.assertTrue((ROOT / name).is_dir(), name)
        self.assertFalse((ROOT / "src").exists())
        self.assertFalse((ROOT / "lib").exists())

    def test_m6_is_boundary_only_in_v1(self):
        files = [path for path in (ROOT / "m6_experience").rglob("*") if path.is_file()]
        self.assertEqual([path.name for path in files], ["README.md"])

    def test_gitignore_contains_caches(self):
        lines = (ROOT / ".gitignore").read_text(encoding="utf-8").splitlines()
        for expected in ("node_modules/", ".venv/", "__pycache__/"):
            self.assertIn(expected, lines)


class ComponentDeclarationTests(unittest.TestCase):
    def setUp(self):
        self.document = json.loads((ROOT / "components.json").read_text(encoding="utf-8"))
        self.components = {item["component_id"]: item for item in self.document["components"]}

    def test_component_entries_have_four_elements(self):
        required = (
            "component_id",
            "module",
            "change_reason",
            "public_entry",
            "declared_dependencies",
            "tests",
            "source_globs",
        )
        for component_id, item in self.components.items():
            for field in required:
                self.assertIn(field, item, component_id)
            python_entry = item["public_entry"]["python"]
            entry_path = ROOT.joinpath(*python_entry.split(".")) / "__init__.py"
            self.assertTrue(entry_path.is_file(), f"{component_id}: {entry_path}")
            docstring = ast.get_docstring(ast.parse(entry_path.read_text(encoding="utf-8")))
            self.assertIsNotNone(docstring)
            self.assertIn(f"component_id: {component_id}", docstring)
            self.assertIn(f"change_reason: {item['change_reason']}", docstring)
            self.assertTrue(item["tests"]["command"].startswith("python -m unittest"))
            self.assertGreaterEqual(len(item["tests"]["paths"]), 1)
            for test_path in item["tests"]["paths"]:
                self.assertTrue((ROOT / test_path).is_file(), test_path)
            matched = sorted(ROOT.glob(item["source_globs"][0]))
            self.assertTrue(matched, f"{component_id}: no source matched")
            self.assertTrue(all(path.is_file() for path in matched))
            for dependency in item["declared_dependencies"]["components"]:
                self.assertIn(dependency, self.components)
            self.assertEqual(set(item["declared_dependencies"]["external"]), set())

    def test_declared_component_dependencies_respect_module_direction(self):
        for item in self.components.values():
            importer_module = item["module"]
            # AG-01 allows a component to depend on another component in the same
            # module (public entry only); the module direction matrix constrains
            # cross-module edges.
            allowed = ALLOWED_IMPORTS[importer_module] | {importer_module}
            for dependency_id in item["declared_dependencies"]["components"]:
                dependency_module = self.components[dependency_id]["module"]
                self.assertIn(dependency_module, allowed, f"{item['component_id']} -> {dependency_id}")

    def test_composition_root_declared_once(self):
        root = self.document["composition_root"]
        self.assertEqual(root["public_entry"]["python"], "composition")
        self.assertTrue((ROOT / "composition" / "__init__.py").is_file())
        self.assertIn("composition", self.document["modules"])
        self.assertEqual(sum(1 for module in self.document["modules"] if module == "composition"), 1)


class StaticRedlineTests(unittest.TestCase):
    def test_production_imports_respect_direction_and_no_private_cross_component(self):
        public_entries = {}
        for component in json.loads((ROOT / "components.json").read_text(encoding="utf-8"))["components"]:
            public_entries[component["public_entry"]["python"]] = component["component_id"]
        for path in production_python_files():
            importer_module = module_of(path)
            own_module = module_of(path)
            for top, full in imports_of(path):
                if top in BUSINESS_MODULES or top in ("common", "composition"):
                    self.assertIn(top, ALLOWED_IMPORTS[importer_module] | {own_module}, f"{path}: {full}")
                    if top != own_module and full not in public_entries:
                        self.fail(f"cross-component import must hit a declared public entry: {path} -> {full}")
                    # Private import = leading-underscore module/package component.
                    # Snake_case public packages (e.g. relation_ops) are valid
                    # declared public entries and are not private imports.
                    self.assertFalse(
                        full.split(".")[-1].startswith("_"),
                        f"private symbol import in {path}: {full}",
                    )

    def test_common_has_no_business_imports(self):
        for path in (ROOT / "common").rglob("*.py"):
            for top, full in imports_of(path):
                self.assertNotIn(top, set(BUSINESS_MODULES) | {"composition"}, f"{path}: {full}")

    def test_m1_does_not_import_m2_or_policy(self):
        for path in (ROOT / "m1_memory_core").rglob("*.py"):
            for top, full in imports_of(path):
                self.assertNotIn(top, {"m2_memory_policy", "m3_data_governance", "m4_channels_hosts", "m5_platform", "m6_experience", "composition"}, f"{path}: {full}")

    def test_no_sys_path_mutation_or_dynamic_plugin_loading_in_production(self):
        for path in production_python_files():
            text = path.read_text(encoding="utf-8")
            self.assertIsNone(re.search(r"\bsys\.path\s*\.\s*(insert|append|extend)", text), str(path))
            for token in FORBIDDEN_TOKENS:
                self.assertNotIn(token, text, f"{path}: forbidden token {token}")

    def test_network_clients_absent_from_domain_and_adapter_modules(self):
        for path in production_python_files():
            if module_of(path) == "m5_platform" and "download" in path.parts:
                continue
            for top, full in imports_of(path):
                for banned in NETWORK_MODULES:
                    self.assertFalse(full == banned or full.startswith(banned + "."), f"{path}: {full}")

    def test_only_declared_network_component_location_is_allowed_for_future_download(self):
        download_dir = ROOT / "m5_platform" / "download"
        self.assertTrue(download_dir.parent.is_dir())


class LockfileTests(unittest.TestCase):
    def test_node_stack_has_single_npm_lock(self):
        package = json.loads((ROOT / "package.json").read_text(encoding="utf-8"))
        self.assertTrue(package["packageManager"].startswith("npm@"))
        node_locks = sorted(
            path.name
            for path in ROOT.rglob("*")
            if path.is_file()
            and path.name in ("package-lock.json", "pnpm-lock.yaml", "yarn.lock", "bun.lockb")
            and "node_modules" not in path.parts
        )
        self.assertEqual(node_locks, ["package-lock.json"])
        lock = json.loads((ROOT / "package-lock.json").read_text(encoding="utf-8"))
        self.assertEqual(lock["lockfileVersion"], 3)

    def test_python_stack_has_single_uv_lock(self):
        pyproject = (ROOT / "pyproject.toml").read_text(encoding="utf-8")
        self.assertIn("[project]", pyproject)
        self.assertIn("[tool.uv]", pyproject)
        self.assertNotIn("[tool.poetry]", pyproject)
        python_locks = sorted(
            path.name
            for path in ROOT.rglob("*")
            if path.is_file()
            and path.name in ("uv.lock", "poetry.lock", "Pipfile.lock", "pdm.lock", "requirements.lock")
            and ".venv" not in path.parts
        )
        self.assertEqual(python_locks, ["uv.lock"])
        self.assertFalse((ROOT / "requirements.txt").exists())


class ExternalConfigTests(unittest.TestCase):
    def test_example_configs_are_valid_and_contain_no_defaults(self):
        app_config = json.loads((ROOT / "config" / "app.example.json").read_text(encoding="utf-8"))
        self.assertEqual(app_config["schema_version"], 1)
        self.assertEqual(app_config["bank_file_name"], "main.knowu.db")
        self.assertEqual(app_config["bank_dir_pattern"], "banks/{bank_id}")
        overrides = json.loads((ROOT / "config" / "parameters.json").read_text(encoding="utf-8"))
        self.assertEqual(overrides, {"schema_version": 1, "overrides": {}})
