// Single path resolver for the plugin host, access CLI, stdio proxy and selfcheck.
// No component hardcodes a port or an absolute machine path.
import os from "node:os";
import path from "node:path";
import { fileURLToPath } from "node:url";

import { expandDataRoot } from "./params.mjs";

export const PACKAGE_ROOT = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "..", "..");

function firstNonEmpty(...values) {
  for (const value of values) {
    if (typeof value === "string" && value.trim()) return value.trim();
  }
  return "";
}

export function homeDir(env = process.env) {
  return firstNonEmpty(env.KNOWU_HOME, env.USERPROFILE, env.HOME) || os.homedir();
}

export function resolveProfileDir({ env = process.env, dshHome, profileDir } = {}) {
  if (firstNonEmpty(profileDir)) return path.resolve(profileDir);
  if (firstNonEmpty(env.DSH_PROFILE_DIR)) return path.resolve(env.DSH_PROFILE_DIR);
  if (firstNonEmpty(env.DSH_PROFILE)) return path.join(dshHome, "profiles", env.DSH_PROFILE);
  return path.join(dshHome, "profiles", "desktop");
}

export function resolvePaths({ env = process.env, params, dshHome, profileDir, dataRoot, pluginDataDir } = {}) {
  const home = homeDir(env);
  const dsh = path.resolve(firstNonEmpty(dshHome, env.DSH_HOME) || path.join(home, ".dsh"));
  const pluginDir = path.resolve(firstNonEmpty(pluginDataDir, env.KNOWU_PLUGIN_DIR) || path.join(dsh, "knowu"));
  const data = path.resolve(firstNonEmpty(dataRoot, env.KNOWU_DATA_ROOT) || path.join(pluginDir, "data"));
  const profile = resolveProfileDir({ env, dshHome: dsh, profileDir });
  const portFile = path.resolve(firstNonEmpty(env.KNOWU_PORT_FILE) || expandDataRoot(params.get("paths.port_file"), data));
  const tokenFile = path.resolve(expandDataRoot(params.get("paths.internal_token_file"), data));
  const connectDir = path.join(data, "connect");
  return {
    home,
    dshHome: dsh,
    profileDir: profile,
    pluginDataDir: pluginDir,
    dataRoot: data,
    portFile,
    tokenFile,
    connectDir,
    runtimeDir: path.join(pluginDir, "runtime"),
    appConfigFile: path.join(pluginDir, "config", "app.json"),
    pluginStateFile: path.join(connectDir, "plugin-state.json"),
    engineStateFile: path.join(connectDir, "plugin-engine.json"),
    hostReaderFile: path.join(connectDir, "host-reader.json"),
    workspaceScenesFile: path.join(connectDir, "workspace-scenes.json"),
    accessSelfcheckFile: path.join(connectDir, "access-selfcheck.json"),
    probeLedgerFile: path.join(connectDir, "selfcheck-probes.jsonl"),
    settingsAuditFile: path.join(connectDir, "settings-audit.jsonl"),
    parametersFile: path.join(pluginDir, "config", "parameters.json"),
    startupLockFile: path.join(data, "engine_start.lock"),
    hostInstanceId: `dsh-${process.pid}`,
    serverSessionId: firstNonEmpty(env.KNOWU_DSH_SERVER_SESSION) || `dsh-${process.pid}`,
    packageRoot: PACKAGE_ROOT,
  };
}

// Lexical workspace-path normalization mirroring m1_memory_core.storage.pure.normalize_workspace_path.
// Unicode NFC normalization is applied when available; null when the path is not absolute.
export function normalizeWorkspacePath(raw) {
  if (typeof raw !== "string") return null;
  let value = raw.normalize ? raw.normalize("NFC") : raw;
  value = value.trim().replaceAll("\\", "/");
  if (!value) return null;
  let prefix;
  let rest;
  const drive = /^[A-Za-z]:/.exec(value);
  if (drive) {
    if (value.length < 3 || value[2] !== "/") return null;
    prefix = `${value[0].toUpperCase()}:`;
    rest = value.slice(2);
  } else if (value.startsWith("//")) {
    prefix = "//";
    rest = value.slice(2);
    if (!rest.replaceAll("/", "").trim()) return null;
  } else if (value.startsWith("/")) {
    prefix = "/";
    rest = value.slice(1);
  } else {
    return null;
  }
  const parts = [];
  for (const part of rest.split("/")) {
    if (part === "" || part === ".") continue;
    if (part === "..") {
      if (parts.length > 0) parts.pop();
      continue;
    }
    parts.push(part);
  }
  const body = parts.join("/").toLowerCase();
  if (prefix === "/") return body ? `/${body}` : "/";
  if (prefix === "//") return `//${body}`;
  return prefix + (body ? `/${body}` : "/");
}
