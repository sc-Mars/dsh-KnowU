// Backup + atomic replace + exclusive target lock primitives shared by access writes.
import crypto from "node:crypto";
import fs from "node:fs";
import path from "node:path";

export function sha256Hex(input) {
  return crypto.createHash("sha256").update(input).digest("hex");
}

export function sha256File(file) {
  return sha256Hex(fs.readFileSync(file));
}

export function utcBackupStamp(date = new Date()) {
  const iso = date.toISOString(); // YYYY-MM-DDTHH:MM:SS.mmmZ
  return `${iso.slice(0, 4)}${iso.slice(5, 7)}${iso.slice(8, 10)}T${iso.slice(11, 13)}${iso.slice(14, 16)}${iso.slice(17, 19)}${iso.slice(20, 23)}Z`;
}

export function backupNameFor(target, stamp, existsFn = fs.existsSync) {
  const base = `${target}.bak_knowu_${stamp}`;
  if (!existsFn(base)) return base;
  for (let n = 1; n < 10000; n += 1) {
    const candidate = `${base}-${n}`;
    if (!existsFn(candidate)) return candidate;
  }
  const error = new Error("backup_failed: exhausted backup name suffixes");
  error.code = "backup_failed";
  throw error;
}

function symlinkError() {
  const error = new Error("atomic_write_symlink: 目标是符号链接/junction，拒绝用普通文件替换链接本身；请先解除链接或直接编辑其指向的真实文件后重试");
  error.code = "atomic_write_symlink";
  return error;
}

// Refuse to replace a symlink/junction with a regular file. Returns
// { exists, mode } for the existing target without following the link.
export function assertWritableTarget(target) {
  let stat;
  try {
    stat = fs.lstatSync(target);
  } catch (error) {
    if (error?.code === "ENOENT") return { exists: false, mode: null };
    const wrapped = new Error(`atomic_write_failed: ${error?.code || "IOError"}`);
    wrapped.code = "atomic_write_failed";
    throw wrapped;
  }
  if (stat.isSymbolicLink()) throw symlinkError();
  return { exists: true, mode: stat.mode & 0o777 };
}

// Write the pre-write bytes into a sibling backup and verify the copy's sha256.
// The backup inherits the original file's permission bits (new files use 0600).
export function writeBackup(target, preBytes) {
  let mode = 0o600;
  try {
    const stat = fs.statSync(target);
    if (stat.isFile()) mode = stat.mode & 0o777;
  } catch { /* target may be absent; keep owner-only default */ }
  const backup = backupNameFor(target, utcBackupStamp());
  try {
    fs.writeFileSync(backup, preBytes, { flag: "wx", mode });
    try { fs.chmodSync(backup, mode); } catch { /* permission bit preservation is best effort on Windows */ }
  } catch (error) {
    const wrapped = new Error(`backup_failed: ${error?.code || "IOError"}`);
    wrapped.code = "backup_failed";
    throw wrapped;
  }
  if (sha256File(backup) !== sha256Hex(preBytes)) {
    const error = new Error("backup_failed: backup hash mismatch");
    error.code = "backup_failed";
    throw error;
  }
  return backup;
}

// Same-directory temp file (prefix .knowu.tmp.) -> full write -> fsync -> hash verify -> rename.
export function atomicReplace(target, bytes, { mode } = {}) {
  const dir = path.dirname(target);
  const base = path.basename(target);
  const temp = path.join(dir, `.knowu.tmp.${base}.${process.pid}.${crypto.randomBytes(6).toString("hex")}`);
  let handle = null;
  try {
    // Never replace a symlink itself with a regular file; keep the link intact.
    const existing = assertWritableTarget(target);
    const effectiveMode = typeof mode === "number" ? mode : (existing.exists ? existing.mode : 0o600);
    handle = fs.openSync(temp, "wx", effectiveMode);
    fs.writeFileSync(handle, bytes);
    fs.fsyncSync(handle);
    fs.closeSync(handle);
    handle = null;
    const expected = sha256Hex(bytes);
    if (sha256File(temp) !== expected) {
      const error = new Error("atomic_write_failed: temp hash mismatch");
      error.code = "atomic_write_failed";
      throw error;
    }
    if (typeof effectiveMode === "number") {
      try { fs.chmodSync(temp, effectiveMode); } catch { /* permission bit preservation is SHOULD */ }
    }
    fs.renameSync(temp, target);
    try {
      const dirHandle = fs.openSync(dir, "r");
      try { fs.fsyncSync(dirHandle); } catch { /* directory fsync is best effort on Windows */ }
      fs.closeSync(dirHandle);
    } catch { /* best effort */ }
  } catch (error) {
    if (handle !== null) {
      try { fs.closeSync(handle); } catch { /* ignore */ }
    }
    try { fs.rmSync(temp, { force: true }); } catch { /* own temp only */ }
    if (error && typeof error.code === "string" && error.code.startsWith("atomic_write_")) throw error;
    const wrapped = new Error(`atomic_write_failed: ${error?.code || "IOError"}`);
    wrapped.code = "atomic_write_failed";
    throw wrapped;
  }
  return temp;
}

// Exclusive lock file with bounded wait; stale lock detection is pid based (never steal a live owner).
export function acquireLock(lockPath, timeoutMs, { pollMs = 50 } = {}) {
  fs.mkdirSync(path.dirname(lockPath), { recursive: true });
  const deadline = Date.now() + Math.max(0, timeoutMs);
  for (;;) {
    try {
      const fd = fs.openSync(lockPath, "wx");
      fs.writeFileSync(fd, JSON.stringify({ pid: process.pid, at: new Date().toISOString() }));
      fs.closeSync(fd);
      return {
        path: lockPath,
        release() { try { fs.rmSync(lockPath, { force: true }); } catch { /* ignore */ } },
      };
    } catch (error) {
      if (error?.code !== "EEXIST") {
        const wrapped = new Error(`lock_failed: ${error?.code || "IOError"}`);
        wrapped.code = "lock_failed";
        throw wrapped;
      }
      try {
        const raw = JSON.parse(fs.readFileSync(lockPath, "utf8"));
        const pid = Number(raw?.pid);
        let alive = false;
        if (Number.isInteger(pid) && pid > 0) {
          try { process.kill(pid, 0); alive = true; } catch (probe) { alive = probe?.code === "EPERM"; }
        }
        const age = Date.now() - (fs.statSync(lockPath).mtimeMs || 0);
        if (!alive && age > 1000) {
          try { fs.rmSync(lockPath, { force: true }); } catch { /* another contender */ }
          continue;
        }
      } catch { /* lock vanished or unreadable: retry */ }
      if (Date.now() >= deadline) {
        const timeout = new Error("lock timeout");
        timeout.code = "timeout";
        throw timeout;
      }
      const sleep = Math.max(1, Math.min(pollMs, Math.max(1, deadline - Date.now())));
      Atomics.wait(new Int32Array(new SharedArrayBuffer(4)), 0, 0, sleep);
    }
  }
}

export function atomicWriteJson(file, value, options = {}) {
  const bytes = Buffer.from(`${JSON.stringify(value, null, 2)}\n`, "utf8");
  fs.mkdirSync(path.dirname(file), { recursive: true });
  return atomicReplace(file, bytes, options);
}
