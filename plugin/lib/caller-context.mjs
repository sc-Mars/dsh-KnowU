// Trusted caller-context encoding shared by the DSH plugin bridge and the stdio proxy.
// The context is produced only by host adapter code from host-owned session facts
// (never from model tool arguments or user messages).
import { normalizeHostIdentity } from "./host-identity.mjs";

export function encodeCallerContext({ agentId, sessionId, workspaceRoots, currentWorkspace, turnId, hostKind, hostInstance } = {}) {
  if (typeof agentId !== "string" || !agentId.trim()) return null;
  if (typeof sessionId !== "string" || !sessionId.trim()) return null;
  const roots = Array.isArray(workspaceRoots)
    ? workspaceRoots.filter((item) => typeof item === "string" && item.trim()).map((item) => item.trim())
    : [];
  if (roots.length === 0) return null;
  const current = typeof currentWorkspace === "string" && currentWorkspace.trim() ? currentWorkspace.trim() : null;
  const payload = {
    v: 1,
    agent_id: agentId.trim(),
    session_id: sessionId.trim(),
    workspace_roots: roots,
    current_workspace: current,
  };
  if (Number.isInteger(turnId) && turnId >= 0) payload.turn_id = turnId;
  // Additive (still v=1): host_kind/host_instance only when the trusted host
  // supplied a complete, well-formed host identity; otherwise omitted (no host).
  const host = normalizeHostIdentity(hostKind, hostInstance);
  if (host) {
    payload.host_kind = host.hostKind;
    payload.host_instance = host.hostInstance;
  }
  return Buffer.from(JSON.stringify(payload), "utf8").toString("base64url");
}

export function callerFromExec(exec, fallbackCwd = null, turnId = null) {
  const agent = exec?.agent;
  const session = agent?.session;
  const sessionId = String(session?.id || agent?.id || "").trim();
  const agentId = String(agent?.id || sessionId || "").trim();
  const cwd = String(session?.header?.cwd || fallbackCwd || "").trim();
  if (!agentId || !sessionId || !cwd) return null;
  const caller = {
    agentId,
    sessionId,
    workspaceRoots: [cwd],
    currentWorkspace: cwd,
  };
  if (Number.isInteger(turnId) && turnId >= 0) caller.turnId = turnId;
  return caller;
}

export function callerHeaders(caller, token) {
  const headers = {};
  if (typeof token === "string" && token.trim()) headers["x-knowu-internal"] = token.trim();
  const encoded = caller ? encodeCallerContext(caller) : null;
  if (encoded) headers["x-knowu-caller-context"] = encoded;
  return headers;
}
