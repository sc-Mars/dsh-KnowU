// Managed prompt-block algorithm (plugin-minimum-loop contract §5, PB-01..PB-11).
// Operates on raw bytes so everything outside the managed region stays byte-exact.
import fs from "node:fs";
import path from "node:path";

import {
  STABLE_CORE_BEGIN,
  STABLE_CORE_END,
  STABLE_CORE_TEXT,
  STABLE_CORE_VERSION,
  renderNoteTakingRules,
  renderManagedBlock,
  versionLine,
} from "../generated/stable-core.mjs";
import { acquireLock, assertWritableTarget, atomicReplace, sha256Hex, writeBackup } from "./fs-atomic.mjs";

const LF = Buffer.from("\n");
const BEGIN_BUF = Buffer.from(STABLE_CORE_BEGIN, "utf8");
const END_BUF = Buffer.from(STABLE_CORE_END, "utf8");
const VERSION_LINE = Buffer.from(`${versionLine(STABLE_CORE_VERSION)}\n`, "utf8");
const VERSION_PREFIX_BUF = Buffer.from("<!-- knowu:version:", "utf8");
// PB-02 version line grammar: `<!-- knowu:version:YYYY-MM-DD.<rev> -->`, sole content of the line.
const VERSION_LINE_RE = /^<!-- knowu:version:\d{4}-\d{2}-\d{2}\.\d+ -->$/;

function fail(code, message) {
  const error = new Error(`${code}: ${message}`);
  error.code = code;
  throw error;
}

function countOccurrences(buf, needle) {
  let count = 0;
  let from = 0;
  for (;;) {
    const at = buf.indexOf(needle, from);
    if (at === -1) return count;
    count += 1;
    from = at + needle.length;
  }
}

function findWholeLine(buf, needle) {
  const found = [];
  let from = 0;
  for (;;) {
    const at = buf.indexOf(needle, from);
    if (at === -1) return found;
    const beforeOk = at === 0 || buf[at - 1] === 0x0a;
    const after = at + needle.length;
    // Accept LF and CRLF line endings (a Windows editor may convert the whole
    // file, including the KnowU markers, to CRLF).
    const afterOk = after === buf.length
      || buf[after] === 0x0a
      || (buf[after] === 0x0d && buf[after + 1] === 0x0a);
    if (beforeOk && afterOk) found.push(at);
    from = at + 1;
  }
}

// When a managed block exists its version line MUST be well formed (PB-02): immediately after the
// begin line, occupying one LF-terminated line with no indentation/trailing whitespace, matching
// `YYYY-MM-DD.<rev>`, and with no further version line inside the same block. A valid version line
// whose version/body differs from CT-3 is NOT malformed; PB-04 still replaces it as a whole block.
function versionLineValid(buf, beginIdx, endIdx) {
  const beginLineEnd = beginIdx + BEGIN_BUF.length;
  let versionStart;
  if (buf[beginLineEnd] === 0x0a) versionStart = beginLineEnd + 1;
  else if (buf[beginLineEnd] === 0x0d && buf[beginLineEnd + 1] === 0x0a) versionStart = beginLineEnd + 2;
  else return false; // begin must be line-terminated before a version line
  if (versionStart >= endIdx) return false;
  const versionEnd = buf.indexOf(0x0a, versionStart);
  if (versionEnd === -1 || versionEnd >= endIdx) return false;
  const lineEnd = versionEnd > versionStart && buf[versionEnd - 1] === 0x0d ? versionEnd - 1 : versionEnd;
  const line = buf.toString("utf8", versionStart, lineEnd);
  if (!VERSION_LINE_RE.test(line)) return false;
  // Any further occurrence of the version marker inside the block is a duplicate version line.
  return buf.subarray(versionEnd + 1, endIdx).indexOf(VERSION_PREFIX_BUF) === -1;
}

export function scanBlock(buf) {
  const beginWhole = findWholeLine(buf, BEGIN_BUF);
  const endWhole = findWholeLine(buf, END_BUF);
  const rawBegin = countOccurrences(buf, BEGIN_BUF);
  const rawEnd = countOccurrences(buf, END_BUF);
  if (rawBegin !== beginWhole.length || rawEnd !== endWhole.length) return { kind: "malformed" };
  if (beginWhole.length === 0 && endWhole.length === 0) return { kind: "ok", present: false, count: 0 };
  if (beginWhole.length > 1) return { kind: "duplicate", count: beginWhole.length };
  if (beginWhole.length !== 1 || endWhole.length !== 1) return { kind: "malformed" };
  const beginIdx = beginWhole[0];
  const endIdx = endWhole[0];
  if (endIdx <= beginIdx) return { kind: "malformed" };
  if (!versionLineValid(buf, beginIdx, endIdx)) return { kind: "malformed" };
  // Include the separator line ending before begin (LF, or the whole CRLF) so
  // outside bytes stay byte-exact and no stray CR is left behind.
  const regionStart = beginIdx === 0
    ? 0
    : (beginIdx >= 2 && buf[beginIdx - 2] === 0x0d && buf[beginIdx - 1] === 0x0a ? beginIdx - 2 : beginIdx - 1);
  const afterEnd = endIdx + END_BUF.length;
  let regionEnd = afterEnd;
  if (afterEnd < buf.length) {
    if (buf[afterEnd] === 0x0d && buf[afterEnd + 1] === 0x0a) regionEnd = afterEnd + 2;
    else if (buf[afterEnd] === 0x0a) regionEnd = afterEnd + 1;
  }
  const outside = Buffer.concat([buf.subarray(0, regionStart), buf.subarray(regionEnd)]);
  const blockBytes = buf.subarray(beginIdx, regionEnd);
  return { kind: "ok", present: true, count: 1, regionStart, regionEnd, beginIdx, endIdx, outside, blockBytes };
}

export function desiredBlock(params = null, options = {}) {
  return Buffer.from(renderManagedBlock(params, options), "utf8");
}

export function computeApply(fileBuf, block = desiredBlock()) {
  const scan = scanBlock(fileBuf);
  if (scan.kind === "duplicate") return { ok: false, reason: "managed_block_duplicate", newFile: fileBuf };
  if (scan.kind === "malformed") return { ok: false, reason: "managed_block_malformed", newFile: fileBuf };
  const outside = scan.present ? scan.outside : fileBuf;
  const newFile = Buffer.concat([outside, outside.length ? LF : Buffer.alloc(0), block]);
  const unchanged = scan.present && fileBuf.equals(newFile);
  return { ok: true, status: unchanged ? "unchanged" : "applied", newFile, outside, backupNeeded: !unchanged };
}

export function computeUnapply(fileBuf) {
  const scan = scanBlock(fileBuf);
  if (scan.kind === "duplicate") return { ok: false, reason: "managed_block_duplicate", newFile: fileBuf };
  if (scan.kind === "malformed") return { ok: false, reason: "managed_block_malformed", newFile: fileBuf };
  if (!scan.present) return { ok: true, status: "absent", newFile: fileBuf, outside: fileBuf, backupNeeded: false };
  return { ok: true, status: "removed", newFile: scan.outside, outside: scan.outside, backupNeeded: true };
}

function strictUtf8(buf) {
  try {
    new TextDecoder("utf-8", { fatal: true }).decode(buf);
    return true;
  } catch {
    return false;
  }
}

function blockVersionOf(blockBytes) {
  const idx = blockBytes.indexOf(VERSION_PREFIX_BUF);
  if (idx < 0) return null;
  const newline = blockBytes.indexOf(0x0a, idx);
  if (newline < 0) return null;
  const end = newline > idx && blockBytes[newline - 1] === 0x0d ? newline - 1 : newline;
  const match = /^<!-- knowu:version:(\d{4}-\d{2}-\d{2}\.\d+) -->$/.exec(blockBytes.toString("utf8", idx, end));
  return match ? match[1] : null;
}

export function inspectBytes(buf) {
  if (!strictUtf8(buf)) fail("prompt_file_unreadable", "目标文件不是合法 UTF-8");
  const scan = scanBlock(buf);
  if (scan.kind === "duplicate") return { blockCount: scan.count, blockVersion: null, blockSha256: null, outsideSha256: sha256Hex(buf), malformed: null };
  if (scan.kind === "malformed") return { blockCount: countOccurrences(buf, BEGIN_BUF), blockVersion: null, blockSha256: null, outsideSha256: sha256Hex(buf), malformed: "managed_block_malformed" };
  if (!scan.present) return { blockCount: 0, blockVersion: null, blockSha256: null, outsideSha256: sha256Hex(buf), malformed: null };
  const body = buf.subarray(scan.beginIdx, scan.regionEnd);
  return {
    blockCount: 1,
    blockVersion: blockVersionOf(body),
    blockSha256: sha256Hex(body),
    outsideSha256: sha256Hex(scan.outside),
    malformed: null,
  };
}

export function inspectFile(targetPath) {
  let buf;
  try {
    buf = fs.readFileSync(targetPath);
  } catch (error) {
    if (error?.code === "ENOENT") buf = Buffer.alloc(0);
    else fail("prompt_file_unreadable", `目标文件不可读：${error?.code || "IOError"}`);
  }
  return { buf, ...inspectBytes(buf) };
}

// Apply (or unapply) the managed block against the target file with lock + backup + atomic replace.
export function runManagedOperation({
  targetPath,
  operation,
  lockTimeoutMs = 5000,
  dryRun = false,
  params = null,
  onWarning = null,
  onlyIfPresent = false,
}) {
  if (operation !== "apply" && operation !== "unapply") fail("invalid_operation", "operation 必须是 apply 或 unapply");
  const noteInfo = operation === "apply"
    ? renderNoteTakingRules(params, { onWarning })
    : { enabled: true, fallback: false, rule_version: null, prompt_template_version: null, warnings: [] };
  const noteRules = {
    enabled: noteInfo.enabled,
    fallback: noteInfo.fallback,
    rule_version: noteInfo.rule_version,
    prompt_template_version: noteInfo.prompt_template_version,
    warnings: noteInfo.warnings,
  };
  const lockPath = `${targetPath}.knowu.lock`;
  let lock;
  try {
    lock = acquireLock(lockPath, lockTimeoutMs);
  } catch (error) {
    if (error?.code === "timeout") fail("managed_block_locked", `目标文件锁在 ${lockTimeoutMs}ms 内未释放`);
    fail("managed_block_locked", `无法获取目标文件锁：${error?.code || "IOError"}`);
  }
  try {
    let preBytes;
    let existed = true;
    try {
      preBytes = fs.readFileSync(targetPath);
    } catch (error) {
      if (error?.code === "ENOENT") {
        preBytes = Buffer.alloc(0);
        existed = false;
      } else {
        fail("prompt_file_unreadable", `目标文件不可读：${error?.code || "IOError"}`);
      }
    }
    if (!strictUtf8(preBytes)) fail("prompt_file_unreadable", "目标文件不是合法 UTF-8");
    const before = inspectBytes(preBytes);
    if (before.malformed) fail(before.malformed, "托管块标记结构非法，拒绝写入");
    if (before.blockCount > 1 || (before.blockCount === 0 && countOccurrences(preBytes, BEGIN_BUF) > 0)) {
      fail("managed_block_duplicate", "存在重复的托管块起始标记，拒绝写入");
    }
    if (operation === "apply" && onlyIfPresent && before.blockCount === 0) {
      return {
        operation,
        status: "skipped",
        reason: "no_managed_block",
        block_count: 0,
        block_version: null,
        block_sha256: null,
        outside_sha256: sha256Hex(preBytes),
        backups: [],
        reasons: ["no_managed_block"],
        note_rules: noteRules,
        bytes_written: false,
      };
    }
    const result = operation === "apply"
      ? computeApply(preBytes, desiredBlock(params, { silent: true }))
      : computeUnapply(preBytes);
    if (!result.ok) fail(result.reason, `托管块操作被拒绝（${result.reason}）`);
    const desired = result.newFile;
    const outsideBefore = sha256Hex(result.outside);
    const response = {
      operation,
      status: result.status,
      block_count: before.blockCount,
      block_version: before.blockVersion,
      block_sha256: before.blockSha256,
      outside_sha256: outsideBefore,
      backups: [],
      reasons: [],
      note_rules: noteRules,
    };
    if (result.status === "unchanged" || result.status === "absent") {
      return { ...response, bytes_written: false };
    }
    if (dryRun) return { ...response, bytes_written: false, dry_run: true };
    // Fail on a symlink/junction target before creating a backup or temp file.
    assertWritableTarget(targetPath);
    let mode;
    if (existed) {
      try { mode = fs.statSync(targetPath).mode & 0o777; } catch { mode = undefined; }
    }
    const backup = existed ? writeBackup(targetPath, preBytes) : null;
    if (backup) response.backups.push(backup);
    fs.mkdirSync(path.dirname(targetPath), { recursive: true });
    atomicReplace(targetPath, desired, { mode });
    const postBytes = fs.readFileSync(targetPath);
    if (!postBytes.equals(desired)) fail("atomic_write_failed", "写入后回读与期望结果不一致");
    const after = inspectBytes(postBytes);
    if (operation === "apply" && after.blockCount !== 1) fail("atomic_write_failed", "写入后托管块数量不是 1");
    if (operation === "unapply" && after.blockCount !== 0) fail("atomic_write_failed", "取消后托管块数量不是 0");
    const outsideAfter = sha256Hex(
      operation === "apply" ? scanBlock(postBytes).outside : postBytes,
    );
    if (outsideAfter !== outsideBefore) fail("atomic_write_failed", "块外字节哈希在写入前后不一致");
    return {
      ...response,
      status: result.status,
      block_count: after.blockCount,
      block_version: after.blockVersion,
      block_sha256: after.blockSha256,
      outside_sha256: outsideAfter,
      bytes_written: true,
    };
  } finally {
    lock.release();
  }
}

export { STABLE_CORE_TEXT, STABLE_CORE_VERSION, VERSION_LINE };
