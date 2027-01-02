// Minimal access selfcheck: plugin_loaded + mcp_endpoint + memory_roundtrip +
// managed_block (read-only AGENTS.md integration check).
// Distinct from the runtime selfcheck.json; writes access-selfcheck.json.
import { spawn } from "node:child_process";
import fs from "node:fs";
import path from "node:path";

import { renderStableCore } from "../generated/stable-core.mjs";
import { atomicWriteJson, sha256Hex } from "./fs-atomic.mjs";
import { isKnowuPluginInstalled, readProfile } from "./host-config.mjs";
import { inspectManagedBlockFile, managedBlockPath } from "./managed-block.mjs";
import { normalizeWorkspacePath } from "./paths.mjs";

const CONTRACT_VERSION = "KU-PLUGIN-CONTRACT-v5.0.0-1";
const REQUIRED_TOOLS = ["query_memory", "read_memory", "save_memory", "memory_status", "list_scenes"];

function iso() {
  return new Date().toISOString();
}

function check(id, status, reasonCode, message, hint, startedAt) {
  return {
    id,
    status,
    checked_at: iso(),
    duration_ms: Math.max(0, Math.round(Date.now() - startedAt)),
    reason_code: reasonCode,
    message,
    hint: status === "ok" ? "" : hint,
  };
}

class McpStdioClient {
  constructor(command, args, env, defaultTimeoutMs) {
    this.defaultTimeoutMs = defaultTimeoutMs;
    this.nextId = 1;
    this.pending = new Map();
    this.buffer = "";
    this.stderr = "";
    this.child = spawn(command, args, { env, stdio: ["pipe", "pipe", "pipe"], windowsHide: true });
    this.exited = null;
    this.child.on("exit", (code) => {
      this.exited = code ?? -1;
      for (const [, pending] of this.pending) pending.reject(Object.assign(new Error("mcp process exited"), { code: "mcp_endpoint_unreachable" }));
      this.pending.clear();
    });
    this.child.on("error", (error) => {
      this.exited = -1;
      for (const [, pending] of this.pending) pending.reject(error);
      this.pending.clear();
    });
    this.child.stdout.on("data", (chunk) => this.onData(chunk));
    this.child.stderr.on("data", (chunk) => { if (this.stderr.length < 2048) this.stderr += chunk.toString("utf8"); });
  }

  onData(chunk) {
    this.buffer += chunk.toString("utf8");
    let idx = this.buffer.indexOf("\n");
    while (idx >= 0) {
      const line = this.buffer.slice(0, idx).trim();
      this.buffer = this.buffer.slice(idx + 1);
      if (line) {
        try {
          const message = JSON.parse(line);
          if (message && "id" in message && this.pending.has(message.id)) {
            const pending = this.pending.get(message.id);
            this.pending.delete(message.id);
            clearTimeout(pending.timer);
            pending.resolve(message);
          }
        } catch { /* ignore non-JSON stdout lines */ }
      }
      idx = this.buffer.indexOf("\n");
    }
  }

  write(message) {
    this.child.stdin.write(`${JSON.stringify(message)}\n`);
  }

  notify(method, params) {
    this.write({ jsonrpc: "2.0", method, ...(params ? { params } : {}) });
  }

  request(method, params, timeoutMs = this.defaultTimeoutMs) {
    if (this.exited !== null) return Promise.reject(Object.assign(new Error("mcp endpoint unavailable"), { code: "mcp_endpoint_unreachable" }));
    const id = this.nextId;
    this.nextId += 1;
    return new Promise((resolve, reject) => {
      const timer = setTimeout(() => {
        this.pending.delete(id);
        reject(Object.assign(new Error(`timeout waiting for ${method}`), { code: "timeout" }));
      }, timeoutMs);
      this.pending.set(id, { resolve, reject, timer });
      try {
        this.write({ jsonrpc: "2.0", id, method, ...(params ? { params } : {}) });
      } catch (error) {
        this.pending.delete(id);
        clearTimeout(timer);
        reject(error);
      }
    });
  }

  async callTool(name, args, timeoutMs = this.defaultTimeoutMs) {
    const rpc = await this.request("tools/call", { name, arguments: args }, timeoutMs);
    if (rpc.error) {
      const code = rpc.error.data?.error?.code || "mcp_tool_error";
      throw Object.assign(new Error(rpc.error.message || "mcp error"), { code });
    }
    const result = rpc.result || {};
    let payload = null;
    const text = result.content?.[0]?.text;
    if (typeof text === "string") {
      try { payload = JSON.parse(text); } catch { payload = null; }
    }
    if (result.isError) {
      const err = new Error(payload?.error?.message || "mcp tool error");
      err.code = payload?.error?.code || "mcp_tool_error";
      err.details = payload?.error?.details || {};
      throw err;
    }
    return payload ?? result.structuredContent ?? {};
  }

  close() {
    try { this.child.stdin.end(); } catch { /* ignore */ }
    try { this.child.kill(); } catch { /* ignore */ }
  }
}

async function withTimeout(promise, timeoutMs, code) {
  let timer;
  try {
    return await Promise.race([
      promise,
      new Promise((_, reject) => {
        timer = setTimeout(() => reject(Object.assign(new Error(`${code} timeout`), { code })), timeoutMs);
      }),
    ]);
  } finally {
    clearTimeout(timer);
  }
}

function pluginLoadedCheck(paths, pluginVersion, startedAt, packageVersion) {
  const state = readPluginState(paths);
  if (!state.present) {
    return { check: check("plugin_loaded", "degraded", "plugin_not_loaded", "未发现宿主运行态插件激活标记（包已安装不代表已加载）", "安装并在 DSH 中启用 dsh-knowu 插件，确认宿主完成加载后重新运行自检", startedAt), loaded: false };
  }
  if (state.plugin !== "dsh-knowu" || state.plugin_version !== packageVersion) {
    return { check: check("plugin_loaded", "degraded", "plugin_state_stale", "插件激活标记的版本与当前安装包不一致或不属于 dsh-knowu", "重新加载当前版本的 dsh-knowu 插件后重试", startedAt), loaded: false };
  }
  const pid = Number(state.host_pid);
  let alive = false;
  if (Number.isInteger(pid) && pid > 0) {
    try { process.kill(pid, 0); alive = true; } catch (error) { alive = error?.code === "EPERM"; }
  }
  const heartbeatAgeMs = Date.now() - Date.parse(state.heartbeat_at || state.activated_at || 0);
  const freshWindowMs = Math.max(30000, Number(state.heartbeat_interval_ms || 5000) * 4);
  if (state.state !== "active" || !alive || !(heartbeatAgeMs >= 0 && heartbeatAgeMs <= freshWindowMs)) {
    return { check: check("plugin_loaded", "degraded", "plugin_state_stale", "插件激活标记已过期（宿主实例不再存活、状态非 active 或心跳超时）", "确认 DSH 正在运行且 dsh-knowu 插件处于启用状态；必要时重新加载插件", startedAt), loaded: false };
  }
  return { check: check("plugin_loaded", "ok", "ok", "宿主运行态激活标记有效且版本/实例一致", "", startedAt), loaded: true };
}

export function readPluginState(paths) {
  try {
    const doc = JSON.parse(fs.readFileSync(paths.pluginStateFile, "utf8"));
    if (doc && typeof doc === "object") {
      const pid = Number(String(doc.host_instance_id || "").replace(/^dsh-/, "")) || Number(doc.host_pid);
      return { present: true, ...doc, host_pid: pid };
    }
  } catch { /* missing or corrupt marker */ }
  return { present: false };
}

export async function runAccessSelfcheck({ paths, params, packageRoot, pluginVersion, proxyPath, timeoutMs }) {
  const checks = [];
  const reasons = [];
  const stepTimeout = timeoutMs ?? params.get("selfcheck.step_timeout_ms");
  const packageJson = JSON.parse(fs.readFileSync(path.join(packageRoot, "package.json"), "utf8"));
  const installedVersion = packageJson.version || pluginVersion || "0.0.0";
  let installed = false;
  try {
    const profile = readProfile(paths.profileDir);
    installed = isKnowuPluginInstalled(profile);
  } catch {
    installed = false;
  }
  const result = {
    schema_version: 1,
    contract_version: CONTRACT_VERSION,
    checked_at: iso(),
    status: "absent",
    checks,
    reasons,
    plugin: { name: "dsh-knowu", version: installedVersion, installed, loaded: false },
    mcp: { endpoint: "stdio:knowu", transport: "stdio" },
    memory: { scene_id: params.get("selfcheck.rw_scene_id"), node_id: null, probe_id: null, wrote: false, read_back: false },
  };
  if (!installed) {
    const now = Date.now();
    checks.push(check("plugin_loaded", "absent", "plugin_not_installed", "dsh-knowu 插件未在 DSH profile 中安装", "安装 dsh-knowu 插件并在 DSH 中启用", now));
    checks.push(check("mcp_endpoint", "skipped", "blocked_by_plugin_not_installed", "插件未安装，未启动 MCP 端点检查", "先安装 dsh-knowu 插件", now));
    checks.push(check("memory_roundtrip", "skipped", "blocked_by_plugin_not_installed", "插件未安装，未执行记忆读写探针", "先安装 dsh-knowu 插件", now));
    checks.push(check("managed_block", "skipped", "blocked_by_plugin_not_installed", "插件未安装，未检查 AGENTS.md 提示词托管块", "先安装 dsh-knowu 插件", now));
    reasons.push({ code: "plugin_not_installed", message: "dsh-knowu 插件未安装", hint: "安装 dsh-knowu 插件并在 DSH 中启用" });
    return result;
  }

  // ---- plugin_loaded (host runtime activation marker) ----
  const loadedStart = Date.now();
  const loadedResult = pluginLoadedCheck(paths, installedVersion, loadedStart, installedVersion);
  checks.push(loadedResult.check);
  result.plugin.loaded = loadedResult.loaded;
  if (loadedResult.check.status !== "ok") {
    reasons.push({ code: loadedResult.check.reason_code, message: loadedResult.check.message, hint: loadedResult.check.hint });
  }

  // ---- mcp_endpoint (spawn the bundle-declared stdio proxy) ----
  const mcpStart = Date.now();
  let client = null;
  let endpointOk = false;
  try {
    const probeWorkspace = probeWorkspacePath(paths, params.get("selfcheck.rw_scene_id"));
    const env = {
      ...process.env,
      ELECTRON_RUN_AS_NODE: "1",
      KNOWU_DSH_SERVER_SESSION: paths.serverSessionId,
      KNOWU_CALLER_AGENT: "knowu-selfcheck",
      KNOWU_CALLER_SESSION: "knowu-selfcheck",
      KNOWU_CALLER_WORKSPACE: probeWorkspace,
      KNOWU_CALLER_CURRENT_WORKSPACE: probeWorkspace,
    };
    client = new McpStdioClient(process.execPath, [proxyPath, "--port-file", paths.portFile], env, stepTimeout);
    const init = await withTimeout(
      client.request("initialize", {
        protocolVersion: "2025-06-18",
        capabilities: {},
        clientInfo: { name: "dsh-knowu-access-selfcheck", version: installedVersion },
      }, stepTimeout),
      stepTimeout + 250,
      "mcp_handshake_failed",
    );
    if (init.error || !init.result || typeof init.result.instructions !== "string") {
      throw Object.assign(new Error("initialize response missing result"), { code: "mcp_handshake_failed" });
    }
    // Compare against the currently effective parameter source (including the
    // hot note_taking.* overrides persisted by settings_*), not the default
    // render constant; otherwise any legitimate hot-parameter change would
    // permanently mark selfcheck degraded.
    const expectedCore = renderStableCore(params, { silent: true });
    const expectedSha = sha256Hex(Buffer.from(expectedCore, "utf8"));
    if (sha256Hex(Buffer.from(init.result.instructions, "utf8")) !== expectedSha) {
      throw Object.assign(new Error("MCP instructions drift from the CT-3 stable core rendered with effective parameters"), { code: "mcp_handshake_failed" });
    }
    client.notify("notifications/initialized", {});
    const listed = await withTimeout(client.request("tools/list", {}, stepTimeout), stepTimeout + 250, "mcp_handshake_failed");
    if (listed.error || !Array.isArray(listed.result?.tools)) {
      throw Object.assign(new Error("tools/list failed"), { code: "mcp_handshake_failed" });
    }
    const names = new Set(listed.result.tools.map((tool) => tool.name));
    const missing = REQUIRED_TOOLS.filter((name) => !names.has(name));
    if (missing.length) {
      throw Object.assign(new Error(`missing tools: ${missing.join(",")}`), { code: "tool_missing", details: { missing } });
    }
    checks.push(check("mcp_endpoint", "ok", "ok", `MCP stdio 轻代理握手成功，工具数 ${names.size}，必需工具齐全`, "", mcpStart));
    endpointOk = true;
  } catch (error) {
    const code = ["mcp_endpoint_unreachable", "mcp_handshake_failed", "tool_missing"].includes(error?.code) ? error.code : "mcp_endpoint_unreachable";
    const message = code === "tool_missing" ? "MCP 工具面缺少必需工具" : code === "mcp_handshake_failed" ? "MCP initialize/tools/list 握手失败或 instructions 与当前有效参数渲染的 CT-3 不一致" : "MCP 端点不可达（端口文件缺失/引擎未启动/代理启动失败）";
    const hint = code === "tool_missing" ? "检查引擎健康与工具面快照，重新启动引擎后重试" : "先确认引擎已启动（engine_port 与 /health 可用）并完成最小接入 apply，再重试自检";
    checks.push(check("mcp_endpoint", "degraded", code, message, hint, mcpStart));
    reasons.push({ code, message, hint });
  }

  // ---- memory_roundtrip (through the same MCP endpoint) ----
  const memStart = Date.now();
  const rwSceneName = params.get("selfcheck.rw_scene_id");
  if (!endpointOk) {
    checks.push(check("memory_roundtrip", "skipped", "blocked_by_mcp", "MCP 端点不可用，跳过记忆读写探针", "先修复 mcp_endpoint 检查失败的原因", memStart));
    reasons.push({ code: "blocked_by_mcp", message: "MCP 端点不可用，跳过记忆读写探针", hint: "先修复 mcp_endpoint 检查失败的原因" });
  } else {
    try {
      const unsafe = isProbeSceneUnsafe(paths, rwSceneName);
      if (unsafe) throw Object.assign(new Error("probe scene equals a user workspace-bound scene"), { code: "probe_scene_unsafe" });
      const probeWorkspace = probeWorkspacePath(paths, rwSceneName);
      fs.mkdirSync(probeWorkspace, { recursive: true });
      const probeId = `probe-${Date.now()}-${Math.random().toString(16).slice(2, 10)}`;
      const title = `自检探针-${probeId.slice(-8)}`;
      const content = `KnowU 自检探针对照内容 ${probeId}`;
      const ledgerLine = `${JSON.stringify({ probe_id: probeId, scene_id: rwSceneName, workspace_path: probeWorkspace, title, content, created_at: iso() })}\n`;
      let lineNumber = 1;
      try {
        const existing = fs.existsSync(paths.probeLedgerFile) ? fs.readFileSync(paths.probeLedgerFile, "utf8") : "";
        lineNumber = existing ? existing.split("\n").filter((line) => line.trim()).length + 1 : 1;
        fs.mkdirSync(path.dirname(paths.probeLedgerFile), { recursive: true });
        const fd = fs.openSync(paths.probeLedgerFile, "a");
        fs.writeSync(fd, ledgerLine, null, "utf8");
        fs.fsyncSync(fd);
        fs.closeSync(fd);
      } catch {
        throw Object.assign(new Error("probe ledger append failed"), { code: "probe_write_failed" });
      }
      result.memory.probe_id = probeId;
      const sourceRef = `connect/selfcheck-probes.jsonl:${lineNumber}`;
      let saved;
      try {
        // The synthetic probe is an explicit maintenance write, not a proactive
        // agent note: declare user_direct so note_taking.enabled=false /
        // explicit_only hot settings never make the access selfcheck fail.
        saved = await withTimeout(client.callTool("save_memory", { content, title, source_ref: sourceRef, source: "user_direct" }, stepTimeout), stepTimeout + 250, "probe_timeout");
      } catch (error) {
        if (error?.code === "probe_timeout" || error?.code === "timeout") throw Object.assign(error, { code: "probe_timeout" });
        throw Object.assign(new Error(`save_memory failed: ${error?.code || "error"}`), { code: "probe_write_failed" });
      }
      const nodeId = saved?.node_id || saved?.card_id;
      if (!nodeId) throw Object.assign(new Error("save_memory returned no node id"), { code: "probe_write_failed" });
      result.memory.scene_id = saved?.scene_id || rwSceneName;
      result.memory.node_id = nodeId;
      result.memory.wrote = true;
      let readBack;
      try {
        readBack = await withTimeout(client.callTool("read_memory", { card_id: nodeId }, stepTimeout), stepTimeout + 250, "probe_timeout");
      } catch (error) {
        if (error?.code === "probe_timeout" || error?.code === "timeout") throw Object.assign(error, { code: "probe_timeout" });
        throw Object.assign(new Error(`read_memory failed: ${error?.code || "error"}`), { code: "probe_readback_mismatch" });
      }
      const readId = readBack?.node_id || readBack?.card_id;
      if (readId !== nodeId || readBack?.title !== title || readBack?.content !== content) {
        throw Object.assign(new Error("read_memory content/title/id mismatch"), { code: "probe_readback_mismatch" });
      }
      result.memory.read_back = true;
      checks.push(check("memory_roundtrip", "ok", "ok", "经同一 MCP 端点完成 save_memory → read_memory 读回一致（专用自检场景）", "", memStart));
    } catch (error) {
      const code = ["probe_scene_unsafe", "probe_write_failed", "probe_readback_mismatch", "probe_timeout"].includes(error?.code) ? error.code : "probe_write_failed";
      const map = {
        probe_scene_unsafe: ["自检探针场景与用户工作区绑定场景冲突，拒绝写入", "改用外置 selfcheck.rw_scene_id 指定未绑定的专用场景"],
        probe_write_failed: ["自检探针写入失败（create_scene/save_memory 或探针账本追加失败）", "检查引擎健康、MCP 工具面与数据目录写权限后重试"],
        probe_readback_mismatch: ["自检探针 read_memory 读回与写入内容/标题/节点 id 不一致", "检查引擎读写链路与检索索引后重试"],
        probe_timeout: ["自检探针在 selfcheck.step_timeout_ms 内超时", "检查引擎负载与端口文件后重试"],
      };
      const [message, hint] = map[code];
      checks.push(check("memory_roundtrip", "degraded", code, message, hint, memStart));
      reasons.push({ code, message, hint });
    }
  }
  if (client) client.close();

  // ---- managed_block (read-only AGENTS.md inspection) ----
  // Independent of the previous checks and of apply-receipt.json: acceptance is
  // the effective managed block in {DSH_HOME}/AGENTS.md rendered from the same
  // effective `params` used by the MCP instructions check above. Never creates,
  // refreshes, repairs, or writes backups.
  const blockStart = Date.now();
  try {
    const classification = inspectManagedBlockFile(managedBlockPath(paths), params);
    if (classification.status === "ok") {
      checks.push(check("managed_block", "ok", "ok", classification.message, "", blockStart));
    } else {
      checks.push(check("managed_block", "degraded", classification.reason_code, classification.message, classification.hint, blockStart));
      reasons.push({ code: classification.reason_code, message: classification.message, hint: classification.hint });
    }
  } catch (error) {
    const code = error?.code === "prompt_file_unreadable" ? "prompt_file_unreadable" : "managed_block_stale";
    const message = code === "prompt_file_unreadable"
      ? "目标 AGENTS.md 不是合法 UTF-8 或不可读"
      : "无法确认 AGENTS.md 托管块与当前有效参数一致";
    const hint = code === "prompt_file_unreadable"
      ? "检查 AGENTS.md 的编码（需合法 UTF-8）、权限与读取条件；修复前不要覆盖该文件"
      : "检查参数文件是否合法并重试自检；若托管块缺失或异常，请先征得用户明确同意后按安装文档处理";
    checks.push(check("managed_block", "degraded", code, message, hint, blockStart));
    reasons.push({ code, message, hint });
  }
  const allOk = checks.length === 4 && checks.every((item) => item.status === "ok");
  result.status = allOk ? "ok" : "degraded";
  result.checked_at = iso();
  result.checks = checks;
  result.reasons = reasons;
  return result;
}

function probeWorkspacePath(paths, sceneName) {
  const override = process.env.KNOWU_SELFCHECK_WORKSPACE;
  if (override && String(override).trim()) return path.resolve(String(override).trim());
  return path.join(paths.dataRoot, "connect", "scenes", String(sceneName));
}

function isProbeSceneUnsafe(paths, sceneName) {
  if (process.env.KNOWU_USER_SCENE_ID && process.env.KNOWU_USER_SCENE_ID === sceneName) return true;
  try {
    const mapping = JSON.parse(fs.readFileSync(paths.workspaceScenesFile, "utf8"));
    const scenes = Object.values(mapping?.scenes || mapping || {}).map((value) => String(value));
    if (scenes.includes(sceneName)) return true;
    const workspace = mapping?.workspace_scenes;
    if (Array.isArray(workspace) && workspace.includes(sceneName)) return true;
  } catch { /* no mapping yet */ }
  return false;
}

export function writeAccessSelfcheck(paths, result) {
  try {
    fs.mkdirSync(path.dirname(paths.accessSelfcheckFile), { recursive: true });
    atomicWriteJson(paths.accessSelfcheckFile, result);
    return true;
  } catch {
    return false;
  }
}
