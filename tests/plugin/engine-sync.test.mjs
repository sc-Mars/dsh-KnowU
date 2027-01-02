import assert from "node:assert/strict";
import fs from "node:fs";
import path from "node:path";
import test from "node:test";

import { collectEngineFiles, computeEngineDigest, syncEngineSource, ENGINE_SRC_MARKER } from "../../plugin/lib/engine-sync.mjs";
import { REPO_ROOT, rmrf, tempDir } from "./helpers.mjs";

const PACKAGES = ["common", "composition", "m1_memory_core", "m2_memory_policy", "m3_data_governance", "m4_channels_hosts", "m5_platform", "m6_experience"];

function put(root, rel, text) {
  const file = path.join(root, ...rel.split("/"));
  fs.mkdirSync(path.dirname(file), { recursive: true });
  fs.writeFileSync(file, text, "utf8");
}

function listFiles(dir, base = dir) {
  const out = [];
  if (!fs.existsSync(dir)) return out;
  for (const entry of fs.readdirSync(dir, { withFileTypes: true })) {
    const full = path.join(dir, entry.name);
    if (entry.isDirectory()) out.push(...listFiles(full, base));
    else out.push(path.relative(base, full).split(path.sep).join("/"));
  }
  return out.sort();
}

function makePackageRoot(root, { version = "5.0.0" } = {}) {
  for (const pkg of PACKAGES) fs.mkdirSync(path.join(root, pkg), { recursive: true });
  put(root, "package.json", JSON.stringify({ name: "dsh-knowu", version }));
  put(root, "common/__init__.py", "# common\n");
  put(root, "composition/engine_server.py", "print('engine')\n");
  put(root, "m1_memory_core/storage/migrations/0001_initial_v5.sql", "-- sql\n");
  put(root, "m2_memory_policy/parameters/registry.json", "{\"keys\":[]}\n");
  put(root, "m4_channels_hosts/mcp/tool_specs.json", "{\"tools\":[]}\n");
  put(root, "m5_platform/download/transfer.py", "VALUE = 1\n");
}

  test("plugin package carries the full Python engine source set (236 files) and syncs byte-identical copies", () => {
  const files = collectEngineFiles(REPO_ROOT);
    assert.equal(files.length, 236);
  const rels = files.map((item) => item.rel);
  assert.ok(rels.includes("composition/engine_server.py"));
  assert.ok(rels.includes("m5_platform/download/transfer.py"));
  assert.ok(rels.includes("m4_channels_hosts/mcp/tool_specs.json"));
  assert.ok(rels.includes("m2_memory_policy/parameters/registry.json"));
  assert.ok(rels.includes("m1_memory_core/storage/migrations/0001_initial_v5.sql"));
  for (const rel of rels) {
    assert.ok(!rel.endsWith(".md"), `README/dev doc must not be part of engine_src: ${rel}`);
    assert.ok(!rel.includes("__pycache__") && !rel.endsWith(".pyc"));
    assert.ok(!rel.split("/").some((part) => ["tests", "test", "evidence"].includes(part)), rel);
  }
  const dir = tempDir("knowu-engine-sync-real-");
  try {
    const runtimeRoot = path.join(dir, "runtime-version");
    fs.mkdirSync(runtimeRoot, { recursive: true });
    fs.writeFileSync(path.join(runtimeRoot, "python.exe"), "fake-python");
    fs.writeFileSync(path.join(runtimeRoot, "runtime-install.json"), "{\"schema_version\":1}");
    const result = syncEngineSource({ packageRoot: REPO_ROOT, runtimeRoot });
    assert.equal(result.updated, true);
    assert.equal(result.fileCount, 236);
    const engineRoot = path.join(runtimeRoot, "engine_src");
    const synced = listFiles(engineRoot).filter((rel) => rel !== ENGINE_SRC_MARKER);
    assert.deepEqual(synced, rels);
    for (const rel of rels) {
      assert.deepEqual(fs.readFileSync(path.join(engineRoot, ...rel.split("/"))), fs.readFileSync(path.join(REPO_ROOT, ...rel.split("/"))), rel);
    }
    assert.equal(fs.readFileSync(path.join(runtimeRoot, "python.exe"), "utf8"), "fake-python");
    assert.equal(fs.readFileSync(path.join(runtimeRoot, "runtime-install.json"), "utf8"), "{\"schema_version\":1}");
    // idempotent: second run skips writes
    const second = syncEngineSource({ packageRoot: REPO_ROOT, runtimeRoot });
    assert.equal(second.updated, false);
    assert.equal(second.digest, result.digest);
    // deleted file is repaired on the next run
    fs.rmSync(path.join(engineRoot, "common", "__init__.py"));
    const repaired = syncEngineSource({ packageRoot: REPO_ROOT, runtimeRoot });
    assert.equal(repaired.updated, true);
    assert.ok(fs.existsSync(path.join(engineRoot, "common", "__init__.py")));
  } finally {
    rmrf(dir);
  }
});

test("engine source updates overwrite, stale files are removed, and idempotent reruns skip", () => {
  const dir = tempDir("knowu-engine-sync-update-");
  try {
    const packageRoot = path.join(dir, "package");
    const runtimeRoot = path.join(dir, "runtime-version");
    makePackageRoot(packageRoot);
    // Pre-existing stale engine_src from an older layout must be fully replaced.
    put(runtimeRoot, "engine_src/common/stale_only.py", "STALE = True\n");
    put(runtimeRoot, "engine_src/old_package/legacy.py", "LEGACY = True\n");
    const first = syncEngineSource({ packageRoot, runtimeRoot });
    assert.equal(first.updated, true);
    const engineRoot = path.join(runtimeRoot, "engine_src");
    assert.ok(!fs.existsSync(path.join(engineRoot, "common", "stale_only.py")));
    assert.ok(!fs.existsSync(path.join(engineRoot, "old_package")));
    const marker = JSON.parse(fs.readFileSync(path.join(engineRoot, ENGINE_SRC_MARKER), "utf8"));
    assert.equal(marker.source, "dsh-knowu-plugin");
    assert.equal(marker.file_count, first.fileCount);
    assert.equal(marker.digest, first.digest);

    // Change one file, add a file, remove a file in the plugin package.
    put(packageRoot, "m5_platform/download/transfer.py", "VALUE = 2\n");
    put(packageRoot, "common/new_module.py", "NEW = True\n");
    fs.rmSync(path.join(packageRoot, "composition", "engine_server.py"));
    const second = syncEngineSource({ packageRoot, runtimeRoot });
    assert.equal(second.updated, true);
    assert.notEqual(second.digest, first.digest);
    assert.equal(fs.readFileSync(path.join(engineRoot, "m5_platform", "download", "transfer.py"), "utf8"), "VALUE = 2\n");
    assert.ok(fs.existsSync(path.join(engineRoot, "common", "new_module.py")));
    assert.ok(!fs.existsSync(path.join(engineRoot, "composition", "engine_server.py")));
    const third = syncEngineSource({ packageRoot, runtimeRoot });
    assert.equal(third.updated, false);
    assert.equal(third.digest, second.digest);
  } finally {
    rmrf(dir);
  }
});

test("sync skips tests, caches, evidence and development markdown; missing required package fails closed", () => {
  const dir = tempDir("knowu-engine-sync-exclude-");
  try {
    const packageRoot = path.join(dir, "package");
    const runtimeRoot = path.join(dir, "runtime-version");
    makePackageRoot(packageRoot);
    put(packageRoot, "common/README.md", "# common\n");
    put(packageRoot, "m1_memory_core/retrieval/DESIGN.md", "# design\n");
    put(packageRoot, "common/tests/test_common.py", "def test_x():\n    pass\n");
    put(packageRoot, "common/test_ignored.py", "def test_y():\n    pass\n");
    put(packageRoot, "common/ignored_test.py", "def test_z():\n    pass\n");
    put(packageRoot, "common/__pycache__/__init__.cpython-312.pyc", "binary-ish");
    put(packageRoot, "common/evidence/foundation.json", "{}\n");
    put(packageRoot, "m1_memory_core/VERIFICATION.md", "# verification\n");
    const files = collectEngineFiles(packageRoot);
    const rels = files.map((item) => item.rel);
    for (const forbidden of ["common/README.md", "m1_memory_core/retrieval/DESIGN.md", "common/tests/test_common.py", "common/test_ignored.py", "common/ignored_test.py", "common/__pycache__/__init__.cpython-312.pyc", "common/evidence/foundation.json", "m1_memory_core/VERIFICATION.md"]) {
      assert.ok(!rels.includes(forbidden), `unexpected engine source member: ${forbidden}`);
    }
    const result = syncEngineSource({ packageRoot, runtimeRoot });
    assert.equal(result.updated, true);
    const synced = listFiles(path.join(runtimeRoot, "engine_src")).filter((rel) => rel !== ENGINE_SRC_MARKER);
    assert.deepEqual(synced, rels);
    assert.ok(synced.every((rel) => rel.endsWith(".py") || rel.endsWith(".json") || rel.endsWith(".sql")));

    const brokenRoot = path.join(dir, "broken-package");
    makePackageRoot(brokenRoot);
    fs.rmSync(path.join(brokenRoot, "m1_memory_core"), { recursive: true, force: true });
    assert.throws(
      () => syncEngineSource({ packageRoot: brokenRoot, runtimeRoot: path.join(dir, "other-runtime") }),
      (error) => error.code === "engine_source_missing",
    );
    // Digest is deterministic over path + content only.
    const first = computeEngineDigest(files);
    const again = computeEngineDigest(collectEngineFiles(packageRoot));
    assert.equal(first.digest, again.digest);
  } finally {
    rmrf(dir);
  }
});

test("sync serializes on the runtime version lock and threads package version into the marker", () => {
  const dir = tempDir("knowu-engine-sync-lock-");
  try {
    const packageRoot = path.join(dir, "package");
    const runtimeRoot = path.join(dir, "runtime-version");
    const lockPath = path.join(dir, "locks", "engine-src.5.0.0-test.lock");
    makePackageRoot(packageRoot, { version: "5.1.2" });
    const result = syncEngineSource({ packageRoot, runtimeRoot, lockPath, lockTimeoutMs: 2000 });
    assert.equal(result.updated, true);
    const marker = JSON.parse(fs.readFileSync(path.join(runtimeRoot, "engine_src", ENGINE_SRC_MARKER), "utf8"));
    assert.equal(marker.engine_version, "5.1.2");
    assert.ok(!fs.existsSync(lockPath), "lock must be released");
  } finally {
    rmrf(dir);
  }
});
