import assert from "node:assert/strict";
import fs from "node:fs";
import http from "node:http";
import path from "node:path";
import test from "node:test";

import { apply } from "../../index.mjs";
import { runApply, runRollback, runUnapply } from "../../plugin/lib/access.mjs";
import { acquireLock } from "../../plugin/lib/fs-atomic.mjs";
import { createManagedBlockRefresher } from "../../plugin/lib/managed-block-refresh.mjs";
import {
  classifyManagedBlock,
  desiredBlock,
  inspectManagedBlockFile,
  scanBlock,
} from "../../plugin/lib/managed-block.mjs";
import { createParams } from "../../plugin/lib/params.mjs";
import { resolvePaths } from "../../plugin/lib/paths.mjs";
import {
  PROMPT_BLOCK_ABNORMAL_NOTICE_ID,
  PROMPT_BLOCK_MISSING_NOTICE_ID,
  clearPromptBlockNoticeState,
  createPromptBlockNoticeController,
  markPromptBlockNoticeDeclined,
  markPromptBlockNoticeDelivered,
  promptBlockNoticeEpoch,
  promptBlockNoticeFile,
  readPromptBlockNoticeState,
} from "../../plugin/lib/prompt-block-notice.mjs";
import { STABLE_CORE_VERSION } from "../../plugin/generated/stable-core.mjs";
import { rmrf, sha256, tempDir, writeFile } from "./helpers.mjs";

const PARAMS = createParams({ overridesFile: null });
const ENV_KEYS = [
  "KNOWU_DATA_ROOT",
  "KNOWU_PLUGIN_DIR",
  "DSH_HOME",
  "DSH_PROFILE_DIR",
  "KNOWU_DSH_SERVER_SESSION",
  "KNOWU_PARAMETERS_FILE",
  "KNOWU_PORT_FILE",
];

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

async function waitFor(predicate, timeoutMs = 4000) {
  const deadline = Date.now() + timeoutMs;
  while (Date.now() < deadline) {
    if (predicate()) return true;
    await new Promise((resolve) => setTimeout(resolve, 20));
  }
  return false;
}

function delay(ms) {
  return new Promise((resolve) => setTimeout(resolve, ms));
}

function currentBlock(params = PARAMS) {
  return desiredBlock(params, { silent: true });
}

function oldBlock() {
  return Buffer.from(
    `<!-- knowu:begin -->\n<!-- knowu:version:${STABLE_CORE_VERSION} -->\nold body\n<!-- knowu:end -->\n`,
    "utf8",
  );
}

function userDecision(text) {
  return {
    kind: "enter",
    messages: [{ id: "m1", role: "user", content: [{ type: "text", text }], source: { kind: "user" } }],
  };
}

function writeParams(file, overrides = {}) {
  writeFile(file, JSON.stringify({ schema_version: 1, overrides }));
  return file;
}

function shortLockParams(dir) {
  const file = path.join(dir, "short-lock-params.json");
  writeParams(file, { "access.lock.timeout_ms": 20 });
  return createParams({ overridesFile: file });
}

function accessFixture({ agents = "用户 AGENTS 文本\n保留空白  \n" } = {}) {
  const dir = tempDir("knowu-notice-access-");
  const dshHome = path.join(dir, "dsh");
  const profileDir = path.join(dshHome, "profiles", "desktop");
  const dataRoot = path.join(dir, "data");
  const agentsPath = path.join(dshHome, "AGENTS.md");
  writeFile(
    path.join(profileDir, "package.json"),
    JSON.stringify({
      name: "profile-desktop",
      private: true,
      dependencies: { "dsh-knowu": "link:." },
      dsh: { profile: { bundles: ["dsh-knowu"] } },
    }, null, 2),
  );
  writeFile(path.join(profileDir, "cordis.patch.yml"), "# empty profile patch\n");
  if (agents !== null) writeFile(agentsPath, agents);
  const paths = resolvePaths({ params: PARAMS, dshHome, profileDir, dataRoot });
  return { dir, dshHome, profileDir, dataRoot, agentsPath, paths };
}

function pluginFixture({ agents = null, paramsOverrides = {} } = {}) {
  const dir = tempDir("knowu-notice-plugin-");
  const dshHome = path.join(dir, "dsh");
  const profileDir = path.join(dshHome, "profiles", "desktop");
  const dataRoot = path.join(dir, "data");
  const agentsPath = path.join(dshHome, "AGENTS.md");
  const pendingManifest = path.join(dir, "runtime_manifest.pending.json");
  writeFile(pendingManifest, JSON.stringify({ schema_version: 1, manifest_version: "test-pending", targets: {} }));
  writeFile(
    path.join(profileDir, "package.json"),
    JSON.stringify({
      name: "test-profile",
      private: true,
      dependencies: { "dsh-knowu": "link:." },
      dsh: { profile: { bundles: ["dsh-knowu"] } },
    }, null, 2),
  );
  writeFile(path.join(profileDir, "cordis.patch.yml"), "# empty profile patch\n");
  if (agents !== null) writeFile(agentsPath, agents);
  const paramsPath = writeParams(path.join(dir, "params.json"), {
    "engine.discovery_timeout_ms": 200,
    "engine.retry_interval_ms": 20,
    "engine.wake_timeout_ms": 200,
    ...paramsOverrides,
  });
  const params = createParams({ overridesFile: paramsPath });
  const paths = resolvePaths({ params, dshHome, profileDir, dataRoot });
  return { dir, dshHome, profileDir, dataRoot, agentsPath, paramsPath, params, paths, pendingManifest };
}

function pluginEnv(fixture) {
  return {
    KNOWU_DATA_ROOT: fixture.dataRoot,
    KNOWU_PLUGIN_DIR: path.join(fixture.dir, "plugin"),
    DSH_HOME: fixture.dshHome,
    DSH_PROFILE_DIR: fixture.profileDir,
    KNOWU_DSH_SERVER_SESSION: `dsh-${process.pid}`,
    KNOWU_PARAMETERS_FILE: fixture.paramsPath,
  };
}

function hostCtx(workspaces = {}) {
  const listeners = {};
  let cleanup = null;
  const ctx = {
    on(name, handler) { listeners[name] = handler; },
    effect(fn) { cleanup = fn(); },
    get(name) {
      if (name === "sessions") {
        return { get: (id) => (workspaces[id] ? { header: { cwd: workspaces[id] } } : undefined) };
      }
      return undefined;
    },
  };
  return { ctx, listeners, cleanup: () => cleanup?.() };
}

function jsonResponse(response, payload) {
  const body = Buffer.from(JSON.stringify(payload), "utf8");
  response.writeHead(200, { "Content-Type": "application/json; charset=utf-8", "Content-Length": body.length, Connection: "close" });
  response.end(body);
}

function listen(server) {
  return new Promise((resolve) => server.listen(0, "127.0.0.1", () => resolve(server.address().port)));
}

test("managed-block classifier covers missing/malformed/duplicate/stale/unreadable/ok and hot params", () => {
  const missing = classifyManagedBlock(Buffer.from("只有用户文本\n", "utf8"), PARAMS);
  assert.equal(missing.status, "missing");
  assert.equal(missing.reason_code, "managed_block_missing");
  assert.equal(missing.present, false);
  assert.match(missing.hint, /dsh-knowu-access/);
  assert.match(missing.hint, /不在 PATH/);
  assert.match(missing.hint, /写前自动备份/);

  const old = oldBlock();
  const malformed = classifyManagedBlock(
    Buffer.concat([Buffer.from("用户\n\n", "utf8"), old, Buffer.from("内联 <!-- knowu:begin --> 文本\n", "utf8")]),
    PARAMS,
  );
  assert.equal(malformed.status, "malformed", "inline multiple begin markers stay malformed, not duplicate");
  assert.equal(malformed.reason_code, "managed_block_malformed");
  assert.equal(malformed.block_count, 2);

  const badVersion = classifyManagedBlock(
    Buffer.from("用户\n<!-- knowu:begin -->\n<!-- knowu:version:garbage -->\nbody\n<!-- knowu:end -->\n", "utf8"),
    PARAMS,
  );
  assert.equal(badVersion.status, "malformed");

  const duplicate = classifyManagedBlock(Buffer.concat([old, Buffer.from("\n", "utf8"), old]), PARAMS);
  assert.equal(duplicate.status, "duplicate");
  assert.equal(duplicate.reason_code, "managed_block_duplicate");
  assert.equal(duplicate.block_count, 2);

  const desired = currentBlock();
  const stale = classifyManagedBlock(old, PARAMS);
  assert.equal(stale.status, "stale");
  assert.equal(stale.reason_code, "managed_block_stale");
  assert.equal(stale.present, true);
  assert.equal(stale.structure_valid, true);
  assert.equal(stale.block_count, 1);
  assert.equal(stale.expected_sha256, sha256(desired));
  assert.notEqual(stale.block_sha256, stale.expected_sha256);
  assert.match(stale.hint, /agent\/created/);
  assert.match(stale.hint, /step 1/);

  const ok = classifyManagedBlock(desired, PARAMS);
  assert.equal(ok.status, "ok");
  assert.equal(ok.reason_code, "ok");
  assert.equal(ok.hint, "");
  assert.equal(ok.present, true);
  assert.equal(ok.block_sha256, sha256(desired));
  assert.equal(ok.expected_sha256, sha256(desired));

  const unreadable = classifyManagedBlock(Buffer.from([0xff, 0xfe, 0x00, 0x80]), PARAMS);
  assert.equal(unreadable.status, "unreadable");
  assert.equal(unreadable.reason_code, "prompt_file_unreadable");
  assert.equal(unreadable.present, false);

  const dir = tempDir("knowu-notice-hot-");
  try {
    const paramsFile = writeParams(path.join(dir, "hot.json"), {
      "note_taking.proactivity": "high",
      "note_taking.rule_version": 7,
    });
    const hotParams = createParams({ overridesFile: paramsFile });
    const hotBlock = currentBlock(hotParams);
    assert.notDeepEqual(hotBlock, desired);
    assert.equal(classifyManagedBlock(desired, hotParams).status, "stale");
    assert.equal(classifyManagedBlock(hotBlock, hotParams).status, "ok");
    assert.equal(classifyManagedBlock(hotBlock, PARAMS).status, "stale");

    const target = path.join(dir, "AGENTS.md");
    assert.equal(inspectManagedBlockFile(target, PARAMS).status, "missing");
    assert.equal(fs.existsSync(target), false, "inspection must not create AGENTS.md");
    const userOnly = Buffer.from("用户文本\r\n", "utf8");
    fs.writeFileSync(target, userOnly);
    const statBefore = fs.statSync(target);
    const inspected = inspectManagedBlockFile(target, PARAMS);
    assert.equal(inspected.status, "missing");
    assert.deepEqual(fs.readFileSync(target), userOnly);
    assert.equal(fs.statSync(target).mtimeMs, statBefore.mtimeMs);
    const invalidBytes = Buffer.from([0xff, 0xfe, 0x00, 0x80]);
    fs.writeFileSync(target, invalidBytes);
    const bad = inspectManagedBlockFile(target, PARAMS);
    assert.equal(bad.status, "unreadable");
    assert.equal(bad.reason_code, "prompt_file_unreadable");
    assert.deepEqual(fs.readFileSync(target), invalidBytes);
  } finally {
    rmrf(dir);
  }
});

test("prompt-block notice state records delivered/declined schema and clears per data_root", () => {
  const dir = tempDir("knowu-notice-state-");
  try {
    const paths = { dataRoot: path.join(dir, "data") };
    const file = promptBlockNoticeFile(paths);
    assert.deepEqual(readPromptBlockNoticeState(paths), { schema_version: 1, notices: {} });
    assert.equal(clearPromptBlockNoticeState(paths), true);
    assert.equal(fs.existsSync(file), false, "clearing an absent state file must not create it");

    assert.equal(markPromptBlockNoticeDelivered(paths, {
      noticeId: PROMPT_BLOCK_MISSING_NOTICE_ID,
      reasonCode: "managed_block_missing",
      sessionId: "s1",
      at: "2027-01-02T00:00:00.000Z",
    }), true);
    const delivered = JSON.parse(fs.readFileSync(file, "utf8"));
    assert.equal(delivered.schema_version, 1);
    assert.deepEqual(delivered.notices[PROMPT_BLOCK_MISSING_NOTICE_ID], {
      notice_id: "prompt_block_missing_v1",
      state: "delivered",
      reason_code: "managed_block_missing",
      updated_at: "2027-01-02T00:00:00.000Z",
      session_id: "s1",
    });

    assert.equal(markPromptBlockNoticeDeclined(paths, {
      reasonCode: "explicit_unapply",
      at: "2027-01-02T00:01:00.000Z",
    }), true);
    const declined = readPromptBlockNoticeState(paths);
    for (const noticeId of [PROMPT_BLOCK_MISSING_NOTICE_ID, PROMPT_BLOCK_ABNORMAL_NOTICE_ID]) {
      assert.equal(declined.notices[noticeId].state, "declined");
      assert.equal(declined.notices[noticeId].reason_code, "explicit_unapply");
      assert.equal(declined.notices[noticeId].updated_at, "2027-01-02T00:01:00.000Z");
    }

    assert.equal(markPromptBlockNoticeDelivered(paths, {
      noticeId: PROMPT_BLOCK_ABNORMAL_NOTICE_ID,
      reasonCode: "managed_block_duplicate",
      at: "2027-01-02T00:02:00.000Z",
    }), true);
    const mixed = readPromptBlockNoticeState(paths);
    assert.equal(mixed.notices[PROMPT_BLOCK_ABNORMAL_NOTICE_ID].state, "delivered");
    assert.equal(mixed.notices[PROMPT_BLOCK_MISSING_NOTICE_ID].state, "declined");

    assert.equal(clearPromptBlockNoticeState(paths), true);
    assert.deepEqual(readPromptBlockNoticeState(paths).notices, {});
  } finally {
    rmrf(dir);
  }
});

test("notice controller delivers once per data_root/cycle/notice_id, resets on valid block, and maps reasons", () => {
  const dir = tempDir("knowu-notice-controller-");
  try {
    const dshHome = path.join(dir, "dsh");
    const dataRoot = path.join(dir, "data");
    fs.mkdirSync(dshHome, { recursive: true });
    const agentsPath = path.join(dshHome, "AGENTS.md");
    const paths = { dshHome, dataRoot };
    const fixedNow = () => "2027-01-02T00:00:00.000Z";
    const first = createPromptBlockNoticeController({ paths, params: PARAMS, now: fixedNow });
    const plan = first.evaluate();
    assert.ok(plan);
    assert.equal(plan.notice_id, PROMPT_BLOCK_MISSING_NOTICE_ID);
    assert.match(plan.text, /KnowU 插件通知/);
    assert.match(plan.text, /非用户发言/);
    assert.match(plan.text, /还差一步提示词接入/);
    assert.match(plan.text, /明确同意/);
    assert.match(plan.text, /dsh-knowu-access 不在 PATH/);
    assert.match(plan.text, /写前自动备份/);
    assert.equal(first.evaluate(), null, "in-flight claim prevents a concurrent duplicate");
    assert.equal(fs.existsSync(promptBlockNoticeFile(paths)), false, "evaluate is read-only until commit");
    assert.equal(first.commitDelivered(plan, "s1"), true);
    const stored = JSON.parse(fs.readFileSync(promptBlockNoticeFile(paths), "utf8"));
    assert.equal(stored.notices[PROMPT_BLOCK_MISSING_NOTICE_ID].state, "delivered");
    assert.equal(stored.notices[PROMPT_BLOCK_MISSING_NOTICE_ID].reason_code, "managed_block_missing");
    assert.equal(stored.notices[PROMPT_BLOCK_MISSING_NOTICE_ID].updated_at, "2027-01-02T00:00:00.000Z");

    const second = createPromptBlockNoticeController({ paths, params: PARAMS });
    assert.equal(second.evaluate(), null, "a fresh controller/process respects the persisted delivered marker");

    // A valid block (even stale) restores the cycle and clears the marker.
    fs.writeFileSync(agentsPath, oldBlock());
    assert.equal(second.evaluate(), null, "stale blocks never send a notice");
    assert.deepEqual(readPromptBlockNoticeState(paths).notices, {}, "observing a valid block clears the marker");

    fs.rmSync(agentsPath, { force: true });
    const nextCycle = second.evaluate();
    assert.ok(nextCycle, "deleting the restored block starts a new missing cycle");
    second.commitDelivered(nextCycle, "s2");

    // Malformed and duplicate blocks have their own notice id and no apply advice.
    fs.writeFileSync(
      agentsPath,
      `用户\n\n${oldBlock().toString("utf8")}内联 <!-- knowu:begin --> 文本\n`,
    );
    const c3 = createPromptBlockNoticeController({ paths, params: PARAMS });
    const malformedPlan = c3.evaluate();
    assert.ok(malformedPlan);
    assert.equal(malformedPlan.notice_id, PROMPT_BLOCK_ABNORMAL_NOTICE_ID);
    assert.equal(malformedPlan.reason_code, "managed_block_malformed");
    assert.match(malformedPlan.text, /托管块结构异常/);
    assert.match(malformedPlan.text, /自动刷新与 apply 都会拒绝写入并保留原字节/);
    assert.match(malformedPlan.text, /人工修复/);
    assert.doesNotMatch(malformedPlan.text, /直接跑 apply/);
    assert.doesNotMatch(malformedPlan.text, /直接运行 apply/);
    assert.doesNotMatch(malformedPlan.text, /请[^。\n]{0,40}(直接)?(运行|执行|跑)[^。\n]{0,20}apply/);
    c3.release(malformedPlan);
    assert.ok(c3.evaluate(), "releasing an undelivered claim allows the next turn to retry");
    c3.release(c3.evaluate());

    fs.writeFileSync(
      agentsPath,
      Buffer.concat([oldBlock(), Buffer.from("\n", "utf8"), oldBlock()]),
    );
    const c4 = createPromptBlockNoticeController({ paths, params: PARAMS });
    const duplicatePlan = c4.evaluate();
    assert.ok(duplicatePlan);
    assert.equal(duplicatePlan.notice_id, PROMPT_BLOCK_ABNORMAL_NOTICE_ID);
    assert.equal(duplicatePlan.reason_code, "managed_block_duplicate");
    assert.match(duplicatePlan.text, /存在多个托管块/);
    assert.doesNotMatch(duplicatePlan.text, /直接跑 apply/);
    assert.doesNotMatch(duplicatePlan.text, /直接运行 apply/);

    // Unreadable and stale never notify and never create notice state.
    const cleanDir = path.join(dir, "clean");
    const cleanDsh = path.join(cleanDir, "dsh");
    const cleanData = path.join(cleanDir, "data");
    fs.mkdirSync(cleanDsh, { recursive: true });
    const cleanPaths = { dshHome: cleanDsh, dataRoot: cleanData };
    const cleanAgents = path.join(cleanDsh, "AGENTS.md");
    fs.writeFileSync(cleanAgents, Buffer.from([0xff, 0xfe, 0x00, 0x80]));
    const cleanController = createPromptBlockNoticeController({ paths: cleanPaths, params: PARAMS });
    assert.equal(cleanController.evaluate(), null);
    assert.equal(fs.existsSync(promptBlockNoticeFile(cleanPaths)), false);
    fs.writeFileSync(cleanAgents, oldBlock());
    assert.equal(cleanController.evaluate(), null);
    assert.equal(fs.existsSync(promptBlockNoticeFile(cleanPaths)), false);
  } finally {
    rmrf(dir);
  }
});

test("refresh clears notice markers only after reading a valid UTF-8 block", () => {
  const dir = tempDir("knowu-notice-refresh-");
  try {
    const dshHome = path.join(dir, "dsh");
    const dataRoot = path.join(dir, "data");
    fs.mkdirSync(dshHome, { recursive: true });
    const agentsPath = path.join(dshHome, "AGENTS.md");
    const paths = { dshHome, dataRoot, parametersFile: path.join(dir, "absent-params.json") };
    markPromptBlockNoticeDelivered(paths, {
      noticeId: PROMPT_BLOCK_MISSING_NOTICE_ID,
      reasonCode: "managed_block_missing",
    });
    fs.writeFileSync(agentsPath, Buffer.concat([oldBlock(), Buffer.from([0xff, 0xfe])]));
    const invalid = createManagedBlockRefresher({ paths, onWarning: () => {} }).refresh();
    assert.equal(invalid.status, "error");
    assert.equal(
      readPromptBlockNoticeState(paths).notices[PROMPT_BLOCK_MISSING_NOTICE_ID].state,
      "delivered",
      "invalid UTF-8 bytes must not clear the marker",
    );
    fs.writeFileSync(agentsPath, oldBlock());
    const valid = createManagedBlockRefresher({ paths, onWarning: () => {} }).refresh();
    assert.equal(valid.status, "updated");
    assert.deepEqual(readPromptBlockNoticeState(paths).notices, {});
  } finally {
    rmrf(dir);
  }
});

test("marker write failure still limits the notice to once in this process and never throws", () => {
  const dir = tempDir("knowu-notice-write-fail-");
  try {
    const dshHome = path.join(dir, "dsh");
    const dataRoot = path.join(dir, "data");
    fs.mkdirSync(dshHome, { recursive: true });
    const noticeFile = promptBlockNoticeFile({ dataRoot });
    fs.mkdirSync(noticeFile, { recursive: true });
    const controller = createPromptBlockNoticeController({ paths: { dshHome, dataRoot }, params: PARAMS });
    const plan = controller.evaluate();
    assert.ok(plan);
    assert.equal(controller.commitDelivered(plan, "s1"), false);
    assert.equal(controller.evaluate(), null, "in-memory fallback suppresses repeats when the marker write failed");
    assert.ok(fs.statSync(noticeFile).isDirectory());
  } finally {
    rmrf(dir);
  }
});

test("write-failure fallback re-arms for the same controller after refresh observes a valid block", () => {
  for (const variant of [
    { label: "updated", bytes: oldBlock(), expected: "updated" },
    { label: "unchanged", bytes: currentBlock(), expected: "unchanged" },
  ]) {
    const dir = tempDir(`knowu-notice-rearm-refresh-${variant.label}-`);
    try {
      const dshHome = path.join(dir, "dsh");
      const dataRoot = path.join(dir, "data");
      fs.mkdirSync(dshHome, { recursive: true });
      const agentsPath = path.join(dshHome, "AGENTS.md");
      fs.writeFileSync(agentsPath, "只有用户文本\n");
      const paths = { dshHome, dataRoot, parametersFile: path.join(dir, "absent-params.json") };
      const controller = createPromptBlockNoticeController({ paths, params: PARAMS });
      const noticeFile = promptBlockNoticeFile(paths);
      fs.mkdirSync(noticeFile, { recursive: true });

      const firstPlan = controller.evaluate();
      assert.ok(firstPlan);
      assert.equal(controller.commitDelivered(firstPlan, "s1"), false, "marker write fails while the path is a directory");
      assert.equal(controller.evaluate(), null, "same missing cycle: write-failure fallback still suppresses repeats");
      const noBlock = createManagedBlockRefresher({ paths, env: {}, onWarning: () => {} }).refresh();
      assert.equal(noBlock.status, "skipped");
      assert.equal(noBlock.reason, "no_managed_block");
      assert.equal(controller.evaluate(), null, "refresh without a valid block must not re-arm");

      // Clear the transient failure and restore a structurally valid block.
      fs.rmdirSync(noticeFile);
      fs.writeFileSync(agentsPath, variant.bytes);
      const restored = createManagedBlockRefresher({ paths, env: {}, onWarning: () => {} }).refresh();
      assert.equal(restored.status, variant.expected);
      assert.deepEqual(readPromptBlockNoticeState(paths).notices, {});

      // Deleting the restored block later is a new missing cycle for the SAME controller.
      fs.rmSync(agentsPath, { force: true });
      const nextPlan = controller.evaluate();
      assert.ok(nextPlan, `same controller must re-arm after refresh status=${variant.expected}`);
      assert.equal(nextPlan.notice_id, PROMPT_BLOCK_MISSING_NOTICE_ID);
      assert.equal(controller.commitDelivered(nextPlan, "s2"), true);
      const stored = JSON.parse(fs.readFileSync(noticeFile, "utf8"));
      assert.equal(stored.notices[PROMPT_BLOCK_MISSING_NOTICE_ID].state, "delivered");
      assert.equal(stored.notices[PROMPT_BLOCK_MISSING_NOTICE_ID].session_id, "s2");
    } finally {
      rmrf(dir);
    }
  }
});

test("write-failure fallback re-arms for the same controller after a real successful apply (changed and unchanged)", () => {
  {
    const env = accessFixture();
    try {
      const controller = createPromptBlockNoticeController({ paths: env.paths, params: PARAMS });
      const noticeFile = promptBlockNoticeFile(env.paths);
      fs.mkdirSync(noticeFile, { recursive: true });
      const firstPlan = controller.evaluate();
      assert.ok(firstPlan);
      assert.equal(controller.commitDelivered(firstPlan, "s1"), false);
      assert.equal(controller.evaluate(), null, "write-failure fallback suppresses repeats in the same missing cycle");

      fs.rmdirSync(noticeFile);
      const applied = runApply(env.paths, PARAMS);
      assert.equal(applied.status, "applied");
      assert.deepEqual(readPromptBlockNoticeState(env.paths).notices, {}, "real apply clears the persisted marker");

      fs.writeFileSync(env.agentsPath, "用户文本仍在\n");
      const nextPlan = controller.evaluate();
      assert.ok(nextPlan, "same controller must re-arm after a changing apply restored the block");
      assert.equal(nextPlan.notice_id, PROMPT_BLOCK_MISSING_NOTICE_ID);
      assert.equal(controller.commitDelivered(nextPlan, "s2"), true);
      const stored = readPromptBlockNoticeState(env.paths);
      assert.equal(stored.notices[PROMPT_BLOCK_MISSING_NOTICE_ID].state, "delivered");
      assert.equal(stored.notices[PROMPT_BLOCK_MISSING_NOTICE_ID].session_id, "s2");
    } finally {
      rmrf(env.dir);
    }
  }
  {
    const env = accessFixture();
    try {
      const controller = createPromptBlockNoticeController({ paths: env.paths, params: PARAMS });
      const noticeFile = promptBlockNoticeFile(env.paths);
      fs.mkdirSync(noticeFile, { recursive: true });
      const firstPlan = controller.evaluate();
      assert.ok(firstPlan);
      assert.equal(controller.commitDelivered(firstPlan, "s1"), false);
      assert.equal(controller.evaluate(), null, "write-failure fallback suppresses repeats in the same missing cycle");

      fs.rmdirSync(noticeFile);
      // Restore the exact desired block outside apply: the real apply is then unchanged.
      fs.writeFileSync(env.agentsPath, currentBlock());
      const applied = runApply(env.paths, PARAMS);
      assert.equal(applied.status, "unchanged");
      assert.deepEqual(readPromptBlockNoticeState(env.paths).notices, {});

      fs.writeFileSync(env.agentsPath, "用户文本仍在\n");
      const nextPlan = controller.evaluate();
      assert.ok(nextPlan, "same controller must re-arm after an unchanged apply restored the block");
      assert.equal(controller.commitDelivered(nextPlan, "s2"), true);
      const stored = readPromptBlockNoticeState(env.paths);
      assert.equal(stored.notices[PROMPT_BLOCK_MISSING_NOTICE_ID].state, "delivered");
      assert.equal(stored.notices[PROMPT_BLOCK_MISSING_NOTICE_ID].session_id, "s2");
    } finally {
      rmrf(env.dir);
    }
  }
});

test("apply dry-run never advances the recovery generation or resets the write-failure fallback", () => {
  const env = accessFixture();
  try {
    const controller = createPromptBlockNoticeController({ paths: env.paths, params: PARAMS });
    const noticeFile = promptBlockNoticeFile(env.paths);
    fs.mkdirSync(noticeFile, { recursive: true });
    const firstPlan = controller.evaluate();
    assert.ok(firstPlan);
    assert.equal(controller.commitDelivered(firstPlan, "s1"), false);
    fs.rmdirSync(noticeFile);

    const epochBefore = promptBlockNoticeEpoch(env.paths);
    const dryApply = runApply(env.paths, PARAMS, { dryRun: true });
    assert.equal(dryApply.status, "applied");
    assert.equal(dryApply.dry_run, true);
    assert.equal(promptBlockNoticeEpoch(env.paths), epochBefore, "dry-run apply must not advance the recovery generation");
    assert.equal(controller.evaluate(), null, "dry-run apply must not reset the write-failure fallback");
    assert.equal(fs.existsSync(noticeFile), false, "dry-run apply must not write notice state");

    const applied = runApply(env.paths, PARAMS);
    assert.equal(applied.status, "applied");
    assert.ok(promptBlockNoticeEpoch(env.paths) > epochBefore, "real apply advances the recovery generation");

    const epochAfterApply = promptBlockNoticeEpoch(env.paths);
    runApply(env.paths, PARAMS, { dryRun: true });
    assert.equal(
      promptBlockNoticeEpoch(env.paths),
      epochAfterApply,
      "dry-run against an unchanged block must not advance the recovery generation",
    );
  } finally {
    rmrf(env.dir);
  }
});

test("a plan claimed before restore cannot write delivered into the new cycle", () => {
  const env = accessFixture();
  try {
    const controller = createPromptBlockNoticeController({ paths: env.paths, params: PARAMS });
    const oldPlan = controller.evaluate();
    assert.ok(oldPlan);
    assert.equal(controller.evaluate(), null, "in-flight claim prevents a concurrent duplicate");

    // An external real apply restores the valid block while oldPlan is in flight.
    const applied = runApply(env.paths, PARAMS);
    assert.equal(applied.status, "applied");

    // Deleting the block again is a new cycle; the same controller must produce a fresh plan.
    fs.writeFileSync(env.agentsPath, "用户文本仍在\n");
    const newPlan = controller.evaluate();
    assert.ok(newPlan, "in-flight claim from the old generation must not suppress the new cycle");
    assert.equal(controller.commitDelivered(oldPlan, "old"), false, "old-generation plan must not write delivered");
    assert.equal(fs.existsSync(promptBlockNoticeFile(env.paths)), false, "old plan must not create new-cycle state");
    assert.equal(controller.commitDelivered(oldPlan, "old-again"), false, "a stale plan stays stale on retry");
    assert.equal(fs.existsSync(promptBlockNoticeFile(env.paths)), false);
    assert.equal(controller.commitDelivered(newPlan, "new"), true);
    const stored = readPromptBlockNoticeState(env.paths);
    assert.equal(stored.notices[PROMPT_BLOCK_MISSING_NOTICE_ID].state, "delivered");
    assert.equal(stored.notices[PROMPT_BLOCK_MISSING_NOTICE_ID].session_id, "new");
  } finally {
    rmrf(env.dir);
  }
});

test("commitDelivered re-checks the block and skips delivered after a manual restore", () => {
  const env = accessFixture();
  try {
    const controller = createPromptBlockNoticeController({ paths: env.paths, params: PARAMS });
    const plan = controller.evaluate();
    assert.ok(plan);
    fs.writeFileSync(env.agentsPath, currentBlock());
    assert.equal(controller.commitDelivered(plan, "s1"), false);
    assert.equal(fs.existsSync(promptBlockNoticeFile(env.paths)), false, "restored block wins over the stale plan");

    fs.writeFileSync(env.agentsPath, "用户文本仍在\n");
    const next = controller.evaluate();
    assert.ok(next, "the controller re-arms after the restored block is deleted again");
    assert.equal(controller.commitDelivered(next, "s2"), true);
  } finally {
    rmrf(env.dir);
  }
});

test("real apply clears notice markers, dry-runs never do; real unapply/rollback decline and failures keep markers", () => {
  const env = accessFixture();
  const envUnapplyAbsent = accessFixture();
  const envRollback = accessFixture();
  const envRollbackFail = accessFixture();
  try {
    // apply dry-run must not clear; real apply (changed or unchanged) clears.
    markPromptBlockNoticeDelivered(env.paths, {
      noticeId: PROMPT_BLOCK_MISSING_NOTICE_ID,
      reasonCode: "managed_block_missing",
    });
    const dryApply = runApply(env.paths, PARAMS, { dryRun: true });
    assert.equal(dryApply.dry_run, true);
    assert.equal(readPromptBlockNoticeState(env.paths).notices[PROMPT_BLOCK_MISSING_NOTICE_ID].state, "delivered");
    const applied = runApply(env.paths, PARAMS);
    assert.equal(applied.status, "applied");
    assert.deepEqual(readPromptBlockNoticeState(env.paths).notices, {});

    // unapply dry-run with a present block does not decline.
    markPromptBlockNoticeDelivered(env.paths, {
      noticeId: PROMPT_BLOCK_MISSING_NOTICE_ID,
      reasonCode: "managed_block_missing",
    });
    const dryUnapply = runUnapply(env.paths, PARAMS, { dryRun: true });
    assert.equal(dryUnapply.status, "removed");
    assert.equal(dryUnapply.dry_run, true);
    assert.equal(readPromptBlockNoticeState(env.paths).notices[PROMPT_BLOCK_MISSING_NOTICE_ID].state, "delivered");
    const removed = runUnapply(env.paths, PARAMS);
    assert.equal(removed.status, "removed");
    const declined = readPromptBlockNoticeState(env.paths).notices;
    assert.equal(declined[PROMPT_BLOCK_MISSING_NOTICE_ID].state, "declined");
    assert.equal(declined[PROMPT_BLOCK_MISSING_NOTICE_ID].reason_code, "explicit_unapply");
    assert.equal(declined[PROMPT_BLOCK_ABNORMAL_NOTICE_ID].state, "declined");

    // Real apply clears a declined marker again.
    const reapplied = runApply(env.paths, PARAMS);
    assert.equal(reapplied.status, "applied");
    assert.deepEqual(readPromptBlockNoticeState(env.paths).notices, {});
    // Unchanged apply also clears.
    markPromptBlockNoticeDeclined(env.paths, { reasonCode: "explicit_unapply" });
    const unchangedApply = runApply(env.paths, PARAMS);
    assert.equal(unchangedApply.status, "unchanged");
    assert.deepEqual(readPromptBlockNoticeState(env.paths).notices, {});

    // Malformed block: failed unapply must not write declined.
    fs.writeFileSync(
      env.agentsPath,
      "用户\n<!-- knowu:begin -->\n<!-- knowu:version:garbage -->\nbody\n<!-- knowu:end -->\n",
    );
    markPromptBlockNoticeDelivered(env.paths, {
      noticeId: PROMPT_BLOCK_MISSING_NOTICE_ID,
      reasonCode: "managed_block_missing",
    });
    assert.throws(() => runUnapply(env.paths, PARAMS), (error) => error?.code === "managed_block_malformed");
    assert.equal(readPromptBlockNoticeState(env.paths).notices[PROMPT_BLOCK_MISSING_NOTICE_ID].state, "delivered");

    // Explicit unapply when no block exists still declines.
    markPromptBlockNoticeDelivered(envUnapplyAbsent.paths, {
      noticeId: PROMPT_BLOCK_MISSING_NOTICE_ID,
      reasonCode: "managed_block_missing",
    });
    const absentUnapply = runUnapply(envUnapplyAbsent.paths, PARAMS);
    assert.equal(absentUnapply.status, "absent");
    assert.equal(readPromptBlockNoticeState(envUnapplyAbsent.paths).notices[PROMPT_BLOCK_MISSING_NOTICE_ID].state, "declined");

    // Complete rollback declines; dry-run and failed rollback do not.
    runApply(envRollback.paths, PARAMS);
    markPromptBlockNoticeDelivered(envRollback.paths, {
      noticeId: PROMPT_BLOCK_MISSING_NOTICE_ID,
      reasonCode: "managed_block_missing",
    });
    const dryRollback = runRollback(envRollback.paths, PARAMS, { dryRun: true });
    assert.equal(dryRollback.dry_run, true);
    assert.equal(readPromptBlockNoticeState(envRollback.paths).notices[PROMPT_BLOCK_MISSING_NOTICE_ID].state, "delivered");
    const rolledBack = runRollback(envRollback.paths, PARAMS);
    assert.equal(rolledBack.status, "rolled_back");
    const rollbackNotices = readPromptBlockNoticeState(envRollback.paths).notices;
    assert.equal(rollbackNotices[PROMPT_BLOCK_MISSING_NOTICE_ID].state, "declined");
    assert.equal(rollbackNotices[PROMPT_BLOCK_MISSING_NOTICE_ID].reason_code, "explicit_rollback");

    runApply(envRollbackFail.paths, PARAMS);
    markPromptBlockNoticeDelivered(envRollbackFail.paths, {
      noticeId: PROMPT_BLOCK_MISSING_NOTICE_ID,
      reasonCode: "managed_block_missing",
    });
    const held = acquireLock(`${envRollbackFail.agentsPath}.knowu.lock`, 1000);
    try {
      assert.throws(
        () => runRollback(envRollbackFail.paths, shortLockParams(envRollbackFail.dir)),
        (error) => Boolean(error?.code),
      );
    } finally {
      held.release();
    }
    assert.equal(readPromptBlockNoticeState(envRollbackFail.paths).notices[PROMPT_BLOCK_MISSING_NOTICE_ID].state, "delivered");
  } finally {
    rmrf(env.dir);
    rmrf(envUnapplyAbsent.dir);
    rmrf(envRollback.dir);
    rmrf(envRollbackFail.dir);
  }
});

test("failed apply keeps markers and dry-run unapply without a block does not decline", () => {
  const envApplyFail = accessFixture();
  const envUnapplyAbsentDry = accessFixture();
  try {
    markPromptBlockNoticeDelivered(envApplyFail.paths, {
      noticeId: PROMPT_BLOCK_MISSING_NOTICE_ID,
      reasonCode: "managed_block_missing",
    });
    const held = acquireLock(`${envApplyFail.agentsPath}.knowu.lock`, 1000);
    try {
      assert.throws(
        () => runApply(envApplyFail.paths, shortLockParams(envApplyFail.dir)),
        (error) => Boolean(error?.code),
      );
    } finally {
      held.release();
    }
    assert.equal(
      readPromptBlockNoticeState(envApplyFail.paths).notices[PROMPT_BLOCK_MISSING_NOTICE_ID].state,
      "delivered",
      "a failed apply must not clear or decline the marker",
    );

    markPromptBlockNoticeDelivered(envUnapplyAbsentDry.paths, {
      noticeId: PROMPT_BLOCK_MISSING_NOTICE_ID,
      reasonCode: "managed_block_missing",
    });
    const dryAbsent = runUnapply(envUnapplyAbsentDry.paths, PARAMS, { dryRun: true });
    assert.equal(dryAbsent.status, "absent");
    assert.equal(
      readPromptBlockNoticeState(envUnapplyAbsentDry.paths).notices[PROMPT_BLOCK_MISSING_NOTICE_ID].state,
      "delivered",
      "explicit unapply without a block only declines in a real run, never in dry-run",
    );
  } finally {
    rmrf(envApplyFail.dir);
    rmrf(envUnapplyAbsentDry.dir);
  }
});

test("notice state and recovery generations are scoped per data_root", () => {
  const env = accessFixture();
  try {
    const otherPaths = { ...env.paths, dataRoot: path.join(env.dir, "data-other") };
    const controllerA = createPromptBlockNoticeController({ paths: env.paths, params: PARAMS });
    const controllerB = createPromptBlockNoticeController({ paths: otherPaths, params: PARAMS });
    const planA = controllerA.evaluate();
    assert.ok(planA);
    assert.equal(controllerA.commitDelivered(planA, "a"), true);
    assert.equal(controllerA.evaluate(), null);

    const planB = controllerB.evaluate();
    assert.ok(planB, "a fresh data_root gets its own missing-cycle notice");
    assert.equal(planB.notice_id, PROMPT_BLOCK_MISSING_NOTICE_ID);
    assert.equal(controllerB.commitDelivered(planB, "b"), true);

    // Clearing data_root B must not touch data_root A's persisted marker.
    assert.equal(clearPromptBlockNoticeState(otherPaths), true);
    assert.deepEqual(readPromptBlockNoticeState(otherPaths).notices, {});
    assert.equal(
      readPromptBlockNoticeState(env.paths).notices[PROMPT_BLOCK_MISSING_NOTICE_ID].state,
      "delivered",
    );
    assert.equal(controllerA.evaluate(), null, "the other data_root's recovery does not re-arm A");
  } finally {
    rmrf(env.dir);
  }
});

test("pre-step delivers the missing notice once per data_root, independent of cwd/engine, and re-arms after apply + delete", async () => {
  const fixture = pluginFixture();
  try {
    await withEnv(pluginEnv(fixture), async () => {
      const host = hostCtx();
      try {
        apply(host.ctx, { runtimeManifest: fixture.pendingManifest });
        assert.ok(await waitFor(() => fs.existsSync(path.join(fixture.dataRoot, "connect", "host-reader.json"))
          && fs.existsSync(path.join(fixture.dataRoot, "connect", "plugin-engine.json")), 5000));
        const listener = host.listeners["agent/pre-step"];
        const decision = userDecision("你好，帮我看下这个插件");
        const noticeFile = promptBlockNoticeFile(fixture.paths);

        // Non-user input, rejected decisions, aborted steps and missing session ids never notify.
        const rejectDecision = { kind: "reject", messages: decision.messages };
        assert.deepEqual(
          await listener({ agent: { id: "s1" }, turn: 1, step: 1, signal: { aborted: false } }, async () => rejectDecision),
          rejectDecision,
        );
        assert.equal(fs.existsSync(noticeFile), false);
        const contextOnly = {
          kind: "enter",
          messages: [{ id: "m2", role: "user", content: [{ type: "text", text: "context" }], source: { kind: "runtime-context" } }],
        };
        assert.deepEqual(
          await listener({ agent: { id: "s1" }, turn: 1, step: 1, signal: { aborted: false } }, async () => contextOnly),
          contextOnly,
        );
        assert.equal(fs.existsSync(noticeFile), false);
        assert.deepEqual(
          await listener({ agent: { id: "s1" }, turn: 1, step: 1, signal: { aborted: true } }, async () => decision),
          decision,
        );
        assert.equal(fs.existsSync(noticeFile), false);
        assert.deepEqual(
          await listener({ agent: {}, turn: 1, step: 1, signal: { aborted: false } }, async () => decision),
          decision,
        );
        assert.equal(fs.existsSync(noticeFile), false);

        // Real user input with no cwd and an unavailable engine still gets the notice.
        const first = await listener(
          { agent: { id: "s1" }, turn: 1, step: 1, signal: { aborted: false } },
          async () => decision,
        );
        assert.equal(first.messages.length, 2);
        assert.deepEqual(first.messages[0], decision.messages[0]);
        assert.equal(first.messages[1].source.kind, "plugin:dsh-knowu");
        assert.match(first.messages[1].content[0].text, /还差一步提示词接入/);
        let state = JSON.parse(fs.readFileSync(noticeFile, "utf8"));
        assert.equal(state.notices[PROMPT_BLOCK_MISSING_NOTICE_ID].state, "delivered");
        assert.equal(state.notices[PROMPT_BLOCK_MISSING_NOTICE_ID].reason_code, "managed_block_missing");

        // Same session next turn and a brand-new session on the same data_root do not repeat it.
        const second = await listener(
          { agent: { id: "s1" }, turn: 2, step: 1, signal: { aborted: false } },
          async () => userDecision("第二轮"),
        );
        assert.equal(second.messages.length, 1);
        const otherSession = await listener(
          { agent: { id: "s2" }, turn: 1, step: 1, signal: { aborted: false } },
          async () => userDecision("新会话"),
        );
        assert.equal(otherSession.messages.length, 1);

        // Real apply restores the valid block and clears the marker.
        const applied = runApply(fixture.paths, fixture.params);
        assert.equal(applied.status, "applied");
        assert.deepEqual(readPromptBlockNoticeState(fixture.paths).notices, {});

        // Deleting the block later is a new missing cycle and notifies once again in the same process.
        fs.writeFileSync(fixture.agentsPath, "用户文本仍在\n");
        const third = await listener(
          { agent: { id: "s1" }, turn: 3, step: 1, signal: { aborted: false } },
          async () => userDecision("再问一次"),
        );
        assert.equal(third.messages.length, 2);
        assert.match(third.messages[1].content[0].text, /还差一步提示词接入/);
        state = JSON.parse(fs.readFileSync(noticeFile, "utf8"));
        assert.equal(state.notices[PROMPT_BLOCK_MISSING_NOTICE_ID].state, "delivered");

        // Explicit successful unapply (even with no block) declines and suppresses later notices.
        const unapplied = runUnapply(fixture.paths, fixture.params);
        assert.equal(unapplied.status, "absent");
        state = JSON.parse(fs.readFileSync(noticeFile, "utf8"));
        assert.equal(state.notices[PROMPT_BLOCK_MISSING_NOTICE_ID].state, "declined");
        const fourth = await listener(
          { agent: { id: "s3" }, turn: 1, step: 1, signal: { aborted: false } },
          async () => userDecision("还有提示吗"),
        );
        assert.equal(fourth.messages.length, 1);
      } finally {
        host.cleanup();
        await delay(60);
      }
    });
  } finally {
    rmrf(fixture.dir);
  }
});

test("pre-step re-arms after a marker write failure when refresh restores a valid block in the same process", async () => {
  const fixture = pluginFixture();
  try {
    await withEnv(pluginEnv(fixture), async () => {
      const host = hostCtx();
      try {
        apply(host.ctx, { runtimeManifest: fixture.pendingManifest });
        assert.ok(await waitFor(() => fs.existsSync(path.join(fixture.dataRoot, "connect", "host-reader.json"))
          && fs.existsSync(path.join(fixture.dataRoot, "connect", "plugin-engine.json")), 5000));
        const listener = host.listeners["agent/pre-step"];
        const noticeFile = promptBlockNoticeFile(fixture.paths);

        // Make the marker write fail (the state path is temporarily a directory).
        fs.mkdirSync(noticeFile, { recursive: true });
        const first = await listener(
          { agent: { id: "s1" }, turn: 1, step: 1, signal: { aborted: false } },
          async () => userDecision("第一轮"),
        );
        assert.equal(first.messages.length, 2, "the notice is still delivered when its marker write fails");
        assert.match(first.messages[1].content[0].text, /还差一步提示词接入/);
        const repeated = await listener(
          { agent: { id: "s1" }, turn: 2, step: 1, signal: { aborted: false } },
          async () => userDecision("同一缺失周期"),
        );
        assert.equal(repeated.messages.length, 1, "the write-failure fallback still allows at most one notice per cycle");

        // Transient failure clears; a valid block restored and observed by the refresher ends the cycle.
        fs.rmdirSync(noticeFile);
        fs.writeFileSync(fixture.agentsPath, currentBlock(fixture.params));
        host.listeners["agent/created"]();
        assert.deepEqual(readPromptBlockNoticeState(fixture.paths).notices, {});

        // Deleting the restored block starts a new missing cycle for the SAME live controller.
        fs.writeFileSync(fixture.agentsPath, "用户文本仍在\n");
        const third = await listener(
          { agent: { id: "s1" }, turn: 3, step: 1, signal: { aborted: false } },
          async () => userDecision("块又被删了"),
        );
        assert.equal(third.messages.length, 2, "the same live controller re-arms after the refresh restore");
        assert.match(third.messages[1].content[0].text, /还差一步提示词接入/);
        const state = readPromptBlockNoticeState(fixture.paths);
        assert.equal(state.notices[PROMPT_BLOCK_MISSING_NOTICE_ID].state, "delivered");
      } finally {
        host.cleanup();
        await delay(60);
      }
    });
  } finally {
    rmrf(fixture.dir);
  }
});

test("notice is delivered with cwd and ready engine even when retrieval returns no matches", async () => {
  const fixture = pluginFixture();
  const workspace = path.join(fixture.dir, "workspace");
  fs.mkdirSync(workspace, { recursive: true });
  let queryCount = 0;
  const server = http.createServer((request, response) => {
    if (request.url === "/mcp") {
      request.resume();
      request.on("end", () => jsonResponse(response, { jsonrpc: "2.0", id: 1, result: { tools: [] } }));
      return;
    }
    if (request.url === "/internal/retrieval/query") {
      queryCount += 1;
      request.resume();
      request.on("end", () => jsonResponse(response, {
        ok: true,
        data: { scene_id: "scene-1", query_id: "query-empty", matches: [] },
      }));
      return;
    }
    response.writeHead(404);
    response.end();
  });
  const port = await listen(server);
  try {
    await withEnv(pluginEnv(fixture), async () => {
      writeFile(path.join(fixture.dataRoot, "engine_port"), `${port}\n`);
      writeFile(path.join(fixture.dataRoot, "internal_token"), "test-internal-token\n");
      const host = hostCtx({ s1: workspace });
      try {
        apply(host.ctx, { runtimeManifest: fixture.pendingManifest });
        assert.ok(await waitFor(() => fs.existsSync(path.join(fixture.dataRoot, "connect", "plugin-engine.json")), 4000));
        const result = await host.listeners["agent/pre-step"](
          { agent: { id: "s1" }, turn: 1, step: 1, signal: { aborted: false } },
          async () => userDecision("查询部署规范"),
        );
        assert.equal(queryCount, 1, "the retrieval query still ran");
        assert.equal(result.messages.length, 2, "no memory hit still appends the prompt-block notice");
        assert.match(result.messages[1].content[0].text, /还差一步提示词接入/);
        assert.equal(
          readPromptBlockNoticeState(fixture.paths).notices[PROMPT_BLOCK_MISSING_NOTICE_ID].state,
          "delivered",
        );
      } finally {
        host.cleanup();
        await delay(60);
      }
    });
  } finally {
    server.close();
    rmrf(fixture.dir);
  }
});

test("stale blocks send no notice; malformed/duplicate blocks notify without apply advice and keep bytes", async () => {
  const staleFixture = pluginFixture({ agents: oldBlock() });
  const duplicateBytes = Buffer.concat([oldBlock(), Buffer.from("\n", "utf8"), oldBlock()]);
  const duplicateFixture = pluginFixture({ agents: duplicateBytes });
  try {
    await withEnv(pluginEnv(staleFixture), async () => {
      const host = hostCtx();
      try {
        apply(host.ctx, { runtimeManifest: staleFixture.pendingManifest });
        assert.ok(await waitFor(() => fs.existsSync(path.join(staleFixture.dataRoot, "connect", "host-reader.json")), 4000));
        // Startup refresh updates the stale existing block (existing refresh semantics).
        const current = currentBlock(staleFixture.params);
        assert.ok(await waitFor(() => {
          try { return scanBlock(fs.readFileSync(staleFixture.agentsPath)).blockBytes?.equals(current) === true; } catch { return false; }
        }, 4000), "startup refresh should update the stale valid block");
        assert.equal(fs.existsSync(promptBlockNoticeFile(staleFixture.paths)), false);
        const decision = userDecision("你好");
        const result = await host.listeners["agent/pre-step"](
          { agent: { id: "s1" }, turn: 1, step: 1, signal: { aborted: false } },
          async () => decision,
        );
        assert.deepEqual(result, decision, "no notice for a present valid block");
        assert.equal(fs.existsSync(promptBlockNoticeFile(staleFixture.paths)), false);
      } finally {
        host.cleanup();
        await delay(60);
      }
    });

    await withEnv(pluginEnv(duplicateFixture), async () => {
      const host = hostCtx();
      try {
        apply(host.ctx, { runtimeManifest: duplicateFixture.pendingManifest });
        assert.ok(await waitFor(() => fs.existsSync(path.join(duplicateFixture.dataRoot, "connect", "host-reader.json")), 4000));
        const result = await host.listeners["agent/pre-step"](
          { agent: { id: "s1" }, turn: 1, step: 1, signal: { aborted: false } },
          async () => userDecision("你好"),
        );
        assert.equal(result.messages.length, 2);
        const text = result.messages[1].content[0].text;
        assert.match(text, /托管块结构异常/);
        assert.match(text, /存在多个托管块/);
        assert.match(text, /自动刷新与 apply 都会拒绝写入并保留原字节/);
        assert.doesNotMatch(text, /直接跑 apply/);
        assert.doesNotMatch(text, /直接运行 apply/);
        const state = readPromptBlockNoticeState(duplicateFixture.paths);
        assert.equal(state.notices[PROMPT_BLOCK_ABNORMAL_NOTICE_ID].state, "delivered");
        assert.equal(state.notices[PROMPT_BLOCK_ABNORMAL_NOTICE_ID].reason_code, "managed_block_duplicate");
        await delay(80);
        assert.deepEqual(fs.readFileSync(duplicateFixture.agentsPath), duplicateBytes, "refresh must preserve malformed/duplicate bytes");
        assert.equal(
          fs.readdirSync(duplicateFixture.dshHome).filter((name) => name.includes(".bak_knowu_")).length,
          0,
          "no backup is created for a refused refresh",
        );
      } finally {
        host.cleanup();
        await delay(60);
      }
    });
  } finally {
    rmrf(staleFixture.dir);
    rmrf(duplicateFixture.dir);
  }
});

test("concurrent pre-step calls deliver at most one copy of the notice", async () => {
  const fixture = pluginFixture();
  const workspace = path.join(fixture.dir, "workspace");
  fs.mkdirSync(workspace, { recursive: true });
  const state = { queryCount: 0, held: null, firstQuery: null };
  state.firstQuery = new Promise((resolve) => { state.resolveFirstQuery = resolve; });
  const server = http.createServer((request, response) => {
    if (request.url === "/mcp") {
      request.resume();
      request.on("end", () => jsonResponse(response, { jsonrpc: "2.0", id: 1, result: { tools: [] } }));
      return;
    }
    if (request.url === "/internal/retrieval/query") {
      state.queryCount += 1;
      request.resume();
      if (state.queryCount === 1) {
        state.resolveFirstQuery();
        state.held = response;
        request.on("end", () => {});
        return;
      }
      request.on("end", () => jsonResponse(response, {
        ok: true,
        data: { scene_id: "scene-1", query_id: "query-empty", matches: [] },
      }));
      return;
    }
    response.writeHead(404);
    response.end();
  });
  const port = await listen(server);
  try {
    await withEnv(pluginEnv(fixture), async () => {
      writeFile(path.join(fixture.dataRoot, "engine_port"), `${port}\n`);
      writeFile(path.join(fixture.dataRoot, "internal_token"), "test-internal-token\n");
      const host = hostCtx({ s1: workspace, s2: workspace });
      try {
        apply(host.ctx, { runtimeManifest: fixture.pendingManifest });
        assert.ok(await waitFor(() => fs.existsSync(path.join(fixture.dataRoot, "connect", "plugin-engine.json")), 4000));
        const listener = host.listeners["agent/pre-step"];
        const firstPromise = listener(
          { agent: { id: "s1" }, turn: 1, step: 1, signal: { aborted: false } },
          async () => userDecision("第一会话"),
        );
        await state.firstQuery;
        const secondResult = await listener(
          { agent: { id: "s2" }, turn: 1, step: 1, signal: { aborted: false } },
          async () => userDecision("第二会话"),
        );
        assert.equal(secondResult.messages.length, 1, "second concurrent turn must not receive a duplicate notice");
        jsonResponse(state.held, { ok: true, data: { scene_id: "scene-1", query_id: "query-empty", matches: [] } });
        const firstResult = await firstPromise;
        assert.equal(firstResult.messages.length, 2);
        assert.match(firstResult.messages[1].content[0].text, /还差一步提示词接入/);
        assert.equal(state.queryCount, 2);
        const stateRaw = JSON.parse(fs.readFileSync(promptBlockNoticeFile(fixture.paths), "utf8"));
        assert.equal(Object.keys(stateRaw.notices).length, 1);
        assert.equal(stateRaw.notices[PROMPT_BLOCK_MISSING_NOTICE_ID].state, "delivered");
      } finally {
        if (state.held && !state.held.writableEnded) {
          try { state.held.destroy(); } catch { /* ignore */ }
        }
        host.cleanup();
        await delay(60);
      }
    });
  } finally {
    server.close();
    rmrf(fixture.dir);
  }
});
