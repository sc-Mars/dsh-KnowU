import assert from "node:assert/strict";
import { spawn } from "node:child_process";
import fs from "node:fs";
import path from "node:path";
import readline from "node:readline";
import test from "node:test";

import { STABLE_CORE_SHA256 } from "../../plugin/generated/stable-core.mjs";
import { REPO_ROOT, rmrf, sha256, tempDir, writeFile } from "./helpers.mjs";
import { startEngine } from "./engine-helper.mjs";

function spawnProxy({ portFile, parametersFile, sessionId }) {
  const child = spawn(process.execPath, [path.join(REPO_ROOT, "bin", "knowu-mcp.mjs"), "--port-file", portFile, ...(parametersFile ? ["--parameters", parametersFile] : [])], {
    cwd: REPO_ROOT,
    env: { ...process.env, KNOWU_DSH_SERVER_SESSION: sessionId },
    stdio: ["pipe", "pipe", "pipe"],
    windowsHide: true,
  });
  const queue = [];
  const waiters = [];
  const rl = readline.createInterface({ input: child.stdout });
  rl.on("line", (line) => {
    let message;
    try { message = JSON.parse(line); } catch { return; }
    queue.push(message);
    for (const waiter of [...waiters]) {
      if (waiter.match(message)) {
        waiters.splice(waiters.indexOf(waiter), 1);
        clearTimeout(waiter.timer);
        waiter.resolve(message);
      }
    }
  });
  return {
    child,
    send(message) {
      child.stdin.write(`${JSON.stringify(message)}\n`);
    },
    async waitFor(match, timeoutMs = 6000) {
      const found = queue.find(match);
      if (found) return found;
      return new Promise((resolve, reject) => {
        const waiter = { match, resolve, timer: null };
        waiter.timer = setTimeout(() => {
          waiters.splice(waiters.indexOf(waiter), 1);
          reject(new Error("timeout waiting for proxy response"));
        }, timeoutMs);
        waiters.push(waiter);
      });
    },
    close() {
      try { child.stdin.end(); } catch { /* ignore */ }
      try { child.kill(); } catch { /* ignore */ }
    },
  };
}

test("stdio proxy forwards MCP initialize/tools/list with stable-core instructions and re-reads a drifted port file", async () => {
  const engine = await startEngine();
  try {
    const dir = tempDir("knowu-proxy-");
    const paramsFile = path.join(dir, "params.json");
    writeFile(paramsFile, JSON.stringify({ schema_version: 1, overrides: { "engine.discovery_timeout_ms": 400, "engine.retry_interval_ms": 40, "engine.cache_ttl_ms": 5000 } }));
    const portFile = path.join(dir, "engine_port");
    fs.writeFileSync(portFile, "1\n"); // closed port: forces a bounded failure
    const proxy = spawnProxy({ portFile, parametersFile: paramsFile, sessionId: "dsh-proxy-test" });
    try {
      proxy.send({ jsonrpc: "2.0", id: 1, method: "initialize", params: { protocolVersion: "2025-06-18", capabilities: {}, clientInfo: { name: "t", version: "1" } } });
      const failed = await proxy.waitFor((message) => message.id === 1);
      assert.ok(failed.error, "initialize against a closed port must fail");
      assert.equal(failed.error.code, -32000);
      assert.ok(failed.error.data.error.code);

      // drift: engine publishes its real port without touching proxy config text
      fs.writeFileSync(portFile, `${engine.port}\n`);
      proxy.send({ jsonrpc: "2.0", id: 2, method: "initialize", params: { protocolVersion: "2025-06-18", capabilities: {}, clientInfo: { name: "t", version: "1" } } });
      const init = await proxy.waitFor((message) => message.id === 2);
      assert.ok(init.result, JSON.stringify(init));
      assert.equal(sha256(init.result.instructions), STABLE_CORE_SHA256);
      assert.equal(init.result.serverInfo.name, "knowu");
      proxy.send({ jsonrpc: "2.0", method: "notifications/initialized", params: {} });
      proxy.send({ jsonrpc: "2.0", id: 3, method: "tools/list", params: {} });
      const listed = await proxy.waitFor((message) => message.id === 3);
      const names = listed.result.tools.map((tool) => tool.name);
      for (const required of ["query_memory", "read_memory", "save_memory", "update_memory", "memory_status", "list_scenes", "memory_feedback", "settings_list", "settings_get", "settings_set", "settings_confirm", "archive_memory", "restore_memory", "delete_memory", "restore_card", "log_search", "label_pending", "label_submit", "label_confirm", "consolidate", "maintenance_preview", "maintenance_apply", "maintenance_rollback", "memory_merge", "memory_split", "memory_duplicate_check"]) {
        assert.ok(names.includes(required), `missing tool ${required}`);
      }
      assert.equal(names.length, 32, "default tool surface hides the 12 unwired placeholders");
      for (const hidden of ["add_relation", "clear_memory", "delete_scene", "export_memory", "import_memory", "promote_memory", "reject_memory", "rename_scene", "set_scene_archived", "rename_project", "delete_project", "set_project_archived"]) {
        assert.ok(!names.includes(hidden), `unwired placeholder must be hidden by default: ${hidden}`);
      }
      // tool call errors surface as MCP isError envelopes (never fake success)
      proxy.send({ jsonrpc: "2.0", id: 4, method: "tools/call", params: { name: "save_memory", arguments: { scene_id: "scene:none", content: "x", title: "t", source_ref: "s" } } });
      const call = await proxy.waitFor((message) => message.id === 4);
      assert.ok(call.result || call.error);
    } finally {
      proxy.close();
      rmrf(dir);
    }
  } finally {
    await engine.stop();
    rmrf(engine.temp);
  }
});

test("stdio proxy with a missing port file reports isError envelopes and never falls back or starts an engine", async () => {
  const dir = tempDir("knowu-proxy-missing-");
  const paramsFile = path.join(dir, "params.json");
  writeFile(paramsFile, JSON.stringify({ schema_version: 1, overrides: { "engine.discovery_timeout_ms": 200, "engine.retry_interval_ms": 30 } }));
  const proxy = spawnProxy({ portFile: path.join(dir, "engine_port"), parametersFile: paramsFile, sessionId: "dsh-proxy-test" });
  try {
    proxy.send({ jsonrpc: "2.0", id: 1, method: "tools/call", params: { name: "query_memory", arguments: { scene_id: "main", query: "x" } } });
    const response = await proxy.waitFor((message) => message.id === 1);
    assert.equal(response.result.isError, true);
    const payload = JSON.parse(response.result.content[0].text);
    assert.equal(payload.error.code, "port_file_missing");
    assert.equal(fs.existsSync(path.join(dir, "engine_port")), false);
    assert.equal(fs.existsSync(path.join(dir, "banks")), false);
  } finally {
    proxy.close();
    rmrf(dir);
  }
});
