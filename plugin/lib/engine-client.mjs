// Loopback engine client, single-instance probe/reuse and on-demand launch.
import { spawn } from "node:child_process";
import fs from "node:fs";
import http from "node:http";
import path from "node:path";

import { acquireLock, atomicWriteJson } from "./fs-atomic.mjs";
import { syncEngineSource } from "./engine-sync.mjs";
import { ensureRuntimeInstalled } from "./runtime-bootstrap.mjs";
import { callerHeaders } from "./caller-context.mjs";

const REUSE_STATES = new Set(["running", "starting", "restarting", "reconnecting"]);
const STOPPED_STATES = new Set(["stopped", "unavailable"]);
const REQUIRED_HEALTH_FIELDS = ["status", "model_ready", "warmup", "port", "engine_state", "protocol_version"];
export const ENGINE_LOG_MAX_BYTES = 2 * 1024 * 1024;
export const ENGINE_LOG_TAIL_LINES = 20;
const ENGINE_LOG_TAIL_MAX_BYTES = 8192;

export function engineLogPath(paths) {
  return path.join(paths.connectDir, "engine.log");
}

export function engineRuntimeRecordPath(paths) {
  return path.join(paths.connectDir, "engine-runtime.json");
}

export function engineStopRequestPath(paths) {
  return path.join(paths.connectDir, "engine-stop.json");
}

export function rotateEngineLog(logFile, { maxBytes = ENGINE_LOG_MAX_BYTES } = {}) {
  try {
    const stat = fs.statSync(logFile);
    if (!stat.isFile() || stat.size < maxBytes) return false;
    const backup = `${logFile}.1`;
    try { fs.rmSync(backup, { force: true }); } catch { /* best effort, keep appending */ }
    try { fs.renameSync(logFile, backup); } catch { return false; }
    return true;
  } catch {
    return false;
  }
}

// One rotating log per data_root: current engine.log plus engine.log.1 (2 MiB
// each). The child receives the inherited file descriptor for stdout+stderr so
// output never blocks on an unread pipe and never dies with the host process.
export function openEngineLog(logFile, options = {}) {
  try {
    fs.mkdirSync(path.dirname(logFile), { recursive: true });
    rotateEngineLog(logFile, options);
    const fd = fs.openSync(logFile, "a", 0o600);
    try { fs.chmodSync(logFile, 0o600); } catch { /* best effort on Windows */ }
    return fd;
  } catch {
    return null;
  }
}

export function readEngineLogTail(logFile, { maxLines = ENGINE_LOG_TAIL_LINES, maxBytes = ENGINE_LOG_TAIL_MAX_BYTES } = {}) {
  try {
    const stat = fs.statSync(logFile);
    if (!stat.isFile() || stat.size <= 0) return "";
    const start = Math.max(0, stat.size - maxBytes);
    const length = stat.size - start;
    const fd = fs.openSync(logFile, "r");
    try {
      const buffer = Buffer.alloc(length);
      fs.readSync(fd, buffer, 0, length, start);
      const lines = buffer.toString("utf8").split(/\r?\n/).filter((line) => line.trim());
      return lines.slice(-maxLines).join("\n").slice(-maxBytes);
    } finally {
      fs.closeSync(fd);
    }
  } catch {
    return "";
  }
}

export function readEngineRuntimeRecord(file = "") {
  let doc;
  try {
    doc = JSON.parse(fs.readFileSync(file, "utf8"));
  } catch {
    return null;
  }
  if (!doc || typeof doc !== "object") return null;
  const pid = Number(doc.pid);
  const port = Number(doc.port);
  if (!Number.isInteger(pid) || pid <= 0 || !Number.isInteger(port) || port < 1 || port > 65535) return null;
  return {
    schema_version: Number(doc.schema_version) || 1,
    pid,
    port,
    protocol_version: Number(doc.protocol_version) || null,
    started_at: typeof doc.started_at === "string" ? doc.started_at : null,
  };
}

export function readPortFile(portFile) {
  let text;
  try {
    text = fs.readFileSync(portFile, "utf8");
  } catch (error) {
    const wrapped = new Error("port_file_missing");
    wrapped.code = error?.code === "ENOENT" ? "port_file_missing" : "port_file_invalid";
    wrapped.status = 503;
    throw wrapped;
  }
  const trimmed = text.endsWith("\n") ? text.slice(0, -1) : text;
  if (!/^[0-9]+$/.test(trimmed)) {
    const wrapped = new Error("port_file_invalid");
    wrapped.code = "port_file_invalid";
    wrapped.status = 503;
    throw wrapped;
  }
  const port = Number(trimmed);
  if (!Number.isInteger(port) || port < 1 || port > 65535) {
    const wrapped = new Error("port_file_invalid");
    wrapped.code = "port_file_invalid";
    wrapped.status = 503;
    throw wrapped;
  }
  return port;
}

export function httpJson({ port, method = "GET", requestPath, payload, headers = {}, timeoutMs = 5000 }) {
  return new Promise((resolve, reject) => {
    const body = payload === undefined ? null : Buffer.from(JSON.stringify(payload), "utf8");
    const request = http.request(
      {
        host: "127.0.0.1",
        port,
        method,
        path: requestPath,
        timeout: timeoutMs,
        headers: {
          Accept: "application/json",
          Connection: "close",
          ...(body ? { "Content-Type": "application/json; charset=utf-8", "Content-Length": body.length } : {}),
          ...headers,
        },
      },
      (response) => {
        const chunks = [];
        response.on("data", (chunk) => chunks.push(chunk));
        response.on("end", () => {
          const raw = Buffer.concat(chunks);
          let json = null;
          try { json = raw.length ? JSON.parse(raw.toString("utf8")) : null; } catch { json = null; }
          resolve({ status: response.statusCode || 0, headers: response.headers, json, raw });
        });
        response.on("error", (error) => reject(Object.assign(error, { code: "connection_failed" })));
      },
    );
    request.on("timeout", () => request.destroy(Object.assign(new Error("timeout"), { code: "timeout" })));
    request.on("error", (error) => reject(error));
    if (body) request.write(body);
    request.end();
  });
}

export async function probeHealth({ portFile, timeoutMs }) {
  let port;
  try {
    port = readPortFile(portFile);
  } catch (error) {
    return { ok: false, compatible: false, ready: false, reason_code: error.code, message: `端口文件不可用（${error.code}）`, port: null, engine_state: null };
  }
  try {
    const response = await httpJson({ port, method: "GET", requestPath: "/health", timeoutMs });
    const payload = response.json;
    if (response.status !== 200 || !payload || typeof payload !== "object") {
      return { ok: false, compatible: false, ready: false, reason_code: "health_invalid", message: `健康接口返回 HTTP ${response.status} 或非 JSON`, port, engine_state: payload?.engine_state ?? null };
    }
    const missing = REQUIRED_HEALTH_FIELDS.filter((field) => !(field in payload));
    if (missing.length || payload.protocol_version !== 1) {
      return {
        ok: false,
        compatible: false,
        ready: false,
        reason_code: payload.protocol_version !== 1 ? "protocol_version_mismatch" : "health_fields_missing",
        message: missing.length ? `健康接口缺少字段：${missing.join(",")}` : "健康接口协议版本不匹配",
        port,
        engine_state: payload.engine_state ?? null,
      };
    }
    const compatible = REUSE_STATES.has(payload.engine_state);
    return {
      ok: true,
      compatible,
      ready: compatible && payload.engine_state === "running",
      reason_code: compatible ? "ok" : payload.engine_state === "stopped" || payload.engine_state === "unavailable" ? payload.engine_state : "engine_not_reusable",
      message: compatible ? (payload.engine_state === "running" ? "引擎健康且可服务" : `引擎处于 ${payload.engine_state}，未就绪`) : `引擎状态为 ${payload.engine_state}`,
      port,
      engine_state: payload.engine_state,
      warmup: payload.warmup,
      model_ready: payload.model_ready,
    };
  } catch (error) {
    return { ok: false, compatible: false, ready: false, reason_code: "connection_unavailable", message: `回环 /health 不可达（${error?.code || "IOError"}）`, port, engine_state: null };
  }
}

const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms));

function degraded(status, extra = {}) {
  return {
    available: false,
    ready: false,
    degraded: true,
    reused: false,
    spawned: false,
    reason_code: "engine_unavailable",
    message: "",
    ...status,
    ...extra,
  };
}

function writeAppConfig(paths) {
  if (!fs.existsSync(paths.parametersFile)) {
    atomicWriteJson(paths.parametersFile, { schema_version: 1, overrides: {} });
  }
  const config = {
    schema_version: 1,
    data_root: paths.dataRoot,
    parameters_file: paths.parametersFile,
    bank_file_name: "main.knowu.db",
    bank_dir_pattern: "banks/{bank_id}",
    archive_confirmation_ttl_seconds: 300.0,
  };
  atomicWriteJson(paths.appConfigFile, config);
  return config;
}

// Probe first; reuse healthy compatible engines; start at most one engine under a per-data_root lock.
export async function ensureEngine({ paths, params, manifestPath, log = () => {} }) {
  const timeoutMs = params.get("engine.connect_timeout_ms");
  const retryMs = params.get("engine.retry_interval_ms");
  const wakeTimeoutMs = params.get("engine.wake_timeout_ms");
  const discoveryTimeoutMs = params.get("engine.discovery_timeout_ms");
  const engineLog = engineLogPath(paths);
  const stateRecord = (value) => {
    const record = { ...value, engine_log: engineLog };
    if (record.available && record.port && record.engine_pid === undefined) {
      const runtime = readEngineRuntimeRecord(engineRuntimeRecordPath(paths));
      if (runtime && runtime.port === Number(record.port)) record.engine_pid = runtime.pid;
    }
    try { atomicWriteJson(paths.engineStateFile, { ...record, checked_at: new Date().toISOString() }); } catch { /* diagnostics best effort */ }
    return value;
  };

  let probe = await probeHealth({ portFile: paths.portFile, timeoutMs });
  if (probe.compatible) {
    const deadline = Date.now() + wakeTimeoutMs;
    while (!probe.ready && Date.now() < deadline) {
      await sleep(retryMs);
      probe = await probeHealth({ portFile: paths.portFile, timeoutMs });
      if (!probe.compatible) break;
    }
    if (probe.ready) {
      return stateRecord({
        available: true, ready: true, degraded: false, reused: true, spawned: false,
        engine_state: probe.engine_state, warmup: probe.warmup, model_ready: probe.model_ready,
        reason_code: "ok", message: "已复用现有健康兼容引擎，未新建进程、未覆盖端口文件", port: probe.port,
      });
    }
    if (probe.compatible) {
      return stateRecord(degraded({
        available: true, reused: true, engine_state: probe.engine_state, warmup: probe.warmup, model_ready: probe.model_ready,
        reason_code: "engine_reuse_wait_timeout", message: `兼容引擎在 wake_timeout_ms=${wakeTimeoutMs} 内未进入 running；不会另起第二个进程`, port: probe.port,
      }));
    }
  }
  if (STOPPED_STATES.has(probe.engine_state)) {
    const deadline = Date.now() + discoveryTimeoutMs;
    while (Date.now() < deadline) {
      await sleep(retryMs);
      probe = await probeHealth({ portFile: paths.portFile, timeoutMs });
      if (probe.compatible && probe.ready) {
        return stateRecord({
          available: true, ready: true, degraded: false, reused: true, spawned: false,
          engine_state: probe.engine_state, warmup: probe.warmup, model_ready: probe.model_ready,
          reason_code: "ok", message: "原引擎恢复后已复用，未另起进程", port: probe.port,
        });
      }
    }
    return stateRecord(degraded({
      engine_state: probe.engine_state, reason_code: "engine_reuse_wait_timeout",
      message: `兼容引擎处于 ${probe.engine_state}，在 discovery_timeout_ms=${discoveryTimeoutMs} 内未恢复；不会另起第二个进程`,
    }));
  }

  // ---- no compatible engine: serialize with a per-data_root start lock ----
  fs.mkdirSync(path.dirname(paths.startupLockFile), { recursive: true });
  const discoveryDeadline = Date.now() + discoveryTimeoutMs;
  let lock = null;
  for (;;) {
    try {
      lock = acquireLock(paths.startupLockFile, 0, { pollMs: 10 });
      break;
    } catch (error) {
      if (error?.code !== "timeout") return stateRecord(degraded({ reason_code: "engine_start_failed", message: `启动锁获取失败（${error?.code || "IOError"}）` }));
      probe = await probeHealth({ portFile: paths.portFile, timeoutMs });
      if (probe.compatible && probe.ready) {
        return stateRecord({
          available: true, ready: true, degraded: false, reused: true, spawned: false,
          engine_state: probe.engine_state, warmup: probe.warmup, model_ready: probe.model_ready,
          reason_code: "ok", message: "其他启动者已拉起兼容引擎，已复用；未重复拉起", port: probe.port,
        });
      }
      if (Date.now() >= discoveryDeadline) {
        return stateRecord(degraded({ reason_code: "engine_start_timeout", message: `启动锁在 discovery_timeout_ms=${discoveryTimeoutMs} 内仍被占用且未发现兼容引擎；不会并发拉起第二个引擎` }));
      }
      await sleep(retryMs);
    }
  }
  try {
    probe = await probeHealth({ portFile: paths.portFile, timeoutMs });
    if (probe.compatible && probe.ready) {
      return stateRecord({
        available: true, ready: true, degraded: false, reused: true, spawned: false,
        engine_state: probe.engine_state, warmup: probe.warmup, model_ready: probe.model_ready,
        reason_code: "ok", message: "锁内双检发现兼容引擎，已复用", port: probe.port,
      });
    }
    let runtime;
    try {
      runtime = await ensureRuntimeInstalled({ manifestPath, runtimeDir: paths.runtimeDir, params });
    } catch (error) {
      const reason = error?.code === "RUNTIME_MANIFEST_PENDING" ? "runtime_manifest_pending"
        : error?.code === "RUNTIME_PLATFORM_UNSUPPORTED" ? "runtime_platform_unsupported" : "runtime_install_failed";
      return stateRecord(degraded({
        reason_code: reason,
        message: `便携运行时尚未就绪（${error?.code || "unknown"}）：${error?.message || ""}`,
      }));
    }
    // The runtime archive only carries the third-party Python environment. Copy the engine
    // sources bundled in this plugin package into <version>/engine_src/ before launch (atomic
    // staging swap, marker-based skip when already in sync, serialized per runtime version).
    try {
      syncEngineSource({
        packageRoot: paths.packageRoot,
        runtimeRoot: runtime.root,
        lockPath: path.join(paths.runtimeDir, ".knowu-locks", `engine-src.${runtime.version}.lock`),
        lockTimeoutMs: params.get("access.lock.timeout_ms"),
      });
    } catch (error) {
      return stateRecord(degraded({
        reason_code: "engine_source_sync_failed",
        message: `插件自带引擎源码同步失败（${error?.code || "IOError"}）：${error?.message || ""}`,
      }));
    }
    let config;
    try {
      config = writeAppConfig(paths);
    } catch (error) {
      return stateRecord(degraded({ reason_code: "engine_start_failed", message: `插件私有配置写入失败（${error?.code || "IOError"}）` }));
    }
    let child;
    let logFd = null;
    try {
      logFd = openEngineLog(engineLog);
      child = spawn(runtime.pythonExecutable, ["-m", "composition.engine_server", "--config", paths.appConfigFile], {
        cwd: runtime.root,
        env: {
          ...process.env,
          PYTHONUTF8: "1",
          KNOWU_DATA_ROOT: paths.dataRoot,
          KNOWU_PLUGIN_DIR: paths.pluginDataDir,
          KNOWU_MODEL_MANIFEST: path.join(paths.packageRoot, "model_manifest.json"),
        },
        stdio: ["ignore", logFd ?? "ignore", logFd ?? "ignore"],
        windowsHide: true,
      });
    } catch (error) {
      return stateRecord(degraded({
        reason_code: "engine_start_failed",
        message: `无法拉起引擎进程（${error?.code || "IOError"}）；引擎日志：${engineLog}`,
        ...(readEngineLogTail(engineLog) ? { engine_log_tail: readEngineLogTail(engineLog) } : {}),
      }));
    } finally {
      if (logFd !== null) {
        try { fs.closeSync(logFd); } catch { /* child keeps its inherited handle */ }
      }
    }
    let exited = null;
    child.on("exit", (code) => { exited = code ?? -1; });
    child.on("error", () => { exited = -1; });
    let attemptError = null;
    if (config && exited !== null) attemptError = `exit=${exited}`;
    const deadline = Date.now() + wakeTimeoutMs;
    for (;;) {
      probe = await probeHealth({ portFile: paths.portFile, timeoutMs });
      if (probe.compatible && probe.ready) {
        child.unref();
        return stateRecord({
          available: true, ready: true, degraded: false, reused: false, spawned: true,
          engine_state: probe.engine_state, warmup: probe.warmup, model_ready: probe.model_ready,
          reason_code: "ok", message: "已启动唯一引擎并通过健康握手", port: probe.port,
        });
      }
      if (exited !== null || attemptError) {
        const tail = readEngineLogTail(engineLog);
        return stateRecord(degraded({
          spawned: true,
          reason_code: "engine_start_failed",
          message: `新拉起的引擎进程在健康握手前退出（exit_code=${exited ?? attemptError}）；引擎日志：${engineLog}`,
          ...(tail ? { engine_log_tail: tail } : {}),
        }));
      }
      if (Date.now() >= deadline) {
        if (probe.compatible) {
          // The engine is listening and speaks protocol_version 1; only the model warmup is still
          // in progress (or degraded, e.g. auto-download disabled with no local model). Model
          // readiness must not block engine startup / keyword writes, so keep this engine and
          // report the truthful degraded state instead of killing it as a failed start.
          child.unref();
          return stateRecord(degraded({
            available: true,
            spawned: true,
            engine_state: probe.engine_state,
            warmup: probe.warmup,
            model_ready: probe.model_ready,
            reason_code: "engine_reuse_wait_timeout",
            message: `新拉起的引擎已通过健康握手（engine_state=${probe.engine_state}，warmup=${probe.warmup}），wake_timeout_ms=${wakeTimeoutMs} 内未进入 running；保留引擎运行并如实标为 degraded`,
            port: probe.port,
          }));
        }
        try { child.kill(); } catch { /* terminating our own child only */ }
        const tail = readEngineLogTail(engineLog);
        return stateRecord(degraded({
          spawned: true,
          reason_code: "engine_start_timeout",
          message: `新拉起的引擎在 wake_timeout_ms=${wakeTimeoutMs} 内未通过健康握手；已结束本次拉起的子进程；引擎日志：${engineLog}`,
          ...(tail ? { engine_log_tail: tail } : {}),
        }));
      }
      await sleep(retryMs);
    }
  } finally {
    lock.release();
  }
}

function processAlive(pid) {
  if (!Number.isInteger(pid) || pid <= 0) return false;
  try {
    process.kill(pid, 0);
  } catch (error) {
    return error?.code === "EPERM";
  }
  // A child that exited but has not been reaped by its parent stays visible to
  // kill(pid, 0) as a zombie on Linux. It is no longer running, and treating it
  // as alive makes a successful graceful stop report engine_stop_timeout.
  try {
    const stat = fs.readFileSync(`/proc/${pid}/stat`, "utf8");
    const closeParen = stat.lastIndexOf(")");
    const state = closeParen >= 0 ? stat[closeParen + 2] : "";
    if (state === "Z" || state === "X") return false;
  } catch { /* /proc is Linux-only; fall back to the signal probe */ }
  return true;
}

function sameProcessHealth(payload, record) {
  return Boolean(
    payload
      && typeof payload === "object"
      && payload.protocol_version === 1
      && Number(payload.pid) === record.pid
      && Number(payload.port) === record.port
      && typeof payload.engine_state === "string",
  );
}

async function fetchHealthAtPort(port, timeoutMs) {
  try {
    const response = await httpJson({ port, method: "GET", requestPath: "/health", timeoutMs });
    if (response.status !== 200 || !response.json || typeof response.json !== "object") return null;
    return response.json;
  } catch {
    return null;
  }
}

const waitSleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms));

async function waitForExit(pid, timeoutMs) {
  const deadline = Date.now() + timeoutMs;
  while (Date.now() < deadline) {
    if (!processAlive(pid)) return true;
    await waitSleep(Math.min(100, Math.max(1, deadline - Date.now())));
  }
  return !processAlive(pid);
}

function removeOwnedRuntimeFiles(paths, record) {
  try {
    const current = readEngineRuntimeRecord(engineRuntimeRecordPath(paths));
    if (current && current.pid === record.pid && current.port === record.port) {
      fs.rmSync(engineRuntimeRecordPath(paths), { force: true });
    }
  } catch { /* best effort */ }
  try {
    const request = JSON.parse(fs.readFileSync(engineStopRequestPath(paths), "utf8"));
    if (Number(request?.pid) === record.pid) fs.rmSync(engineStopRequestPath(paths), { force: true });
  } catch { /* missing or foreign request file is left untouched */ }
  try {
    const port = fs.readFileSync(paths.portFile, "utf8").trim();
    if (port === String(record.port)) fs.rmSync(paths.portFile, { force: true });
  } catch { /* best effort */ }
}

export async function engineStatus({ paths, timeoutMs = 2000 } = {}) {
  const record = readEngineRuntimeRecord(engineRuntimeRecordPath(paths));
  if (!record) {
    const probe = await probeHealth({ portFile: paths.portFile, timeoutMs });
    if (probe.compatible) {
      return {
        ok: true,
        operation: "engine.status",
        status: "running_unmanaged",
        message: "检测到兼容引擎，但没有 engine-runtime.json 进程记录；无法安全校验/停止（请重新加载插件或按旧方式确认进程）",
        port: probe.port,
        engine_state: probe.engine_state,
        warmup: probe.warmup,
        model_ready: probe.model_ready,
      };
    }
    return { ok: true, operation: "engine.status", status: "not_running", message: "引擎未运行", port: probe.port ?? null };
  }
  const alive = processAlive(record.pid);
  const health = await fetchHealthAtPort(record.port, timeoutMs);
  if (sameProcessHealth(health, record)) {
    return {
      ok: true,
      operation: "engine.status",
      status: "running",
      pid: record.pid,
      port: record.port,
      engine_state: health.engine_state,
      warmup: health.warmup,
      model_ready: Boolean(health.model_ready),
      started_at: record.started_at,
      engine_log: engineLogPath(paths),
    };
  }
  if (!alive) {
    return {
      ok: true,
      operation: "engine.status",
      status: "stale",
      pid: record.pid,
      port: record.port,
      message: "运行记录对应的引擎进程已不存在（残留记录）；可执行 stop 安全清理",
      engine_log: engineLogPath(paths),
    };
  }
  return {
    ok: false,
    operation: "engine.status",
    status: "unresponsive",
    pid: record.pid,
    port: record.port,
    reason_code: "engine_identity_mismatch",
    message: "引擎进程仍存活，但 /health 不可达或 pid/port 与 engine-runtime.json 不一致；为免误杀，不自动结束",
    engine_log: engineLogPath(paths),
  };
}

export async function stopEngine({ paths, timeoutMs = 5000, killTimeoutMs = 2000 } = {}) {
  const record = readEngineRuntimeRecord(engineRuntimeRecordPath(paths));
  if (!record) {
    const probe = await probeHealth({ portFile: paths.portFile, timeoutMs: Math.min(timeoutMs, 2000) });
    if (probe.compatible) {
      return {
        ok: false,
        operation: "engine.stop",
        status: "refused",
        reason_code: "engine_pid_unknown",
        message: "检测到兼容引擎但缺少 engine-runtime.json（旧版或非本插件启动），无法校验进程身份；请重新加载插件后再试，或按日志/端口人工确认进程",
        port: probe.port,
      };
    }
    return { ok: true, operation: "engine.stop", status: "not_running", message: "引擎未运行，无需停止" };
  }
  const health = await fetchHealthAtPort(record.port, Math.min(timeoutMs, 2000));
  const identityOk = sameProcessHealth(health, record);
  if (!identityOk) {
    if (!processAlive(record.pid)) {
      removeOwnedRuntimeFiles(paths, record);
      return {
        ok: true,
        operation: "engine.stop",
        status: "not_running",
        message: "引擎进程已不存在，已清理残留的 engine-runtime.json/端口文件",
        pid: record.pid,
        port: record.port,
      };
    }
    return {
      ok: false,
      operation: "engine.stop",
      status: "refused",
      reason_code: "engine_identity_mismatch",
      message: "引擎进程存活但 /health 的 pid/port 与 engine-runtime.json 不一致或不可达；为免误杀其它进程，已拒绝停止",
      pid: record.pid,
      port: record.port,
    };
  }

  // Preferred graceful stop: the engine polls this owner-only request file and
  // exits its own loop cleanly (works on Windows too, unlike POSIX signals).
  try {
    atomicWriteJson(engineStopRequestPath(paths), {
      schema_version: 1,
      pid: record.pid,
      requested_at: new Date().toISOString(),
    });
  } catch (error) {
    return {
      ok: false,
      operation: "engine.stop",
      status: "refused",
      reason_code: "engine_stop_request_failed",
      message: `无法写入停止请求文件（${error?.code || "IOError"}）`,
      pid: record.pid,
      port: record.port,
    };
  }
  let exited = await waitForExit(record.pid, timeoutMs);
  let forced = false;
  if (!exited) {
    // Re-check identity immediately before the OS-level fallback signal.
    const again = await fetchHealthAtPort(record.port, 1500);
    if (sameProcessHealth(again, record)) {
      try {
        process.kill(record.pid, "SIGTERM");
        forced = true;
      } catch { /* process may have exited between check and kill */ }
    }
    exited = await waitForExit(record.pid, killTimeoutMs);
  }
  if (!exited) {
    // The process is still alive (or the fallback signal could not be
    // delivered): keep engine-runtime.json and the port file so status still
    // reports the truth and a later `stop` can retry. Never delete records of
    // a live engine.
    return {
      ok: false,
      operation: "engine.stop",
      status: "timeout",
      reason_code: "engine_stop_timeout",
      message: "已发出停止请求，但引擎进程在等待时间内仍未退出；请查看 engine.log 后重试或由用户结束该进程",
      pid: record.pid,
      port: record.port,
      forced_signal_sent: forced,
      engine_log: engineLogPath(paths),
    };
  }
  removeOwnedRuntimeFiles(paths, record);
  return {
    ok: true,
    operation: "engine.stop",
    status: forced ? "stopped_forced" : "stopped",
    graceful: !forced,
    pid: record.pid,
    port: record.port,
    message: forced ? "停止请求超时后已按校验过的 pid 结束引擎进程" : "引擎已按停止请求优雅退出",
    engine_log: engineLogPath(paths),
  };
}

export async function callMcpTool({ portFile, sessionId, name, args, timeoutMs = 15000, requestId = 1, headers = {} }) {
  const port = readPortFile(portFile);
  const response = await httpJson({
    port,
    method: "POST",
    requestPath: "/mcp",
    timeoutMs,
    headers: { "x-knowu-mcp-session": sessionId, ...headers },
    payload: { jsonrpc: "2.0", id: requestId, method: "tools/call", params: { name, arguments: args } },
  });
  if (response.status !== 200 || !response.json) {
    throw Object.assign(new Error(`mcp http ${response.status}`), { code: "mcp_endpoint_unreachable" });
  }
  const rpc = response.json;
  if (rpc.error) throw Object.assign(new Error(rpc.error.message || "mcp rpc error"), { code: "mcp_handshake_failed" });
  const result = rpc.result || {};
  if (result.isError) {
    let parsed = null;
    try { parsed = JSON.parse(result.content?.[0]?.text || "null"); } catch { parsed = null; }
    const err = new Error(parsed?.error?.message || "mcp tool error");
    err.code = parsed?.error?.code || "mcp_tool_error";
    err.details = parsed?.error?.details || {};
    throw err;
  }
  let payload = null;
  try { payload = JSON.parse(result.content?.[0]?.text || "null"); } catch { payload = result.structuredContent ?? null; }
  return payload;
}

export function readInternalToken(tokenFile) {
  try {
    const token = fs.readFileSync(tokenFile, "utf8").trim();
    return token || null;
  } catch {
    return null;
  }
}

export async function listMcpTools({ portFile, sessionId, timeoutMs = 15000, headers = {} }) {
  const port = readPortFile(portFile);
  const response = await httpJson({
    port,
    method: "POST",
    requestPath: "/mcp",
    timeoutMs,
    headers: { "x-knowu-mcp-session": sessionId, ...headers },
    payload: { jsonrpc: "2.0", id: 1, method: "tools/list", params: {} },
  });
  if (response.status !== 200 || !response.json) {
    throw Object.assign(new Error(`mcp http ${response.status}`), { code: "mcp_endpoint_unreachable" });
  }
  const rpc = response.json;
  if (rpc.error) throw Object.assign(new Error(rpc.error.message || "mcp rpc error"), { code: "mcp_handshake_failed" });
  const tools = rpc.result?.tools;
  if (!Array.isArray(tools)) throw Object.assign(new Error("mcp tools/list invalid"), { code: "mcp_tools_invalid" });
  return tools;
}

export async function callInternalRetrievalQuery({ paths, params, sessionId, body, caller = null }) {
  const port = readPortFile(paths.portFile);
  let token;
  try {
    token = fs.readFileSync(paths.tokenFile, "utf8").trim();
  } catch {
    throw Object.assign(new Error("internal token missing"), { code: "internal_auth_missing" });
  }
  if (!token) throw Object.assign(new Error("internal token missing"), { code: "internal_auth_missing" });
  const headers = {
    "x-knowu-internal": token,
    "x-knowu-session": caller?.sessionId || sessionId,
    ...callerHeaders(caller, null),
  };
  const response = await httpJson({
    port,
    method: "POST",
    requestPath: "/internal/retrieval/query",
    timeoutMs: params.get("engine.request_timeout_ms"),
    headers,
    payload: body,
  });
  if (response.status !== 200 || !response.json?.ok) {
    const code = response.json?.error?.code || "engine_request_failed";
    throw Object.assign(new Error(response.json?.error?.message || `HTTP ${response.status}`), { code });
  }
  return response.json.data;
}

const INTERNAL_LOG_LAYER_PATHS = new Set([
  "/internal/log-layer/status",
  "/internal/log-layer/sync",
  "/internal/log-layer/purge-session",
]);

// Internal log-layer routes (status/sync/purge-session). Loopback only, internal
// file token in x-knowu-internal, timeout from engine.request_timeout_ms. Returns
// only the structured `data` payload; transport details never leak to callers
// and raw-original text is never logged here.
export async function callInternalLogLayer({ paths, params, requestPath, payload = {} }) {
  if (!INTERNAL_LOG_LAYER_PATHS.has(requestPath)) {
    throw Object.assign(new Error("unsupported internal log-layer route"), { code: "invalid_request_path" });
  }
  const port = readPortFile(paths.portFile);
  const token = readInternalToken(paths.tokenFile);
  if (!token) throw Object.assign(new Error("internal token missing"), { code: "internal_auth_missing" });
  const response = await httpJson({
    port,
    method: "POST",
    requestPath,
    timeoutMs: params.get("engine.request_timeout_ms"),
    headers: { "x-knowu-internal": token },
    payload,
  });
  if (response.status !== 200 || !response.json?.ok) {
    const code = response.json?.error?.code || "engine_request_failed";
    throw Object.assign(new Error(response.json?.error?.message || `HTTP ${response.status}`), {
      code,
      status: response.status,
      details: response.json?.error?.details || {},
    });
  }
  return response.json.data ?? null;
}

export async function callInternalModel({ paths, params, requestPath, payload = {} }) {
  const port = readPortFile(paths.portFile);
  let token;
  try {
    token = fs.readFileSync(paths.tokenFile, "utf8").trim();
  } catch {
    throw Object.assign(new Error("internal token missing"), { code: "internal_auth_missing" });
  }
  if (!token) throw Object.assign(new Error("internal token missing"), { code: "internal_auth_missing" });
  const response = await httpJson({
    port,
    method: "POST",
    requestPath,
    timeoutMs: params.get("engine.request_timeout_ms"),
    headers: { "x-knowu-internal": token },
    payload,
  });
  if (response.status !== 200 || !response.json?.ok) {
    const code = response.json?.error?.code || "engine_request_failed";
    throw Object.assign(new Error(response.json?.error?.message || `HTTP ${response.status}`), {
      code,
      details: response.json?.error?.details || {},
    });
  }
  return response.json.data;
}
