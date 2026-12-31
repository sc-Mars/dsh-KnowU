// Keep the runtime directory's engine_src/ in sync with the engine sources bundled in this plugin
// package. The downloadable runtime archive only carries the third-party Python environment;
// KnowU's own Python sources ship inside the npm package and are copied here before launch.
import crypto from "node:crypto";
import fs from "node:fs";
import path from "node:path";

import { acquireLock, atomicWriteJson } from "./fs-atomic.mjs";

export const ENGINE_PACKAGES = Object.freeze([
  "common",
  "composition",
  "m1_memory_core",
  "m2_memory_policy",
  "m3_data_governance",
  "m4_channels_hosts",
  "m5_platform",
  "m6_experience",
]);
export const ENGINE_SRC_DIR = "engine_src";
export const ENGINE_SRC_MARKER = ".knowu-engine-src.json";
const REQUIRED_PACKAGES = new Set([
  "common",
  "composition",
  "m1_memory_core",
  "m2_memory_policy",
  "m3_data_governance",
  "m4_channels_hosts",
  "m5_platform",
]);
const SKIP_DIRS = new Set([
  "__pycache__", ".git", "node_modules", "tests", "test", "evidence", ".venv",
  ".pytest_cache", ".mypy_cache", ".ruff_cache", "dist", "build",
]);
const SKIP_SUFFIXES = [".pyc", ".pyo", ".md"];

function fail(code, message) {
  const error = new Error(message);
  error.code = code;
  throw error;
}

function sha256File(file) {
  return crypto.createHash("sha256").update(fs.readFileSync(file)).digest("hex");
}

function posixRel(root, file) {
  return path.relative(root, file).split(path.sep).join("/");
}

// Deterministic ordered list of engine source files carried by the plugin package.
export function collectEngineFiles(packageRoot) {
  const root = path.resolve(packageRoot);
  const files = [];
  for (const pkg of ENGINE_PACKAGES) {
    const pkgRoot = path.join(root, pkg);
    let stat = null;
    try { stat = fs.statSync(pkgRoot); } catch { /* handled below */ }
    if (!stat || !stat.isDirectory()) {
      if (REQUIRED_PACKAGES.has(pkg)) fail("engine_source_missing", `插件包缺少引擎源码目录：${pkg}`);
      continue;
    }
    const walk = (dir) => {
      const entries = fs.readdirSync(dir, { withFileTypes: true }).sort((a, b) => (a.name < b.name ? -1 : a.name > b.name ? 1 : 0));
      for (const entry of entries) {
        const abs = path.join(dir, entry.name);
        if (entry.isDirectory()) {
          if (!SKIP_DIRS.has(entry.name)) walk(abs);
          continue;
        }
        if (!entry.isFile()) continue;
        const lower = entry.name.toLowerCase();
        if (SKIP_SUFFIXES.some((suffix) => lower.endsWith(suffix))) continue;
        if (/^(test_.*\.py|.*_test\.py)$/.test(entry.name)) continue;
        files.push({ rel: posixRel(root, abs), abs });
      }
    };
    walk(pkgRoot);
  }
  files.sort((a, b) => (a.rel < b.rel ? -1 : a.rel > b.rel ? 1 : 0));
  return files;
}

// Digest over sorted (relative path, file sha256) pairs; stable across machines and mtimes.
export function computeEngineDigest(files) {
  const hash = crypto.createHash("sha256");
  for (const file of files) {
    hash.update(file.rel);
    hash.update("\0");
    hash.update(sha256File(file.abs));
    hash.update("\n");
  }
  return { digest: hash.digest("hex"), fileCount: files.length };
}

function readMarker(engineRoot) {
  try {
    const parsed = JSON.parse(fs.readFileSync(path.join(engineRoot, ENGINE_SRC_MARKER), "utf8"));
    return parsed && typeof parsed === "object" && !Array.isArray(parsed) ? parsed : null;
  } catch {
    return null;
  }
}

function readPackageVersion(packageRoot) {
  try {
    const parsed = JSON.parse(fs.readFileSync(path.join(packageRoot, "package.json"), "utf8"));
    return typeof parsed?.version === "string" ? parsed.version : null;
  } catch {
    return null;
  }
}

function installedFilesMatch(engineRoot, files) {
  for (const file of files) {
    const target = path.join(engineRoot, ...file.rel.split("/"));
    try {
      const stat = fs.statSync(target);
      if (!stat.isFile()) return false;
      if (sha256File(target) !== sha256File(file.abs)) return false;
    } catch {
      return false;
    }
  }
  return true;
}

function markerMatches(marker, digest, fileCount) {
  return Boolean(
    marker
    && marker.schema_version === 1
    && marker.source === "dsh-knowu-plugin"
    && marker.digest === digest
    && marker.file_count === fileCount,
  );
}

function removeStaleSiblings(runtimeRoot) {
  for (const name of fs.readdirSync(runtimeRoot)) {
    if (name.startsWith(".engine-src.staging-") || name.startsWith(".engine-src.old-")) {
      try { fs.rmSync(path.join(runtimeRoot, name), { recursive: true, force: true }); } catch { /* own stale temp */ }
    }
  }
}

// Copy the bundled engine sources into <runtimeRoot>/engine_src/.
// - Idempotent: a matching marker + byte-identical files skip all writes.
// - Safe replace: copy into a sibling staging dir, verify every file, then swap directories.
// - Locked: optional lockPath serializes concurrent callers for the same runtime version.
export function syncEngineSource({ packageRoot, runtimeRoot, lockPath = null, lockTimeoutMs = 5000 } = {}) {
  const pkgRoot = path.resolve(packageRoot);
  const rtRoot = path.resolve(runtimeRoot);
  const engineRoot = path.join(rtRoot, ENGINE_SRC_DIR);
  const markerPath = path.join(engineRoot, ENGINE_SRC_MARKER);
  const files = collectEngineFiles(pkgRoot);
  if (!files.length) fail("engine_source_missing", "插件包内未找到引擎源码文件");
  const { digest, fileCount } = computeEngineDigest(files);
  const packageVersion = readPackageVersion(pkgRoot);
  let lock = null;
  if (lockPath) {
    try {
      lock = acquireLock(lockPath, lockTimeoutMs);
    } catch (error) {
      fail("engine_source_sync_failed", `引擎源码同步锁获取失败：${error?.code || "IOError"}`);
    }
  }
  try {
    const existingMarker = readMarker(engineRoot);
    if (markerMatches(existingMarker, digest, fileCount) && installedFilesMatch(engineRoot, files)) {
      return { updated: false, digest, fileCount, engineRoot, markerPath, packageVersion };
    }
    let staging = null;
    try {
      fs.mkdirSync(rtRoot, { recursive: true });
      removeStaleSiblings(rtRoot);
      const token = `${process.pid}-${crypto.randomBytes(6).toString("hex")}`;
      staging = path.join(rtRoot, `.engine-src.staging-${token}`);
      const backup = path.join(rtRoot, `.engine-src.old-${token}`);
      fs.mkdirSync(staging, { recursive: true });
      for (const file of files) {
        const destination = path.join(staging, ...file.rel.split("/"));
        fs.mkdirSync(path.dirname(destination), { recursive: true });
        fs.copyFileSync(file.abs, destination);
        if (sha256File(destination) !== sha256File(file.abs)) {
          fail("engine_source_sync_failed", `引擎源码复制校验失败：${file.rel}`);
        }
      }
      atomicWriteJson(path.join(staging, ENGINE_SRC_MARKER), {
        schema_version: 1,
        source: "dsh-knowu-plugin",
        engine_version: packageVersion,
        digest,
        file_count: fileCount,
        packages: [...ENGINE_PACKAGES],
        synced_at: new Date().toISOString(),
      });
      let movedOld = false;
      try {
        if (fs.existsSync(engineRoot)) {
          fs.renameSync(engineRoot, backup);
          movedOld = true;
        }
        fs.renameSync(staging, engineRoot);
        staging = null;
      } catch (error) {
        if (movedOld && !fs.existsSync(engineRoot)) {
          try { fs.renameSync(backup, engineRoot); } catch { /* keep backup beside runtime */ }
        }
        fail("engine_source_sync_failed", `引擎源码目录替换失败：${error?.code || error?.message || "IOError"}`);
      }
      if (movedOld) {
        try { fs.rmSync(backup, { recursive: true, force: true }); } catch { /* own backup */ }
      }
      return { updated: true, digest, fileCount, engineRoot, markerPath, packageVersion };
    } catch (error) {
      if (staging) {
        try { fs.rmSync(staging, { recursive: true, force: true }); } catch { /* own staging */ }
      }
      if (error?.code === "engine_source_sync_failed") throw error;
      fail("engine_source_sync_failed", `引擎源码同步失败：${error?.code || error?.message || "IOError"}`);
    }
  } finally {
    if (lock) lock.release();
  }
}
