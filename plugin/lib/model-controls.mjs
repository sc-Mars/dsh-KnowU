// User-facing model download controls (additive; no new MCP tools or M2 keys).
// The engine owns live download/retry state; when the engine is not running the
// access CLI falls back to the persisted ModelManager status/preferences files.
import fs from "node:fs";
import path from "node:path";

import { atomicWriteJson } from "./fs-atomic.mjs";

export const MODEL_USAGE = [
  "model commands:",
  "  dsh-knowu-access model status [--json] [--data-root <dir>] [--plugin-dir <dir>]",
  "  dsh-knowu-access model retry [--json] [--data-root <dir>] [--plugin-dir <dir>]",
  "  dsh-knowu-access model auto-download <on|off> [--json] [--data-root <dir>] [--plugin-dir <dir>]",
  "",
  "模型获取只从白名单分发源（默认 https://hf-mirror.com → https://modelscope.cn（魔搭）→ https://huggingface.co，按序自动回退）",
  "获取 model_manifest.json 清单内的 12 个文件（约 2.3GB），逐文件校验 SHA-256；",
  "请求不携带记忆内容、用户原文或查询。关闭自动下载只影响之后自动触发，",
  "已就绪推理不受影响；未就绪时语义检索降级为关键词检索，仍可手动重试。",
].join("\n");

const _UNREACHABLE_CODES = new Set([
  "port_file_missing",
  "port_file_invalid",
  "connection_unavailable",
  "connection_failed",
  "timeout",
  "ECONNREFUSED",
  "ECONNRESET",
  "EHOSTUNREACH",
  "ENOTFOUND",
]);

export function isEngineUnreachableError(error) {
  return Boolean(error && _UNREACHABLE_CODES.has(String(error.code || "")));
}

function readJsonObject(file) {
  try {
    const parsed = JSON.parse(fs.readFileSync(file, "utf8"));
    return parsed && typeof parsed === "object" && !Array.isArray(parsed) ? parsed : null;
  } catch {
    return null;
  }
}

export function resolveModelStateDir({ paths, env = process.env } = {}) {
  const override = typeof env.KNOWU_MODEL_INSTALL_ROOT === "string" ? env.KNOWU_MODEL_INSTALL_ROOT.trim() : "";
  const installRoot = override ? path.resolve(override) : path.join(paths.pluginDataDir, "runtime");
  return path.join(installRoot, ".knowu-state");
}

export function readModelStateFromDisk({ paths, env = process.env } = {}) {
  const stateDir = resolveModelStateDir({ paths, env });
  const status = readJsonObject(path.join(stateDir, "model-status.json"));
  const preferences = readJsonObject(path.join(stateDir, "preferences.json"));
  const autoDownload =
    preferences && typeof preferences.auto_download === "boolean" ? preferences.auto_download : true;
  return {
    source: "state-file",
    engine_running: false,
    data: {
      model: status,
      auto_download: autoDownload,
      engine_running: false,
    },
  };
}

export function writeAutoDownloadPreference({ paths, env = process.env, enabled } = {}) {
  if (typeof enabled !== "boolean") {
    const error = new Error("auto-download 需要 on 或 off");
    error.code = "invalid_argument";
    throw error;
  }
  const target = path.join(resolveModelStateDir({ paths, env }), "preferences.json");
  const current = readJsonObject(target) || {};
  atomicWriteJson(target, { ...current, schema_version: 1, auto_download: enabled });
  return { auto_download: enabled, preferences_written: true };
}
