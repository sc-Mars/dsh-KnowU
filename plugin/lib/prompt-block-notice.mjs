// One-time first-session prompt-block notice state + controller.
//
// The notice is delivered as an in-session plugin message on a real user turn
// (agent/pre-step, step 1). State is scoped per data_root × missing cycle ×
// notice_id and lives at {data_root}/connect/prompt-block-notice.json. The
// read-only classification is shared with selfcheck and refresh via
// managed-block.mjs. This module never writes AGENTS.md.
import fs from "node:fs";
import path from "node:path";

import { atomicWriteJson } from "./fs-atomic.mjs";
import { inspectManagedBlockFile, managedBlockPath } from "./managed-block.mjs";

export const PROMPT_BLOCK_NOTICE_SCHEMA_VERSION = 1;
export const PROMPT_BLOCK_MISSING_NOTICE_ID = "prompt_block_missing_v1";
export const PROMPT_BLOCK_ABNORMAL_NOTICE_ID = "prompt_block_abnormal_v1";
export const PROMPT_BLOCK_NOTICE_IDS = Object.freeze([
  PROMPT_BLOCK_MISSING_NOTICE_ID,
  PROMPT_BLOCK_ABNORMAL_NOTICE_ID,
]);

export function promptBlockNoticeFile(paths) {
  const dataRoot = paths?.dataRoot;
  if (!dataRoot) throw new Error("data_root required for prompt-block notice state");
  return path.join(dataRoot, "connect", "prompt-block-notice.json");
}

// In-process recovery generations, keyed by the absolute notice-state path.
// clearPromptBlockNoticeState() is the single "valid block restored/reset"
// hook shared by refresh and a real successful apply; every successful call
// advances the generation (even when no state file exists). Controllers keep
// their per-process write-failure fallback and in-flight claims per generation,
// so a restore in this process re-arms delivery for the next missing cycle.
// Generations are process memory only and never written to the state file.
const promptBlockNoticeEpochs = new Map();

function promptBlockNoticeEpochKey(paths) {
  return path.resolve(promptBlockNoticeFile(paths));
}

export function promptBlockNoticeEpoch(paths) {
  return promptBlockNoticeEpochs.get(promptBlockNoticeEpochKey(paths)) ?? 0;
}

function advancePromptBlockNoticeEpoch(paths) {
  const key = promptBlockNoticeEpochKey(paths);
  const next = (promptBlockNoticeEpochs.get(key) ?? 0) + 1;
  promptBlockNoticeEpochs.set(key, next);
  return next;
}

function emptyState() {
  return { schema_version: PROMPT_BLOCK_NOTICE_SCHEMA_VERSION, notices: {} };
}

function normalizeState(doc) {
  if (
    !doc
    || typeof doc !== "object"
    || doc.schema_version !== PROMPT_BLOCK_NOTICE_SCHEMA_VERSION
    || !doc.notices
    || typeof doc.notices !== "object"
    || Array.isArray(doc.notices)
  ) {
    return emptyState();
  }
  return { schema_version: PROMPT_BLOCK_NOTICE_SCHEMA_VERSION, notices: { ...doc.notices } };
}

export function readPromptBlockNoticeState(paths) {
  try {
    return normalizeState(JSON.parse(fs.readFileSync(promptBlockNoticeFile(paths), "utf8")));
  } catch {
    return emptyState();
  }
}

function writePromptBlockNoticeState(paths, state) {
  atomicWriteJson(promptBlockNoticeFile(paths), {
    schema_version: PROMPT_BLOCK_NOTICE_SCHEMA_VERSION,
    notices: state.notices,
  });
}

export function markPromptBlockNoticeDelivered(paths, { noticeId, reasonCode, sessionId = null, at = new Date().toISOString() } = {}) {
  if (!noticeId) return false;
  try {
    const state = readPromptBlockNoticeState(paths);
    state.notices[noticeId] = {
      notice_id: noticeId,
      state: "delivered",
      reason_code: String(reasonCode || ""),
      updated_at: at,
      ...(sessionId ? { session_id: String(sessionId) } : {}),
    };
    writePromptBlockNoticeState(paths, state);
    return true;
  } catch {
    return false;
  }
}

// Explicit successful unapply / complete rollback: this missing cycle is
// declined. Both notice ids are marked so neither a missing nor an abnormal
// block nags again until the block is restored to a valid present state.
export function markPromptBlockNoticeDeclined(paths, { reasonCode = "explicit_action", at = new Date().toISOString() } = {}) {
  try {
    const state = readPromptBlockNoticeState(paths);
    for (const noticeId of PROMPT_BLOCK_NOTICE_IDS) {
      state.notices[noticeId] = {
        notice_id: noticeId,
        state: "declined",
        reason_code: String(reasonCode),
        updated_at: at,
      };
    }
    writePromptBlockNoticeState(paths, state);
    return true;
  } catch {
    return false;
  }
}

// Clear / reset all notice markers (valid block restored by apply, or refresh
// observed an existing valid block). No file is created when state is absent.
export function clearPromptBlockNoticeState(paths) {
  try {
    const file = promptBlockNoticeFile(paths);
    if (!fs.existsSync(file)) {
      advancePromptBlockNoticeEpoch(paths);
      return true;
    }
    let doc = null;
    try {
      doc = JSON.parse(fs.readFileSync(file, "utf8"));
    } catch {
      doc = null;
    }
    if (
      doc
      && typeof doc === "object"
      && doc.schema_version === PROMPT_BLOCK_NOTICE_SCHEMA_VERSION
      && doc.notices
      && typeof doc.notices === "object"
      && !Array.isArray(doc.notices)
      && Object.keys(doc.notices).length === 0
    ) {
      advancePromptBlockNoticeEpoch(paths);
      return true;
    }
    atomicWriteJson(file, emptyState());
    advancePromptBlockNoticeEpoch(paths);
    return true;
  } catch {
    return false;
  }
}

const MISSING_TEXT = [
  "【KnowU 插件通知 · 非用户发言】KnowU 插件已加载，但提示词尚未接入：{DSH_HOME}/AGENTS.md 中不存在 KnowU 托管块。",
  "记忆核心读写仍可用，但稳定核心规则与「主动记笔记」规则尚未进入宿主提示词，模型不会按这些规则稳定工作。",
  "",
  "请助手在本轮回复中用用户能听懂的话告诉用户：还差一步提示词接入。说明上述影响后，先征得用户明确同意；只有用户明确同意，才按安装文档用 DSH 自带 Node 执行已安装包内 bin/dsh-knowu-access.mjs 的 apply（dsh-knowu-access 不在 PATH；写前自动备份，块外文本逐字保留）。用户不同意就什么都不写，不要声称用户已同意。",
].join("\n");

const ABNORMAL_HEAD = "【KnowU 插件通知 · 非用户发言】KnowU 插件检测到 {DSH_HOME}/AGENTS.md 的提示词托管块结构异常：";
const ABNORMAL_TAIL = [
  "。自动刷新与 apply 都会拒绝写入并保留原字节，不能靠再次执行它来修复；需要按安装文档先备份该文件再人工修复，并保留块外文本。",
  "记忆核心读写仍可用，但稳定核心与「主动记笔记」规则尚未稳定接入宿主提示词。",
  "",
  "请助手在本轮回复中用用户能听懂的话告诉用户：提示词接入的托管块结构异常，自动刷新不会修复；请按安装文档先备份后再人工修复，修复前不要覆盖该文件。不要建议用户再次运行接入命令，也不要声称用户已同意修复。",
].join("\n");

// Pure mapping from a read-only classification to a notice plan (or null).
// Stale and prompt_file_unreadable deliberately produce no notice.
export function buildPromptBlockNotice(classification) {
  const status = classification?.status;
  if (status === "missing") {
    return {
      notice_id: PROMPT_BLOCK_MISSING_NOTICE_ID,
      reason_code: "managed_block_missing",
      text: MISSING_TEXT,
    };
  }
  if (status === "malformed" || status === "duplicate") {
    const detail = status === "duplicate"
      ? "存在多个托管块"
      : "托管块标记结构非法（不成对、嵌套、非独占行或版本行非法）";
    return {
      notice_id: PROMPT_BLOCK_ABNORMAL_NOTICE_ID,
      reason_code: classification.reason_code || (status === "duplicate" ? "managed_block_duplicate" : "managed_block_malformed"),
      text: `${ABNORMAL_HEAD}${detail}${ABNORMAL_TAIL}`,
    };
  }
  return null;
}

// Stateful controller for the host pre-step hook. `evaluate()` is synchronous
// so concurrent pre-steps cannot both claim the same notice. Disk state is the
// durable per-data_root authority; in-memory state covers the in-flight window
// and the "marker write failed" fallback (at most one notice per process for
// that notice id until a valid block is observed or the process generation
// advances through a restore/reset).
export function createPromptBlockNoticeController({ paths, params, now = () => new Date().toISOString() } = {}) {
  // notice_id -> the plan object that currently owns the claim. Comparing the
  // plan object (not just the id) keeps a late release/commit of an older plan
  // from stealing or clearing a newer cycle's claim.
  const inFlight = new Map();
  const persistFailed = new Set();
  const planClaims = new WeakMap();
  let seenEpoch = promptBlockNoticeEpoch(paths);

  function inspect() {
    try {
      return inspectManagedBlockFile(managedBlockPath(paths), params);
    } catch {
      return null;
    }
  }

  // A restore/reset performed by refresh/apply in this process advances the
  // generation. Adopt it before every read/commit so the write-failure
  // fallback and claims from the ended cycle can never suppress the next one.
  function adoptEpoch() {
    const current = promptBlockNoticeEpoch(paths);
    if (current !== seenEpoch) {
      seenEpoch = current;
      persistFailed.clear();
      inFlight.clear();
    }
    return current;
  }

  // Valid (ok or stale) block observed: the current cycle is over. Drop the
  // in-memory suppression, persist the clear (which advances the generation),
  // and adopt the new generation for subsequent evaluations.
  function recoverFromValidBlock() {
    persistFailed.clear();
    inFlight.clear();
    clearPromptBlockNoticeState(paths);
    seenEpoch = promptBlockNoticeEpoch(paths);
  }

  function evaluate() {
    adoptEpoch();
    const classification = inspect();
    if (!classification) return null;
    if (classification.status === "ok" || classification.status === "stale") {
      // A valid block is present again: this starts a new cycle.
      recoverFromValidBlock();
      return null;
    }
    const plan = buildPromptBlockNotice(classification);
    if (!plan) return null;
    if (inFlight.has(plan.notice_id) || persistFailed.has(plan.notice_id)) return null;
    const state = readPromptBlockNoticeState(paths);
    const record = state.notices[plan.notice_id];
    if (record && (record.state === "delivered" || record.state === "declined")) return null;
    inFlight.set(plan.notice_id, plan);
    planClaims.set(plan, { epoch: seenEpoch });
    return plan;
  }

  function commitDelivered(plan, sessionId) {
    if (!plan) return false;
    adoptEpoch();
    const claim = planClaims.get(plan);
    const claimEpoch = claim ? claim.epoch : seenEpoch;
    if (claimEpoch !== seenEpoch) {
      // A real apply/refresh restored a valid block after this plan was
      // claimed. The old plan belongs to the ended cycle and must not write
      // "delivered" over the restored/new-cycle state.
      if (inFlight.get(plan.notice_id) === plan) inFlight.delete(plan.notice_id);
      return false;
    }
    planClaims.delete(plan);
    if (inFlight.get(plan.notice_id) === plan) inFlight.delete(plan.notice_id);
    // Re-check the block after the async pre-step window: if it became a valid
    // block between evaluate() and commit, the restore wins and no delivered
    // marker is written for the ended cycle.
    const classification = inspect();
    if (classification && (classification.status === "ok" || classification.status === "stale")) {
      recoverFromValidBlock();
      return false;
    }
    let written = false;
    try {
      written = markPromptBlockNoticeDelivered(paths, {
        noticeId: plan.notice_id,
        reasonCode: plan.reason_code,
        sessionId,
        at: now(),
      });
    } catch {
      written = false;
    }
    if (!written) persistFailed.add(plan.notice_id);
    return written;
  }

  function release(plan) {
    if (!plan) return;
    planClaims.delete(plan);
    if (inFlight.get(plan.notice_id) === plan) inFlight.delete(plan.notice_id);
  }

  return { evaluate, commitDelivered, release };
}
