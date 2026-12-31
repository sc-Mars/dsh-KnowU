#!/usr/bin/env node
// dsh-knowu-access: minimal access CLI (apply | unapply | selfcheck) plus
// user-discoverable model download controls (model status | retry | auto-download).
import path from "node:path";

import { createParams } from "../plugin/lib/params.mjs";
import { PACKAGE_ROOT, resolvePaths } from "../plugin/lib/paths.mjs";
import { AccessError, runApply, runRollback, runUnapply } from "../plugin/lib/access.mjs";
import { callInternalModel, engineStatus, stopEngine } from "../plugin/lib/engine-client.mjs";
import {
  MODEL_USAGE,
  isEngineUnreachableError,
  readModelStateFromDisk,
  writeAutoDownloadPreference,
} from "../plugin/lib/model-controls.mjs";
import { runAccessSelfcheck, writeAccessSelfcheck } from "../plugin/lib/selfcheck.mjs";

const WRITE_ERROR_CODES = new Set(["backup_failed", "atomic_write_failed", "apply_partial_failed", "lock_failed"]);
const USAGE = [
  "usage: dsh-knowu-access <apply|unapply|rollback|selfcheck|stop|engine|model> [options]",
  "  apply | unapply [--dry-run] [--json] [path flags]",
  "  rollback [--dry-run] [--json] [path flags]",
  "  selfcheck [--json] [--hard-fail] [path flags]",
  "  stop [--json] [path flags]          safely stop this data_root's KnowU engine (pid+port verified via /health)",
  "  engine status [--json] [path flags] report engine pid/port/health from engine-runtime.json",
  "  model status | retry | auto-download <on|off> [--json] [path flags]",
  "  path flags: --dsh-home <dir> --profile-dir <dir> --data-root <dir> --plugin-dir <dir>",
  "",
  MODEL_USAGE,
].join("\n");

function parseArgs(argv) {
  const options = {
    command: null,
    modelCommand: null,
    modelValue: null,
    json: false,
    hardFail: false,
    dryRun: false,
    help: false,
    positionals: [],
  };
  for (let i = 0; i < argv.length; i += 1) {
    const token = argv[i];
    if (token === "--help" || token === "-h" || token === "help") { options.help = true; continue; }
    if (!token.startsWith("--")) { options.positionals.push(token); continue; }
    if (token === "--json") options.json = true;
    else if (token === "--hard-fail") options.hardFail = true;
    else if (token === "--dry-run") options.dryRun = true;
    else if (token === "--dsh-home") options.dshHome = argv[++i];
    else if (token === "--profile-dir") options.profileDir = argv[++i];
    else if (token === "--data-root") options.dataRoot = argv[++i];
    else if (token === "--plugin-dir") options.pluginDataDir = argv[++i];
  }
  options.command = options.positionals[0] || null;
  options.modelCommand = options.command === "model" ? (options.positionals[1] || null) : null;
  options.modelValue = options.command === "model" ? (options.positionals[2] || null) : null;
  options.engineCommand = options.command === "engine" ? (options.positionals[1] || null) : null;
  return options;
}

function output(value) {
  process.stdout.write(`${JSON.stringify(value, null, 2)}\n`);
}

function failure(operation, error) {
  const code = error?.code || "access_failed";
  const message = error?.detailMessage || error?.message || "操作失败";
  return {
    ok: false,
    operation,
    status: "refused",
    error: { code, message, ...(error?.details && Object.keys(error.details).length ? { details: error.details } : {}) },
    reasons: [{ code, message }],
    ...(error?.partial ? { partial: true, backups: error.details?.backups || [] } : {}),
  };
}

function parseToggle(raw) {
  if (raw === "on" || raw === "true") return true;
  if (raw === "off" || raw === "false") return false;
  return null;
}

async function main() {
  const options = parseArgs(process.argv.slice(2));
  if (options.help) {
    process.stdout.write(`${USAGE}\n`);
    process.exit(0);
  }
  if (!["apply", "unapply", "rollback", "selfcheck", "stop", "engine", "model"].includes(options.command)) {
    process.stderr.write(`${USAGE}\n`);
    process.exit(1);
  }
  if (options.command === "model" && !["status", "retry", "auto-download"].includes(options.modelCommand)) {
    process.stderr.write(`${USAGE}\n`);
    process.exit(1);
  }
  if (options.command === "engine" && options.engineCommand !== "status") {
    process.stderr.write(`${USAGE}\n`);
    process.exit(1);
  }
  let params;
  let paths;
  try {
    // Resolve paths first with registry defaults only; never let an unrelated
    // real-home parameters file influence --dsh-home/--data-root/--plugin-dir
    // isolation. Then use the resolved target file (env KNOWU_PARAMETERS_FILE
    // still wins inside createParams) even when the target file is absent.
    const baseParams = createParams({ overridesFile: null });
    paths = resolvePaths({
      params: baseParams,
      dshHome: options.dshHome,
      profileDir: options.profileDir,
      dataRoot: options.dataRoot,
      pluginDataDir: options.pluginDataDir,
    });
    params = createParams({ defaultFile: paths.parametersFile });
    paths = resolvePaths({
      params,
      dshHome: options.dshHome,
      profileDir: options.profileDir,
      dataRoot: options.dataRoot,
      pluginDataDir: options.pluginDataDir,
    });
  } catch (error) {
    output(failure(options.command, error));
    process.exit(1);
  }

  if (options.command === "stop" || options.command === "engine") {
    const operation = options.command === "stop" ? "stop" : "engine.status";
    try {
      const result = options.command === "stop"
        ? await stopEngine({ paths })
        : await engineStatus({ paths });
      output(result);
      process.exit(result.ok ? 0 : 1);
    } catch (error) {
      output(failure(operation, error));
      process.exit(1);
    }
  }

  if (options.command === "model") {
    const action = options.modelCommand;
    const operation = `model.${action}`;
    try {
      if (action === "status") {
        try {
          const data = await callInternalModel({ paths, params, requestPath: "/internal/model/status" });
          output({ ok: true, operation, source: "engine", data });
        } catch (error) {
          if (!isEngineUnreachableError(error)) throw error;
          const fallback = readModelStateFromDisk({ paths });
          output({
            ok: true,
            operation,
            ...fallback,
            hint: "引擎未运行：以上为已持久化的状态文件快照；启动引擎后可查看实时下载进度",
          });
        }
        process.exit(0);
      }
      if (action === "retry") {
        let data;
        try {
          data = await callInternalModel({ paths, params, requestPath: "/internal/model/retry" });
        } catch (error) {
          if (isEngineUnreachableError(error)) {
            output({
              ok: false,
              operation,
              status: "unavailable",
              error: {
                code: "engine_unavailable",
                message: "模型手动重试需要 KnowU 引擎运行；请先启动引擎（或执行 apply/selfcheck 拉起后）再重试",
                details: { cause_code: error.code || "IOError" },
              },
              reasons: [{ code: "engine_unavailable", message: "模型手动重试需要 KnowU 引擎运行" }],
            });
            process.exit(1);
          }
          throw error;
        }
        output({ ok: true, operation, source: "engine", data });
        process.exit(0);
      }
      const enabled = parseToggle(options.modelValue);
      if (enabled === null) {
        output(failure(operation, Object.assign(new Error("model auto-download 需要 on 或 off"), { code: "invalid_argument" })));
        process.exit(1);
      }
      try {
        const data = await callInternalModel({
          paths,
          params,
          requestPath: "/internal/model/auto-download",
          payload: { enabled },
        });
        output({ ok: true, operation, source: "engine", data });
      } catch (error) {
        if (!isEngineUnreachableError(error)) throw error;
        const written = writeAutoDownloadPreference({ paths, enabled });
        output({
          ok: true,
          operation,
          source: "preferences-file",
          data: written,
          hint: "引擎未运行：已写入模型状态目录的 preferences.json，下次引擎启动/自动触发按该开关生效",
        });
      }
      process.exit(0);
    } catch (error) {
      output(failure(operation, error));
      process.exit(error?.code && WRITE_ERROR_CODES.has(error.code) ? 2 : 1);
    }
  }

  if (options.command === "selfcheck") {
    const packageJson = (await import("node:fs")).readFileSync(path.join(PACKAGE_ROOT, "package.json"), "utf8");
    const version = JSON.parse(packageJson).version;
    const result = await runAccessSelfcheck({
      paths,
      params,
      packageRoot: PACKAGE_ROOT,
      pluginVersion: version,
      proxyPath: path.join(PACKAGE_ROOT, "bin", "knowu-mcp.mjs"),
    });
    if (!writeAccessSelfcheck(paths, result)) {
      process.stderr.write(`${JSON.stringify({ error: { code: "selfcheck_write_failed", message: "access-selfcheck.json 写入失败；请检查数据目录写权限" } })}\n`);
      process.exit(2);
    }
    output(result);
    if (options.hardFail && result.status !== "ok") process.exit(1);
    process.exit(0);
  }
  try {
    const result = options.command === "apply"
      ? runApply(paths, params, { dryRun: options.dryRun })
      : options.command === "rollback"
        ? runRollback(paths, params, { dryRun: options.dryRun })
        : runUnapply(paths, params, { dryRun: options.dryRun });
    output({ ok: true, ...result });
    process.exit(0);
  } catch (error) {
    const payload = failure(options.command, error instanceof AccessError ? error : Object.assign(new AccessError(error?.code || "access_failed", error?.message || "操作失败"), { partial: error?.partial }));
    output(payload);
    if (WRITE_ERROR_CODES.has(payload.error.code)) process.exit(2);
    process.exit(error?.partial ? 2 : 1);
  }
}

main().catch((error) => {
  process.stderr.write(`${JSON.stringify({ error: { code: error?.code || "access_failed", message: "CLI 未捕获异常（已脱敏）" } })}\n`);
  process.exit(2);
});
