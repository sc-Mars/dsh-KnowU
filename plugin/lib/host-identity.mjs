// Trusted DSH host identity (IDE/profile scope) derived ONLY from the current
// DSH profile directory. The identity is an "installation/profile domain", not a
// session, agent, workspace, window title, PID or port: those either change per
// run or already belong to another anchor layer.
//
// Frozen resolution order (design §3.5.1, one implementation only):
//   1. require an absolute, non-empty profileDir
//   2. physical resolution: fs.realpathSync.native (symlink / junction / 8.3 name)
//   3. lexical normalization: normalizeWorkspacePath (NFC, casefold, slashes, ./..)
//   4. temp/test suppression on the resolved, normalized path
//   5. host_instance = sha256("knowu-host-v1\0dsh\0" + normalized)[:16]
import crypto from "node:crypto";
import fs from "node:fs";
import os from "node:os";

import { normalizeWorkspacePath } from "./paths.mjs";

export const DSH_HOST_KIND = "dsh";
export const HOST_IDENTITY_DOMAIN = "knowu-host-v1";

const HOST_KIND_RE = /^[a-z][a-z0-9_-]{1,31}$/;
const HOST_INSTANCE_RE = /^[0-9a-f]{16,64}$/;
const TEMP_SEGMENTS = new Set(["tmp", "temp", ".tmp", ".temp"]);
const PYTEST_SEGMENT_RE = /^(pytest-of-|pytest-|\.pytest_cache$|__pycache__$)/;

// Normalize optional host fields carried by a trusted caller context. Returns
// null unless BOTH fields are valid, so a half identity never becomes an IDE.
export function normalizeHostIdentity(hostKind, hostInstance) {
  if (typeof hostKind !== "string" || typeof hostInstance !== "string") return null;
  const kind = (hostKind.normalize ? hostKind.normalize("NFC") : hostKind).trim().toLowerCase();
  const instance = (hostInstance.normalize ? hostInstance.normalize("NFC") : hostInstance).trim().toLowerCase();
  if (!HOST_KIND_RE.test(kind) || !HOST_INSTANCE_RE.test(instance)) return null;
  return { hostKind: kind, hostInstance: instance };
}

function tempRoots() {
  const raw = new Set([os.tmpdir()]);
  for (const name of ["TEMP", "TMP", "TMPDIR"]) {
    const value = process.env[name];
    if (value) raw.add(value);
  }
  if (process.platform !== "win32") {
    raw.add("/tmp");
    raw.add("/var/tmp");
  }
  const roots = new Set();
  for (const root of raw) {
    if (!root) continue;
    try {
      const normalized = normalizeWorkspacePath(fs.realpathSync.native(root));
      if (normalized) roots.add(normalized);
    } catch { /* unreadable temp root is simply not a suppression root */ }
  }
  return [...roots];
}

// Mirrors m2_memory_policy.anchor_policy.is_temporary_or_test_workspace on an
// already realpath-resolved + normalized path.
export function isTemporaryOrTestPath(normalizedPath) {
  if (typeof normalizedPath !== "string" || !normalizedPath) return true;
  const folded = normalizedPath.toLowerCase();
  if (folded === "/tmp" || folded.startsWith("/tmp/")) return true;
  if (folded === "/var/tmp" || folded.startsWith("/var/tmp/")) return true;
  for (const root of tempRoots()) {
    const target = root.toLowerCase();
    if (folded === target) return true;
    const separator = target.endsWith("/") ? "" : "/";
    if (folded.startsWith(target + separator)) return true;
  }
  for (const segment of folded.split("/")) {
    if (!segment) continue;
    if (TEMP_SEGMENTS.has(segment)) return true;
    if (segment.endsWith(".tmp") || segment.endsWith(".temp")) return true;
    if (PYTEST_SEGMENT_RE.test(segment)) return true;
  }
  return false;
}

// Deterministic fingerprint of an ALREADY normalized host profile path. Exposed
// so the pure SHA-256 vectors can be tested without touching the filesystem.
export function hostInstanceForNormalizedPath(normalizedPath) {
  if (typeof normalizedPath !== "string" || !normalizedPath) return null;
  return crypto
    .createHash("sha256")
    .update(`${HOST_IDENTITY_DOMAIN}\0${DSH_HOST_KIND}\0${normalizedPath}`, "utf8")
    .digest("hex")
    .slice(0, 16);
}

// Compute the DSH host identity from the profile directory resolved by
// resolvePaths(). Returns null (never guesses) for empty, relative, missing,
// non-directory, unresolvable, temp or test profile paths.
export function hostIdentityFromProfileDir(profileDir) {
  if (typeof profileDir !== "string" || !profileDir.trim()) return null;
  // Relative / empty / malformed paths are rejected before realpath, which
  // would otherwise resolve them against the process cwd.
  if (!normalizeWorkspacePath(profileDir)) return null;
  let resolved;
  try {
    resolved = fs.realpathSync.native(profileDir);
  } catch {
    return null;
  }
  const normalized = normalizeWorkspacePath(resolved);
  if (!normalized) return null;
  try {
    if (!fs.statSync(resolved).isDirectory()) return null;
  } catch {
    return null;
  }
  if (isTemporaryOrTestPath(normalized)) return null;
  const hostInstance = hostInstanceForNormalizedPath(normalized);
  if (!hostInstance) return null;
  return {
    hostKind: DSH_HOST_KIND,
    hostInstance,
    scopeKey: `${DSH_HOST_KIND}:${hostInstance}`,
  };
}
