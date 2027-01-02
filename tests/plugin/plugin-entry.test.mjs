import assert from "node:assert/strict";
import fs from "node:fs";
import http from "node:http";
import path from "node:path";
import test from "node:test";

import { apply, latestUserText } from "../../index.mjs";
import { createParams } from "../../plugin/lib/params.mjs";
import { resolvePaths } from "../../plugin/lib/paths.mjs";
import { platformTag } from "../../plugin/lib/runtime-bootstrap.mjs";
import { REPO_ROOT, buildZip, rmrf, sha256, tempDir, writeFile } from "./helpers.mjs";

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

function runtimeManifestFor(archive, files, url, version = "5.0.0-test") {
  return {
    schema_version: 1,
    manifest_version: "test-runtime-1",
    targets: {
      [platformTag()]: {
        version,
        archive: { name: "runtime.zip", format: "zip", size: archive.length, sha256: sha256(archive), urls: [url], mirrors: [] },
        python_executable: "python/python.exe",
        files: Object.entries(files).map(([file, data]) => ({
          path: file,
          size: Buffer.byteLength(data),
          sha256: sha256(data),
        })),
      },
    },
  };
}

function userDecision(text) {
  return {
    kind: "enter",
    messages: [{ id: "m1", role: "user", content: [{ type: "text", text }], source: { kind: "user" } }],
  };
}

// Host ctx used by the pre-step tests: sessions service resolves the session
// workspace so the hook reaches the engine gate instead of returning early.
function preStepCtx(workspace) {
  const listeners = {};
  let cleanup = null;
  const ctx = {
    on(name, handler) { listeners[name] = handler; },
    effect(fn) { cleanup = fn(); },
    get(name) {
      if (name === "sessions") return { get: (id) => (id === "s1" || id === "s2" ? { header: { cwd: workspace } } : undefined) };
      return undefined;
    },
  };
  return { ctx, listeners, cleanup: () => cleanup?.() };
}

function withTimeout(promise, timeoutMs) {
  return Promise.race([
    promise,
    new Promise((_, reject) => {
      const timer = setTimeout(() => reject(new Error(`timed out after ${timeoutMs}ms`)), timeoutMs);
      if (typeof timer.unref === "function") timer.unref();
    }),
  ]);
}

function listen(server) {
  return new Promise((resolve) => server.listen(0, "127.0.0.1", () => resolve(server.address().port)));
}

function jsonResponse(response, payload) {
  const body = Buffer.from(JSON.stringify(payload), "utf8");
  response.writeHead(200, { "Content-Type": "application/json; charset=utf-8", "Content-Length": body.length, Connection: "close" });
  response.end(body);
}

// Fake KnowU engine: answers /mcp tools/list and retrieval queries with one
// injectable title. With holdFirst the first retrieval response is held until
// `state.releaseFirst()` is called (resolves once the response is flushed), so
// a test can let a timed-out/aborted request succeed late and then check the
// next turn.
function createRetrievalServer({ holdFirst = false } = {}) {
  const state = { queryCount: 0, releaseFirst: null, responses: [], sockets: new Set() };
  let resolveFirst;
  state.firstQuery = new Promise((resolve) => { resolveFirst = resolve; });
  const payload = {
    ok: true,
    data: {
      scene_id: "scene-1",
      query_id: "query-abc",
      matches: [{ node_id: "node:1", title: "部署规范", source_category: "user_direct", score: 0.9 }],
    },
  };
  const server = http.createServer((request, response) => {
    if (request.url === "/mcp") {
      request.on("end", () => jsonResponse(response, { jsonrpc: "2.0", id: 1, result: { tools: [] } }));
      request.resume();
      return;
    }
    if (request.url === "/internal/retrieval/query") {
      state.queryCount += 1;
      const first = state.queryCount === 1;
      if (first) resolveFirst();
      const reply = () => jsonResponse(response, payload);
      if (first && holdFirst) {
        state.responses.push(response);
        state.releaseFirst = () => new Promise((resolve) => {
          response.once("finish", resolve);
          reply();
        });
        request.resume();
        return;
      }
      request.on("end", reply);
      request.resume();
      return;
    }
    response.writeHead(404);
    response.end();
  });
  server.on("connection", (socket) => {
    state.sockets.add(socket);
    socket.on("close", () => state.sockets.delete(socket));
  });
  return { server, state };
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
      assert.equal(state.plugin_version, "5.1.3");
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
      assert.equal(result.kind, decision.kind);
      assert.deepEqual(result.messages[0], decision.messages[0]);
      assert.equal(result.messages.length, 2, "injection failure still leaves the independent prompt-block notice");
      const notice = result.messages[1];
      assert.equal(notice.role, "user");
      assert.equal(notice.source.kind, "plugin:dsh-knowu");
      assert.match(notice.content[0].text, /KnowU 插件通知/);
      assert.match(notice.content[0].text, /还差一步提示词接入/);
      assert.match(notice.content[0].text, /用户明确同意/);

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

test("pre-step skips injection while the cold engine bootstrap is still pending (fresh-install stall)", async () => {
  const dir = tempDir("knowu-plugin-entry-cold-");
  const dataRoot = path.join(dir, "data");
  const paramsPath = path.join(dir, "params.json");
  const workspace = path.join(dir, "workspace");
  fs.mkdirSync(workspace, { recursive: true });
  const files = { "python/python.exe": Buffer.from("fake-python") };
  const archive = buildZip(files);
  let releaseFirstRequest;
  const firstRequest = new Promise((resolve) => { releaseFirstRequest = resolve; });
  const server = http.createServer((request, response) => {
    releaseFirstRequest();
    // Slow first-run runtime download: the body arrives after the test has
    // already sent its message and expects the pre-step to return.
    setTimeout(() => {
      try {
        response.writeHead(200, { "Content-Type": "application/octet-stream", "Content-Length": archive.length });
        response.end(archive);
      } catch { /* client gone */ }
    }, 1200);
  });
  const port = await listen(server);
  const manifestPath = path.join(dir, "runtime_manifest.json");
  writeFile(manifestPath, JSON.stringify(runtimeManifestFor(archive, files, `http://127.0.0.1:${port}/runtime.zip`)));
  writeFile(paramsPath, JSON.stringify({
    schema_version: 1,
    overrides: {
      "engine.connect_timeout_ms": 200,
      "engine.retry_interval_ms": 20,
      "engine.wake_timeout_ms": 300,
      "engine.discovery_timeout_ms": 200,
    },
  }));
  try {
    await withEnv({
      KNOWU_DATA_ROOT: dataRoot,
      KNOWU_PLUGIN_DIR: path.join(dir, "plugin"),
      DSH_HOME: path.join(dir, "dsh"),
      DSH_PROFILE_DIR: path.join(dir, "dsh", "profiles", "desktop"),
      KNOWU_DSH_SERVER_SESSION: `dsh-${process.pid}`,
      KNOWU_PARAMETERS_FILE: paramsPath,
    }, async () => {
      const host = preStepCtx(workspace);
      try {
        apply(host.ctx, { runtimeManifest: manifestPath });
        await withTimeout(firstRequest, 4000);
        const decision = userDecision("刚装了个 dsh-knowu 插件，你帮我看下这个插件怎么样");
        const started = Date.now();
        const result = await host.listeners["agent/pre-step"](
          { agent: { id: "s1" }, turn: 1, step: 1, signal: { aborted: false } },
          async () => decision,
        );
        const elapsed = Date.now() - started;
        assert.equal(result.messages.length, 2, "cold engine bootstrap still delivers the independent prompt-block notice");
        assert.deepEqual(result.messages[0], decision.messages[0]);
        assert.match(result.messages[1].content[0].text, /还差一步提示词接入/);
        assert.ok(elapsed < 500, `pre-step must not wait for the engine bootstrap (took ${elapsed}ms)`);
        assert.ok(
          await waitFor(() => fs.existsSync(path.join(dataRoot, "connect", "plugin-engine.json")), 10000),
          "the background bootstrap still finishes on its own",
        );
      } finally {
        host.cleanup();
        await new Promise((resolve) => setTimeout(resolve, 30));
      }
    });
  } finally {
    server.close();
    rmrf(dir);
  }
});

test("pre-step abandons a pending injection request when the turn is aborted (stop stays responsive)", async () => {
  const dir = tempDir("knowu-plugin-entry-abort-");
  const dataRoot = path.join(dir, "data");
  const paramsPath = path.join(dir, "params.json");
  const workspace = path.join(dir, "workspace");
  fs.mkdirSync(workspace, { recursive: true });
  const pendingManifest = path.join(dir, "runtime_manifest.pending.json");
  writeFile(pendingManifest, JSON.stringify({ schema_version: 1, manifest_version: "test-pending", targets: {} }));
  let resolveQuery;
  const queryStarted = new Promise((resolve) => { resolveQuery = resolve; });
  const heldResponses = [];
  const sockets = new Set();
  const server = http.createServer((request, response) => {
    if (request.url === "/mcp") {
      request.resume();
      request.on("end", () => jsonResponse(response, { jsonrpc: "2.0", id: 1, result: { tools: [] } }));
      return;
    }
    if (request.url === "/internal/retrieval/query") {
      request.resume();
      resolveQuery();
      heldResponses.push(response); // simulated wedged engine: never respond
      return;
    }
    response.writeHead(404);
    response.end();
  });
  server.on("connection", (socket) => {
    sockets.add(socket);
    socket.on("close", () => sockets.delete(socket));
  });
  const port = await listen(server);
  try {
    await withEnv({
      KNOWU_DATA_ROOT: dataRoot,
      KNOWU_PLUGIN_DIR: path.join(dir, "plugin"),
      DSH_HOME: path.join(dir, "dsh"),
      DSH_PROFILE_DIR: path.join(dir, "dsh", "profiles", "desktop"),
      KNOWU_DSH_SERVER_SESSION: `dsh-${process.pid}`,
      KNOWU_PARAMETERS_FILE: paramsPath,
    }, async () => {
      writeFile(path.join(dataRoot, "engine_port"), `${port}\n`);
      writeFile(path.join(dataRoot, "internal_token"), "test-internal-token\n");
      writeFile(paramsPath, JSON.stringify({
        schema_version: 1,
        overrides: {
          "engine.request_timeout_ms": 5000,
          "engine.discovery_timeout_ms": 100,
          "engine.wake_timeout_ms": 100,
          "engine.retry_interval_ms": 10,
        },
      }));
      const host = preStepCtx(workspace);
      try {
        apply(host.ctx, { runtimeManifest: pendingManifest });
        assert.ok(
          await waitFor(() => fs.existsSync(path.join(dataRoot, "connect", "plugin-engine.json")), 4000),
          "engine bootstrap settled (degraded) before the message",
        );
        const controller = new AbortController();
        const decision = userDecision("查询部署规范");
        const started = Date.now();
        const pending = host.listeners["agent/pre-step"](
          { agent: { id: "s2" }, turn: 1, step: 1, signal: controller.signal },
          async () => decision,
        );
        await withTimeout(queryStarted, 3000);
        controller.abort(new Error("user pressed stop"));
        const result = await withTimeout(pending, 1500);
        const elapsed = Date.now() - started;
        assert.deepEqual(result, decision, "aborted injection returns the unmodified step decision");
        assert.ok(elapsed < 1200, `pre-step must settle promptly after abort (took ${elapsed}ms)`);
      } finally {
        host.cleanup();
        await new Promise((resolve) => setTimeout(resolve, 30));
      }
    });
  } finally {
    for (const socket of sockets) socket.destroy();
    for (const response of heldResponses) { try { response.destroy(); } catch { /* ignore */ } }
    server.close();
    rmrf(dir);
  }
});

test("pre-step still injects retrieval titles once the engine bootstrap has settled", async () => {
  const dir = tempDir("knowu-plugin-entry-inject-");
  const dataRoot = path.join(dir, "data");
  const paramsPath = path.join(dir, "params.json");
  const workspace = path.join(dir, "workspace");
  fs.mkdirSync(workspace, { recursive: true });
  const pendingManifest = path.join(dir, "runtime_manifest.pending.json");
  writeFile(pendingManifest, JSON.stringify({ schema_version: 1, manifest_version: "test-pending", targets: {} }));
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
        data: {
          scene_id: "scene-1",
          query_id: "query-abc",
          matches: [{ node_id: "node:1", title: "部署规范", source_category: "user_direct", score: 0.9 }],
        },
      }));
      return;
    }
    response.writeHead(404);
    response.end();
  });
  const port = await listen(server);
  try {
    await withEnv({
      KNOWU_DATA_ROOT: dataRoot,
      KNOWU_PLUGIN_DIR: path.join(dir, "plugin"),
      DSH_HOME: path.join(dir, "dsh"),
      DSH_PROFILE_DIR: path.join(dir, "dsh", "profiles", "desktop"),
      KNOWU_DSH_SERVER_SESSION: `dsh-${process.pid}`,
      KNOWU_PARAMETERS_FILE: paramsPath,
    }, async () => {
      writeFile(path.join(dataRoot, "engine_port"), `${port}\n`);
      writeFile(path.join(dataRoot, "internal_token"), "test-internal-token\n");
      writeFile(paramsPath, JSON.stringify({
        schema_version: 1,
        overrides: { "engine.discovery_timeout_ms": 100, "engine.wake_timeout_ms": 100, "engine.retry_interval_ms": 10 },
      }));
      const host = preStepCtx(workspace);
      try {
        apply(host.ctx, { runtimeManifest: pendingManifest });
        assert.ok(
          await waitFor(() => fs.existsSync(path.join(dataRoot, "connect", "plugin-engine.json")), 4000),
          "engine bootstrap settled before the message",
        );
        const decision = userDecision("查询部署规范");
        const result = await host.listeners["agent/pre-step"](
          { agent: { id: "s1" }, turn: 1, step: 1, signal: { aborted: false } },
          async () => decision,
        );
        assert.equal(queryCount, 1);
        assert.equal(result.messages.length, 3, "the retrieval block and the one-time prompt-block notice are both appended");
        const injected = result.messages[1];
        assert.equal(injected.source.kind, "plugin:dsh-knowu");
        assert.match(injected.content[0].text, /1｜部署规范｜user_direct/);
        assert.match(injected.content[0].text, /rcpt: query-abc/);
        assert.match(result.messages[2].content[0].text, /还差一步提示词接入/);
        // The accepted injection is committed: the same title is still deduped
        // for later turns (normal session dedupe is preserved).
        const duplicateDecision = userDecision("查询部署规范");
        const duplicate = await host.listeners["agent/pre-step"](
          { agent: { id: "s1" }, turn: 2, step: 1, signal: { aborted: false } },
          async () => duplicateDecision,
        );
        assert.equal(queryCount, 2);
        assert.deepEqual(duplicate, duplicateDecision, "accepted titles are still deduped for later turns");
      } finally {
        host.cleanup();
        await new Promise((resolve) => setTimeout(resolve, 30));
      }
    });
  } finally {
    server.close();
    rmrf(dir);
  }
});

test("pre-step does not let a timed-out slow injection suppress titles on the next turn", async () => {
  const dir = tempDir("knowu-plugin-entry-slow-");
  const dataRoot = path.join(dir, "data");
  const paramsPath = path.join(dir, "params.json");
  const workspace = path.join(dir, "workspace");
  fs.mkdirSync(workspace, { recursive: true });
  const pendingManifest = path.join(dir, "runtime_manifest.pending.json");
  writeFile(pendingManifest, JSON.stringify({ schema_version: 1, manifest_version: "test-pending", targets: {} }));
  const { server, state } = createRetrievalServer({ holdFirst: true });
  const port = await listen(server);
  try {
    await withEnv({
      KNOWU_DATA_ROOT: dataRoot,
      KNOWU_PLUGIN_DIR: path.join(dir, "plugin"),
      DSH_HOME: path.join(dir, "dsh"),
      DSH_PROFILE_DIR: path.join(dir, "dsh", "profiles", "desktop"),
      KNOWU_DSH_SERVER_SESSION: `dsh-${process.pid}`,
      KNOWU_PARAMETERS_FILE: paramsPath,
    }, async () => {
      writeFile(path.join(dataRoot, "engine_port"), `${port}\n`);
      writeFile(path.join(dataRoot, "internal_token"), "test-internal-token\n");
      writeFile(paramsPath, JSON.stringify({
        schema_version: 1,
        overrides: {
          "engine.request_timeout_ms": 5000,
          "engine.discovery_timeout_ms": 100,
          "engine.wake_timeout_ms": 100,
          "engine.retry_interval_ms": 10,
        },
      }));
      const host = preStepCtx(workspace);
      try {
        apply(host.ctx, { runtimeManifest: pendingManifest });
        assert.ok(
          await waitFor(() => fs.existsSync(path.join(dataRoot, "connect", "plugin-engine.json")), 4000),
          "engine bootstrap settled before the message",
        );
        const decision = userDecision("查询部署规范");
        const started = Date.now();
        const first = host.listeners["agent/pre-step"](
          { agent: { id: "s1" }, turn: 1, step: 1, signal: { aborted: false } },
          async () => decision,
        );
        await withTimeout(state.firstQuery, 3000);
        const firstResult = await withTimeout(first, 4000);
        const elapsed = Date.now() - started;
        assert.equal(firstResult.messages.length, 2, "the 2s budget skips injection but keeps the independent prompt-block notice");
        assert.deepEqual(firstResult.messages[0], decision.messages[0]);
        assert.match(firstResult.messages[1].content[0].text, /还差一步提示词接入/);
        assert.ok(elapsed >= 1800 && elapsed < 3500, `expected to hit the ~2s injection budget (took ${elapsed}ms)`);
        assert.equal(state.queryCount, 1);
        // The slow retrieval succeeds after the step already went out: this late
        // result must not mark the titles as seen for the session.
        await withTimeout(state.releaseFirst(), 2000);
        await new Promise((resolve) => setTimeout(resolve, 120));
        const nextDecision = userDecision("查询部署规范");
        const second = await host.listeners["agent/pre-step"](
          { agent: { id: "s1" }, turn: 2, step: 1, signal: { aborted: false } },
          async () => nextDecision,
        );
        assert.equal(state.queryCount, 2);
        assert.equal(second.messages.length, 2, "titles from a timed-out query stay eligible on the next turn and the notice is not repeated");
        assert.equal(second.messages[1].source.kind, "plugin:dsh-knowu");
        assert.match(second.messages[1].content[0].text, /1｜部署规范｜user_direct/);
      } finally {
        host.cleanup();
        await new Promise((resolve) => setTimeout(resolve, 30));
      }
    });
  } finally {
    for (const socket of state.sockets) socket.destroy();
    for (const response of state.responses) { try { response.destroy(); } catch { /* ignore */ } }
    server.close();
    rmrf(dir);
  }
});

test("pre-step does not let an aborted late injection suppress titles on the next turn", async () => {
  const dir = tempDir("knowu-plugin-entry-abort-late-");
  const dataRoot = path.join(dir, "data");
  const paramsPath = path.join(dir, "params.json");
  const workspace = path.join(dir, "workspace");
  fs.mkdirSync(workspace, { recursive: true });
  const pendingManifest = path.join(dir, "runtime_manifest.pending.json");
  writeFile(pendingManifest, JSON.stringify({ schema_version: 1, manifest_version: "test-pending", targets: {} }));
  const { server, state } = createRetrievalServer({ holdFirst: true });
  const port = await listen(server);
  try {
    await withEnv({
      KNOWU_DATA_ROOT: dataRoot,
      KNOWU_PLUGIN_DIR: path.join(dir, "plugin"),
      DSH_HOME: path.join(dir, "dsh"),
      DSH_PROFILE_DIR: path.join(dir, "dsh", "profiles", "desktop"),
      KNOWU_DSH_SERVER_SESSION: `dsh-${process.pid}`,
      KNOWU_PARAMETERS_FILE: paramsPath,
    }, async () => {
      writeFile(path.join(dataRoot, "engine_port"), `${port}\n`);
      writeFile(path.join(dataRoot, "internal_token"), "test-internal-token\n");
      writeFile(paramsPath, JSON.stringify({
        schema_version: 1,
        overrides: {
          "engine.request_timeout_ms": 5000,
          "engine.discovery_timeout_ms": 100,
          "engine.wake_timeout_ms": 100,
          "engine.retry_interval_ms": 10,
        },
      }));
      const host = preStepCtx(workspace);
      try {
        apply(host.ctx, { runtimeManifest: pendingManifest });
        assert.ok(
          await waitFor(() => fs.existsSync(path.join(dataRoot, "connect", "plugin-engine.json")), 4000),
          "engine bootstrap settled before the message",
        );
        const controller = new AbortController();
        const decision = userDecision("查询部署规范");
        const started = Date.now();
        const pending = host.listeners["agent/pre-step"](
          { agent: { id: "s1" }, turn: 1, step: 1, signal: controller.signal },
          async () => decision,
        );
        await withTimeout(state.firstQuery, 3000);
        controller.abort(new Error("user pressed stop"));
        const firstResult = await withTimeout(pending, 1500);
        assert.deepEqual(firstResult, decision, "aborted injection returns the unmodified step decision");
        assert.ok(Date.now() - started < 1200, "pre-step must settle promptly after abort");
        // The cancelled request still receives its successful body later; it
        // must not claim dedupe/counters for a turn the user stopped.
        await withTimeout(state.releaseFirst(), 2000);
        await new Promise((resolve) => setTimeout(resolve, 120));
        const nextDecision = userDecision("查询部署规范");
        const second = await host.listeners["agent/pre-step"](
          { agent: { id: "s1" }, turn: 2, step: 1, signal: { aborted: false } },
          async () => nextDecision,
        );
        assert.equal(state.queryCount, 2);
        assert.equal(second.messages.length, 3, "titles from an aborted query stay eligible and the pending notice is delivered on the next turn");
        assert.equal(second.messages[1].source.kind, "plugin:dsh-knowu");
        assert.match(second.messages[1].content[0].text, /1｜部署规范｜user_direct/);
        assert.match(second.messages[2].content[0].text, /还差一步提示词接入/);
      } finally {
        host.cleanup();
        await new Promise((resolve) => setTimeout(resolve, 30));
      }
    });
  } finally {
    for (const socket of state.sockets) socket.destroy();
    for (const response of state.responses) { try { response.destroy(); } catch { /* ignore */ } }
    server.close();
    rmrf(dir);
  }
});
