// DSH plugin tool bridge: registers the engine MCP catalog as host tools so
// each call carries trusted per-call caller context (exec.agent.session.id and
// cwd) over the authenticated loopback MCP endpoint. The stock DSH MCP client
// shares one stdio process per plugin instance and forwards no session/agent
// identity, so it cannot supply this context.
import { callMcpTool, listMcpTools, readInternalToken } from "./engine-client.mjs";
import { callerFromExec, callerHeaders } from "./caller-context.mjs";
import { hostIdentityFromProfileDir } from "./host-identity.mjs";

export function publicToolName(rawName, serverName = "knowu") {
  return `mcp__${serverName}__${rawName}`;
}

function renderText(_args, value) {
  return [{ type: "text", text: JSON.stringify(value ?? null) }];
}

const OUTPUT_SCHEMA = { type: "object", additionalProperties: true };

export function createToolBridge({ ctx, paths, params = null, serverName = "knowu", sessionId, resolveCwd = null, resolveTurn = null, logger = () => {} }) {
  let disposers = [];
  let registered = false;
  let disposed = false;
  let inFlight = null;
  let registeredNames = [];
  // Host identity comes from the DSH profile dir (never from exec/env/args).
  const hostIdentity = hostIdentityFromProfileDir(paths?.profileDir);

  function toolsService() {
    try {
      return ctx?.get?.("tools") || ctx?.tools || null;
    } catch {
      return null;
    }
  }

  function clearRegistrations() {
    for (const dispose of disposers) {
      try { dispose(); } catch { /* host already removed it */ }
    }
    disposers = [];
    registeredNames = [];
    registered = false;
  }

  function buildDefinition(tool) {
    const rawName = String(tool.name || "");
    return {
      name: publicToolName(rawName, serverName),
      description: String(tool.description || tool.summary || rawName),
      parameters: tool.inputSchema || { type: "object", properties: {} },
      output: { schema: OUTPUT_SCHEMA, render: renderText },
      execute: async (args, exec) => {
        const sessionIdForCall = String(exec?.agent?.session?.id || exec?.agent?.id || "").trim();
        const turnId = sessionIdForCall && typeof resolveTurn === "function" ? resolveTurn(sessionIdForCall) : null;
        let caller = callerFromExec(exec, null, turnId);
        if (!caller && exec?.agent && typeof resolveCwd === "function") {
          if (sessionIdForCall) {
            const fallbackCwd = String(resolveCwd(sessionIdForCall) || "").trim();
            if (fallbackCwd) caller = callerFromExec(exec, fallbackCwd, turnId);
          }
        }
        if (caller && hostIdentity) {
          caller = { ...caller, hostKind: hostIdentity.hostKind, hostInstance: hostIdentity.hostInstance };
        }
        const token = readInternalToken(paths.tokenFile);
        const headers = callerHeaders(caller, token);
        const callSession = caller?.sessionId || String(exec?.agent?.id || sessionId || "dsh-tool");
        const timeoutMs = params && typeof params.get === "function" ? params.get("engine.request_timeout_ms") : 15000;
        const payload = await callMcpTool({
          portFile: paths.portFile,
          sessionId: callSession,
          name: rawName,
          args: args && typeof args === "object" && !Array.isArray(args) ? args : {},
          headers,
          timeoutMs,
        });
        return payload;
      },
    };
  }

  async function registerFromCatalog(tools) {
    if (disposed) return false;
    const registry = toolsService();
    if (!registry || typeof registry.register !== "function") return false;
    if (!Array.isArray(tools) || tools.length === 0) return false;
    clearRegistrations();
    const next = [];
    try {
      for (const tool of tools) {
        if (!tool || typeof tool.name !== "string" || !tool.name) continue;
        const definition = buildDefinition(tool);
        next.push(registry.register(definition));
        registeredNames.push(definition.name);
      }
    } catch (error) {
      for (const dispose of next) {
        try { dispose(); } catch { /* rollback */ }
      }
      registeredNames = [];
      registered = false;
      throw error;
    }
    disposers = next;
    registered = true;
    return true;
  }

  async function ensureRegistered(enginePromise) {
    if (disposed || registered) return registered;
    if (inFlight) return inFlight;
    inFlight = (async () => {
      try {
        if (enginePromise) {
          try { await enginePromise; } catch { /* engine may still be unavailable */ }
        }
        if (disposed || registered) return registered;
        if (!toolsService()) return false;
        const timeoutMs = params && typeof params.get === "function" ? params.get("engine.request_timeout_ms") : 15000;
        const catalog = await listMcpTools({ portFile: paths.portFile, sessionId: sessionId || "dsh-tool", timeoutMs });
        return await registerFromCatalog(catalog);
      } catch (error) {
        logger(`tool bridge registration skipped: ${error?.code || error?.message || "error"}`);
        return false;
      } finally {
        inFlight = null;
      }
    })();
    return inFlight;
  }

  function dispose() {
    disposed = true;
    clearRegistrations();
  }

  return {
    ensureRegistered,
    registerFromCatalog,
    dispose,
    registeredTools: () => [...registeredNames],
    isRegistered: () => registered,
  };
}
