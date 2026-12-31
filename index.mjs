// dsh-knowu DSH host plugin entry.
// Responsibilities: host lifecycle marker, single-instance engine probe/reuse,
// loop-injection hook (agent/pre-step, same-step append, no extra model round),
// and the official-session-data bridge used by the engine's HostOriginalReader.
import crypto from "node:crypto";
import fs from "node:fs";
import path from "node:path";

import { atomicWriteJson } from "./plugin/lib/fs-atomic.mjs";
import { createParams } from "./plugin/lib/params.mjs";
import { PACKAGE_ROOT, resolvePaths } from "./plugin/lib/paths.mjs";
import { ensureEngine } from "./plugin/lib/engine-client.mjs";
import { createManagedBlockRefresher } from "./plugin/lib/managed-block-refresh.mjs";
import { createInjectionController } from "./plugin/lib/injection.mjs";
import { startHostReader } from "./plugin/lib/host-reader.mjs";
import { createToolBridge } from "./plugin/lib/tool-bridge.mjs";

export const name = "dsh-knowu";

// Injection is a best-effort enhancement appended to a user turn. DSH awaits
// the whole agent/pre-step waterfall before it checks the turn's abort signal,
// so this hook must never wait on a slow or wedged engine: a pending engine
// bootstrap is skipped immediately and a live injection request gets a small
// bounded budget that is abandoned on abort (the stop button must stay usable).
const INJECTION_STEP_WAIT_MS = 2000;

function waitForStepPromise(promise, signal, timeoutMs) {
  return new Promise((resolve, reject) => {
    let settled = false;
    let timer = null;
    const finish = (settle, value) => {
      if (settled) return;
      settled = true;
      if (timer) clearTimeout(timer);
      try { signal?.removeEventListener?.("abort", onAbort); } catch { /* non-EventTarget test signals */ }
      settle(value);
    };
    const onAbort = () => finish(reject, Object.assign(new Error("pre-step wait aborted"), { code: "aborted" }));
    if (signal?.aborted) {
      onAbort();
      return;
    }
    try { signal?.addEventListener?.("abort", onAbort, { once: true }); } catch { /* non-EventTarget test signals */ }
    timer = setTimeout(
      () => finish(reject, Object.assign(new Error("pre-step injection budget exceeded"), { code: "timeout" })),
      Math.max(1, Number(timeoutMs) || INJECTION_STEP_WAIT_MS),
    );
    Promise.resolve(promise).then(
      (value) => finish(resolve, value),
      (error) => finish(reject, error),
    );
  });
}

function packageVersion() {
  try {
    return JSON.parse(fs.readFileSync(path.join(PACKAGE_ROOT, "package.json"), "utf8")).version || "0.0.0";
  } catch {
    return "0.0.0";
  }
}

function messageText(message) {
  const content = message?.content;
  if (!Array.isArray(content)) return "";
  return content
    .filter((block) => block && block.type === "text" && typeof block.text === "string" && !String(block.text).startsWith("<!-- knowu:"))
    .map((block) => block.text)
    .join("\n")
    .trim();
}

export function latestUserText(messages) {
  if (!Array.isArray(messages)) return "";
  for (let i = messages.length - 1; i >= 0; i -= 1) {
    const message = messages[i];
    if (!message || message.role !== "user") continue;
    const sourceKind = String(message?.source?.kind || "");
    // DSH also delivers role=user context/receipt messages (runtime-context,
    // time-context, agent-instructions, subagent-settled, agent-message, ...).
    // KU-PRD-C-5931 seeds from the latest actual user message: GUI/user-rpc
    // input has source kind "user"; scheduled reminders can also be schedule
    // change notices, so they are not user messages.
    if (sourceKind !== "user") continue;
    const text = messageText(message);
    if (text) return text;
  }
  return "";
}

function sessionCwd(ctx, sessionId) {
  try {
    const sessions = ctx.get?.("sessions");
    const session = sessions?.get?.(sessionId);
    if (session?.header?.cwd) return session.header.cwd;
    const workingDirectory = ctx.get?.("workingDirectory");
    if (session && workingDirectory?.get) {
      const cwd = workingDirectory.get(session);
      if (cwd) return cwd;
    }
    const agents = ctx.get?.("agents");
    const agent = agents?.get?.(sessionId);
    if (agent?.ctx) {
      const cwd = workingDirectory?.get?.(agent);
      if (cwd) return cwd;
    }
  } catch { /* host facts unavailable; injection is skipped, never guessed */ }
  return "";
}

function pluginMessage(text) {
  return {
    id: `knowu-${Date.now()}-${crypto.randomBytes(4).toString("hex")}`,
    role: "user",
    content: [{ type: "text", text }],
    source: { kind: "plugin:dsh-knowu", form: "instructions" },
  };
}

export function apply(ctx, config = {}) {
  let params = createParams();
  let paths = resolvePaths({
    params,
    dshHome: config.dshHome,
    profileDir: config.profileDir,
    dataRoot: config.dataRoot,
    pluginDataDir: config.pluginDataDir,
  });
  // settings_* persist overrides into {pluginDir}/config/parameters.json; the
  // plugin-side hot path must read that same file even when the host exported
  // no KNOWU_PARAMETERS_FILE. createParams() itself now defaults to this file;
  // an explicit override still wins and the re-resolve keeps path parameters hot.
  if (!process.env.KNOWU_PARAMETERS_FILE && (!params.file || path.resolve(params.file) !== paths.parametersFile)) {
    // config.pluginDataDir may point at a plugin directory other than the env default.
    params = createParams({ defaultFile: paths.parametersFile });
    paths = resolvePaths({
      params,
      dshHome: config.dshHome,
      profileDir: config.profileDir,
      dataRoot: config.dataRoot,
      pluginDataDir: config.pluginDataDir,
    });
  }
  const version = packageVersion();
  const heartbeatIntervalMs = 5000;
  let disposed = false;
  let reader = null;
  let enginePromise = null;
  let toolBridge = null;
  const turnBySession = new Map();
  const injection = createInjectionController({ paths, params, dependencies: { atomicWriteJson } });
  const managedBlockRefresher = createManagedBlockRefresher({ paths });
  const refreshManagedBlockSafely = ({ force = false } = {}) => {
    try {
      return managedBlockRefresher.refresh({ force });
    } catch {
      return null; // refresh failures preserve the old block and never break the host
    }
  };

  const writeState = (state) => {
    try {
      atomicWriteJson(paths.pluginStateFile, {
        plugin: "dsh-knowu",
        plugin_version: version,
        host_instance_id: paths.hostInstanceId,
        host_pid: process.pid,
        instance: paths.serverSessionId,
        state,
        activated_at: state === "active" ? new Date().toISOString() : (lastActivatedAt || new Date().toISOString()),
        heartbeat_at: new Date().toISOString(),
        heartbeat_interval_ms: heartbeatIntervalMs,
      });
      if (state === "active") lastActivatedAt = new Date().toISOString();
    } catch { /* marker failure only degrades selfcheck, never crashes the host */ }
  };
  let lastActivatedAt = null;
  writeState("active");
  const heartbeat = setInterval(() => { if (!disposed) writeState("active"); }, heartbeatIntervalMs);
  if (typeof heartbeat.unref === "function") heartbeat.unref();
  // Plugin load/startup: refresh an existing managed block asynchronously from
  // the current external parameter overrides; missing/unchanged blocks are no-ops.
  queueMicrotask(() => { if (!disposed) refreshManagedBlockSafely(); });

  ctx.effect(() => () => {
    disposed = true;
    clearInterval(heartbeat);
    writeState("stopped");
    try { reader?.close?.(); } catch { /* ignore */ }
    try { toolBridge?.dispose?.(); } catch { /* ignore */ }
  });

  startHostReader({ ctx, paths }).then((handle) => {
    if (disposed) {
      try { handle.close(); } catch { /* ignore */ }
    } else {
      reader = handle;
    }
  }).catch(() => { reader = null; });

  enginePromise = ensureEngine({
    paths,
    params,
    manifestPath: config.runtimeManifest || path.join(PACKAGE_ROOT, "config", "runtime_manifest.json"),
  }).catch(() => null);
  if (enginePromise && typeof enginePromise.catch === "function") enginePromise.catch(() => null);

  // DSH's stock MCP client shares one stdio process and forwards no per-call
  // session/agent identity. Register the same MCP catalog as host tools so each
  // call can carry trusted caller context derived from exec.agent.
  toolBridge = createToolBridge({
    ctx,
    paths,
    params,
    sessionId: paths.serverSessionId,
    resolveCwd: (sessionId) => sessionCwd(ctx, sessionId),
    resolveTurn: (sessionId) => turnBySession.get(String(sessionId)) ?? null,
  });
  toolBridge.ensureRegistered(enginePromise).catch(() => false);

  // A new entered agent/session is ready for initialization here; the event is
  // awaited before creation resolves, so refreshing the existing managed block
  // now makes a next-session change visible before queued input is admitted.
  // The refresher is idempotent and never creates/repairs a block or throws.
  ctx.on("agent/created", () => {
    if (!disposed) refreshManagedBlockSafely({ force: true });
  });

  // Same-step dynamic suffix via the official agent/pre-step waterfall. The
  // stable core prefix comes from MCP instructions + the AGENTS.md managed block;
  // the block is refreshed only at boundaries (startup/session creation/turn
  // start with unchanged-content no-op, never per-step rewrites).
  const onPreStep = async (payload, next) => {
    if (Number(payload?.step || 0) === 1 && !payload?.signal?.aborted) {
      // Turn-start change detection for an already-open session (microtask:
      // refresh must not delay or block the model step; no-op when bytes match).
      queueMicrotask(() => { if (!disposed) refreshManagedBlockSafely(); });
    }
    const decision = await next();
    try {
      if (!decision || decision.kind === "reject") return decision;
      if (Number(payload?.step || 0) !== 1) return decision;
      if (payload?.signal?.aborted) return decision;
      const sessionId = String(payload?.agent?.id || "");
      if (!sessionId) return decision;
      if (Number(payload?.step || 0) === 1) {
        turnBySession.set(sessionId, Number(payload?.turn || 0));
      }
      const seed = latestUserText(decision.messages);
      if (!seed) return decision;
      const cwd = sessionCwd(ctx, sessionId);
      if (!cwd) return decision;
      if (toolBridge && !toolBridge.isRegistered()) {
        toolBridge.ensureRegistered(enginePromise).catch(() => false);
      }
      // Cold start downloads/extracts/verifies the portable runtime and spawns
      // the engine (tens of seconds to minutes on a fresh machine). Never await
      // enginePromise here: the model step would stall and the host only
      // observes the abort signal after this hook returns. The retrieval call
      // below reads the port file directly, so it fails fast and degrades to
      // "skip this step" while the engine is still unavailable.
      if (payload?.signal?.aborted) return decision;
      const pendingInjection = injection.injectForStep({
        sessionId,
        workspacePath: cwd,
        seed,
        turn: Number(payload?.turn || 0),
        deferCommit: true,
      });
      const injected = await waitForStepPromise(pendingInjection, payload?.signal, INJECTION_STEP_WAIT_MS);
      if (!injected) return decision;
      if (payload?.signal?.aborted) return decision;
      // Only an injection accepted within the wait/abort budget may claim the
      // session dedupe + counters. A slow response that resolved after the 2s
      // timeout (or after stop) is discarded untouched, so those titles remain
      // eligible for automatic injection on the next turn.
      if (typeof injected.commit === "function") injected.commit();
      return { ...decision, messages: [...decision.messages, pluginMessage(injected.text)] };
    } catch {
      return decision; // auto injection never breaks a model step
    }
  };
  ctx.on("agent/pre-step", onPreStep);

  // INJ-10: with inject.visible_enabled=false and inject.session_summary.enabled=true, the session
  // end emits exactly one cumulative summary line. DSH has no pre-disposal model step, so the line is
  // written to the plugin-owned observable sink connect/injection-summaries.jsonl (at most once per
  // session) when the official session/disposed (or agent/disposed) event fires.
  const summariesEmitted = new Set();
  const emitSessionSummary = (rawSessionId) => {
    try {
      const sessionId = String(rawSessionId || "");
      if (!sessionId || summariesEmitted.has(sessionId)) return null;
      const line = injection.finishSession(sessionId, { consume: true });
      if (!line) return null;
      summariesEmitted.add(sessionId);
      try {
        const sink = path.join(paths.dataRoot, "connect", "injection-summaries.jsonl");
        fs.mkdirSync(path.dirname(sink), { recursive: true });
        fs.appendFileSync(sink, `${JSON.stringify({ session_id: sessionId, at: new Date().toISOString(), summary: line })}\n`, "utf8");
      } catch { /* best-effort observability sink */ }
      return line;
    } catch {
      return null;
    }
  };
  ctx.on("session/disposed", (session) => { emitSessionSummary(session?.id); });
  ctx.on("agent/disposed", (payload) => { emitSessionSummary(payload?.agent?.id); });
}

export default { name, apply };
