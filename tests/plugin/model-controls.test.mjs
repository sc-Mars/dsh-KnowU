import assert from "node:assert/strict";
import { spawn, spawnSync } from "node:child_process";
import fs from "node:fs";
import http from "node:http";
import path from "node:path";
import test from "node:test";

import { REPO_ROOT, rmrf, tempDir, writeFile } from "./helpers.mjs";

const CLI = path.join(REPO_ROOT, "bin", "dsh-knowu-access.mjs");

function cleanEnv(extra = {}) {
  const env = { ...process.env, ...extra };
  for (const key of [
    "KNOWU_MODEL_INSTALL_ROOT",
    "KNOWU_PORT_FILE",
    "KNOWU_DATA_ROOT",
    "KNOWU_PLUGIN_DIR",
    "KNOWU_PARAMETERS_FILE",
    "KNOWU_HOME",
    "DSH_HOME",
  ]) {
    if (!(key in extra)) delete env[key];
  }
  return env;
}

function runCli(args, env = {}) {
  return spawnSync(process.execPath, [CLI, ...args], {
    encoding: "utf8",
    timeout: 30000,
    env: cleanEnv(env),
  });
}

function runCliAsync(args, env = {}) {
  return new Promise((resolve) => {
    const child = spawn(process.execPath, [CLI, ...args], { env: cleanEnv(env) });
    let stdout = "";
    let stderr = "";
    child.stdout.on("data", (chunk) => { stdout += chunk.toString("utf8"); });
    child.stderr.on("data", (chunk) => { stderr += chunk.toString("utf8"); });
    child.on("close", (status) => resolve({ status, stdout, stderr }));
  });
}

function pathArgs(dir) {
  return [
    "--json",
    "--dsh-home", path.join(dir, "dsh"),
    "--profile-dir", path.join(dir, "profile"),
    "--data-root", path.join(dir, "data"),
    "--plugin-dir", path.join(dir, "plugin"),
  ];
}

test("README and plugin user guide document the model download network exception and controls", () => {
  const readme = fs.readFileSync(path.join(REPO_ROOT, "README.md"), "utf8");
  const guide = fs.readFileSync(path.join(REPO_ROOT, "plugin", "user-guide.md"), "utf8");
  for (const text of [readme, guide]) {
    assert.match(text, /模型获取与联网例外/);
    assert.match(text, /https:\/\/hf-mirror\.com/);
    assert.match(text, /https:\/\/huggingface\.co/);
    assert.match(text, /12 个文件/);
    assert.match(text, /2\.3\s?GB/);
    assert.match(text, /model status/);
    assert.match(text, /model retry/);
    assert.match(text, /model auto-download/);
    assert.match(text, /已就绪/);
    assert.match(text, /关键词/);
    assert.doesNotMatch(text, /尚不可作为产品使用/);
  }
  assert.match(readme, /只请求[\s\S]*清单内的 12 个文件/);
  assert.match(readme, /不携带记忆内容/);
  assert.match(readme, /auto_download/);
  assert.match(guide, /plugin:user-guide/);
  assert.match(guide, /show_network_exception_notice|首次运行联网/);
});

test("access CLI help exposes model controls", () => {
  const result = runCli(["--help"]);
  assert.equal(result.status, 0, result.stderr);
  assert.match(result.stdout, /model status/);
  assert.match(result.stdout, /model retry/);
  assert.match(result.stdout, /model auto-download/);
  const bad = runCli(["model", "bogus"]);
  assert.equal(bad.status, 1);
  assert.match(bad.stderr, /model status/);
});

test("model auto-download persists via preferences file when engine is not running", () => {
  const dir = tempDir("knowu-model-cli-");
  try {
    const off = runCli(["model", "auto-download", "off", ...pathArgs(dir)]);
    assert.equal(off.status, 0, off.stderr);
    const offPayload = JSON.parse(off.stdout);
    assert.equal(offPayload.ok, true);
    assert.equal(offPayload.source, "preferences-file");
    assert.equal(offPayload.data.auto_download, false);
    const preferences = JSON.parse(
      fs.readFileSync(path.join(dir, "plugin", "runtime", ".knowu-state", "preferences.json"), "utf8"),
    );
    assert.equal(preferences.auto_download, false);
    const status = runCli(["model", "status", ...pathArgs(dir)]);
    assert.equal(status.status, 0, status.stderr);
    const statusPayload = JSON.parse(status.stdout);
    assert.equal(statusPayload.ok, true);
    assert.equal(statusPayload.source, "state-file");
    assert.equal(statusPayload.data.auto_download, false);
    const on = runCli(["model", "auto-download", "on", ...pathArgs(dir)]);
    assert.equal(on.status, 0, on.stderr);
    assert.equal(JSON.parse(on.stdout).data.auto_download, true);
    assert.equal(
      JSON.parse(fs.readFileSync(
        path.join(dir, "plugin", "runtime", ".knowu-state", "preferences.json"),
        "utf8",
      )).auto_download,
      true,
    );
    const invalid = runCli(["model", "auto-download", "maybe", ...pathArgs(dir)]);
    assert.equal(invalid.status, 1);
    assert.equal(JSON.parse(invalid.stdout).error.code, "invalid_argument");
    const retry = runCli(["model", "retry", ...pathArgs(dir)]);
    assert.equal(retry.status, 1);
    const retryPayload = JSON.parse(retry.stdout);
    assert.equal(retryPayload.status, "unavailable");
    assert.equal(retryPayload.error.code, "engine_unavailable");
  } finally {
    rmrf(dir);
  }
});

test("access CLI model status/retry/auto-download use the token-guarded engine routes", async () => {
  const dir = tempDir("knowu-model-cli-http-");
  const token = "model-cli-test-token";
  const calls = [];
  let autoDownload = true;
  const server = http.createServer((request, response) => {
    const chunks = [];
    request.on("data", (chunk) => chunks.push(chunk));
    request.on("end", () => {
      const body = JSON.parse(Buffer.concat(chunks).toString("utf8") || "{}");
      calls.push({ path: request.url, token: request.headers["x-knowu-internal"], body });
      if (request.headers["x-knowu-internal"] !== token) {
        response.writeHead(401, { "Content-Type": "application/json" });
        response.end(JSON.stringify({ ok: false, error: { code: "internal_auth_missing", message: "missing" } }));
        return;
      }
      const model = { state: "warming", warmup: "warming", model_ready: false, auto_download: autoDownload };
      let data;
      if (request.url === "/internal/model/status") {
        data = {
          model,
          auto_download: autoDownload,
          network_notice: { notice_id: "network_exception_v1", first_time: true, text: "联网说明" },
        };
      } else if (request.url === "/internal/model/retry") {
        data = { model: { ...model, state: "ready", warmup: "ready", model_ready: true }, auto_download: autoDownload };
      } else if (request.url === "/internal/model/auto-download") {
        autoDownload = body.enabled === true;
        data = { model: { ...model, auto_download: autoDownload }, auto_download: autoDownload };
      } else {
        response.writeHead(404, { "Content-Type": "application/json" });
        response.end(JSON.stringify({ ok: false, error: { code: "route_not_found", message: "not found" } }));
        return;
      }
      response.writeHead(200, { "Content-Type": "application/json" });
      response.end(JSON.stringify({ ok: true, data }));
    });
  });
  try {
    await new Promise((resolve) => server.listen(0, "127.0.0.1", resolve));
    const port = server.address().port;
    writeFile(path.join(dir, "data", "engine_port"), `${port}\n`);
    writeFile(path.join(dir, "data", "internal_token"), `${token}\n`);
    const status = await runCliAsync(["model", "status", ...pathArgs(dir)]);
    assert.equal(status.status, 0, status.stderr);
    const statusPayload = JSON.parse(status.stdout);
    assert.equal(statusPayload.source, "engine");
    assert.equal(statusPayload.data.model.state, "warming");
    assert.equal(statusPayload.data.network_notice.notice_id, "network_exception_v1");
    const off = await runCliAsync(["model", "auto-download", "off", ...pathArgs(dir)]);
    assert.equal(off.status, 0, off.stderr);
    assert.equal(JSON.parse(off.stdout).data.auto_download, false);
    const retry = await runCliAsync(["model", "retry", ...pathArgs(dir)]);
    assert.equal(retry.status, 0, retry.stderr);
    assert.equal(JSON.parse(retry.stdout).data.model.state, "ready");
    assert.deepEqual(
      calls.map((item) => item.path),
      ["/internal/model/status", "/internal/model/auto-download", "/internal/model/retry"],
    );
    assert.ok(calls.every((item) => item.token === token));
    assert.deepEqual(calls[1].body, { enabled: false });
  } finally {
    await new Promise((resolve) => server.close(resolve));
    rmrf(dir);
  }
});
