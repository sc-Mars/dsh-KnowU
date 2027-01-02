// Minimal access orchestration: apply = managed prompt block + unique knowu MCP
// declaration via the bundle patch + legacy hooks disabled; unapply = block only.
import fs from "node:fs";
import path from "node:path";

import { renderNoteTakingRules } from "../generated/stable-core.mjs";
import { atomicReplace, atomicWriteJson, sha256Hex, writeBackup } from "./fs-atomic.mjs";
import {
  applyProfilePlan,
  applyProfileRollback,
  isKnowuPluginInstalled,
  planProfileConfig,
  planProfileRollback,
  readProfile,
} from "./host-config.mjs";
import { computeApply, computeUnapply, desiredBlock, inspectBytes, runManagedOperation, scanBlock } from "./managed-block.mjs";
import { clearPromptBlockNoticeState, markPromptBlockNoticeDeclined } from "./prompt-block-notice.mjs";

export class AccessError extends Error {
  constructor(code, message, details = {}) {
    super(`${code}: ${message}`);
    this.code = code;
    this.detailMessage = message;
    this.details = details;
  }
}

function refuse(code, message, details = {}) {
  throw new AccessError(code, message, details);
}

function promptFilePath(paths) {
  return path.join(paths.dshHome, "AGENTS.md");
}

function applyReceiptPath(paths) {
  return path.join(paths.connectDir, "apply-receipt.json");
}

function readApplyReceipt(paths) {
  const file = applyReceiptPath(paths);
  let text;
  try {
    text = fs.readFileSync(file, "utf8");
  } catch (error) {
    if (error?.code === "ENOENT") return { present: false, file, receipt: null };
    refuse("apply_receipt_invalid", `apply 收据不可读：${error?.code || "IOError"}`);
  }
  let receipt;
  try {
    receipt = JSON.parse(text);
  } catch {
    refuse("apply_receipt_invalid", "apply 收据不是合法 JSON；已拒绝自动回滚 profile，可手动恢复或重新 apply");
  }
  if (!receipt || typeof receipt !== "object" || receipt.schema_version !== 1) {
    refuse("apply_receipt_invalid", "apply 收据结构不合法；已拒绝自动回滚 profile");
  }
  return { present: true, file, receipt };
}

function baseResult(operation, paths, params) {
  return {
    operation,
    status: "unchanged",
    block_count: 0,
    block_version: null,
    block_sha256: null,
    outside_sha256: null,
    backups: [],
    reasons: [],
    paths: {
      prompt_file: "<DSH_HOME>/AGENTS.md",
      profile_dir: "<DSH_PROFILE_DIR>",
      data_root: "<data_root>",
    },
    _params: params,
  };
}

function publicResult(result) {
  const { _params, ...rest } = result;
  return rest;
}

export function runApply(paths, params, { dryRun = false } = {}) {
  const result = baseResult("apply", paths, params);
  const target = promptFilePath(paths);
  const lockTimeoutMs = params.get("access.lock.timeout_ms");
  const noteInfo = renderNoteTakingRules(params);
  result.note_rules = {
    enabled: noteInfo.enabled,
    fallback: noteInfo.fallback,
    rule_version: noteInfo.rule_version,
    prompt_template_version: noteInfo.prompt_template_version,
    warnings: noteInfo.warnings,
  };

  // ---- read-only preflight -------------------------------------------------
  let preBytes = Buffer.alloc(0);
  let targetExisted = false;
  try {
    preBytes = fs.readFileSync(target);
    targetExisted = true;
  } catch (error) {
    if (error?.code !== "ENOENT") refuse("prompt_file_unreadable", `目标规则文件不可读：${error?.code || "IOError"}`);
  }
  let before;
  try {
    before = inspectBytes(preBytes);
  } catch (error) {
    refuse(error?.code || "prompt_file_unreadable", "目标规则文件不是合法 UTF-8");
  }
  if (before.malformed) refuse(before.malformed, "托管块标记结构非法（不成对、嵌套或非独占行），已拒绝写入");
  if (before.blockCount > 1) refuse("managed_block_duplicate", "目标文件含多个 knowu 托管块，已拒绝写入");

  let profile;
  let plan;
  try {
    profile = readProfile(paths.profileDir);
    plan = planProfileConfig(profile);
  } catch (error) {
    if (error instanceof AccessError) throw error;
    refuse(error?.code || "host_config_invalid", error?.message || "宿主配置预检失败");
  }
  if (!isKnowuPluginInstalled(profile)) {
    refuse(
      "host_config_invalid",
      "profile 未安装/启用 dsh-knowu 插件：包内 cordis.patch.yml 是 knowu MCP 条目的唯一声明来源，请先安装插件再 apply",
      { reason: "knowu_mcp_entry_missing" },
    );
  }

  const expectedBlock = desiredBlock(params, { silent: true });
  const expectedBlockSha = sha256Hex(expectedBlock);
  const computed = computeApply(preBytes, expectedBlock);
  if (!computed.ok) refuse(computed.reason, "托管块计算被拒绝");
  const blockWillChange = computed.status === "applied";
  const profileWillChange = plan.patchChanged || plan.packageChanged;

  result.block_count = before.blockCount;
  result.block_version = before.blockVersion;
  result.block_sha256 = before.blockSha256;
  result.outside_sha256 = sha256Hex(computed.outside);
  result.old_hooks_state = plan.oldHooksState;
  result.knowu_mcp_entries = 1;
  result.bundle_removals = [...plan.competingBundles];
  result.third_party_unchanged = true;

  if (!blockWillChange && !profileWillChange) {
    result.status = "unchanged";
    result.competing_knowu_entries_remaining = 0;
    // A real successful apply (including unchanged) restores/resets the
    // one-time notice marker; a dry-run never touches it.
    if (!dryRun) clearPromptBlockNoticeState(paths);
    return publicResult(result);
  }
  result.status = "applied";
  if (dryRun) {
    result.dry_run = true;
    result.knowu_mcp_entries = null;
    result.planned = {
      prompt_block: blockWillChange,
      profile_config: profileWillChange,
      disable_ids: plan.disableIds,
      bundle_removals: [...plan.competingBundles],
    };
    return publicResult(result);
  }

  // ---- apply order: prompt block first, then profile overrides -------
  let promptBackup = null;
  let promptChanged = false;
  if (blockWillChange) {
    let run;
    try {
      run = runManagedOperation({
        targetPath: target,
        operation: "apply",
        lockTimeoutMs,
        params,
        onWarning: () => {},
      });
    } catch (error) {
      refuse(error?.code || "atomic_write_failed", error?.message || "托管块写入失败");
    }
    promptChanged = run.bytes_written;
    result.backups = [...run.backups];
    if (run.note_rules) result.note_rules = run.note_rules;
    result.status = "applied";
  } else {
    // acquire lock only for byte verification
    const lockPath = `${target}.knowu.lock`;
    void lockPath;
  }

  let profileChanged = false;
  if (profileWillChange) {
    try {
      const applied = applyProfilePlan(profile, plan, {
        backupWriter: (file, bytes) => writeBackup(file, bytes),
        atomicWriter: (file, bytes) => atomicReplace(file, bytes),
        lockTimeoutMs,
      });
      profileChanged = applied.changed;
      result.backups.push(...applied.backups);
      // ensure the appended override rows are effective for every target id
      for (const id of plan.disableIds) {
        const last = applied.recordsAfter.filter((record) => record.id === id).at(-1);
        if (!last || last.disabled !== true) {
          refuse("legacy_hooks_disable_failed", `停用行 ${id} 写入后校验失败`);
        }
      }
    } catch (error) {
      if (error?.code === "third_party_entry_would_change" || error?.code === "legacy_hooks_disable_failed" || error?.code === "duplicate_knowu_mcp_entry") {
        const wrapped = new AccessError(error.code, error.message, { partial: promptChanged, backups: result.backups });
        wrapped.partial = promptChanged;
        throw wrapped;
      }
      if (error instanceof AccessError) throw error;
      const wrapped = new AccessError(promptChanged ? "apply_partial_failed" : "host_config_invalid", error?.message || "宿主配置写入失败", {
        partial: promptChanged,
        backups: result.backups,
      });
      wrapped.partial = promptChanged;
      throw wrapped;
    }
  }

  // ---- post verification ----------------------------------------------
  try {
    const postBytes = fs.readFileSync(target);
    const postInspect = inspectBytes(postBytes);
    const postScan = scanBlock(postBytes);
    if (postInspect.blockCount !== 1) refuse("atomic_write_failed", "写后校验失败：托管块数量不是 1");
    if (!postScan.present) refuse("atomic_write_failed", "写后校验失败：未找到托管块");
    if (postInspect.blockSha256 !== expectedBlockSha) refuse("atomic_write_failed", "写后校验失败：托管块哈希与当前参数渲染结果不一致");
    if (sha256Hex(postScan.outside) !== result.outside_sha256) refuse("atomic_write_failed", "写后校验失败：块外字节哈希变化");
    const postProfile = readProfile(paths.profileDir);
    const postPlan = planProfileConfig(postProfile);
    if (plan.patchChanged && !postProfile.patchText.startsWith(profile.patchText)) {
      refuse("third_party_entry_would_change", "写后校验失败：profile 补丁原有字节发生变化");
    }
    if (plan.packageChanged && postProfile.packageRaw !== plan.packageTextAfter) {
      refuse("atomic_write_failed", "写后校验失败：profile package.json 与期望字节不一致");
    }
    if (postPlan.disableIds.length > 0) refuse("apply_partial_failed", "写后校验失败：仍存在未停用的旧 hooks 或竞争性 knowu 条目");
    if (postPlan.competingBundles.length > 0) {
      refuse("apply_partial_failed", "写后校验失败：dsh.profile.bundles 仍加载声明 knowu MCP 条目的旧 bundle");
    }
    for (const id of plan.disableIds) {
      if (postPlan.oldHooksInstalled && id === "knowu-dsh-hooks" && postPlan.oldHooksState !== "disabled") {
        refuse("dual_owner_conflict", "旧 hooks 停用未生效，自动注入 owner 不唯一");
      }
    }
    result.block_count = postInspect.blockCount;
    result.block_version = postInspect.blockVersion;
    result.block_sha256 = postInspect.blockSha256;
    result.outside_sha256 = sha256Hex(postScan.outside);
    result.knowu_mcp_entries = 1;
    result.old_hooks_state = postPlan.oldHooksState;
    result.competing_knowu_entries_remaining = postProfile.records
      .filter((r) => r.serverName === "knowu")
      .filter((r) => {
        const matching = postProfile.records.filter((item) => item.id === r.id);
        const last = matching.at(-1);
        return !(last && last.disabled === true);
      }).length + postPlan.competingBundles.length;
    if (result.competing_knowu_entries_remaining > 0) refuse("duplicate_knowu_mcp_entry", "写后仍存在启用的竞争性 knowu MCP 条目");
  } catch (error) {
    if (error instanceof AccessError) {
      if (error.code !== "apply_partial_failed" && promptChanged && !error.partial) {
        const wrapped = new AccessError(error.code, error.message, { ...error.details, partial: true, backups: result.backups });
        wrapped.partial = true;
        throw wrapped;
      }
      throw error;
    }
    refuse("atomic_write_failed", error?.message || "写后校验失败");
  }
  if (result.status === "applied" && !promptChanged && !profileChanged) result.status = "unchanged";
  if (promptChanged || profileChanged) {
    // Minimal undo receipt: only what KnowU itself appended/removed. Rollback
    // never restores whole-file backups (that would drop later third-party edits).
    let priorReceipt = null;
    try {
      const parsed = JSON.parse(fs.readFileSync(applyReceiptPath(paths), "utf8"));
      if (parsed && typeof parsed === "object" && parsed.schema_version === 1) priorReceipt = parsed;
    } catch { /* no prior receipt or unreadable receipt: start a fresh one */ }
    const priorPatch = priorReceipt?.profile?.patch || null;
    const priorPackage = priorReceipt?.profile?.package || null;
    const currentPatchSha = sha256Hex(Buffer.from(profile.patchText, "utf8"));
    const currentPackageSha = typeof profile.packageRaw === "string"
      ? sha256Hex(Buffer.from(profile.packageRaw, "utf8"))
      : null;
    let patchReceipt = null;
    if (plan.patchChanged) {
      patchReceipt = {
        file: "cordis.patch.yml",
        appended_text: plan.appended,
        disable_ids: [...plan.disableIds],
        before_sha256: sha256Hex(Buffer.from(profile.patchText, "utf8")),
        after_sha256: sha256Hex(Buffer.from(profile.patchText + plan.appended, "utf8")),
      };
      if (
        priorPatch?.appended_text
        && currentPatchSha === priorPatch.after_sha256
        && profile.patchText.endsWith(priorPatch.appended_text)
      ) {
        // Accumulate a contiguous suffix across repeated applies so rollback
        // can still undo every KnowU-appended override row.
        patchReceipt.appended_text = priorPatch.appended_text + plan.appended;
        patchReceipt.disable_ids = [...new Set([...(priorPatch.disable_ids || []), ...plan.disableIds])];
        patchReceipt.before_sha256 = priorPatch.before_sha256;
      }
    } else if (
      priorPatch?.appended_text
      && currentPatchSha === priorPatch.after_sha256
      && profile.patchText.endsWith(priorPatch.appended_text)
    ) {
      patchReceipt = priorPatch;
    }
    let packageReceipt = null;
    if (plan.packageChanged) {
      packageReceipt = {
        file: "package.json",
        removed_bundles: [...plan.competingBundles],
        before_sha256: sha256Hex(Buffer.from(profile.packageRaw, "utf8")),
        after_sha256: sha256Hex(Buffer.from(plan.packageTextAfter, "utf8")),
      };
      if (priorPackage && currentPackageSha === priorPackage.after_sha256) {
        packageReceipt.removed_bundles = [...new Set([...(priorPackage.removed_bundles || []), ...plan.competingBundles])];
        packageReceipt.before_sha256 = priorPackage.before_sha256;
      }
    } else if (priorPackage && currentPackageSha === priorPackage.after_sha256) {
      packageReceipt = priorPackage;
    }
    const priorBackups = Array.isArray(priorReceipt?.backups) ? priorReceipt.backups : [];
    const receipt = {
      schema_version: 1,
      operation: "apply",
      created_at: priorReceipt?.created_at || new Date().toISOString(),
      updated_at: new Date().toISOString(),
      prompt: {
        file: "AGENTS.md",
        block_changed: Boolean(promptChanged),
        block_sha256_after: result.block_sha256,
      },
      profile: {
        patch: patchReceipt,
        package: packageReceipt,
      },
      backups: [...new Set([...priorBackups, ...result.backups])],
    };
    try {
      atomicWriteJson(applyReceiptPath(paths), receipt);
      result.apply_receipt = { written: true, path: "<data_root>/connect/apply-receipt.json", rollback_available: true };
    } catch (error) {
      result.apply_receipt = {
        written: false,
        error_code: error?.code || "IOError",
        note: "apply 已生效，但回滚收据写入失败；如需回滚请按返回的备份路径手动恢复",
      };
    }
  }
  if (!dryRun) clearPromptBlockNoticeState(paths);
  return publicResult(result);
}

export function runUnapply(paths, params, { dryRun = false } = {}) {
  const target = promptFilePath(paths);
  let preBytes = Buffer.alloc(0);
  let existed = true;
  try {
    preBytes = fs.readFileSync(target);
  } catch (error) {
    if (error?.code === "ENOENT") {
      preBytes = Buffer.alloc(0);
      existed = false;
    } else {
      refuse("prompt_file_unreadable", `目标规则文件不可读：${error?.code || "IOError"}`);
    }
  }
  const before = inspectBytes(preBytes);
  if (before.malformed) refuse(before.malformed, "托管块标记结构非法，拒绝写入");
  if (before.blockCount > 1) refuse("managed_block_duplicate", "存在多个托管块，拒绝猜测合并");
  const unapply = computeUnapply(preBytes);
  if (!unapply.ok) refuse(unapply.reason, "托管块计算被拒绝");
  const result = {
    operation: "unapply",
    status: unapply.status,
    block_count: before.blockCount,
    block_version: before.blockVersion,
    block_sha256: before.blockSha256,
    outside_sha256: sha256Hex(unapply.outside),
    backups: [],
    reasons: [],
    profile_kept: true,
    rollback_hint: "unapply 只移除 AGENTS.md 托管块，不会撤销 apply 对 profile 的停用行/bundle 移除；如需回到 apply 前状态，请在同一 DSH 会话运行 rollback --json（依据 data/connect/apply-receipt.json，仅撤销 KnowU 记录的改动）",
  };
  if (unapply.status === "absent") {
    // Explicit real unapply is a user decision to disconnect; dry-run never
    // records it.
    if (!dryRun) markPromptBlockNoticeDeclined(paths, { reasonCode: "explicit_unapply" });
    return result;
  }
  if (dryRun) {
    result.bytes_written = false;
    result.dry_run = true;
    return result;
  }
  const lockTimeoutMs = params.get("access.lock.timeout_ms");
  let run;
  try {
    run = runManagedOperation({ targetPath: target, operation: "unapply", lockTimeoutMs });
  } catch (error) {
    refuse(error?.code || "atomic_write_failed", error?.message || "取消托管块失败");
  }
  result.status = run.status;
  result.block_count = run.block_count;
  result.block_version = run.block_version;
  result.block_sha256 = run.block_sha256;
  result.outside_sha256 = run.outside_sha256;
  result.backups = run.backups;
  const postBytes = fs.readFileSync(target);
  if (postBytes.length && !existed) refuse("atomic_write_failed", "取消后出现意外文件");
  if (sha256Hex(postBytes) !== result.outside_sha256) refuse("atomic_write_failed", "取消后文件字节不等于 outside");
  if (!dryRun) markPromptBlockNoticeDeclined(paths, { reasonCode: "explicit_unapply" });
  return result;
}

export function runRollback(paths, params, { dryRun = false } = {}) {
  const target = promptFilePath(paths);
  const { present: receiptPresent, file: receiptFile, receipt } = readApplyReceipt(paths);
  let preBytes = Buffer.alloc(0);
  try {
    preBytes = fs.readFileSync(target);
  } catch (error) {
    if (error?.code !== "ENOENT") refuse("prompt_file_unreadable", `目标规则文件不可读：${error?.code || "IOError"}`);
  }
  const before = inspectBytes(preBytes);
  if (before.malformed) refuse(before.malformed, "托管块标记结构非法，拒绝写入");
  if (before.blockCount > 1) refuse("managed_block_duplicate", "存在多个托管块，拒绝猜测合并");
  const unapply = computeUnapply(preBytes);
  if (!unapply.ok) refuse(unapply.reason, "托管块计算被拒绝");

  let profile;
  let profilePlan;
  try {
    profile = readProfile(paths.profileDir);
    profilePlan = planProfileRollback(profile, receipt);
  } catch (error) {
    if (error instanceof AccessError) throw error;
    refuse(error?.code || "host_config_invalid", error?.message || "profile 回滚预检失败");
  }
  const manualActions = [];
  if (profilePlan.changes.patch.action === "manual_required") manualActions.push(profilePlan.changes.patch.message);
  if (profilePlan.changes.package.action === "manual_required") manualActions.push(profilePlan.changes.package.message);
  const blockWillChange = unapply.status === "removed";
  const profileWillChange = profilePlan.patchChanged || profilePlan.packageChanged;
  const result = {
    operation: "rollback",
    status: "unchanged",
    receipt_found: receiptPresent,
    receipt_file: "<data_root>/connect/apply-receipt.json",
    block: {
      status: unapply.status,
      block_count: before.blockCount,
      block_version: before.blockVersion,
      block_sha256: before.blockSha256,
      outside_sha256: sha256Hex(unapply.outside),
      backups: [],
    },
    profile: profilePlan.changes,
    backups: [],
    manual_actions: manualActions,
    bytes_written: false,
  };
  if (dryRun) {
    result.dry_run = true;
    result.planned = { prompt_block: blockWillChange, profile_patch: profilePlan.patchChanged, profile_package: profilePlan.packageChanged };
    return result;
  }
  if (!blockWillChange && !profileWillChange) {
    result.status = manualActions.length ? "manual_required" : "unchanged";
    if (manualActions.length === 0 && receiptPresent) {
      // Complete (idempotent) rollback: retire the stale receipt.
      try { fs.rmSync(receiptFile, { force: true }); } catch { /* best effort */ }
    }
    if (manualActions.length === 0) {
      // Complete rollback is an explicit disconnect: decline the notice.
      markPromptBlockNoticeDeclined(paths, { reasonCode: "explicit_rollback" });
    }
    return result;
  }
  const lockTimeoutMs = params.get("access.lock.timeout_ms");
  let profileChanged = false;
  let promptChanged = false;
  const partialError = (message, code = "rollback_partial_failed") => {
    const wrapped = new AccessError(code, message, {
      partial: true,
      backups: [...result.backups],
      rollback_complete: false,
    });
    wrapped.partial = true;
    return wrapped;
  };
  if (profileWillChange) {
    try {
      const applied = applyProfileRollback(profile, profilePlan, {
        backupWriter: (file, bytes) => {
          const backup = writeBackup(file, bytes);
          result.backups.push(backup);
          return backup;
        },
        atomicWriter: (file, bytes) => atomicReplace(file, bytes),
        lockTimeoutMs,
      });
      profileChanged = applied.changed;
    } catch (error) {
      let profileWrote = false;
      try {
        const afterError = readProfile(paths.profileDir);
        profileWrote = afterError.patchText !== profile.patchText || afterError.packageRaw !== profile.packageRaw;
      } catch { /* cannot inspect; report no verified partial write */ }
      const wrapped = new AccessError(error?.code || "host_config_invalid", error?.message || "profile 回滚写入失败", {
        partial: profileWrote,
        backups: [...result.backups],
        rollback_complete: false,
      });
      wrapped.partial = profileWrote;
      throw wrapped;
    }
  }
  if (blockWillChange) {
    let run;
    try {
      run = runManagedOperation({ targetPath: target, operation: "unapply", lockTimeoutMs });
    } catch (error) {
      const wrapped = new AccessError(profileChanged ? "rollback_partial_failed" : (error?.code || "atomic_write_failed"), error?.message || "移除托管块失败", {
        partial: profileChanged,
        backups: result.backups,
        rollback_complete: false,
      });
      wrapped.partial = profileChanged;
      throw wrapped;
    }
    promptChanged = Boolean(run.bytes_written);
    result.block = {
      status: run.status,
      block_count: run.block_count,
      block_version: run.block_version,
      block_sha256: run.block_sha256,
      outside_sha256: run.outside_sha256,
      backups: run.backups,
    };
    result.backups.push(...run.backups);
    const postBytes = fs.readFileSync(target);
    if (sha256Hex(postBytes) !== result.block.outside_sha256) {
      throw partialError("移除托管块后文件字节校验失败，请按备份恢复");
    }
  }
  if (profileChanged) {
    try {
      const postProfile = readProfile(paths.profileDir);
      if (postProfile.patchText !== profilePlan.newPatchText || postProfile.packageRaw !== profilePlan.newPackageText) {
        throw partialError("profile 回滚后回读与期望字节不一致，请按备份恢复");
      }
    } catch (error) {
      if (error instanceof AccessError) throw error;
      throw partialError("profile 回滚后回读校验失败，请按备份恢复");
    }
  }
  result.bytes_written = profileChanged || promptChanged;
  result.status = manualActions.length ? "manual_required" : "rolled_back";
  if (manualActions.length === 0) {
    // Complete rollback: retire the receipt so a later apply starts cleanly.
    try { fs.rmSync(receiptFile, { force: true }); } catch { /* best effort */ }
    result.receipt_retained = false;
  } else {
    result.receipt_retained = receiptPresent;
  }
  if (manualActions.length === 0) {
    markPromptBlockNoticeDeclined(paths, { reasonCode: "explicit_rollback" });
  }
  return result;
}
