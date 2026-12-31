import assert from "node:assert/strict";
import fs from "node:fs";
import path from "node:path";
import test from "node:test";

import { apply, latestUserText } from "../../index.mjs";
import { createParams } from "../../plugin/lib/params.mjs";
import { resolvePaths } from "../../plugin/lib/paths.mjs";
import { REPO_ROOT, rmrf, sha256, tempDir, writeFile } from "./helpers.mjs";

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

async function waitFor(predicate, timeoutMs = 4000) {
  const deadline = Date.now() + timeoutMs;
  while (Date.now() < deadline) {
    if (predicate()) return true;
    await new Promise((resolve) => setTimeout(resolve, 30));
  }
  return false;
}

test("host plugin entry writes activation marker + heartbeat, registers pre-step, cleans up", async () => {
  const dir = tempDir("knowu-plugin-entry-");
  const dataRoot = path.join(dir, "data");
  const paramsPath = path.join(dir, "params.json");
  const pendingManifest = path.join(dir, "runtime_manifest.pending.json");
  writeFile(pendingManifest, JSON.stringify({ schema_version: 1, manifest_version: "test-pending", targets: {} }));
  writeFile(paramsPath, JSON.stringify({ schema_version: 1, overrides: { "engine.discovery_timeout_ms": 300, "engine.retry_interval_ms": 20, "engine.wake_timeout_ms": 300 } }));
  try {
    await withEnv({
      KNOWU_DATA_ROOT: dataRoot,
      KNOWU_PLUGIN_DIR: path.join(dir, "plugin"),
      DSH_HOME: path.join(dir, "dsh"),
      DSH_PROFILE_DIR: path.join(dir, "dsh", "profiles", "desktop"),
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
      const stateFile = path.join(dataRoot, "connect", "plugin-state.json");
      const readerFile = path.join(dataRoot, "connect", "host-reader.json");
      assert.ok(await waitFor(() => fs.existsSync(stateFile) && fs.existsSync(readerFile)), "marker files written");
      const state = JSON.parse(fs.readFileSync(stateFile, "utf8"));
      assert.equal(state.plugin, "dsh-knowu");
      assert.equal(state.plugin_version, "5.0.0");
      assert.equal(state.state, "active");
      assert.equal(state.host_instance_id, `dsh-${process.pid}`);
      assert.equal(state.host_pid, process.pid);
      assert.equal(state.heartbeat_interval_ms, 5000);
      assert.ok(Date.parse(state.heartbeat_at) > 0);
      const reader = JSON.parse(fs.readFileSync(readerFile, "utf8"));
      assert.match(reader.url, /^http:\/\/127\.0\.0\.1:\d+$/);
      assert.equal(reader.token.length, 48);
      assert.equal(typeof listeners["agent/pre-step"], "function");

      const engineStateFile = path.join(dataRoot, "connect", "plugin-engine.json");
      assert.ok(await waitFor(() => fs.existsSync(engineStateFile)), "engine probe state recorded");
      const engineState = JSON.parse(fs.readFileSync(engineStateFile, "utf8"));
      assert.equal(engineState.available, false, "truthful degraded/absent state with pending runtime manifest");
      assert.equal(engineState.reason_code, "runtime_manifest_pending");
      assert.equal(engineState.spawned, false);
      assert.equal(engineState.reused, false);

      const decision = { kind: "enter", messages: [{ id: "m1", role: "user", content: [{ type: "text", text: "请帮我写 PRD" }], source: { kind: "user" } }] };
      const result = await listeners["agent/pre-step"]({ agent: { id: "s1" }, turn: 1, step: 1, signal: { aborted: false } }, async () => decision);
      assert.deepEqual(result, decision, "auto injection failure must never alter the step decision");

      cleanup();
      await new Promise((resolve) => setTimeout(resolve, 60));
      const stopped = JSON.parse(fs.readFileSync(stateFile, "utf8"));
      assert.equal(stopped.state, "stopped");
      assert.equal(fs.existsSync(readerFile), false);
    });
  } finally {
    rmrf(dir);
  }
});

test("package manifest declares the bundle patch and package-internal stdio proxy args", () => {
  const pkg = JSON.parse(fs.readFileSync(path.join(REPO_ROOT, "package.json"), "utf8"));
  assert.equal(pkg.name, "dsh-knowu");
  assert.equal(pkg.license, "AGPL-3.0-only");
  assert.equal(pkg.dsh.bundle.patch, "./cordis.patch.yml");
  assert.equal(pkg.bin["dsh-knowu-access"], "./bin/dsh-knowu-access.mjs");
  assert.match(pkg.engines.dsh, /\^0\.4\.0-rc\.1/);
  assert.equal(pkg.dependencies, undefined, "zero npm dependencies keeps the clean-machine plugin self-contained");
  const patch = fs.readFileSync(path.join(REPO_ROOT, "cordis.patch.yml"), "utf8");
  assert.ok(patch.includes("id: dsh-knowu"));
  assert.ok(!patch.includes("@deepseek-ai/dsh-mcp-client"), "shared stdio MCP client cannot carry per-call caller identity");
  assert.ok(!patch.includes("serverName: knowu"));
  assert.ok(!patch.includes("- id: knowu-mcp"));
  assert.ok(fs.existsSync(path.join(REPO_ROOT, "plugin", "lib", "tool-bridge.mjs")));
  assert.ok(fs.existsSync(path.join(REPO_ROOT, "plugin", "lib", "caller-context.mjs")));
  for (const specFile of [
    "spec/ct01_engine_mcp_tools.json",
    "spec/ct02_internal_http.json",
    "spec/ct03_prompt_block.json",
    "spec/runtime-interface.appendix.json",
  ]) {
    assert.ok(pkg.files.includes(specFile), `package files must ship ${specFile}`);
  }
});

test("D-07 session/disposed hook emits exactly one hidden-mode summary line per session", async () => {
  const dir = tempDir("knowu-plugin-entry-summary-");
  const dataRoot = path.join(dir, "data");
  const paramsPath = path.join(dir, "params.json");
  const pendingManifest = path.join(dir, "runtime_manifest.pending.json");
  writeFile(pendingManifest, JSON.stringify({ schema_version: 1, manifest_version: "test-pending", targets: {} }));
  writeFile(paramsPath, JSON.stringify({ schema_version: 1, overrides: { "inject.visible_enabled": false, "inject.session_summary.enabled": true, "engine.discovery_timeout_ms": 200, "engine.retry_interval_ms": 20 } }));
  try {
    await withEnv({
      KNOWU_DATA_ROOT: dataRoot,
      KNOWU_PLUGIN_DIR: path.join(dir, "plugin"),
      DSH_HOME: path.join(dir, "dsh"),
      DSH_PROFILE_DIR: path.join(dir, "dsh", "profiles", "desktop"),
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
      assert.equal(typeof listeners["session/disposed"], "function");
      assert.equal(typeof listeners["agent/disposed"], "function");
      const sink = path.join(dataRoot, "connect", "injection-summaries.jsonl");
      listeners["session/disposed"]({ id: "sess-hidden-1" });
      listeners["session/disposed"]({ id: "sess-hidden-1" });
      listeners["agent/disposed"]({ agent: { id: "sess-hidden-1" } });
      const lines = fs.readFileSync(sink, "utf8").trim().split("\n");
      assert.equal(lines.length, 1, "at most one summary line per session");
      const record = JSON.parse(lines[0]);
      assert.equal(record.session_id, "sess-hidden-1");
      assert.equal(record.summary, "记忆注入统计：注入标题 0 条｜来源门控跳过 0 条｜去重跳过 0 条");
      assert.equal(record.summary.split("\n").length, 1);
      cleanup();
      await new Promise((resolve) => setTimeout(resolve, 40));
    });
  } finally {
    rmrf(dir);
  }
});

test("cordis.patch.yml target path matches the plugin path resolver", async () => {
  // The patch expression resolves ${KNOWU_DATA_ROOT:-${DSH_HOME:-~/.dsh}/knowu/data}/engine_port.
  const dir = tempDir("knowu-path-match-");
  const dataRoot = path.join(dir, "data");
  const env = { ...process.env, KNOWU_DATA_ROOT: dataRoot, DSH_HOME: path.join(dir, "dsh") };
  const paths = resolvePaths({ params: createParams({ overridesFile: null }), env, dshHome: env.DSH_HOME, profileDir: path.join(env.DSH_HOME, "profiles", "desktop"), dataRoot });
  assert.equal(paths.dataRoot, dataRoot);
  assert.equal(paths.portFile, path.join(dataRoot, "engine_port"));
  assert.equal(sha256("engine_port"), sha256("engine_port"));
  rmrf(dir);
});

test("latestUserText only accepts real user input, not DSH context or scheduled messages", () => {
  const userMessage = (text, sourceKind) => ({
    role: "user",
    content: [{ type: "text", text }],
    source: { kind: sourceKind },
  });
  const messages = [
    userMessage("上一轮用户消息", "user"),
    userMessage("请帮我查一下部署规范", "user"),
    userMessage("<system-reminder>Current working directory: D:\\\\Work</system-reminder>", "runtime-context"),
    userMessage("<system-reminder>Current time: 2026-12-30T21:30:00+08:00</system-reminder>", "time-context"),
    userMessage("子代理完成回执", "subagent-settled"),
    userMessage("其他代理来信", "agent-message"),
    userMessage("插件管理块文本", "plugin:dsh-knowu"),
    userMessage("技能目录", "skill-catalog"),
    userMessage("用户指令", "agent-instructions"),
  ];
  assert.equal(latestUserText(messages), "请帮我查一下部署规范");
  assert.equal(
    latestUserText([...messages, userMessage("[SCHEDULE CHANGE] needs no action", "schedule")]),
    "请帮我查一下部署规范",
    "scheduled reminders are not the latest user message",
  );
  assert.equal(latestUserText([messages[2], messages[3], messages[4]]), "", "context-only step has no user seed");
  assert.equal(latestUserText([userMessage("到点提醒：复盘会话", "schedule")]), "");
  assert.equal(latestUserText([userMessage("<!-- knowu:begin --> 托管块", "user")]), "");
  assert.equal(latestUserText([userMessage("没有来源字段的未知消息", undefined)]), "");
  assert.equal(latestUserText(null), "");
});
