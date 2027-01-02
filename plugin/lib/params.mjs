// Effective parameter reader for the plugin-side JavaScript components.
// Defaults come from the generated copy of the single M2 registry; an optional
// external overrides file (KNOWU_PARAMETERS_FILE) may change overridable keys.
import fs from "node:fs";
import os from "node:os";
import path from "node:path";

import { PARAMETER_DEFAULTS, PARAMETER_REGISTERED, PARAMETER_SPECS } from "../generated/parameters.mjs";

function fail(code, message) {
  const error = new Error(message);
  error.code = code;
  throw error;
}

function checkType(spec, key, value) {
  const type = spec.type;
  if (type === "integer") {
    if (typeof value !== "number" || !Number.isInteger(value)) fail("parameters_invalid", `${key} 必须是整数`);
    const { min, max } = spec.constraints || {};
    if (typeof min === "number" && value < min) fail("parameters_invalid", `${key} 低于下限 ${min}`);
    if (typeof max === "number" && value > max) fail("parameters_invalid", `${key} 高于上限 ${max}`);
    return value;
  }
  if (type === "number") {
    if (typeof value !== "number" || !Number.isFinite(value)) fail("parameters_invalid", `${key} 必须是有限数字`);
    const { min, max } = spec.constraints || {};
    if (typeof min === "number" && value < min) fail("parameters_invalid", `${key} 低于下限 ${min}`);
    if (typeof max === "number" && value > max) fail("parameters_invalid", `${key} 高于上限 ${max}`);
    return value;
  }
  if (type === "boolean") {
    if (typeof value !== "boolean") fail("parameters_invalid", `${key} 必须是布尔值`);
    return value;
  }
  if (type === "string") {
    if (typeof value !== "string" || !value.trim()) fail("parameters_invalid", `${key} 必须是非空字符串`);
    return value;
  }
  if (type === "enum") {
    const allowed = (spec.constraints || {}).enum || [];
    if (!allowed.includes(value)) fail("parameters_invalid", `${key} 取值不在枚举内`);
    return value;
  }
  if (type === "array<enum>") {
    const itemEnum = ((spec.constraints || {}).items || {}).enum || spec.constraints?.enum || [];
    if (!Array.isArray(value)) fail("parameters_invalid", `${key} 必须是数组`);
    const { min_items: minItems, max_items: maxItems, unique } = spec.constraints || {};
    if (typeof minItems === "number" && value.length < minItems) fail("parameters_invalid", `${key} 元素个数低于下限 ${minItems}`);
    if (typeof maxItems === "number" && value.length > maxItems) fail("parameters_invalid", `${key} 元素个数高于上限 ${maxItems}`);
    if (unique && new Set(value).size !== value.length) fail("parameters_invalid", `${key} 元素不得重复`);
    for (const item of value) {
      if (itemEnum.length && !itemEnum.includes(item)) fail("parameters_invalid", `${key} 含未知枚举项`);
    }
    return value.slice();
  }
  return value;
}

export function loadOverrides(file) {
  if (!file) return {};
  let text;
  try {
    text = fs.readFileSync(file, "utf8");
  } catch (error) {
    if (error && error.code === "ENOENT") return {};
    fail("parameters_invalid", `参数覆盖文件无法读取：${error?.code || "IOError"}`);
  }
  let doc;
  try {
    doc = JSON.parse(text);
  } catch {
    fail("parameters_invalid", "参数覆盖文件不是合法 JSON");
  }
  if (!doc || typeof doc !== "object" || doc.schema_version !== 1 || typeof doc.overrides !== "object" || doc.overrides === null) {
    fail("parameters_invalid", "参数覆盖文件必须为 {schema_version:1, overrides:{...}}");
  }
  return doc.overrides;
}

function defaultParametersFile(env = process.env) {
  const dshHome = env.DSH_HOME || path.join(env.USERPROFILE || env.HOME || os.homedir(), ".dsh");
  const pluginDir = env.KNOWU_PLUGIN_DIR || path.join(dshHome, "knowu");
  return path.join(pluginDir, "config", "parameters.json");
}

function fileSignature(file) {
  if (!file) return "none";
  try {
    const stat = fs.statSync(file);
    return `${stat.size}:${stat.mtimeMs}:${stat.ctimeMs}`;
  } catch (error) {
    return error?.code === "ENOENT" ? "absent" : "unreadable";
  }
}

function buildEffective(file) {
  const overrides = loadOverrides(file);
  const effective = { ...PARAMETER_DEFAULTS };
  for (const [key, value] of Object.entries(overrides)) {
    if (!Object.hasOwn(PARAMETER_REGISTERED, key)) {
      fail("parameters_invalid", `未知或未开放给插件侧的参数键：${key}`);
    }
    if (PARAMETER_REGISTERED[key] === false) fail("parameters_invalid", `参数不可覆盖：${key}`);
    const spec = PARAMETER_SPECS[key];
    // Registered engine-only key: accepted as-is; the plugin does not consume
    // it and the engine ParameterStore validates its type/range on load.
    if (!spec) continue;
    if (spec.overridable === false) fail("parameters_invalid", `参数不可覆盖：${key}`);
    effective[key] = checkType(spec, key, value);
  }
  return effective;
}

// overridesFile === null explicitly disables file overrides (tests/defaults);
// omitted/undefined falls back to KNOWU_PARAMETERS_FILE, then the plugin's
// {pluginDir}/config/parameters.json (the same single source settings_* writes
// and the Python engine reads). get()/all() refresh from the file when its
// signature changes, so hot inject.* / engine timeout keys take effect without
// restarting the plugin; an invalid later edit keeps the last validated values.
export function createParams({ overridesFile, defaultFile = null, env = process.env } = {}) {
  const file = overridesFile === null
    ? ""
    : overridesFile || env.KNOWU_PARAMETERS_FILE || defaultFile || defaultParametersFile(env);
  let effective = buildEffective(file);
  let signature = fileSignature(file);
  function refresh() {
    if (!file) return false;
    const nextSignature = fileSignature(file);
    if (nextSignature === signature) return false;
    try {
      const candidate = buildEffective(file);
      effective = candidate;
      signature = nextSignature;
      return true;
    } catch {
      // Keep the last validated snapshot; settings_*/engine load failures
      // surface through their own explicit error paths instead of breaking
      // every injection step.
      signature = nextSignature;
      return false;
    }
  }
  return {
    file: file || null,
    get(key) {
      refresh();
      if (!(key in effective)) fail("parameters_invalid", `未知参数键：${key}`);
      return structuredClone(effective[key]);
    },
    all() {
      refresh();
      return structuredClone(effective);
    },
    refresh,
  };
}

export function expandDataRoot(template, dataRoot) {
  if (typeof template !== "string" || !template.trim()) fail("parameters_invalid", "路径模板不能为空");
  const expanded = template.replaceAll("{data_root}", String(dataRoot));
  return expanded;
}
