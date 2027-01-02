#!/usr/bin/env node
// KnowU MCP stdio light proxy (package-internal entry, zero npm dependencies).
// Protocol: JSON-RPC 2.0 lines on stdin/stdout, forwarded to the loopback /mcp
// endpoint resolved from --port-file. It NEVER starts an engine, never touches
// the database and never falls back to a fixed port.
import crypto from "node:crypto";
import fs from "node:fs";
import path from "node:path";
import readline from "node:readline";

import { createParams } from "../plugin/lib/params.mjs";
import { httpJson, readPortFile } from "../plugin/lib/engine-client.mjs";
import { encodeCallerContext } from "../plugin/lib/caller-context.mjs";
import { normalizeHostIdentity } from "../plugin/lib/host-identity.mjs";

const TRANSPORT_ERROR = -32000;

function stderrJson(error) {
  process.stderr.write(`${JSON.stringify({ error })}\n`);
}

function parseArgs(argv) {
  const args = { portFile: null, parameters: null, tokenFile: null };
  for (let i = 0; i < argv.length; i += 1) {
    const token = argv[i];
    if (token === "--port-file") args.portFile = argv[++i] || null;
    else if (token.startsWith("--port-file=")) args.portFile = token.slice("--port-file=".length);
    else if (token === "--parameters") args.parameters = argv[++i] || null;
    else if (token.startsWith("--parameters=")) args.parameters = token.slice("--parameters=".length);
    else if (token === "--token-file") args.tokenFile = argv[++i] || null;
    else if (token.startsWith("--token-file=")) args.tokenFile = token.slice("--token-file=".length);
  }
  return args;
}

function errorEnvelope(code, message, details) {
  return { error: { code, message, ...(details ? { details } : {}) } };
}

function transportFailure(message, failure) {
  if (!("id" in message)) return null;
  if (message.method === "tools/call") {
    const payload = errorEnvelope(failure.code, failure.message, failure.details);
    return {
      jsonrpc: "2.0",
      id: message.id,
      result: { isError: true, content: [{ type: "text", text: JSON.stringify(payload) }] },
    };
  }
  return {
    jsonrpc: "2.0",
    id: message.id,
    error: { code: TRANSPORT_ERROR, message: failure.code, data: errorEnvelope(failure.code, failure.message, failure.details) },
  };
}

function writeLine(stream, payload) {
  stream.write(`${JSON.stringify(payload)}\n`);
}

export function envCaller(env = process.env) {
  let roots = [];
  if (typeof env.KNOWU_CALLER_WORKSPACES === "string" && env.KNOWU_CALLER_WORKSPACES.trim()) {
    try {
      const parsed = JSON.parse(env.KNOWU_CALLER_WORKSPACES);
      if (Array.isArray(parsed)) roots = parsed.filter((item) => typeof item === "string" && item.trim());
    } catch { roots = []; }
  }
  if (roots.length === 0 && typeof env.KNOWU_CALLER_WORKSPACE === "string" && env.KNOWU_CALLER_WORKSPACE.trim()) {
    roots = [env.KNOWU_CALLER_WORKSPACE.trim()];
  }
  const sessionId = String(env.KNOWU_CALLER_SESSION || env.KNOWU_DSH_SERVER_SESSION || "").trim();
  const agentId = String(env.KNOWU_CALLER_AGENT || sessionId).trim();
  const current = typeof env.KNOWU_CALLER_CURRENT_WORKSPACE === "string" && env.KNOWU_CALLER_CURRENT_WORKSPACE.trim()
    ? env.KNOWU_CALLER_CURRENT_WORKSPACE.trim()
    : (roots.length === 1 ? roots[0] : null);
  if (!agentId || !sessionId || roots.length === 0) return null;
  const caller = { agentId, sessionId, workspaceRoots: roots, currentWorkspace: current };
  // Optional stable host identity for non-DSH MCP hosts: only when BOTH env
  // vars are well-formed. Never guessed from session/workspace/PID.
  const host = normalizeHostIdentity(env.KNOWU_CALLER_HOST_KIND, env.KNOWU_CALLER_HOST_INSTANCE);
  if (host) {
    caller.hostKind = host.hostKind;
    caller.hostInstance = host.hostInstance;
  }
  return caller;
}

function readToken(tokenFile) {
  try {
    const token = fs.readFileSync(tokenFile, "utf8").trim();
    return token || null;
  } catch {
    return null;
  }
}

export function createProxy({ portFile, parametersFile = null, tokenFile = null, caller = null }) {
  const params = parametersFile === null
    ? createParams()
    : createParams({ overridesFile: parametersFile });
  const callerContext = caller === null ? envCaller() : caller;
  const encodedCaller = callerContext ? encodeCallerContext(callerContext) : null;
  const resolvedTokenFile = tokenFile || path.join(path.dirname(portFile), "internal_token");
  let sessionId = callerContext?.sessionId || process.env.KNOWU_DSH_SERVER_SESSION || `mcp-${crypto.randomBytes(12).toString("hex")}`;
  let cached = null;

  function resolvePort({ invalidate = false } = {}) {
    if (invalidate) cached = null;
    const now = Date.now();
    const cacheTtlMs = params.get("engine.cache_ttl_ms");
    if (cached && now - cached.at < cacheTtlMs) return cached.port;
    const port = readPortFile(portFile); // uncached read on failure / expiry
    cached = { port, at: now };
    return port;
  }

  async function forward(message) {
    let lastError = null;
    const discoveryTimeoutMs = params.get("engine.discovery_timeout_ms");
    const deadline = Date.now() + discoveryTimeoutMs;
    for (let attempt = 0; ; attempt += 1) {
      let port;
      try {
        port = resolvePort({ invalidate: attempt > 0 });
      } catch (error) {
        lastError = { code: error?.code || "port_file_missing", message: "engine_port 不可用或非法；未回落固定端口，也不会启动引擎" };
        if (Date.now() >= deadline) break;
        const retryIntervalMs = params.get("engine.retry_interval_ms");
        await new Promise((resolve) => setTimeout(resolve, Math.min(retryIntervalMs, Math.max(1, deadline - Date.now()))));
        continue;
      }
      try {
        const token = readToken(resolvedTokenFile);
        const adapterHeaders = {};
        if (token) adapterHeaders["x-knowu-internal"] = token;
        if (encodedCaller) adapterHeaders["x-knowu-caller-context"] = encodedCaller;
        const connectTimeoutMs = params.get("engine.connect_timeout_ms");
        const requestTimeoutMs = params.get("engine.request_timeout_ms");
        const response = await httpJson({
          port,
          method: "POST",
          requestPath: "/mcp",
          payload: message,
          timeoutMs: Math.max(connectTimeoutMs, requestTimeoutMs),
          headers: { "x-knowu-mcp-session": sessionId, ...adapterHeaders },
        });
        const headerSession = response.headers?.["mcp-session-id"];
        if (typeof headerSession === "string" && headerSession) sessionId = headerSession;
        if (response.status === 200 && response.json) {
          return { response: response.json, requestId: message.id, hasId: "id" in message };
        }
        const payload = response.json || {};
        const error = payload.error && typeof payload.error === "object" ? payload.error : {};
        const code = String(error.code || "protocol_handshake_failed");
        const text = String(error.message || `/mcp 返回 HTTP ${response.status}`);
        return { failure: { code, message: text, details: { stage: "proxy_forward", http_status: response.status } }, hasId: "id" in message };
      } catch (error) {
        const code = error?.code === "timeout" ? "wake_timeout" : error?.code === "port_file_invalid" || error?.code === "port_file_missing" ? error.code : "connection_unavailable";
        lastError = { code, message: "无法连接本机回环引擎；已清空端口缓存并重新读取 engine_port" };
        if (Date.now() >= deadline) break;
        const retryIntervalMs = params.get("engine.retry_interval_ms");
        await new Promise((resolve) => setTimeout(resolve, Math.min(retryIntervalMs, Math.max(1, deadline - Date.now()))));
      }
    }
    return { failure: lastError || { code: "connection_unavailable", message: "引擎不可达" }, hasId: "id" in message };
  }

  return async function handleLine(line, stdout) {
    let message;
    try {
      message = JSON.parse(line);
    } catch {
      writeLine(stdout, { jsonrpc: "2.0", id: null, error: { code: -32700, message: "JSON 解析失败" } });
      return;
    }
    if (!message || typeof message !== "object" || Array.isArray(message)) {
      writeLine(stdout, { jsonrpc: "2.0", id: null, error: { code: -32600, message: "JSON-RPC 消息必须是对象" } });
      return;
    }
    const outcome = await forward(message);
    if (outcome.failure) {
      const failure = transportFailure(message, outcome.failure);
      if (failure) writeLine(stdout, failure);
      return;
    }
    if (!outcome.hasId) return;
    writeLine(stdout, outcome.response);
  };
}

async function main() {
  const args = parseArgs(process.argv.slice(2));
  if (!args.portFile) {
    stderrJson({ code: "port_file_required", message: "MCP stdio 轻代理必须显式传入 --port-file <engine_port 路径>；不会回落到任何固定端口" });
    process.exit(2);
  }
  let handleLine;
  try {
    handleLine = createProxy({ portFile: args.portFile, parametersFile: args.parameters, tokenFile: args.tokenFile });
  } catch (error) {
    stderrJson({ code: error?.code === "parameters_invalid" ? "parameters_invalid" : "proxy_startup_failed", message: error?.code === "parameters_invalid" ? "无法加载参数覆盖文件" : `代理启动失败（${error?.code || "IOError"}）` });
    process.exit(2);
  }
  const rl = readline.createInterface({ input: process.stdin, crlfDelay: Infinity });
  for await (const rawLine of rl) {
    const line = rawLine.trim();
    if (!line) continue;
    await handleLine(line, process.stdout);
  }
}

const invokedDirectly = process.argv[1] && fs.realpathSync(process.argv[1]) === fs.realpathSync(new URL(import.meta.url));
if (invokedDirectly) {
  main().catch((error) => {
    stderrJson({ code: "proxy_failed", message: `代理异常退出（${error?.code || "IOError"}）` });
    process.exit(2);
  });
}
