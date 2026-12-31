import assert from "node:assert/strict";
import fs from "node:fs";
import path from "node:path";
import test from "node:test";

import { apply } from "../../index.mjs";
import { createParams } from "../../plugin/lib/params.mjs";
import { createManagedBlockRefresher, managedBlockPath } from "../../plugin/lib/managed-block-refresh.mjs";
import { runManagedOperation, scanBlock } from "../../plugin/lib/managed-block.mjs";
import { STABLE_CORE_VERSION, renderManagedBlock } from "../../plugin/generated/stable-core.mjs";
import { rmrf, sha256, tempDir, writeFile } from "./helpers.mjs";

const ENV_KEYS = ["KNOWU_DATA_ROOT", "KNOWU_PLUGIN_DIR", "DSH_HOME", "DSH_PROFILE_DIR", "KNOWU_DSH_SERVER_SESSION", "KNOWU_PARAMETERS_FILE", "KNOWU_PORT_FILE"];

function withEnv(overrides, fn) {
  const saved = {};
  for (const key of ENV_KEYS) saved[key] = process.env[key];
  for (const [key, value] of Object.entries(overrides)) {
    if (value === undefined) delete process.env[key];
    else process.env[key] = value;
  }
  return Promise.resolve().then(fn).finally(() => {
    for (const key of ENV_KEYS) {
      if (saved[key] === undefined) delete process.env[key];
      else process.env[key] = saved[key];
    }
  });
}

function writeParams(file, overrides) {
  writeFile(file, JSON.stringify({ schema_version: 1, overrides }));
  return file;
}

function oldBlock(overrides = {}) {
  const dir = tempDir("knowu-refresh-old-params-");
  try {
    const file = path.join(dir, "params.json");
    writeParams(file, overrides);
    return Buffer.from(renderManagedBlock(createParams({ overridesFile: file }), { silent: true }), "utf8");
  } finally {
    rmrf(dir);
  }
}

function fixture({ overrides = {}, userBytes = Buffer.from("用户 AGENTS 文本\r\n保留空白  \r\n", "utf8"), block = oldBlock() } = {}) {
  const dir = tempDir("knowu-refresh-");
  const dshHome = path.join(dir, "dsh");
  const parametersFile = path.join(dir, "plugin", "config", "parameters.json");
  writeParams(parametersFile, overrides);
  const target = path.join(dshHome, "AGENTS.md");
  fs.mkdirSync(dshHome, { recursive: true });
  fs.writeFileSync(target, Buffer.concat([userBytes, Buffer.from("\n"), block]));
  const paths = { dshHome, parametersFile, dataRoot: path.join(dir, "data") };
  return { dir, dshHome, parametersFile, paths, target, userBytes };
}

test("refresh updates a stale managed block from hot parameters, then is byte-stable and backup-safe", () => {
  const env = fixture({
    overrides: {
      "note_taking.proactivity": "high",
      "note_taking.max_writes_per_turn": 7,
      "note_taking.rule_version": 2,
    },
  });
  try {
    const refresher = createManagedBlockRefresher({ paths: env.paths });
    const first = refresher.refresh();
    assert.equal(first.status, "updated");
    assert.equal(first.bytes_written, true);
    assert.equal(first.note_rules.rule_version, 2);
    assert.equal(first.backups.length, 1);
    assert.ok(fs.existsSync(first.backups[0]));
    assert.deepEqual(fs.readFileSync(first.backups[0]), Buffer.concat([env.userBytes, Buffer.from("\n"), oldBlock()]));
    const afterFirst = fs.readFileSync(env.target);
    const text = afterFirst.toString("utf8");
    assert.ok(text.includes("rule_version=2"));
    assert.ok(text.includes("proactivity=high"));
    assert.ok(text.includes("每轮≤7条"));
    const scan = scanBlock(afterFirst);
    assert.equal(scan.kind, "ok");
    assert.equal(scan.present, true);
    assert.deepEqual(scan.outside, env.userBytes);
    assert.equal(scan.regionEnd, afterFirst.length);

    const second = refresher.refresh();
    assert.equal(second.status, "unchanged");
    assert.equal(second.bytes_written, false);
    assert.deepEqual(second.backups, []);
    assert.ok(fs.readFileSync(env.target).equals(afterFirst));
    const backupsAfterSecond = fs.readdirSync(env.dshHome).filter((name) => name.startsWith("AGENTS.md.bak_knowu_"));
    assert.equal(backupsAfterSecond.length, 1, "unchanged refresh must not create backups or rewrite");

    writeParams(env.parametersFile, { "note_taking.enabled": false, "note_taking.rule_version": 3 });
    const off = refresher.refresh();
    assert.equal(off.status, "updated");
    assert.equal(off.note_rules.enabled, false);
    assert.equal(off.note_rules.rule_version, 3);
    const offText = fs.readFileSync(env.target, "utf8");
    assert.equal(offText.includes("主动记笔记"), false);
    assert.equal(scanBlock(fs.readFileSync(env.target)).present, true);
    assert.equal(refresher.refresh().status, "unchanged");
  } finally {
    rmrf(env.dir);
  }
});

test("refresh only updates an existing valid managed block and preserves malformed/missing files", () => {
  const dir = tempDir("knowu-refresh-shapes-");
  try {
    const dshHome = path.join(dir, "dsh");
    fs.mkdirSync(dshHome, { recursive: true });
    const target = path.join(dshHome, "AGENTS.md");
    const parametersFile = writeParams(path.join(dir, "params.json"), { "note_taking.rule_version": 4 });
    const paths = { dshHome, parametersFile };

    const missing = createManagedBlockRefresher({ paths, onWarning: () => {} });
    assert.equal(missing.refresh().status, "skipped");
    assert.equal(fs.existsSync(target), false, "must not create AGENTS.md");

    const userOnly = Buffer.from("只有用户文本\n", "utf8");
    fs.writeFileSync(target, userOnly);
    const absent = createManagedBlockRefresher({ paths, onWarning: () => {} });
    const absentResult = absent.refresh();
    assert.equal(absentResult.status, "skipped");
    assert.equal(absentResult.reason, "no_managed_block");
    assert.deepEqual(fs.readFileSync(target), userOnly);

    const duplicate = Buffer.from(
      `<!-- knowu:begin -->\n<!-- knowu:version:${STABLE_CORE_VERSION} -->\nold\n<!-- knowu:end -->\n` +
      `<!-- knowu:begin -->\n<!-- knowu:version:${STABLE_CORE_VERSION} -->\nold\n<!-- knowu:end -->\n`,
      "utf8",
    );
    fs.writeFileSync(target, duplicate);
    const warnings = [];
    const malformed = createManagedBlockRefresher({ paths, onWarning: (warning) => warnings.push(warning) });
    const malformedResult = malformed.refresh();
    assert.equal(malformedResult.status, "skipped");
    assert.equal(malformedResult.reason, "managed_block_duplicate");
    assert.deepEqual(fs.readFileSync(target), duplicate);
    assert.equal(warnings.length, 1);
    assert.equal(warnings[0].code, "managed_block_refresh_refused");

    // A valid, already-current block is untouched even when unrelated outside
    // text was appended after it (no rewrite/reorder, no backup, no lock write).
    const paramsFile = writeParams(path.join(dir, "valid-params.json"), {});
    const currentBlock = Buffer.from(renderManagedBlock(createParams({ overridesFile: paramsFile }), { silent: true }), "utf8");
    const userAfter = Buffer.from("用户前缀\n", "utf8");
    const outsideTail = Buffer.from("块后用户文本\n", "utf8");
    fs.writeFileSync(target, Buffer.concat([userAfter, Buffer.from("\n"), currentBlock, outsideTail]));
    const currentBefore = fs.readFileSync(target);
    const current = createManagedBlockRefresher({ paths: { dshHome, parametersFile: paramsFile }, onWarning: () => {} });
    const currentResult = current.refresh();
    assert.equal(currentResult.status, "unchanged");
    assert.equal(currentResult.bytes_written, false);
    assert.deepEqual(currentResult.backups, []);
    assert.ok(fs.readFileSync(target).equals(currentBefore), "outside-only edits must not trigger a rewrite");
  } finally {
    rmrf(dir);
  }
});

test("refresh keeps the old block and warns on invalid parameters, render fallback, or lock failure", () => {
  const env = fixture({ overrides: { "note_taking.rule_version": 2 } });
  try {
    const before = fs.readFileSync(env.target);

    writeFile(env.parametersFile, "{invalid json");
    const warnings = [];
    const invalid = createManagedBlockRefresher({ paths: env.paths, onWarning: (warning) => warnings.push(warning) });
    const invalidResult = invalid.refresh();
    assert.equal(invalidResult.status, "skipped");
    assert.equal(invalidResult.reason, "parameters_invalid");
    assert.deepEqual(fs.readFileSync(env.target), before);
    assert.equal(warnings.length, 1);
    assert.equal(warnings[0].code, "managed_block_refresh_parameters_invalid");

    // Renderer fallback (unexpected invalid value from a custom parameter source) preserves the old block.
    const fallbackWarnings = [];
    const real = createParams({ overridesFile: writeParams(path.join(env.dir, "fallback-params.json"), {}) });
    const brokenParams = {
      get(key) {
        if (key === "note_taking.min_confidence") return 9.9;
        return real.get(key);
      },
    };
    writeParams(env.parametersFile, { "note_taking.rule_version": 5 });
    const fallback = createManagedBlockRefresher({
      paths: env.paths,
      onWarning: (warning) => fallbackWarnings.push(warning),
      paramsFactory: () => brokenParams,
    });
    const fallbackResult = fallback.refresh();
    assert.equal(fallbackResult.status, "skipped");
    assert.equal(fallbackResult.reason, "note_rules_fallback");
    assert.equal(fallbackResult.fallback, true);
    assert.deepEqual(fs.readFileSync(env.target), before);
    assert.ok(fallbackWarnings.some((warning) => warning.code === "managed_block_refresh_note_rules_fallback"));

    // Lock contention: bounded wait then failure keeps old block, no throw, retried after lock clears.
    writeParams(env.parametersFile, { "note_taking.rule_version": 6, "access.lock.timeout_ms": 20 });
    const lockPath = `${env.target}.knowu.lock`;
    writeFile(lockPath, JSON.stringify({ pid: process.pid, at: new Date().toISOString() }));
    const lockWarnings = [];
    const locked = createManagedBlockRefresher({ paths: env.paths, onWarning: (warning) => lockWarnings.push(warning) });
    const lockedResult = locked.refresh();
    assert.equal(lockedResult.status, "error");
    assert.equal(lockedResult.preserved, true);
    assert.deepEqual(fs.readFileSync(env.target), before);
    assert.ok(lockWarnings.some((warning) => warning.code === "managed_block_refresh_failed"));
    fs.rmSync(lockPath, { force: true });
    const retried = locked.refresh();
    assert.equal(retried.status, "updated");
    assert.equal(retried.note_rules.rule_version, 6);
    assert.ok(fs.readFileSync(env.target, "utf8").includes("rule_version=6"));
  } finally {
    rmrf(env.dir);
  }
});

test("plugin startup and agent/created refresh the existing block idempotently before queued input", async () => {
  const dir = tempDir("knowu-refresh-plugin-");
  const dataRoot = path.join(dir, "data");
  const dshHome = path.join(dir, "dsh");
  const paramsPath = writeParams(path.join(dir, "params.json"), {
    "note_taking.proactivity": "low",
    "note_taking.max_writes_per_turn": 1,
    "note_taking.rule_version": 8,
    "engine.discovery_timeout_ms": 200,
    "engine.retry_interval_ms": 20,
  });
  const pendingManifest = path.join(dir, "runtime_manifest.pending.json");
  writeFile(pendingManifest, JSON.stringify({ schema_version: 1, manifest_version: "test-pending", targets: {} }));
  const oldBytes = Buffer.from(
    "用户文本\n\n" + renderManagedBlock(createParams({ overridesFile: null }), { silent: true }),
    "utf8",
  );
  fs.mkdirSync(dshHome, { recursive: true });
  const agents = path.join(dshHome, "AGENTS.md");
  fs.writeFileSync(agents, oldBytes);
  try {
    await withEnv({
      KNOWU_DATA_ROOT: dataRoot,
      KNOWU_PLUGIN_DIR: path.join(dir, "plugin"),
      DSH_HOME: dshHome,
      DSH_PROFILE_DIR: path.join(dshHome, "profiles", "desktop"),
      KNOWU_DSH_SERVER_SESSION: `dsh-${process.pid}`,
      KNOWU_PARAMETERS_FILE: paramsPath,
    }, async () => {
      const listeners = {};
      let cleanup = null;
      const ctx = {
        on(name, handler) { listeners[name] = handler; },
        effect(fn) { cleanup = fn(); },
        get() { return undefined; },
      };
      apply(ctx, { runtimeManifest: pendingManifest });
      assert.equal(typeof cleanup, "function");
      assert.equal(typeof listeners["agent/created"], "function");
      assert.equal(typeof listeners["agent/pre-step"], "function");
      // Let the plugin's async host-reader/engine-probe startup settle (same as
      // plugin-entry tests) so teardown can close every handle cleanly.
      const startupFiles = [
        path.join(dataRoot, "connect", "host-reader.json"),
        path.join(dataRoot, "connect", "plugin-engine.json"),
      ];
      const settleDeadline = Date.now() + 3000;
      while (Date.now() < settleDeadline && !startupFiles.every((file) => fs.existsSync(file))) {
        await new Promise((resolve) => setTimeout(resolve, 20));
      }
      assert.ok(startupFiles.every((file) => fs.existsSync(file)), "plugin startup state files written");
      // Startup refresh is asynchronous and updates the existing block.
      const deadline = Date.now() + 3000;
      let startupUpdated = false;
      while (Date.now() < deadline) {
        if (fs.readFileSync(agents, "utf8").includes("rule_version=8")) { startupUpdated = true; break; }
        await new Promise((resolve) => setTimeout(resolve, 20));
      }
      assert.equal(startupUpdated, true, "startup refresh should update the existing managed block");
      assert.ok(fs.readFileSync(agents, "utf8").includes("proactivity=low"));
      assert.ok(fs.readFileSync(agents, "utf8").includes("每轮≤1条"));

      // Put a stale block back, then simulate the next DSH session becoming ready.
      fs.writeFileSync(agents, oldBytes);
      const backupsBefore = fs.readdirSync(dshHome).filter((name) => name.startsWith("AGENTS.md.bak_knowu_")).length;
      const returned = listeners["agent/created"]({ agent: { id: "session-new-1" } });
      assert.equal(returned, undefined, "listener must not reject session creation");
      const updatedBySession = fs.readFileSync(agents);
      assert.ok(updatedBySession.toString("utf8").includes("rule_version=8"));
      assert.equal(scanBlock(updatedBySession).present, true);
      assert.equal(scanBlock(updatedBySession).outside.toString("utf8"), "用户文本\n");
      const backupsAfter = fs.readdirSync(dshHome).filter((name) => name.startsWith("AGENTS.md.bak_knowu_")).length;
      assert.equal(backupsAfter, backupsBefore + 1, "one backup per actual content change");

      // A second session with unchanged parameters must not rewrite or add backups.
      const beforeSecond = fs.readFileSync(agents);
      listeners["agent/created"]({ agent: { id: "session-new-2" } });
      assert.ok(fs.readFileSync(agents).equals(beforeSecond));
      assert.equal(fs.readdirSync(dshHome).filter((name) => name.startsWith("AGENTS.md.bak_knowu_")).length, backupsAfter);

      // A parameter change is detected at the next session boundary and removes the rule segment.
      writeParams(paramsPath, { "note_taking.enabled": false, "note_taking.rule_version": 9 });
      listeners["agent/created"]({ agent: { id: "session-new-3" } });
      const offText = fs.readFileSync(agents, "utf8");
      assert.equal(offText.includes("主动记笔记"), false);
      assert.equal(offText.includes("<!-- knowu:version:"), true);
      assert.equal(scanBlock(fs.readFileSync(agents)).outside.toString("utf8"), "用户文本\n");

      // Pre-step remains non-blocking for the model decision and leaves unchanged bytes alone.
      const decision = { kind: "enter", messages: [{ id: "m1", role: "user", content: [{ type: "text", text: "hello" }], source: { kind: "user" } }] };
      const backupsBeforePrestep = fs.readdirSync(dshHome).filter((name) => name.startsWith("AGENTS.md.bak_knowu_")).length;
      const result = await listeners["agent/pre-step"]({ agent: { id: "session-new-4" }, turn: 1, step: 1, signal: { aborted: false } }, async () => decision);
      assert.deepEqual(result, decision);
      await new Promise((resolve) => setTimeout(resolve, 40));
      assert.ok(fs.readFileSync(agents).equals(Buffer.from(offText, "utf8")));
      assert.equal(fs.readdirSync(dshHome).filter((name) => name.startsWith("AGENTS.md.bak_knowu_")).length, backupsBeforePrestep);

      // A mid-session parameter change is picked up at the next turn boundary
      // (step 1, microtask) without changing or blocking the step decision.
      writeParams(paramsPath, { "note_taking.proactivity": "high", "note_taking.rule_version": 10 });
      const turnDecision = await listeners["agent/pre-step"]({ agent: { id: "session-new-4" }, turn: 2, step: 1, signal: { aborted: false } }, async () => decision);
      assert.deepEqual(turnDecision, decision);
      await new Promise((resolve) => setTimeout(resolve, 80));
      const turnText = fs.readFileSync(agents, "utf8");
      assert.ok(turnText.includes("rule_version=10"));
      assert.ok(turnText.includes("proactivity=high"));
      // Non-step-1 events never run the refresh path.
      const beforeStep2 = fs.readFileSync(agents);
      writeParams(paramsPath, { "note_taking.rule_version": 11 });
      await listeners["agent/pre-step"]({ agent: { id: "session-new-4" }, turn: 2, step: 2, signal: { aborted: false } }, async () => decision);
      await new Promise((resolve) => setTimeout(resolve, 40));
      assert.ok(fs.readFileSync(agents).equals(beforeStep2));

      cleanup();
      await new Promise((resolve) => setTimeout(resolve, 200));
      assert.equal(fs.existsSync(path.join(dataRoot, "connect", "host-reader.json")), false, "host reader closed on cleanup");
    });
  } finally {
    rmrf(dir);
  }
});

test("managedBlockPath matches the explicit access target path", () => {
  assert.equal(managedBlockPath({ dshHome: path.join("x", "dsh") }), path.join("x", "dsh", "AGENTS.md"));
  assert.equal(sha256("engine_port"), sha256("engine_port"));
});

test("onlyIfPresent guard refuses to create a missing managed block under lock", () => {
  const dir = tempDir("knowu-refresh-absent-");
  try {
    const target = path.join(dir, "AGENTS.md");
    const original = Buffer.from("只有用户文本\n", "utf8");
    fs.writeFileSync(target, original);
    const result = runManagedOperation({ targetPath: target, operation: "apply", lockTimeoutMs: 100, onlyIfPresent: true });
    assert.equal(result.status, "skipped");
    assert.equal(result.reason, "no_managed_block");
    assert.equal(result.bytes_written, false);
    assert.deepEqual(fs.readFileSync(target), original);
    assert.deepEqual(result.backups, []);
  } finally {
    rmrf(dir);
  }
});
