// First-boot portable-runtime bootstrap for the DSH plugin JavaScript entry.
// The clean-machine constraint (no system Python/Node) means provisioning must
// run on DSH's own Node runtime before any Python exists. Layout and marker
// fields match m5_platform.runtime.provisioner so the Python provisioner later
// recognises an installation created here (same version-isolated directory).
import crypto from "node:crypto";
import fs from "node:fs";
import http from "node:http";
import https from "node:https";
import path from "node:path";
import { Worker } from "node:worker_threads";
import zlib from "node:zlib";

import { acquireLock, atomicWriteJson, sha256Hex } from "./fs-atomic.mjs";

function fail(code, message) {
  const error = new Error(`${code}: ${message}`);
  error.code = code;
  throw error;
}

export function platformTag(platform = process.platform, arch = process.arch) {
  const os = platform === "win32" ? "win" : platform === "darwin" ? "darwin" : platform;
  return `${os}-${arch}`;
}

export function loadRuntimeManifest(file) {
  let doc;
  try {
    doc = JSON.parse(fs.readFileSync(file, "utf8"));
  } catch (error) {
    fail("RUNTIME_MANIFEST_INVALID", `运行时清单无法读取：${error?.code || "InvalidJson"}`);
  }
  if (!doc || doc.schema_version !== 1 || typeof doc.manifest_version !== "string" || typeof doc.targets !== "object" || doc.targets === null) {
    fail("RUNTIME_MANIFEST_INVALID", "运行时清单结构不合法");
  }
  return doc;
}

function safeRelativePath(relative) {
  if (typeof relative !== "string" || !relative || relative.includes("\\") || relative.startsWith("/") || /^[A-Za-z]:/.test(relative)) {
    fail("RUNTIME_ARCHIVE_UNSAFE_MEMBER", "运行时归档包含不安全成员路径");
  }
  const normalized = path.posix.normalize(relative);
  if (normalized !== relative || normalized.split("/").some((part) => part === ".." || part === "." || part === "")) {
    fail("RUNTIME_ARCHIVE_UNSAFE_MEMBER", "运行时归档成员路径未规范化或越界");
  }
  return normalized;
}

function fileMatches(root, spec) {
  try {
    const file = path.join(root, ...spec.path.split("/"));
    const stat = fs.statSync(file);
    if (!stat.isFile() || stat.size !== spec.size) return false;
    return sha256Hex(fs.readFileSync(file)) === spec.sha256;
  } catch {
    return false;
  }
}

function inspectInstalled(versionDir, manifestVersion, target) {
  let marker;
  try {
    marker = JSON.parse(fs.readFileSync(path.join(versionDir, "runtime-install.json"), "utf8"));
  } catch {
    return null;
  }
  if (
    marker.schema_version !== 1
    || marker.manifest_version !== manifestVersion
    || marker.platform !== target.platform
    || marker.version !== target.version
    || marker.archive_sha256 !== target.archive.sha256
    || marker.python_executable !== target.python_executable
    || marker.files_verified !== target.files.length
  ) {
    return null;
  }
  for (const spec of target.files) {
    safeRelativePath(spec.path);
    if (!fileMatches(versionDir, spec)) return null;
  }
  return {
    manifestVersion,
    platform: target.platform,
    version: target.version,
    root: versionDir,
    pythonExecutable: path.join(versionDir, ...target.python_executable.split("/")),
    archiveSha256: target.archive.sha256,
    filesVerified: target.files.length,
  };
}

function quarantineDir(target, quarantineRoot, hint) {
  fs.mkdirSync(quarantineRoot, { recursive: true });
  const destination = path.join(quarantineRoot, `${hint}-${Date.now()}-${crypto.randomBytes(3).toString("hex")}`);
  try {
    fs.renameSync(target, destination);
  } catch {
    /* best effort, matches move_to_quarantine semantics */
  }
}

// ---------- archive inspection + extraction primitives ----------
export function listZipMembers(buf) {
  let eocd = -1;
  for (let i = buf.length - 22; i >= Math.max(0, buf.length - 65557); i -= 1) {
    if (buf.readUInt32LE(i) === 0x06054b50) { eocd = i; break; }
  }
  if (eocd < 0) fail("RUNTIME_ARCHIVE_INVALID", "zip 缺少中央目录结尾记录");
  const total = buf.readUInt16LE(eocd + 10);
  let offset = buf.readUInt32LE(eocd + 16);
  const members = new Map();
  for (let n = 0; n < total; n += 1) {
    if (buf.readUInt32LE(offset) !== 0x02014b50) fail("RUNTIME_ARCHIVE_INVALID", "zip 中央目录损坏");
    const method = buf.readUInt16LE(offset + 10);
    const compressedSize = buf.readUInt32LE(offset + 20);
    const uncompressedSize = buf.readUInt32LE(offset + 24);
    const nameLength = buf.readUInt16LE(offset + 28);
    const extraLength = buf.readUInt16LE(offset + 30);
    const commentLength = buf.readUInt16LE(offset + 32);
    const localOffset = buf.readUInt32LE(offset + 42);
    const name = buf.subarray(offset + 46, offset + 46 + nameLength).toString("utf8");
    offset += 46 + nameLength + extraLength + commentLength;
    if (name.endsWith("/")) continue;
    const memberName = safeRelativePath(name);
    if (members.has(memberName)) fail("RUNTIME_ARCHIVE_MEMBER_DUPLICATE", "运行时归档包含重复文件成员");
    members.set(memberName, { method, compressedSize, uncompressedSize, localOffset });
  }
  return members;
}

export function readZipMember(buf, member) {
  const local = member.localOffset;
  if (buf.readUInt32LE(local) !== 0x04034b50) fail("RUNTIME_ARCHIVE_INVALID", "zip 本地文件头损坏");
  const nameLength = buf.readUInt16LE(local + 26);
  const extraLength = buf.readUInt16LE(local + 28);
  const start = local + 30 + nameLength + extraLength;
  const data = buf.subarray(start, start + member.compressedSize);
  let out;
  if (member.method === 0) out = Buffer.from(data);
  else if (member.method === 8) {
    try { out = zlib.inflateRawSync(data); } catch { fail("RUNTIME_ARCHIVE_INVALID", "zip deflate 成员解压失败"); }
  } else fail("RUNTIME_ARCHIVE_INVALID", `不支持的 zip 压缩方法 ${member.method}`);
  if (out.length !== member.uncompressedSize) fail("RUNTIME_ARCHIVE_INVALID", "zip 成员大小不一致");
  return out;
}

// Keep the checksum loops cooperative on the host event loop; the heavy
// whole-tree verification/extraction runs in runtime-bootstrap-worker.mjs.
async function sha256BufferAsync(buffer) {
  const hash = crypto.createHash("sha256");
  const step = 4 * 1024 * 1024;
  for (let offset = 0; offset < buffer.length; offset += step) {
    hash.update(buffer.subarray(offset, Math.min(buffer.length, offset + step)));
    if (offset + step < buffer.length) await new Promise((resolve) => setImmediate(resolve));
  }
  return hash.digest("hex");
}

function sha256FileAsync(file) {
  return new Promise((resolve, reject) => {
    const hash = crypto.createHash("sha256");
    const stream = fs.createReadStream(file);
    stream.on("data", (chunk) => hash.update(chunk));
    stream.once("error", reject);
    stream.once("end", () => resolve(hash.digest("hex")));
  });
}

export function listTarMembers(gzipBuf) {
  let buf;
  try { buf = zlib.gunzipSync(gzipBuf); } catch { fail("RUNTIME_ARCHIVE_INVALID", "tar.gz 解压失败"); }
  const members = new Map();
  let offset = 0;
  while (offset + 512 <= buf.length) {
    const header = buf.subarray(offset, offset + 512);
    if (header.every((byte) => byte === 0)) break;
    const name = header.subarray(0, 100).toString("utf8").replace(/\0.*$/, "");
    const sizeRaw = header.subarray(124, 136).toString("utf8").replace(/\0.*$/, "").trim();
    const size = parseInt(sizeRaw || "0", 8);
    if (!Number.isFinite(size) || size < 0) fail("RUNTIME_ARCHIVE_INVALID", "tar 头大小字段非法");
    const type = String.fromCharCode(header[156] || 0x30);
    const prefix = header.subarray(345, 500).toString("utf8").replace(/\0.*$/, "");
    const fullName = prefix ? `${prefix}/${name}` : name;
    const dataStart = offset + 512;
    if (type === "0" || type === "\0") {
      const memberName = safeRelativePath(fullName);
      if (members.has(memberName)) fail("RUNTIME_ARCHIVE_MEMBER_DUPLICATE", "运行时归档包含重复文件成员");
      members.set(memberName, { dataStart, size });
    } else if (type !== "5") {
      fail("RUNTIME_ARCHIVE_UNSAFE_MEMBER", "运行时归档只允许普通文件与目录，拒绝链接或设备条目");
    }
    offset = dataStart + Math.ceil(size / 512) * 512;
  }
  return { buf, members };
}

function validateMemberSet(foundNames, expectedPaths) {
  const found = new Set(foundNames);
  const expected = new Set(expectedPaths);
  const extra = [...found].filter((name) => !expected.has(name)).sort();
  const missing = [...expected].filter((name) => !found.has(name)).sort();
  if (extra.length) fail("RUNTIME_ARCHIVE_EXTRA_MEMBER", `运行时归档包含清单外成员：${extra.join(",")}`);
  if (missing.length) fail("RUNTIME_ARCHIVE_MISSING_MEMBER", `运行时归档缺少清单内成员：${missing.join(",")}`);
}

// ---------- download ----------
// Some CDNs (e.g. ModelScope) reject requests with no User-Agent (HTTP 403). Keep the
// value in sync with m5_platform/download/policy.py DOWNLOAD_USER_AGENT.
export const RUNTIME_DOWNLOAD_USER_AGENT = "dsh-knowu/5.1.0";

// Mirrors m5_platform/download/policy.py redirect families for the runtime's
// two distribution vendors. A source may redirect only to itself, its manifest
// peers, or these vendor CDN suffixes (label-boundary checked).
const RUNTIME_REDIRECT_FAMILIES = [
  ["modelscope.cn", ["modelscope.cn", "modelscope.ai"]],
  ["modelscope.ai", ["modelscope.ai", "modelscope.cn"]],
  ["github.com", ["github.com", "githubusercontent.com", "githubassets.com"]],
  ["githubusercontent.com", ["githubusercontent.com", "github.com"]],
  ["huggingface.co", ["huggingface.co", "hf.co"]],
  ["hf-mirror.com", ["hf-mirror.com", "huggingface.co", "hf.co"]],
  ["hf.co", ["hf.co", "huggingface.co"]],
];

function hostHasSuffix(host, suffix) {
  return host === suffix || host.endsWith(`.${suffix}`);
}

function redirectSuffixesFor(sourceHost) {
  const host = String(sourceHost || "").toLowerCase().replace(/\.$/, "");
  for (const [sourceSuffix, redirectSuffixes] of RUNTIME_REDIRECT_FAMILIES) {
    if (hostHasSuffix(host, sourceSuffix)) return redirectSuffixes;
  }
  return [];
}

export function runtimeRedirectHostAllowed(targetHost, { allowedHosts = [], sourceHost = "" } = {}) {
  const host = String(targetHost || "").toLowerCase().replace(/\.$/, "");
  if (!host) return false;
  const allowed = new Set([...allowedHosts].map((item) => String(item || "").toLowerCase().replace(/\.$/, "")).filter(Boolean));
  if (allowed.has(host)) return true;
  return redirectSuffixesFor(sourceHost).some((suffix) => hostHasSuffix(host, suffix));
}

function isLoopbackHostname(hostname) {
  return hostname === "127.0.0.1" || hostname === "localhost" || hostname === "[::1]" || hostname === "::1";
}

function downloadOnce(urlString, { timeoutMs, maxRedirects = 5, maxBytes = null, allowedHosts = [], sourceHost = null, sourceLoopback = false, redirect = false }) {
  return new Promise((resolve, reject) => {
    let parsed;
    try { parsed = new URL(urlString); } catch { reject(Object.assign(new Error("url invalid"), { code: "RUNTIME_DOWNLOAD_FAILED" })); return; }
    const loopback = isLoopbackHostname(parsed.hostname);
    if (parsed.protocol !== "https:" && !(parsed.protocol === "http:" && loopback)) {
      reject(Object.assign(new Error("仅允许 https 或回环 http 测试源"), { code: "RUNTIME_SOURCE_NOT_ALLOWED" }));
      return;
    }
    const originHost = sourceHost || parsed.hostname;
    if (redirect) {
      if (loopback && !sourceLoopback) {
        reject(Object.assign(new Error("重定向不得降级到回环 http"), { code: "RUNTIME_SOURCE_NOT_ALLOWED" }));
        return;
      }
      if (!loopback && !runtimeRedirectHostAllowed(parsed.hostname, { allowedHosts, sourceHost: originHost })) {
        reject(Object.assign(new Error(`重定向到未授权主机：${parsed.hostname}`), { code: "RUNTIME_SOURCE_NOT_ALLOWED" }));
        return;
      }
    }
    const client = parsed.protocol === "https:" ? https : http;
    const request = client.get(parsed, { timeout: timeoutMs, headers: { "User-Agent": RUNTIME_DOWNLOAD_USER_AGENT } }, (response) => {
      const status = response.statusCode || 0;
      if (status >= 300 && status < 400 && response.headers.location) {
        response.resume();
        if (maxRedirects <= 0) { reject(Object.assign(new Error("redirect limit"), { code: "RUNTIME_DOWNLOAD_FAILED" })); return; }
        const next = new URL(response.headers.location, parsed).toString();
        downloadOnce(next, {
          timeoutMs,
          maxRedirects: maxRedirects - 1,
          maxBytes,
          allowedHosts,
          sourceHost: originHost,
          sourceLoopback,
          redirect: true,
        }).then(resolve, reject);
        return;
      }
      if (status !== 200) {
        response.resume();
        reject(Object.assign(new Error(`HTTP ${status}`), { code: "RUNTIME_DOWNLOAD_FAILED" }));
        return;
      }
      const declaredLength = Number(response.headers["content-length"]);
      if (Number.isFinite(declaredLength) && declaredLength < 0) {
        response.resume();
        reject(Object.assign(new Error("invalid Content-Length"), { code: "RUNTIME_DOWNLOAD_FAILED" }));
        return;
      }
      if (maxBytes !== null && Number.isFinite(declaredLength) && declaredLength > maxBytes) {
        response.resume();
        reject(Object.assign(new Error("响应体超过清单归档大小上限"), { code: "RUNTIME_DOWNLOAD_TOO_LARGE" }));
        return;
      }
      const chunks = [];
      let received = 0;
      let settled = false;
      const failOnce = (error) => {
        if (settled) return;
        settled = true;
        response.destroy();
        request.destroy();
        reject(error);
      };
      response.on("data", (chunk) => {
        if (settled) return;
        received += chunk.length;
        if (maxBytes !== null && received > maxBytes) {
          failOnce(Object.assign(new Error("响应体超过清单归档大小上限"), { code: "RUNTIME_DOWNLOAD_TOO_LARGE" }));
          return;
        }
        chunks.push(chunk);
      });
      response.on("end", () => {
        if (settled) return;
        settled = true;
        resolve(Buffer.concat(chunks));
      });
      response.on("error", (error) => reject(Object.assign(error, { code: "RUNTIME_DOWNLOAD_FAILED" })));
    });
    request.on("timeout", () => { request.destroy(Object.assign(new Error("timeout"), { code: "RUNTIME_DOWNLOAD_FAILED" })); });
    request.on("error", (error) => reject(Object.assign(error, { code: error.code === "RUNTIME_SOURCE_NOT_ALLOWED" ? error.code : "RUNTIME_DOWNLOAD_FAILED" })));
  });
}

async function fetchArchive(target, params, downloadsRoot) {
  const archive = target.archive;
  const urls = [...(archive.urls || []), ...(archive.mirrors || [])];
  if (!urls.length) fail("RUNTIME_DOWNLOAD_FAILED", "运行时清单未提供下载源");
  const allowedHosts = [];
  for (const url of urls) {
    try {
      const parsed = new URL(url);
      if (parsed.hostname) allowedHosts.push(parsed.hostname);
    } catch {
      fail("RUNTIME_SOURCE_NOT_ALLOWED", "运行时清单下载源 URL 非法");
    }
  }
  if (!Number.isInteger(archive.size) || archive.size < 1) {
    fail("RUNTIME_MANIFEST_INVALID", "运行时清单 archive.size 必须为正整数");
  }
  // The runtime archive is one large transfer. Node's socket timeout covers
  // connection setup and idle reads, so reusing the 10s connect budget aborts
  // legitimate first-run downloads (observed in DSH's Electron runtime, where
  // the first TLS connection to GitHub can take longer than 10s, and slow
  // links that pause mid-body). Use the read/transfer budget instead, matching
  // the read phase of the Python model downloader.
  const timeoutMs = Math.max(
    params.get("model.embedding.connect_timeout_ms"),
    params.get("model.embedding.read_timeout_ms"),
  );
  const retries = params.get("model.embedding.max_retries");
  const backoffMs = params.get("model.embedding.retry_backoff_base_ms");
  const relative = path.join("archives", `${target.version}-${archive.sha256}`, archive.name);
  const destination = path.join(downloadsRoot, relative);
  if (fs.existsSync(destination)) {
    try {
      const stat = fs.statSync(destination);
      if (stat.isFile() && stat.size === archive.size && await sha256FileAsync(destination) === archive.sha256) {
        return { destination };
      }
    } catch { /* re-download an unreadable cached archive */ }
  }
  let lastError = null;
  for (const url of urls) {
    for (let attempt = 0; attempt <= retries; attempt += 1) {
      try {
        const parsed = new URL(url);
        const bytes = await downloadOnce(url, {
          timeoutMs,
          maxBytes: archive.size,
          allowedHosts,
          sourceHost: parsed.hostname,
          sourceLoopback: isLoopbackHostname(parsed.hostname),
        });
        if (bytes.length !== archive.size || await sha256BufferAsync(bytes) !== archive.sha256) {
          fail("RUNTIME_ARCHIVE_VERIFY_FAILED", "运行时归档大小或 SHA-256 校验失败");
        }
        fs.mkdirSync(path.dirname(destination), { recursive: true });
        await fs.promises.writeFile(destination, bytes);
        return { destination };
      } catch (error) {
        lastError = error;
        if (["RUNTIME_ARCHIVE_VERIFY_FAILED", "RUNTIME_SOURCE_NOT_ALLOWED", "RUNTIME_DOWNLOAD_TOO_LARGE"].includes(error?.code)) break;
        if (attempt < retries) {
          const wait = backoffMs * 2 ** attempt;
          await new Promise((resolve) => setTimeout(resolve, wait));
        }
      }
    }
  }
  if (["RUNTIME_ARCHIVE_VERIFY_FAILED", "RUNTIME_SOURCE_NOT_ALLOWED", "RUNTIME_DOWNLOAD_TOO_LARGE"].includes(lastError?.code)) throw lastError;
  fail("RUNTIME_DOWNLOAD_FAILED", `运行时归档下载失败（${lastError?.code || "IOError"}）`);
}

function extractArchive(archiveFormat, archiveBytes, target, staging) {
  const expected = target.files.map((spec) => safeRelativePath(spec.path));
  if (archiveFormat === "zip") {
    const members = listZipMembers(archiveBytes);
    validateMemberSet(members.keys(), expected);
    for (const spec of target.files) {
      const data = readZipMember(archiveBytes, members.get(spec.path));
      const output = path.join(staging, ...spec.path.split("/"));
      fs.mkdirSync(path.dirname(output), { recursive: true });
      fs.writeFileSync(output, data);
    }
    return;
  }
  if (archiveFormat === "tar.gz") {
    const { buf, members } = listTarMembers(archiveBytes);
    validateMemberSet(members.keys(), expected);
    for (const spec of target.files) {
      const member = members.get(spec.path);
      const data = buf.subarray(member.dataStart, member.dataStart + member.size);
      const output = path.join(staging, ...spec.path.split("/"));
      fs.mkdirSync(path.dirname(output), { recursive: true });
      fs.writeFileSync(output, data);
    }
    return;
  }
  fail("RUNTIME_MANIFEST_INVALID", `不支持的运行时归档格式：${archiveFormat}`);
}

// ---- worker task entry points (also imported by runtime-bootstrap-worker.mjs) ----
export function inspectInstalledTask({ versionDir, manifestVersion, target }) {
  return inspectInstalled(versionDir, manifestVersion, target);
}

export function extractArchiveTask({ archiveFormat, archivePath, target, staging }) {
  extractArchive(archiveFormat, fs.readFileSync(archivePath), target, staging);
  return null;
}

export function verifyRuntimeTreeTask({ root, target }) {
  for (const spec of target.files) {
    safeRelativePath(spec.path);
    if (!fileMatches(root, spec)) fail("RUNTIME_FILE_VERIFICATION_FAILED", `运行时文件校验失败：${spec.path}`);
  }
  return null;
}

export function runRuntimeWorker(task) {
  return new Promise((resolve, reject) => {
    let worker;
    try {
      worker = new Worker(new URL("./runtime-bootstrap-worker.mjs", import.meta.url), { workerData: task });
    } catch (error) {
      reject(Object.assign(new Error(error?.message || "runtime worker spawn failed"), { code: error?.code || "RUNTIME_INSTALL_FAILED" }));
      return;
    }
    let settled = false;
    worker.once("message", (message) => {
      if (settled) return;
      settled = true;
      if (message && message.ok) {
        resolve(message.result ?? null);
      } else {
        const error = new Error(message?.error?.message || "runtime worker task failed");
        error.code = message?.error?.code || "RUNTIME_INSTALL_FAILED";
        reject(error);
      }
    });
    worker.once("error", (error) => {
      if (settled) return;
      settled = true;
      reject(Object.assign(new Error(error?.message || "runtime worker error"), { code: error?.code || "RUNTIME_INSTALL_FAILED" }));
    });
    worker.once("exit", (code) => {
      if (settled) return;
      settled = true;
      reject(Object.assign(new Error(`runtime worker exited before replying (code ${code})`), { code: "RUNTIME_INSTALL_FAILED" }));
    });
  });
}

export async function ensureRuntimeInstalled({ manifestPath, runtimeDir, params, platform = platformTag(), now = () => new Date().toISOString() }) {
  const manifest = loadRuntimeManifest(manifestPath);
  const target = manifest.targets[platform];
  if (!target) {
    fail(Object.keys(manifest.targets).length === 0 ? "RUNTIME_MANIFEST_PENDING" : "RUNTIME_PLATFORM_UNSUPPORTED",
      Object.keys(manifest.targets).length === 0 ? "运行时清单 targets 为空（等待打包任务生成真实清单）" : `运行时清单不支持平台 ${platform}`);
  }
  if (!target.archive || !Array.isArray(target.files) || typeof target.version !== "string" || typeof target.python_executable !== "string") {
    fail("RUNTIME_MANIFEST_INVALID", "运行时目标字段不完整");
  }
  target.platform = platform;
  if (fs.statfsSync) {
    // The precheck must run even when runtimeDir (or an ancestor) does not exist yet. statfs on a
    // missing path throws ENOENT and the old catch swallowed it, silently skipping the disk check
    // and starting a download that could only fail later. Create the dir (or fall back to the
    // nearest existing ancestor) before measuring free space.
    let statfsRoot = runtimeDir;
    try {
      fs.mkdirSync(runtimeDir, { recursive: true });
    } catch {
      for (;;) {
        try {
          if (fs.statSync(statfsRoot).isDirectory()) break;
        } catch { /* keep walking up */ }
        const parent = path.dirname(statfsRoot);
        if (parent === statfsRoot) break;
        statfsRoot = parent;
      }
    }
    try {
      const stat = fs.statfsSync(statfsRoot, { bigint: false });
      const free = Number(stat.bavail) * Number(stat.bsize);
      const required = Number(target.archive.size) + target.files.reduce((sum, item) => sum + item.size, 0)
        + params.get("model.embedding.disk_reserve_bytes");
      if (free < required) fail("DISK_SPACE_INSUFFICIENT", "运行时下载/解压所需磁盘空间不足");
    } catch (error) {
      if (error?.code === "DISK_SPACE_INSUFFICIENT") throw error;
    }
  }
  const versionDir = path.join(runtimeDir, target.version);
  const quarantineRoot = path.join(runtimeDir, ".knowu-quarantine");
  // Verification / extraction of the ~906MB tree must not block the DSH host
  // event loop: run the full (unchanged) integrity checks in a worker thread.
  const inspectTask = () => runRuntimeWorker({
    op: "inspect",
    versionDir,
    manifestVersion: manifest.manifest_version,
    target,
  });
  const existing = await inspectTask();
  if (existing) return existing;
  const lock = acquireLock(path.join(runtimeDir, ".knowu-locks", `${target.version}.${platform}.install.lock`), params.get("access.lock.timeout_ms"));
  try {
    const again = await inspectTask();
    if (again) return again;
    if (fs.existsSync(versionDir)) quarantineDir(versionDir, quarantineRoot, `runtime-${target.version}-invalid`);
    fs.mkdirSync(runtimeDir, { recursive: true });
    const downloadsRoot = path.join(runtimeDir, ".downloads");
    const { destination } = await fetchArchive(target, params, downloadsRoot);
    const staging = path.join(runtimeDir, ".staging", `${target.version}-${crypto.randomBytes(8).toString("hex")}`);
    fs.mkdirSync(staging, { recursive: true });
    try {
      await runRuntimeWorker({
        op: "extract",
        archiveFormat: target.archive.format,
        archivePath: destination,
        target,
        staging,
      });
      await runRuntimeWorker({ op: "verify", root: staging, target });
      atomicWriteJson(path.join(staging, "runtime-install.json"), {
        schema_version: 1,
        manifest_version: manifest.manifest_version,
        platform: target.platform,
        version: target.version,
        archive_sha256: target.archive.sha256,
        archive_size: target.archive.size,
        python_executable: target.python_executable,
        files_verified: target.files.length,
        installed_at: now(),
      });
      fs.mkdirSync(path.dirname(versionDir), { recursive: true });
      fs.renameSync(staging, versionDir);
    } catch (error) {
      if (fs.existsSync(staging)) quarantineDir(staging, quarantineRoot, `staging-${target.version}`);
      if (!error?.code) error.code = "RUNTIME_INSTALL_FAILED";
      throw error;
    }
    const installed = await inspectTask();
    if (!installed) fail("RUNTIME_INSTALL_FAILED", "运行时安装完成但回读校验未通过");
    return installed;
  } finally {
    lock.release();
  }
}
