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
import { createPromptBlockNoticeController } from "./plugin/lib/prompt-block-notice.mjs";
import { startHostReader } from "./plugin/lib/host-reader.mjs";
import { createToolBridge } from "./plugin/lib/tool-bridge.mjs";
import { OriginalsIndexer } from "./plugin/lib/originals-indexer.mjs";
import {
  DSH_SOURCE_LOG_FIELD,
  confirmLegacyParametersFile,
  isDefinitiveGateCause,
  resolveInitialGate,
} from "./plugin/lib/originals-config.mjs";

export const name = "dsh-knowu";

// Profile row id of this bundle (cordis.patch.yml and the client form key).
export const PLUGIN_ENTRY_ID = "dsh-knowu";

// DSH serves host packages from its installation. A profile-local install
// resolves them automatically, but a linked local plugin (`dsh plugin --profile
// web add link:<dir>`) goes through peer-aware lookup: package.json must list
// the host package under peerDependencies for `@deepseek-ai/schemastery` to
// resolve from the running DSH installation. peerDependenciesMeta.optional
// keeps npm/pnpm from downloading a copy; DSH supplies it at runtime.
//
// Plain `node --test` has no DSH installation, so the import fails there and
// the schema falls back to a metadata-only builder with the same field
// metadata. That fallback is NOT a validator: Cordis validates through
// Config["~standard"].validate, so its `~standard` getter throws a descriptive
// error if a real host ever reaches it (fail-closed, never silently accepted).
function createMetadataSchema() {
  const field = (type) => {
    const node = {
      type,
      meta: {},
      description(text) { node.meta.description = text; return node; },
      default(value) { node.meta.default = value; return node; },
      volatile() { node.meta.volatile = true; return node; },
    };
    return node;
  };
  return {
    string: () => field("string"),
    boolean: () => field("boolean"),
    object(dict) {
      const schema = { type: "object", meta: {}, dict, __knowuMetadataSchema: true };
      Object.defineProperty(schema, "~standard", {
        enumerable: false,
        configurable: true,
        get() {
          throw new Error(
            "dsh-knowu: Config validation requires the host-provided @deepseek-ai/schemastery; "
            + "the package could not be resolved from the DSH installation (check the peerDependencies declaration).",
          );
        },
      });
      return schema;
    },
  };
}

let hostSchema = null;
try {
  const schemastery = await import("@deepseek-ai/schemastery");
  hostSchema = schemastery?.default ?? schemastery;
} catch {
  hostSchema = null;
}

function buildConfigSchema(api) {
  return api.object({
    // Existing keys (L-M1): string, optional and non-volatile; apply() keeps
    // reading them with its previous fallbacks.
    dshHome: api.string().description("DSH home 目录（既有键，可选）"),
    profileDir: api.string().description("DSH profile 目录（既有键，可选）"),
    dataRoot: api.string().description("KnowU data root（既有键，可选）"),
    pluginDataDir: api.string().description("KnowU 插件数据目录（既有键，可选）"),
    runtimeManifest: api.string().description("运行时清单路径（既有键，可选）"),
    // The only new key, and the only volatile one: read live through .get().
    [DSH_SOURCE_LOG_FIELD]: api.boolean().default(true).volatile()
      .description("在本机索引我本人发送的 DSH 会话文本；关闭后停止新采集/索引"),
  });
}

let hostConfig = null;
if (hostSchema && typeof hostSchema.object === "function" && typeof hostSchema.string === "function" && typeof hostSchema.boolean === "function") {
  try {
    hostConfig = buildConfigSchema(hostSchema);
    if (typeof hostConfig["~standard"]?.validate !== "function") hostConfig = null;
  } catch {
    hostConfig = null;
  }
}
// Only a host schema implementing Standard Schema validation may be exported
// as the real Config. Component tests without a DSH installation get the
// metadata-only fallback, whose `~standard` getter fails closed if validated.
export const Config = hostConfig ?? buildConfigSchema(createMetadataSchema());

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
  // A corrupt legacy parameters file must not prevent the Host plugin from
  // loading: the gate decision below reports legacy_settings_unreadable and
  // stays closed, while the rest of the plugin runs with registry defaults.
  // createParams' own invalid-file behavior is unchanged for other callers.
  let params;
  try {
    params = createParams();
  } catch {
    params = createParams({ overridesFile: null });
  }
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
    try {
      params = createParams({ defaultFile: paths.parametersFile });
    } catch {
      params = createParams({ overridesFile: null });
    }
    paths = resolvePaths({
      params,
      dshHome: config.dshHome,
      profileDir: config.profileDir,
      dataRoot: config.dataRoot,
      pluginDataDir: config.pluginDataDir,
    });
  }
  // The file the gate must inspect (same precedence as createParams) even when
  // createParams fell back to defaults because the file itself is invalid.
  const parametersFile = process.env.KNOWU_PARAMETERS_FILE || paths.parametersFile;
  const version = packageVersion();
  const heartbeatIntervalMs = 5000;
  let disposed = false;
  let reader = null;
  let readerPromise = null;
  let indexer = null;
  let enginePromise = null;
  let engineReady = false;
  let engineRetryUsed = false;
  let toolBridge = null;
  let currentGate = null;
  let lastResolution = null;
  let gateDecided = false;
  let initInFlight = null;
  let pendingSettingsEvent = false;
  let pendingServices = null;
  let resolutionServices = null;
  const turnBySession = new Map();
  const injection = createInjectionController({ paths, params, dependencies: { atomicWriteJson } });
  const promptBlockNotice = createPromptBlockNoticeController({ paths, params });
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
    // Cleanup order: stop the indexer (clears queues/aborts in-flight work)
    // before closing the host reader, then the tool bridge.
    try { indexer?.dispose?.(); } catch { /* ignore */ }
    try { reader?.close?.(); } catch { /* ignore */ }
    try { toolBridge?.dispose?.(); } catch { /* ignore */ }
    writeState("stopped");
  });

  // Publish the closed/pending gate before any decision can be made. The
  // reader HTTP service stays up while closed so already-deposited memory
  // provenance readback keeps working.
  readerPromise = startHostReader({
    ctx,
    paths,
    initialOriginals: { enabled: false, cause: "migration_pending" },
  }).then((handle) => {
    if (disposed) {
      try { handle.close(); } catch { /* ignore */ }
      return null;
    }
    reader = handle;
    const originals = handle.record?.originals || {};
    currentGate = {
      enabled: originals.enabled === true,
      cause: typeof originals.cause === "string" ? originals.cause : "migration_pending",
      generation: Number.isInteger(originals.generation) ? originals.generation : 0,
    };
    try { indexer?.setGate(false, currentGate.generation); } catch { /* ignore */ }
    return handle;
  }).catch(() => {
    reader = null;
    return null;
  });

  // start() only registers the official session-persistence/delete listeners;
  // it stays closed (gate.enabled=false) until the initial decision publishes
  // a generation and calls setGate. Purge stays independent of the gate.
  try {
    indexer = new OriginalsIndexer({ ctx, paths, params });
    indexer.start();
  } catch {
    indexer = null;
  }

  enginePromise = ensureEngine({
    paths,
    params,
    manifestPath: config.runtimeManifest || path.join(PACKAGE_ROOT, "config", "runtime_manifest.json"),
  }).catch(() => null);
  if (enginePromise && typeof enginePromise.catch === "function") enginePromise.catch(() => null);
  enginePromise.then((engine) => {
    if (disposed || !engine || engine.available !== true || engine.ready !== true) return;
    engineReady = true;
    maybeRetryForEngine();
    // The original-log indexer may have reconciled while the engine was still
    // warming up (sync then failed transiently). Re-run the checkpoint-gated
    // reconcile now that the engine is ready, so persisted sessions are
    // auto-backfilled without waiting for a manual open or flush event.
    try { indexer?.reconcileAll(); } catch { /* ignore */ }
  }).catch(() => null);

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

  // -------------------------------------------------------------------------
  // Original-log gate wiring (v5.1.2, design-log-layer §3.3 / §5.1 / §5.2).
  // The volatile Config field is the only runtime authority; the layered
  // explicit-value decision and the legacy migration run once per startup in
  // a single flight. Events received before the decision cannot open the gate.
  const serviceFromCtx = (name) => {
    try {
      return typeof ctx.get === "function" ? (ctx.get(name) ?? null) : null;
    } catch {
      return null;
    }
  };
  const serviceFromScope = (scope, name) => {
    try {
      if (scope && scope[name]) return scope[name];
      if (scope && typeof scope.get === "function") {
        const value = scope.get(name);
        if (value) return value;
      }
    } catch { /* fall through */ }
    return serviceFromCtx(name);
  };
  const readConfiguredEnabled = () => {
    const holder = config && typeof config === "object" ? config[DSH_SOURCE_LOG_FIELD] : undefined;
    if (holder && typeof holder.get === "function") {
      try {
        const value = holder.get();
        return typeof value === "boolean" ? value : null;
      } catch {
        return null;
      }
    }
    // Plain object configs (older host shape / component tests).
    return typeof holder === "boolean" ? holder : null;
  };
  const publishGate = async (enabled, cause) => {
    if (disposed) return false;
    const handle = await readerPromise;
    if (disposed || !handle) return false;
    const nextEnabled = enabled === true;
    if (currentGate && currentGate.enabled === nextEnabled && currentGate.cause === cause) return true;
    try {
      const state = handle.setOriginalsState({ enabled: nextEnabled, cause });
      currentGate = {
        enabled: state.enabled === true,
        cause: state.cause,
        generation: state.generation,
      };
      try { indexer?.setGate(currentGate.enabled, currentGate.generation); } catch { /* ignore */ }
      return true;
    } catch {
      // Descriptor write failed: never leave the indexer running half-open.
      try { indexer?.setGate(false, currentGate?.generation ?? 0); } catch { /* ignore */ }
      return false;
    }
  };
  const applyLatestConfigValue = async () => {
    if (disposed || !gateDecided) return;
    const value = readConfiguredEnabled();
    if (value === null) {
      // Missing/non-boolean: treat as not explicitly set and re-run the layered
      // rules instead of guessing an on state.
      await runResolution({ trigger: "config_value_unset" });
      return;
    }
    lastResolution = { enabled: value, cause: "user" };
    // Same enabled state: no gate transition, so do not bump the generation or
    // rewrite a migration/default cause just because a form descriptor refreshed.
    if (currentGate && currentGate.enabled === value) return;
    await publishGate(value, "user");
  };
  const runResolution = async ({ trigger = "startup", services = null } = {}) => {
    if (disposed) return null;
    if (initInFlight) return initInFlight;
    let rerunForSettingsEvent = false;
    initInFlight = (async () => {
      let settings = services?.settings ?? serviceFromCtx("settings");
      let configEditor = services?.configEditor ?? serviceFromCtx("configEditor");
      if ((!settings || !configEditor) && pendingServices) {
        settings = settings ?? pendingServices.settings;
        configEditor = configEditor ?? pendingServices.configEditor;
        pendingServices = null;
      }
      resolutionServices = { settings, configEditor };
      let result;
      try {
        result = await resolveInitialGate({
          settings,
          configEditor,
          ownEntryId: PLUGIN_ENTRY_ID,
          paramsFile: parametersFile,
          legacyConfirm: () => confirmLegacyParametersFile({ paths, params, paramsFile: parametersFile }),
        });
      } catch {
        result = { enabled: false, cause: "settings_layers_unreadable" };
      }
      if (disposed) return result;
      gateDecided = isDefinitiveGateCause(result.cause);
      if (pendingSettingsEvent) {
        pendingSettingsEvent = false;
        if (gateDecided) {
          // Apply the newest Host value before publishing, so an event that
          // arrived while the initial decision was in flight cannot make the
          // gate open (or close) on a stale value first.
          const latest = readConfiguredEnabled();
          if (latest !== null && latest !== (result.enabled === true)) {
            result = { enabled: latest, cause: "user" };
          }
        } else {
          rerunForSettingsEvent = true;
        }
      }
      lastResolution = result;
      await publishGate(gateDecided && result.enabled === true, result.cause);
      return result;
    })();
    try {
      return await initInFlight;
    } finally {
      initInFlight = null;
      if (!disposed) {
        if (pendingServices && !gateDecided) {
          const next = pendingServices;
          pendingServices = null;
          queueMicrotask(() => { void runResolution({ trigger: "services_ready", services: next }); });
        } else {
          pendingServices = null;
          if (gateDecided && pendingSettingsEvent) {
            pendingSettingsEvent = false;
            queueMicrotask(() => { void applyLatestConfigValue(); });
          } else if (!gateDecided && (rerunForSettingsEvent || pendingSettingsEvent)) {
            pendingSettingsEvent = false;
            queueMicrotask(() => { void runResolution({ trigger: "settings_event" }); });
          } else if (!gateDecided && engineReady && !engineRetryUsed
            && lastResolution?.cause === "legacy_params_unconfirmed") {
            engineRetryUsed = true;
            queueMicrotask(() => { void runResolution({ trigger: "engine_ready" }); });
          }
        }
      }
    }
  };
  const maybeRetryForEngine = () => {
    if (disposed || !engineReady || engineRetryUsed || gateDecided || initInFlight) return;
    if (lastResolution?.cause !== "legacy_params_unconfirmed") return;
    engineRetryUsed = true;
    void runResolution({ trigger: "engine_ready" });
  };
  const onDocumentUpdated = (ns) => {
    if (disposed) return;
    if (typeof ns !== "string" || ns !== PLUGIN_ENTRY_ID) return;
    if (initInFlight) {
      pendingSettingsEvent = true;
      return;
    }
    if (!gateDecided) {
      // Fail-closed or not yet decided: recompute from the official layers;
      // a settings notification alone never opens the gate.
      void runResolution({ trigger: "settings_event" });
      return;
    }
    // After a real decision, the Host's committed volatile value is the
    // authority; nothing here opens the gate from local UI state.
    void applyLatestConfigValue();
  };
  ctx.on("settings/document-updated", onDocumentUpdated);
  const onServicesReady = (scope) => {
    if (disposed) return;
    const nextServices = {
      settings: serviceFromScope(scope, "settings"),
      configEditor: serviceFromScope(scope, "configEditor"),
    };
    const sameServices = resolutionServices
      && resolutionServices.settings === nextServices.settings
      && resolutionServices.configEditor === nextServices.configEditor;
    if (initInFlight) {
      // The same service objects already used by the in-flight attempt need
      // no second judgment; only newly available/replaced services do.
      if (!sameServices) pendingServices = nextServices;
      return;
    }
    if (gateDecided) return;
    if (sameServices && lastResolution) return;
    void runResolution({ trigger: "services_ready", services: nextServices });
  };
  if (typeof ctx.inject === "function") {
    try {
      ctx.inject(["settings", "configEditor"], onServicesReady);
    } catch { /* initial attempt below fails closed */ }
  }
  // Never start enabled: the first decision is asynchronous and publishes a
  // new generation through setOriginalsState only after it is confirmed.
  void runResolution({ trigger: "startup" });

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
    let noticePlan = null;
    let noticeCommitted = false;
    try {
      if (!decision || decision.kind === "reject") return decision;
      if (Number(payload?.step || 0) !== 1) return decision;
      if (payload?.signal?.aborted) return decision;
      const sessionId = String(payload?.agent?.id || "");
      if (!sessionId) return decision;
      turnBySession.set(sessionId, Number(payload?.turn || 0));
      const seed = latestUserText(decision.messages);
      if (!seed) return decision;

      // One-time first-session prompt-block notice: independent of memory
      // injection, workspace/cwd resolution and engine readiness. Claim the
      // plan synchronously so concurrent step-1 calls cannot both deliver it.
      try {
        noticePlan = promptBlockNotice.evaluate();
      } catch {
        noticePlan = null;
      }
      if (noticePlan && payload?.signal?.aborted) {
        promptBlockNotice.release(noticePlan);
        noticePlan = null;
      }

      let injected = null;
      try {
        const cwd = sessionCwd(ctx, sessionId);
        if (cwd && !payload?.signal?.aborted) {
          if (toolBridge && !toolBridge.isRegistered()) {
            toolBridge.ensureRegistered(enginePromise).catch(() => false);
          }
          // Cold start downloads/extracts/verifies the portable runtime and spawns
          // the engine (tens of seconds to minutes on a fresh machine). Never await
          // enginePromise here: the model step would stall and the host only
          // observes the abort signal after this hook returns. The retrieval call
          // below reads the port file directly, so it fails fast and degrades to
          // "skip this step" while the engine is still unavailable.
          if (!payload?.signal?.aborted) {
            const pendingInjection = injection.injectForStep({
              sessionId,
              workspacePath: cwd,
              seed,
              turn: Number(payload?.turn || 0),
              deferCommit: true,
            });
            injected = await waitForStepPromise(pendingInjection, payload?.signal, INJECTION_STEP_WAIT_MS);
          }
        }
      } catch {
        injected = null; // injection failures never suppress the independent notice
      }
      if (payload?.signal?.aborted) {
        if (noticePlan) promptBlockNotice.release(noticePlan);
        return decision;
      }

      const extra = [];
      if (injected) {
        try {
          // Only an injection accepted within the wait/abort budget may claim the
          // session dedupe + counters. A slow response that resolved after the 2s
          // timeout (or after stop) is discarded untouched, so those titles remain
          // eligible for automatic injection on the next turn.
          if (typeof injected.commit === "function") injected.commit();
          if (injected.text) extra.push(pluginMessage(injected.text));
        } catch {
          /* auto injection never breaks the step or the independent notice */
        }
      }
      if (noticePlan) extra.push(pluginMessage(noticePlan.text));
      if (extra.length === 0) return decision;
      const nextDecision = { ...decision, messages: [...decision.messages, ...extra] };
      if (noticePlan) {
        // Write "delivered" only after the notice is part of the outgoing
        // decision messages; a marker write failure still keeps at most one
        // notice in this process and never fails the step.
        promptBlockNotice.commitDelivered(noticePlan, sessionId);
        noticeCommitted = true;
      }
      return nextDecision;
    } catch {
      if (noticePlan && !noticeCommitted) promptBlockNotice.release(noticePlan);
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

// DSH's loader unwraps `exports.default ?? exports`, so Config must also be on
// this default export object to be seen by the host; the named export stays
// for component tests and direct importers.
export default { name, Config, apply };
