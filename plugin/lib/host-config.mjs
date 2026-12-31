// Conservative YAML-subset scanner for the DSH profile patch layer.
// It never rewrites existing bytes: "apply" only appends override rows for
// KnowU-owned / competing rows, so third-party entries stay byte-identical.
import fs from "node:fs";
import path from "node:path";

import { acquireLock, assertWritableTarget, sha256Hex } from "./fs-atomic.mjs";

export const OLD_HOOK_NAMES = ["@local/knowu-dsh-hooks", "knowu-dsh-hooks"];
export const OLD_HOOK_ID = "knowu-dsh-hooks";
export const KNOWU_MCP_SERVER_NAME = "knowu";
export const KNOWU_MCP_CLIENT = "@deepseek-ai/dsh-mcp-client";
export const OLD_KNOWU_MCP_PACKAGE = "@local/knowu-mcp";
export const KNOWU_BUNDLE_NAME = "dsh-knowu";
// Row ids declared by the dsh-knowu bundle patch. A profile-layer row with the same id is
// ambiguous (a non-insert patch targets the last mounted row with that id), so fail closed.
export const OWN_BUNDLE_ROW_IDS = ["dsh-knowu", "knowu-mcp"];

function fail(code, message) {
  const error = new Error(`${code}: ${message}`);
  error.code = code;
  throw error;
}

function unquote(raw) {
  const value = raw.trim();
  if (value.length >= 2 && value[0] === '"' && value.at(-1) === '"') {
    try { return JSON.parse(value); } catch { fail("host_config_invalid", "YAML 双引号标量无法解析"); }
  }
  if (value.length >= 2 && value[0] === "'" && value.at(-1) === "'") {
    return value.slice(1, -1).replaceAll("''", "'");
  }
  return value;
}

function stripInlineComment(raw) {
  if (raw.startsWith('"') || raw.startsWith("'")) return raw;
  const idx = raw.indexOf(" #");
  return idx >= 0 ? raw.slice(0, idx) : raw;
}

function indentOf(line) {
  const match = /^[ ]*/.exec(line);
  return match ? match[0].length : 0;
}

// Parse top-level / nested list rows sufficient for row detection and safety checks.
export function scanPatchYaml(text) {
  if (typeof text !== "string") fail("host_config_invalid", "配置内容不是文本");
  if (text.includes("\u0000")) fail("host_config_invalid", "配置含 NUL 字节");
  const lines = text.split(/\r?\n/);
  const records = [];
  const stack = []; // records that can still receive nested keys
  let blockScalarIndent = null;
  for (let index = 0; index < lines.length; index += 1) {
    const line = lines[index];
    const trimmed = line.trim();
    if (blockScalarIndent !== null) {
      if (!trimmed || indentOf(line) > blockScalarIndent) continue;
      blockScalarIndent = null;
    }
    if (!trimmed || trimmed.startsWith("#")) continue;
    // DSH creates fresh profiles with a comments-only patch plus an empty flow list (`[]`).
    if (indentOf(line) === 0 && trimmed === "[]") {
      if (records.length > 0) fail("host_config_invalid", `第 ${index + 1} 行不是顶层列表项`);
      continue;
    }
    if (indentOf(line) === 0 && trimmed === "---") continue;
    const leading = line.slice(0, indentOf(line));
    if (leading.includes("\t")) fail("host_config_invalid", `第 ${index + 1} 行缩进含制表符`);
    const indent = indentOf(line);
    const itemMatch = /^(\s*)-\s*(.*)$/.exec(line);
    if (itemMatch) {
      const content = itemMatch[2];
      const record = { indent, index, order: records.length, id: null, name: null, disabled: null, serverName: null, kind: "item" };
      records.push(record);
      while (stack.length && stack.at(-1).indent >= indent) stack.pop();
      stack.push(record);
      if (content && !content.startsWith("#")) {
        const keyMatch = /^([A-Za-z0-9_-]+):\s*(.*)$/.exec(content);
        if (keyMatch) assignKey(record, keyMatch[1], keyMatch[2]);
        else record.scalar = unquote(content);
      }
      continue;
    }
    if (indent === 0) fail("host_config_invalid", `第 ${index + 1} 行不是顶层列表项`);
    const keyMatch = /^([ ]*)([A-Za-z0-9_-]+):\s*(.*)$/.exec(line);
    if (!keyMatch) {
      // continuation of a folded scalar / flow list; accept only when indented under a known key.
      if (stack.length === 0) fail("host_config_invalid", `第 ${index + 1} 行无法解析`);
      continue;
    }
    const key = keyMatch[2];
    const rawValue = keyMatch[3];
    if (/^[|>][-+]?$/.test(stripInlineComment(rawValue).trim())) {
      blockScalarIndent = indent;
      continue;
    }
    if (stack.length === 0) fail("host_config_invalid", `第 ${index + 1} 行的键不属于任何行`);
    // attribute to the innermost record whose indentation is shallower than this key line
    let owner = null;
    for (let s = stack.length - 1; s >= 0; s -= 1) {
      if (stack[s].indent < indent) { owner = stack[s]; break; }
    }
    if (owner) assignKey(owner, key, rawValue);
  }
  return records;
}

function assignKey(record, key, rawValue) {
  const value = rawValue === undefined ? "" : stripInlineComment(rawValue).trim();
  if (key === "id") {
    if (!value) fail("host_config_invalid", "行 id 为空");
    record.id = unquote(value);
  } else if (key === "name") {
    record.name = unquote(value);
  } else if (key === "disabled") {
    const clean = unquote(value);
    if (clean === "true") record.disabled = true;
    else if (clean === "false") record.disabled = false;
    else record.disabled = value.startsWith("!!js") ? "expr" : null;
  } else if (key === "serverName") {
    record.serverName = unquote(value);
  } else if (key === "insert" && !value) {
    record.insert = true;
  } else if (key === "insert" && value) {
    // Flow-style insert lists cannot be scanned row-by-row by this conservative reader; refusing
    // beats silently missing a competing knowu MCP declaration.
    fail("host_config_invalid", "insert 条目必须使用块列表写法，保守扫描器无法核对 flow 写法");
  } else if (key === "config" && value.startsWith("{") && value !== "{}") {
    fail("host_config_invalid", "config 必须使用块写法（或空对象 {}），保守扫描器无法核对 flow 内容");
  } else if (key === "config" && value.startsWith("[")) {
    fail("host_config_invalid", "config 不能使用 flow 数组，保守扫描器无法核对");
  }
}

export function readProfile(profileDir) {
  const patchPath = path.join(profileDir, "cordis.patch.yml");
  const packagePath = path.join(profileDir, "package.json");
  let patchText = "";
  let patchExists = false;
  try {
    const stat = fs.statSync(patchPath);
    if (stat.isFile()) {
      patchExists = true;
      const raw = fs.readFileSync(patchPath);
      try {
        patchText = new TextDecoder("utf-8", { fatal: true }).decode(raw);
      } catch {
        fail("host_config_invalid", "profile cordis.patch.yml 不是合法 UTF-8");
      }
    }
  } catch (error) {
    if (error?.code !== "ENOENT") fail("host_config_invalid", `profile 配置不可读：${error?.code || "IOError"}`);
  }
  let packageDoc = null;
  let packageRaw = null;
  try {
    packageRaw = fs.readFileSync(packagePath, "utf8");
    packageDoc = JSON.parse(packageRaw);
  } catch (error) {
    if (error?.code !== "ENOENT") fail("host_config_invalid", `profile package.json 无法解析：${error?.code || "InvalidJson"}`);
  }
  const records = scanPatchYaml(patchText);
  return { patchPath, patchExists, patchText, packagePath, packageDoc, packageRaw, records };
}

function bundleList(packageDoc) {
  const list = packageDoc?.dsh?.profile?.bundles;
  return Array.isArray(list) ? list.filter((item) => typeof item === "string") : [];
}

function depNames(packageDoc) {
  return Object.keys(packageDoc?.dependencies || {});
}

export function isKnowuPluginInstalled(profile) {
  const bundles = bundleList(profile.packageDoc);
  const deps = depNames(profile.packageDoc);
  return bundles.includes("dsh-knowu") || deps.includes("dsh-knowu") || Boolean(profile.packageDoc?.dsh?.knowu);
}

function isCompetingKnowuRow(record) {
  return record.serverName === KNOWU_MCP_SERVER_NAME || record.name === OLD_KNOWU_MCP_PACKAGE;
}

// Resolve one bundle's own patch layer (dsh.bundle.patch) and scan its rows. Official
// @deepseek-ai bundles are not installed under the profile by design; every other bundle must be
// resolvable or the competition scan cannot be trusted (fail closed).
function inspectBundlePatch(profileDir, bundleName) {
  if (bundleName === KNOWU_BUNDLE_NAME) return { rows: [], own: true };
  const pkgDir = path.join(profileDir, "node_modules", ...bundleName.split("/"));
  const pkgPath = path.join(pkgDir, "package.json");
  let pkgText;
  try {
    pkgText = fs.readFileSync(pkgPath, "utf8");
  } catch (error) {
    // A bundle that is not present under the profile's node_modules cannot be loaded by DSH
    // (DSH warns and skips it), so it contributes no rows. Official @deepseek-ai bundles live in
    // the host install instead of the profile and are trusted built-ins.
    if (error?.code === "ENOENT") {
      return { rows: [], unresolved: true, unresolvedBuiltin: bundleName.startsWith("@deepseek-ai/") };
    }
    fail(
      "host_config_invalid",
      `profile bundles 中的 ${bundleName} 无法解析 package.json（${error?.code || "IOError"}），无法核对是否声明 knowu MCP 条目`,
    );
  }
  let pkg;
  try {
    pkg = JSON.parse(pkgText);
  } catch {
    fail("host_config_invalid", `bundle ${bundleName} 的 package.json 不是合法 JSON`);
  }
  const patchRel = pkg?.dsh?.bundle?.patch;
  if (patchRel === undefined || patchRel === null) return { rows: [] };
  if (typeof patchRel !== "string" || !patchRel.trim()) {
    fail("host_config_invalid", `bundle ${bundleName} 的 dsh.bundle.patch 不是合法路径`);
  }
  const patchPath = path.resolve(pkgDir, patchRel);
  const relative = path.relative(pkgDir, patchPath);
  if (!relative || relative.startsWith("..") || path.isAbsolute(relative)) {
    fail("host_config_invalid", `bundle ${bundleName} 的 patch 路径越出包目录`);
  }
  let patchText;
  try {
    patchText = fs.readFileSync(patchPath, "utf8");
  } catch (error) {
    fail("host_config_invalid", `bundle ${bundleName} 的 bundle patch 不可读（${error?.code || "IOError"}）`);
  }
  return { rows: scanPatchYaml(patchText), patchPath };
}

// Discover competing knowu MCP declarations across the whole bundle layer (not just one hardcoded
// package name). A bundle whose patch declares a knowu MCP row is only auto-unloaded when every
// row it contributes is a competing knowu declaration (the legacy config-only bundle); bundles
// mixing competing knowu rows with other entries are refused rather than silently disabled.
function discoverCompetingKnowuBundles(profileDir, bundles) {
  const competing = [];
  const unresolvedBuiltin = [];
  for (const bundleName of bundles) {
    if (typeof bundleName !== "string" || !bundleName.trim()) continue;
    const inspected = inspectBundlePatch(profileDir, bundleName);
    if (inspected.unresolved) continue;
    if (inspected.own) continue;
    const meaningful = (inspected.rows || []).filter((record) => record.id || record.name || record.serverName);
    const competingRows = meaningful.filter(isCompetingKnowuRow);
    if (competingRows.length === 0) continue;
    const allCompeting = meaningful.every(isCompetingKnowuRow);
    if (!allCompeting) {
      fail(
        "duplicate_knowu_mcp_entry",
        `bundle ${bundleName} 的 patch 同时声明了竞争性 knowu MCP 条目和其他条目，无法只停用 knowu 条目；请人工处理后重试`,
      );
    }
    competing.push(bundleName);
  }
  return { competing, unresolvedBuiltin };
}

// Surgically remove string elements from the dsh.profile.bundles array of a package.json text.
// Only the removed element lines (plus their comma/whitespace) change; every other byte is kept.
export function removeBundleEntriesFromPackageJsonText(rawText, names) {
  if (typeof rawText !== "string") fail("host_config_invalid", "profile package.json 内容不是文本");
  let doc;
  try {
    doc = JSON.parse(rawText);
  } catch {
    fail("host_config_invalid", "profile package.json 无法解析");
  }
  const bundles = doc?.dsh?.profile?.bundles;
  if (!Array.isArray(bundles) || bundles.some((item) => typeof item !== "string")) {
    fail("host_config_invalid", "profile dsh.profile.bundles 不是字符串数组");
  }
  const targets = new Set(names);
  const present = bundles.filter((name) => targets.has(name));
  if (new Set(present).size !== targets.size) {
    fail("duplicate_knowu_mcp_entry", "请求移除的 bundle 与 dsh.profile.bundles 当前内容不一致");
  }
  if (present.length === 0) return rawText;
  const matches = [...rawText.matchAll(/"bundles"\s*:\s*\[/g)];
  let located = null;
  for (const match of matches) {
    const openIndex = match.index + match[0].length - 1;
    const scanned = scanJsonArrayStrings(rawText, openIndex);
    if (!scanned) continue;
    if (scanned.elements.length === bundles.length && scanned.elements.every((element, index) => element.value === bundles[index])) {
      if (located) fail("host_config_invalid", "profile package.json 中存在多个 bundles 数组，无法安全定位");
      located = scanned;
    }
  }
  if (!located) fail("host_config_invalid", "profile package.json 中无法安全定位 dsh.profile.bundles 数组");
  const spans = [];
  for (let index = 0; index < located.elements.length; index += 1) {
    const element = located.elements[index];
    if (!targets.has(element.value)) continue;
    let end = element.end;
    let cursor = end;
    while (cursor < rawText.length && /\s/.test(rawText[cursor])) cursor += 1;
    if (rawText[cursor] === ",") {
      cursor += 1;
      while (cursor < rawText.length && /\s/.test(rawText[cursor])) cursor += 1;
      spans.push([element.start, cursor]);
    } else {
      let prev = element.start - 1;
      while (prev > located.openIndex && /\s/.test(rawText[prev])) prev -= 1;
      if (rawText[prev] === ",") spans.push([prev, end]);
      else spans.push([element.start, end]);
    }
  }
  spans.sort((left, right) => left[0] - right[0]);
  const merged = [];
  for (const span of spans) {
    const last = merged.at(-1);
    if (last && span[0] <= last[1]) last[1] = Math.max(last[1], span[1]);
    else merged.push([span[0], span[1]]);
  }
  let newText = rawText;
  for (let index = merged.length - 1; index >= 0; index -= 1) {
    const [start, end] = merged[index];
    newText = newText.slice(0, start) + newText.slice(end);
  }
  const expected = JSON.parse(rawText);
  expected.dsh.profile.bundles = bundles.filter((name) => !targets.has(name));
  let reparsed;
  try {
    reparsed = JSON.parse(newText);
  } catch {
    fail("host_config_invalid", "精准移除 bundle 后 package.json 不再是合法 JSON");
  }
  if (JSON.stringify(reparsed) !== JSON.stringify(expected)) {
    fail("third_party_entry_would_change", "精准移除 bundle 后 package.json 其他字段发生变化，已中止");
  }
  return newText;
}

// Surgically add string elements back to dsh.profile.bundles while keeping all
// other package.json bytes intact. Used by rollback of bundle removals.
export function addBundleEntriesToPackageJsonText(rawText, names) {
  if (typeof rawText !== "string") fail("host_config_invalid", "profile package.json 内容不是文本");
  let doc;
  try {
    doc = JSON.parse(rawText);
  } catch {
    fail("host_config_invalid", "profile package.json 无法解析");
  }
  const bundles = doc?.dsh?.profile?.bundles;
  if (!Array.isArray(bundles) || bundles.some((item) => typeof item !== "string")) {
    fail("host_config_invalid", "profile dsh.profile.bundles 不是字符串数组");
  }
  const missing = [...new Set(names)]
    .filter((name) => typeof name === "string" && name.trim())
    .filter((name) => !bundles.includes(name));
  if (missing.length === 0) return rawText;
  const matches = [...rawText.matchAll(/"bundles"\s*:\s*\[/g)];
  let located = null;
  for (const match of matches) {
    const openIndex = match.index + match[0].length - 1;
    const scanned = scanJsonArrayStrings(rawText, openIndex);
    if (!scanned) continue;
    if (scanned.elements.length === bundles.length && scanned.elements.every((element, index) => element.value === bundles[index])) {
      if (located) fail("host_config_invalid", "profile package.json 中存在多个 bundles 数组，无法安全定位");
      located = scanned;
    }
  }
  if (!located) fail("host_config_invalid", "profile package.json 中无法安全定位 dsh.profile.bundles 数组");
  let insertAt = located.closeIndex;
  while (insertAt > located.openIndex + 1 && /\s/.test(rawText[insertAt - 1])) insertAt -= 1;
  const hasElements = insertAt > located.openIndex + 1;
  const additions = missing.map((name) => JSON.stringify(name));
  let insertion;
  if (!hasElements) {
    insertion = additions.join(", ");
  } else {
    const last = located.elements.at(-1);
    const linePrefix = rawText.slice(Math.max(located.openIndex + 1, rawText.lastIndexOf("\n", last.start - 1) + 1), last.start);
    if (rawText.slice(located.openIndex + 1, last.start).includes("\n") && /^[ \t]*$/.test(linePrefix)) {
      // Multi-line array (pretty-printed package.json): keep one element per line
      // with the same indentation so rollback restores the original bytes.
      insertion = additions.map((name) => `,\n${linePrefix}${name}`).join("");
    } else {
      insertion = `, ${additions.join(", ")}`;
    }
  }
  const newText = rawText.slice(0, insertAt) + insertion + rawText.slice(insertAt);
  const expected = JSON.parse(rawText);
  expected.dsh.profile.bundles = [...bundles, ...missing];
  let reparsed;
  try {
    reparsed = JSON.parse(newText);
  } catch {
    fail("host_config_invalid", "精准恢复 bundle 后 package.json 不再是合法 JSON");
  }
  if (JSON.stringify(reparsed) !== JSON.stringify(expected)) {
    fail("third_party_entry_would_change", "精准恢复 bundle 后 package.json 其他字段发生变化，已中止");
  }
  return newText;
}

function scanJsonArrayStrings(text, openIndex) {
  let index = openIndex + 1;
  let depth = 1;
  let closeIndex = -1;
  const elements = [];
  while (index < text.length) {
    const ch = text[index];
    if (ch === '"') {
      const start = index;
      let end = index + 1;
      while (end < text.length) {
        if (text[end] === "\\") { end += 2; continue; }
        if (text[end] === '"') break;
        end += 1;
      }
      if (end >= text.length) return null;
      if (depth === 1) {
        let value;
        try { value = JSON.parse(text.slice(start, end + 1)); } catch { return null; }
        elements.push({ start, end: end + 1, value });
      }
      index = end + 1;
      continue;
    }
    if (ch === "[" || ch === "{") depth += 1;
    else if (ch === "]" || ch === "}") {
      depth -= 1;
      if (depth === 0) { closeIndex = index; break; }
      if (depth < 0) return null;
    }
    index += 1;
  }
  if (closeIndex < 0) return null;
  return { openIndex, closeIndex, elements };
}

export function planProfileConfig(profile) {
  const records = profile.records;
  const bundles = bundleList(profile.packageDoc);
  const deps = depNames(profile.packageDoc);
  const reasons = [];
  const disableIds = [];
  const addDisable = (id) => {
    if (typeof id === "string" && id.trim() && !disableIds.includes(id)) disableIds.push(id.trim());
  };
  const isDisabledAtEnd = (id) => {
    const matching = records.filter((record) => record.id === id);
    if (matching.length === 0) return false;
    const last = matching.at(-1);
    return last.disabled === true;
  };

  // --- old hooks: must be installed AND disable-able through a row id
  const hookRecords = records.filter(
    (record) => OLD_HOOK_NAMES.includes(record.name) || record.id === OLD_HOOK_ID,
  );
  const hooksReferenced = hookRecords.length > 0
    || bundles.some((name) => OLD_HOOK_NAMES.includes(name))
    || deps.some((name) => OLD_HOOK_NAMES.includes(name));
  let oldHooksState = "not_installed";
  if (hooksReferenced) {
    const rowIds = [...new Set(hookRecords.map((record) => record.id).filter(Boolean))];
    if (rowIds.length === 0) {
      fail("legacy_hooks_disable_failed", "检测到旧 hooks 但 profile patch 中没有可停用的行 id；不会删除旧 hooks 代码");
    }
    const pending = rowIds.filter((id) => !isDisabledAtEnd(id));
    if (pending.length === 0) oldHooksState = "disabled";
    else {
      oldHooksState = "needs_disable";
      pending.forEach(addDisable);
    }
  }

  // --- competing rows in the profile's own patch layer ----------------------
  // A profile-layer row reusing an id declared by the dsh-knowu bundle patch cannot be targeted
  // safely (patch overrides resolve by id to the last mounted row), so refuse instead of guessing.
  const collidingOwnRows = records.filter((record) => OWN_BUNDLE_ROW_IDS.includes(record.id));
  if (collidingOwnRows.length > 0) {
    fail(
      "duplicate_knowu_mcp_entry",
      "profile cordis.patch.yml 中存在与 dsh-knowu 包内条目同 id 的行（knowu-mcp/dsh-knowu），无法安全判定停用目标；请人工确认并移除该手工/旧覆盖行后重试",
    );
  }

  // --- competing knowu MCP entries inside the profile patch layer
  const competing = records.filter((record) => {
    if (record.serverName === KNOWU_MCP_SERVER_NAME) return true;
    if (record.name === OLD_KNOWU_MCP_PACKAGE) return true;
    return false;
  });
  let competingPending = 0;
  for (const record of competing) {
    if (record.disabled === true) continue;
    if (!record.id) {
      fail("duplicate_knowu_mcp_entry", "发现缺少 id 的竞争性 knowu MCP 条目，无法安全停用；请人工处理后重试");
    }
    if (!isDisabledAtEnd(record.id)) {
      competingPending += 1;
      addDisable(record.id);
    }
  }
  if (competingPending > 0) reasons.push({ code: "competing_knowu_mcp_entries", message: `发现 ${competingPending} 条竞争性 knowu MCP 条目，将停用` });

  // --- competing knowu MCP declarations from the bundle layer ----------------
  const { competing: competingBundles, unresolvedBuiltin } = discoverCompetingKnowuBundles(path.dirname(profile.packagePath), bundles);
  let packageChanged = false;
  let packageTextAfter = profile.packageRaw;
  if (competingBundles.length > 0) {
    if (typeof profile.packageRaw !== "string") {
      fail("host_config_invalid", "profile package.json 缺失或不可读，无法将旧 knowu MCP bundle 设为不加载");
    }
    packageTextAfter = removeBundleEntriesFromPackageJsonText(profile.packageRaw, competingBundles);
    packageChanged = packageTextAfter !== profile.packageRaw;
    reasons.push({
      code: "competing_knowu_mcp_bundles",
      message: `发现 ${competingBundles.length} 个在 patch 中声明 knowu MCP 条目的旧 bundle（${competingBundles.join(", ")}），将从 dsh.profile.bundles 移除（设为不加载）；依赖、包目录与旧代码保留，第三方条目不改`,
    });
  }

  // --- bundle references to old hooks (bundle list only, no row): cannot disable safely
  const bundleOnlyHooks = hooksReferenced && hookRecords.length === 0;
  if (bundleOnlyHooks) {
    fail("legacy_hooks_disable_failed", "旧 hooks 仅出现在 profile bundles 列表、没有可停用的 patch 行；拒绝改动第三方 bundle 列表");
  }

  let appended = "";
  if (disableIds.length > 0) {
    const base = profile.patchText;
    const needsNewline = base.length > 0 && !base.endsWith("\n");
    const lines = [
      "# knowu-access: disable legacy KnowU hooks / competing knowu MCP declarations",
      ...disableIds.flatMap((id) => [`- id: ${id}`, "  disabled: true"]),
      "",
    ];
    appended = `${needsNewline ? "\n" : ""}${lines.join("\n")}`;
  }
  return {
    oldHooksState,
    oldHooksInstalled: hooksReferenced,
    competingEntries: competing.length,
    competingBundles,
    unresolvedBuiltin,
    disableIds,
    appended,
    patchChanged: disableIds.length > 0,
    packageChanged,
    packageTextAfter,
    reasons,
  };
}

export function applyProfilePlan(profile, plan, { backupWriter, atomicWriter, lockTimeoutMs = 5000 }) {
  const patchChanged = Boolean(plan.patchChanged);
  const packageChanged = Boolean(plan.packageChanged);
  if (!patchChanged && !packageChanged) {
    return { changed: false, backups: [], newText: profile.patchText, recordsAfter: profile.records };
  }
  const newText = patchChanged ? profile.patchText + plan.appended : profile.patchText;
  const recordsAfter = patchChanged ? scanPatchYaml(newText) : profile.records;
  if (patchChanged) {
    // verify: every non-target row from before still parses identically (prefix is untouched by construction)
    const beforePrefixRecords = profile.records;
    for (const old of beforePrefixRecords) {
      const same = recordsAfter[old.order];
      if (!same || same.id !== old.id || same.name !== old.name || same.serverName !== old.serverName) {
        fail("third_party_entry_would_change", "profile 配置重解析后条目发生变化，已中止写入");
      }
    }
    const targetSet = new Set(plan.disableIds);
    for (const id of targetSet) {
      const last = recordsAfter.filter((record) => record.id === id).at(-1);
      if (!last || last.disabled !== true) fail("legacy_hooks_disable_failed", `停用行 ${id} 写入后校验失败`);
    }
  }
  if (packageChanged) {
    let parsedAfter;
    try {
      parsedAfter = JSON.parse(plan.packageTextAfter);
    } catch {
      fail("third_party_entry_would_change", "package.json 精准移除 bundle 后不再可解析，已中止写入");
    }
    const expected = JSON.parse(profile.packageRaw);
    const removed = new Set(plan.competingBundles || []);
    expected.dsh.profile.bundles = bundleList(profile.packageDoc).filter((name) => !removed.has(name));
    if (JSON.stringify(parsedAfter) !== JSON.stringify(expected)) {
      fail("third_party_entry_would_change", "package.json 精准移除 bundle 后其他条目发生变化，已中止写入");
    }
  }
  const writes = [];
  if (patchChanged) {
    writes.push({ target: profile.patchPath, existed: profile.patchExists, oldText: profile.patchText, newText });
  }
  if (packageChanged) {
    writes.push({ target: profile.packagePath, existed: true, oldText: profile.packageRaw, newText: plan.packageTextAfter });
  }
  for (const write of writes) assertWritableTarget(write.target);
  // Backups for every actually changing file are created and verified before any write.
  const backups = [];
  for (const write of writes) {
    if (!write.existed) continue;
    backups.push(backupWriter(write.target, Buffer.from(write.oldText, "utf8")));
  }
  for (const write of writes) {
    let lock;
    try {
      lock = acquireLock(`${write.target}.knowu.lock`, lockTimeoutMs);
    } catch (error) {
      if (error?.code === "timeout") fail("host_config_locked", `目标配置 ${path.basename(write.target)} 锁在 ${lockTimeoutMs}ms 内未释放`);
      fail("host_config_invalid", `无法锁定目标配置 ${path.basename(write.target)}：${error?.code || "IOError"}`);
    }
    try {
      atomicWriter(write.target, Buffer.from(write.newText, "utf8"));
    } finally {
      lock.release();
    }
  }
  return { changed: true, backups, newText, recordsAfter };
}

// Compute the minimal undo of a recorded apply: strip only the exact override
// suffix KnowU appended (if it is still at the end), re-add bundle names whose
// dependency still exists, and otherwise report what needs manual recovery.
export function planProfileRollback(profile, receipt) {
  const changes = { patch: { action: "none" }, package: { action: "none" } };
  let newPatchText = profile.patchText;
  const patchReceipt = receipt?.profile?.patch;
  const currentPatchSha = sha256Hex(Buffer.from(profile.patchText, "utf8"));
  if (patchReceipt && typeof patchReceipt.appended_text === "string" && patchReceipt.appended_text) {
    if (profile.patchText.endsWith(patchReceipt.appended_text)) {
      newPatchText = profile.patchText.slice(0, -patchReceipt.appended_text.length);
      changes.patch = {
        action: "restored",
        removed_disable_ids: Array.isArray(patchReceipt.disable_ids) ? [...patchReceipt.disable_ids] : [],
      };
    } else if (patchReceipt.before_sha256 && currentPatchSha === patchReceipt.before_sha256) {
      // A previous rollback attempt already restored this file before failing
      // on a later step: retrying must stay idempotent, not demand manual action.
      changes.patch = { action: "already_restored" };
    } else {
      changes.patch = {
        action: "manual_required",
        reason: "profile_patch_changed_since_apply",
        message: "cordis.patch.yml 在 apply 后已被其它操作修改，无法自动确认哪些停用行属于 KnowU；已保留当前文件，请按 apply-receipt 或 .bak_knowu_ 备份手动恢复",
      };
    }
  }
  let newPackageText = profile.packageRaw;
  const packageReceipt = receipt?.profile?.package;
  const currentPackageSha = typeof profile.packageRaw === "string"
    ? sha256Hex(Buffer.from(profile.packageRaw, "utf8"))
    : null;
  const removed = Array.isArray(receipt?.profile?.package?.removed_bundles)
    ? receipt.profile.package.removed_bundles.filter((name) => typeof name === "string" && name.trim())
    : [];
  if (removed.length > 0) {
    if (typeof profile.packageRaw !== "string" || !profile.packageDoc) {
      changes.package = {
        action: "manual_required",
        reason: "profile_package_unavailable",
        message: "profile package.json 不存在或不可解析，无法自动恢复 bundles；已保留当前文件",
      };
    } else if (packageReceipt?.before_sha256 && currentPackageSha === packageReceipt.before_sha256) {
      changes.package = { action: "already_restored" };
    } else {
      const dependencies = profile.packageDoc?.dependencies && typeof profile.packageDoc.dependencies === "object"
        ? profile.packageDoc.dependencies
        : {};
      const restorable = [];
      const skipped = [];
      for (const name of removed) {
        if (!(name in dependencies)) skipped.push({ bundle: name, reason: "dependency_missing" });
        else restorable.push(name);
      }
      if (restorable.length > 0) {
        newPackageText = addBundleEntriesToPackageJsonText(profile.packageRaw, restorable);
        changes.package = {
          action: newPackageText === profile.packageRaw ? "none" : "restored",
          restored_bundles: restorable,
          skipped_bundles: skipped,
        };
      } else {
        changes.package = { action: skipped.length ? "skipped" : "none", skipped_bundles: skipped };
      }
    }
  }
  return {
    patchChanged: newPatchText !== profile.patchText,
    packageChanged: newPackageText !== profile.packageRaw,
    newPatchText,
    newPackageText,
    changes,
  };
}

export function applyProfileRollback(profile, plan, { backupWriter, atomicWriter, lockTimeoutMs = 5000 }) {
  const writes = [];
  if (plan.patchChanged) {
    writes.push({ target: profile.patchPath, existed: profile.patchExists, oldText: profile.patchText, newText: plan.newPatchText });
  }
  if (plan.packageChanged) {
    writes.push({ target: profile.packagePath, existed: true, oldText: profile.packageRaw, newText: plan.newPackageText });
  }
  if (writes.length === 0) return { changed: false, backups: [] };
  for (const write of writes) assertWritableTarget(write.target);
  const backups = [];
  for (const write of writes) {
    if (write.existed) backups.push(backupWriter(write.target, Buffer.from(write.oldText, "utf8")));
  }
  for (const write of writes) {
    let lock;
    try {
      lock = acquireLock(`${write.target}.knowu.lock`, lockTimeoutMs);
    } catch (error) {
      if (error?.code === "timeout") fail("host_config_locked", `目标配置 ${path.basename(write.target)} 锁在 ${lockTimeoutMs}ms 内未释放`);
      fail("host_config_invalid", `无法锁定目标配置 ${path.basename(write.target)}：${error?.code || "IOError"}`);
    }
    try {
      atomicWriter(write.target, Buffer.from(write.newText, "utf8"));
    } finally {
      lock.release();
    }
  }
  return { changed: true, backups };
}
