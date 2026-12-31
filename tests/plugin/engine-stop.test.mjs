import assert from "node:assert/strict";
import { spawn } from "node:child_process";
import fs from "node:fs";
import path from "node:path";
import test from "node:test";

import {
  engineRuntimeRecordPath,
  engineStatus,
  engineStopRequestPath,
  openEngineLog,
  readEngineLogTail,
  readEngineRuntimeRecord,
  rotateEngineLog,
  stopEngine,
} from "../../plugin/lib/engine-client.mjs";
import { createParams } from "../../plugin/lib/params.mjs";
import { resolvePaths } from "../../plugin/lib/paths.mjs";
import { rmrf, tempDir, writeFile } from "./helpers.mjs";

const PARAMS = createParams({ overridesFile: null });
const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms));

async function waitFor(predicate, timeoutMs = 5000) {
  const deadline = Date.now() + timeoutMs;
  while (Date.now() < deadline) {
    if (predicate()) return true;
    await sleep(30);
  }
  return false;
}

function fixturePaths(dir) {
  return resolvePaths({
    params: PARAMS,
    dshHome: path.join(dir, "dsh"),
    profileDir: path.join(dir, "profile"),
    dataRoot: path.join(dir, "data"),
    pluginDataDir: path.join(dir, "plugin"),
  });
}

const FAKE_ENGINE = [
  'const http = require("node:http");',
  'const fs = require("node:fs");',
  'const path = require("node:path");',
  'const connectDir = process.argv[2];',
  'const portFile = path.join(path.dirname(connectDir), "engine_port");',
  'const advertisePid = process.argv[3] && process.argv[3] !== "self" ? Number(process.argv[3]) : process.pid;',
  'const ignoreStop = process.argv[4] === "ignore";',
  'const stopFile = path.join(connectDir, "engine-stop.json");',
  'const server = http.createServer((req, res) => {',
  '  if (req.url === "/health") {',
  '    const body = JSON.stringify({ status: "ok", model_ready: false, warmup: "warming", port: server.address().port, pid: advertisePid, engine_state: "running", protocol_version: 1 });',
  '    res.writeHead(200, { "content-type": "application/json" });',
  '    res.end(body);',
  '    return;',
  '  }',
  '  res.writeHead(404); res.end();',
  '});',
  'server.listen(0, "127.0.0.1", () => {',
  '  const port = server.address().port;',
  '  fs.mkdirSync(connectDir, { recursive: true });',
  '  fs.writeFileSync(path.join(connectDir, "engine-runtime.json"), JSON.stringify({ schema_version: 1, pid: process.pid, port, protocol_version: 1, started_at: new Date().toISOString() }));',
  '  fs.writeFileSync(portFile, String(port) + "\\n");',
  '  setInterval(() => {',
  '    try {',
  '      const doc = JSON.parse(fs.readFileSync(stopFile, "utf8"));',
  '      if (!ignoreStop && doc && doc.pid === process.pid) {',
  '        for (const name of ["engine-runtime.json", "engine-stop.json"]) { try { fs.unlinkSync(path.join(connectDir, name)); } catch {} }',
  '        try { fs.unlinkSync(portFile); } catch {}',
  '        server.close(() => process.exit(0));',
  '      }',
  '    } catch {}',
  '  }, 50);',
  '});',
].join("\n");

function startFakeEngine(dir, paths, advertisePid = null, ignoreStop = false) {
  const script = writeFile(path.join(dir, "fake-engine.cjs"), FAKE_ENGINE);
  const args = [script, paths.connectDir, advertisePid === null ? "self" : String(advertisePid), ignoreStop ? "ignore" : "honor"];
  return spawn(process.execPath, args, { stdio: "ignore", windowsHide: true });
}

test("stopEngine verifies pid/port, gracefully stops the fake engine and cleans runtime files", async () => {
  const dir = tempDir("knowu-engine-stop-");
  const paths = fixturePaths(dir);
  let child = null;
  try {
    child = startFakeEngine(dir, paths);
    assert.ok(await waitFor(() => fs.existsSync(engineRuntimeRecordPath(paths))), "runtime record was not written");
    const record = readEngineRuntimeRecord(engineRuntimeRecordPath(paths));
    assert.equal(record.pid, child.pid);
    const status = await engineStatus({ paths });
    assert.equal(status.status, "running");
    assert.equal(status.pid, child.pid);
    assert.equal(status.port, record.port);
    const stopped = await stopEngine({ paths, timeoutMs: 5000, killTimeoutMs: 1000 });
    assert.equal(stopped.ok, true, JSON.stringify(stopped));
    assert.equal(stopped.status, "stopped");
    assert.equal(stopped.graceful, true);
    assert.equal(stopped.pid, child.pid);
    assert.ok(await waitFor(() => child.exitCode !== null, 3000));
    assert.equal(child.exitCode, 0);
    assert.equal(fs.existsSync(engineRuntimeRecordPath(paths)), false);
    assert.equal(fs.existsSync(paths.portFile), false);
    const after = await engineStatus({ paths });
    assert.equal(after.status, "not_running");
  } finally {
    try { child?.kill(); } catch { /* already stopped */ }
    rmrf(dir);
  }
});

test("stopEngine timeout keeps runtime record/port, reports timeout, and a later retry still stops the engine", async () => {
  const dir = tempDir("knowu-engine-stop-timeout-");
  const paths = fixturePaths(dir);
  let child = null;
  const realKill = process.kill;
  try {
    // The fake engine ignores the graceful stop request; process.kill is mocked
    // so both the graceful wait and the forced fallback report failure.
    child = startFakeEngine(dir, paths, null, true);
    assert.ok(await waitFor(() => fs.existsSync(engineRuntimeRecordPath(paths))), "runtime record was not written");
    const recordPath = engineRuntimeRecordPath(paths);
    const before = await engineStatus({ paths });
    assert.equal(before.status, "running");
    process.kill = function () { return true; };
    let timedOut;
    try {
      timedOut = await stopEngine({ paths, timeoutMs: 250, killTimeoutMs: 250 });
    } finally {
      process.kill = realKill;
    }
    assert.equal(timedOut.ok, false);
    assert.equal(timedOut.status, "timeout");
    assert.equal(timedOut.reason_code, "engine_stop_timeout");
    assert.equal(timedOut.forced_signal_sent, true);
    assert.equal(fs.existsSync(recordPath), true, "runtime record of a live engine must remain");
    assert.equal(fs.existsSync(paths.portFile), true, "port file of a live engine must remain");
    assert.equal(child.exitCode, null);
    const afterTimeout = await engineStatus({ paths });
    assert.equal(afterTimeout.ok, true);
    assert.equal(afterTimeout.status, "running");
    assert.equal(afterTimeout.pid, child.pid);
    // Retry with the real process.kill: since this fake engine ignores the stop
    // request file, the identity-checked SIGTERM fallback finishes the stop.
    const retried = await stopEngine({ paths, timeoutMs: 200, killTimeoutMs: 4000 });
    assert.equal(retried.ok, true, JSON.stringify(retried));
    assert.equal(retried.status, "stopped_forced");
    // POSIX: a child terminated by SIGTERM reports signalCode with exitCode
    // staying null (Windows emulates the kill through TerminateProcess).
    assert.ok(await waitFor(() => child.exitCode !== null || child.signalCode !== null, 3000));
    if (process.platform !== "win32") assert.equal(child.signalCode, "SIGTERM");
    assert.equal(fs.existsSync(recordPath), false);
    assert.equal(fs.existsSync(paths.portFile), false);
    const after = await engineStatus({ paths });
    assert.equal(after.status, "not_running");
  } finally {
    process.kill = realKill;
    try { child?.kill(); } catch { /* already stopped */ }
    rmrf(dir);
  }
});

test("stopEngine refuses to kill when /health pid/port does not match the runtime record", async () => {
  const dir = tempDir("knowu-engine-mismatch-");
  const paths = fixturePaths(dir);
  let child = null;
  try {
    child = startFakeEngine(dir, paths, 2147483000);
    assert.ok(await waitFor(() => fs.existsSync(engineRuntimeRecordPath(paths))), "runtime record was not written");
    const status = await engineStatus({ paths });
    assert.equal(status.ok, false);
    assert.equal(status.status, "unresponsive");
    assert.equal(status.reason_code, "engine_identity_mismatch");
    const stopped = await stopEngine({ paths, timeoutMs: 500, killTimeoutMs: 500 });
    assert.equal(stopped.ok, false);
    assert.equal(stopped.status, "refused");
    assert.equal(stopped.reason_code, "engine_identity_mismatch");
    assert.equal(fs.existsSync(engineStopRequestPath(paths)), false);
    await sleep(150);
    assert.equal(child.exitCode, null, "foreign/mismatched process must not be killed");
  } finally {
    try { child?.kill(); } catch { /* test cleanup */ }
    rmrf(dir);
  }
});

test("engineStatus reports a stale record and stopEngine cleans only matching stale files", async () => {
  const dir = tempDir("knowu-engine-stale-");
  const paths = fixturePaths(dir);
  try {
    const child = spawn(process.execPath, ["-e", "process.exit(0)"], { stdio: "ignore", windowsHide: true });
    const deadPid = child.pid;
    await waitFor(() => child.exitCode !== null, 3000);
    writeFile(path.join(dir, "data", "connect", "engine-runtime.json"), JSON.stringify({
      schema_version: 1, pid: deadPid, port: 6553, protocol_version: 1,
    }));
    writeFile(paths.portFile, "6553\n");
    const status = await engineStatus({ paths });
    assert.equal(status.ok, true);
    assert.equal(status.status, "stale");
    const stopped = await stopEngine({ paths, timeoutMs: 500, killTimeoutMs: 500 });
    assert.equal(stopped.ok, true);
    assert.equal(stopped.status, "not_running");
    assert.equal(fs.existsSync(engineRuntimeRecordPath(paths)), false);
    assert.equal(fs.existsSync(paths.portFile), false);
  } finally {
    rmrf(dir);
  }
});

test("engine log rotates at the configured cap, reads a bounded tail and stays owner-only", () => {
  const dir = tempDir("knowu-engine-log-");
  try {
    const logFile = path.join(dir, "engine.log");
    writeFile(logFile, "line-1\nline-2\nline-3\n");
    assert.equal(readEngineLogTail(logFile, { maxLines: 2 }), "line-2\nline-3");
    assert.equal(rotateEngineLog(logFile, { maxBytes: 1024 }), false);
    writeFile(logFile, "x".repeat(2048));
    assert.equal(rotateEngineLog(logFile, { maxBytes: 1024 }), true);
    assert.equal(fs.existsSync(logFile), false);
    assert.equal(fs.statSync(`${logFile}.1`).size, 2048);
    const fd = openEngineLog(logFile, { maxBytes: 1024 });
    assert.notEqual(fd, null);
    fs.writeSync(fd, "fresh line\n");
    fs.closeSync(fd);
    assert.equal(readEngineLogTail(logFile), "fresh line");
    if (process.platform !== "win32") {
      assert.equal(fs.statSync(logFile).mode & 0o777, 0o600);
    }
    assert.equal(readEngineRuntimeRecord(path.join(dir, "missing.json")), null);
    writeFile(path.join(dir, "bad.json"), JSON.stringify({ pid: "x", port: 1 }));
    assert.equal(readEngineRuntimeRecord(path.join(dir, "bad.json")), null);
  } finally {
    rmrf(dir);
  }
});
