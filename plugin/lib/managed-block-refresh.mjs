// Idempotent managed-block refresh at DSH session boundaries.
//
// The explicit `dsh-knowu-access apply` still owns initial installation and
// profile/hook cleanup. This module only refreshes an *already present*, valid
// KnowU managed block when the rendered note-taking rules (or static core)
// differ from the bytes on disk. It never creates a missing block, never
// repairs malformed/duplicate blocks, never rewrites the file when the desired
// bytes match, and never throws into the host lifecycle: all failures keep the
// old block and emit a structured warning.
import fs from "node:fs";

import { createParams } from "./params.mjs";
import { STABLE_CORE_VERSION, renderNoteTakingRules } from "../generated/stable-core.mjs";
import { sha256Hex } from "./fs-atomic.mjs";
import { desiredBlock, hasValidManagedBlock, managedBlockPath, runManagedOperation, scanBlock } from "./managed-block.mjs";
import { clearPromptBlockNoticeState } from "./prompt-block-notice.mjs";

export { managedBlockPath };

function fileSignature(file) {
  if (!file) return "default";
  try {
    const stat = fs.statSync(file);
    return `${stat.size}:${stat.mtimeMs}`;
  } catch (error) {
    if (error?.code === "ENOENT") return "absent";
    return "unreadable";
  }
}

function noteMeta(noteInfo) {
  return {
    enabled: noteInfo.enabled,
    fallback: noteInfo.fallback,
    rule_version: noteInfo.rule_version,
    prompt_template_version: noteInfo.prompt_template_version,
    warnings: noteInfo.warnings,
  };
}

export function createManagedBlockRefresher({ paths, env = process.env, onWarning = null, paramsFactory = createParams } = {}) {
  const targetPath = managedBlockPath(paths);
  const envFile = typeof env.KNOWU_PARAMETERS_FILE === "string" && env.KNOWU_PARAMETERS_FILE.trim()
    ? env.KNOWU_PARAMETERS_FILE.trim()
    : "";
  let cachedSignature = null;
  let cachedResult = null;
  let lastResult = null;

  function warn(warning) {
    try {
      if (typeof onWarning === "function") onWarning(warning);
      else process.stderr.write(`${JSON.stringify({ warning })}\n`);
    } catch { /* observability failure must never affect the session */ }
  }

  function cacheAndReturn(signature, result) {
    cachedSignature = signature;
    cachedResult = result;
    lastResult = result;
    return result;
  }

  function skip(signature, reason, extra = {}) {
    return cacheAndReturn(signature, {
      status: "skipped",
      reason,
      bytes_written: false,
      preserved: true,
      ...extra,
    });
  }

  function refresh({ force = false } = {}) {
    const overridesFile = envFile || (paths.parametersFile && fs.existsSync(paths.parametersFile) ? paths.parametersFile : null);
    const signature = [
      overridesFile || "default",
      fileSignature(overridesFile),
      fileSignature(paths.parametersFile),
      fileSignature(targetPath),
    ].join("|");
    if (!force && cachedResult && signature === cachedSignature) {
      // A cached "unchanged"/"updated" result still means a structurally valid
      // block is present. Re-assert the notice-state reset so a live notice
      // controller in this process re-arms even when the target file's cached
      // signature matches (for example restored bytes with the same mtime).
      if (cachedResult.status === "unchanged" || cachedResult.status === "updated") {
        clearPromptBlockNoticeState(paths);
      }
      return { ...cachedResult, cached: true };
    }

    let params;
    try {
      params = paramsFactory({ overridesFile });
    } catch (error) {
      const warning = {
        code: "managed_block_refresh_parameters_invalid",
        error_code: error?.code || "parameters_invalid",
        message: String(error?.message || error).slice(0, 200),
      };
      warn(warning);
      return skip(signature, "parameters_invalid", { warning, reason_code: warning.code });
    }

    let preBytes;
    try {
      preBytes = fs.readFileSync(targetPath);
    } catch (error) {
      if (error?.code === "ENOENT") return skip(signature, "prompt_file_missing");
      const warning = {
        code: "managed_block_refresh_read_failed",
        error_code: error?.code || "IOError",
        message: `AGENTS.md 读取失败，保留旧块：${error?.code || "IOError"}`,
      };
      warn(warning);
      return { status: "error", reason: "prompt_file_unreadable", bytes_written: false, preserved: true, warning };
    }

    const scan = scanBlock(preBytes);
    if (scan.kind === "duplicate" || scan.kind === "malformed") {
      const reason = scan.kind === "duplicate" ? "managed_block_duplicate" : "managed_block_malformed";
      const warning = {
        code: "managed_block_refresh_refused",
        reason_code: reason,
        message: `AGENTS.md 托管块结构异常（${scan.kind}），自动刷新拒绝写入并保留原字节`,
      };
      warn(warning);
      return skip(signature, reason, { warning, reason_code: warning.code });
    }
    if (!scan.present) return skip(signature, "no_managed_block");
    // A structurally valid existing block counts as prompt integration again:
    // clear any one-time notice marker for this data_root cycle. This is
    // best-effort and never changes the refresh result or write behavior.
    if (hasValidManagedBlock(preBytes)) clearPromptBlockNoticeState(paths);

    const renderWarnings = [];
    const noteInfo = renderNoteTakingRules(params, { onWarning: (warning) => renderWarnings.push(warning) });
    if (noteInfo.fallback) {
      for (const warning of renderWarnings) warn(warning);
      const warning = {
        code: "managed_block_refresh_note_rules_fallback",
        message: "主动记笔记规则渲染失败，保留旧托管块并告警",
      };
      warn(warning);
      return skip(signature, "note_rules_fallback", {
        fallback: true,
        note_rules: noteMeta(noteInfo),
        warning,
        reason_code: warning.code,
      });
    }

    const desired = desiredBlock(params, { silent: true });
    if (scan.blockBytes && scan.blockBytes.equals(desired)) {
      // Managed-block content is already current: do not touch the file even if
      // unrelated outside text changed, and do not acquire the write lock.
      return cacheAndReturn(signature, {
        status: "unchanged",
        bytes_written: false,
        preserved: true,
        block_version: STABLE_CORE_VERSION,
        block_sha256: sha256Hex(desired),
        outside_sha256: sha256Hex(scan.outside),
        backups: [],
        note_rules: noteMeta(noteInfo),
      });
    }

    try {
      const configuredTimeout = Number(params.get("access.lock.timeout_ms"));
      const lockTimeoutMs = Math.max(1, Math.min(Number.isFinite(configuredTimeout) ? configuredTimeout : 5000, 500));
      const result = runManagedOperation({
        targetPath,
        operation: "apply",
        lockTimeoutMs,
        params,
        onWarning: () => {},
        onlyIfPresent: true,
      });
      if (result.status === "skipped") {
        return skip(signature, result.reason || "no_managed_block", { note_rules: result.note_rules });
      }
      const response = {
        status: result.status === "applied" ? "updated" : "unchanged",
        bytes_written: Boolean(result.bytes_written),
        preserved: true,
        block_version: result.block_version,
        block_sha256: result.block_sha256,
        outside_sha256: result.outside_sha256,
        backups: result.backups || [],
        note_rules: result.note_rules,
      };
      return cacheAndReturn(signature, response);
    } catch (error) {
      const warning = {
        code: "managed_block_refresh_failed",
        error_code: error?.code || "refresh_failed",
        message: String(error?.message || error).slice(0, 200),
        preserved: true,
      };
      warn(warning);
      lastResult = { status: "error", reason: error?.code || "refresh_failed", bytes_written: false, preserved: true, warning };
      return lastResult;
    }
  }

  return {
    refresh,
    targetPath,
    lastResult: () => lastResult,
    resetCache() { cachedSignature = null; cachedResult = null; },
  };
}

export function refreshManagedBlockOnce({ paths, env = process.env, onWarning = null, force = false } = {}) {
  return createManagedBlockRefresher({ paths, env, onWarning }).refresh({ force });
}
