import { spawn } from "node:child_process";
import fs from "node:fs";
import path from "node:path";

import { REPO_ROOT, tempDir, writeFile } from "./helpers.mjs";

export function pythonExecutable() {
  return process.env.KNOWU_TEST_PYTHON || (process.platform === "win32" ? "python" : "python3");
}

export async function startEngine(temp = tempDir("knowu-engine-"), overrides = {}) {
  const dataRoot = path.join(temp, "data");
  const paramsPath = path.join(temp, "params.json");
  writeFile(paramsPath, JSON.stringify({ schema_version: 1, overrides }));
  const configPath = path.join(temp, "app.json");
  writeFile(configPath, JSON.stringify({
    schema_version: 1,
    data_root: dataRoot,
    parameters_file: paramsPath,
    bank_file_name: "main.knowu.db",
    bank_dir_pattern: "banks/{bank_id}",
    archive_confirmation_ttl_seconds: 300.0,
  }));
  // Isolated model install root with auto-download disabled so tests never fetch the 2.3GB bge-m3 model.
  const modelInstallRoot = path.join(temp, "model-runtime");
  writeFile(path.join(modelInstallRoot, ".knowu-state", "preferences.json"), JSON.stringify({ schema_version: 1, auto_download: false }));
  const child = spawn(pythonExecutable(), ["-m", "composition.engine_server", "--config", configPath], {
    cwd: REPO_ROOT,
    env: {
      ...process.env,
      PYTHONUTF8: "1",
      KNOWU_MODEL_INSTALL_ROOT: modelInstallRoot,
      KNOWU_MODEL_MANIFEST: path.join(REPO_ROOT, "model_manifest.json"),
    },
    stdio: ["ignore", "pipe", "pipe"],
    windowsHide: true,
  });
  let stderr = "";
  child.stderr.on("data", (chunk) => { if (stderr.length < 4096) stderr += chunk.toString("utf8"); });
  const portFile = path.join(dataRoot, "engine_port");
  const deadline = Date.now() + 20000;
  let port = 0;
  while (Date.now() < deadline) {
    if (child.exitCode !== null) throw new Error(`engine exited early: ${child.exitCode} ${stderr}`);
    if (fs.existsSync(portFile)) {
      try {
        const value = Number(fs.readFileSync(portFile, "utf8").trim());
        if (Number.isInteger(value) && value > 0) {
          // wait for /health running
          const health = await fetch(`http://127.0.0.1:${value}/health`).then((r) => r.json()).catch(() => null);
          const reusedStates = new Set(["running", "starting", "restarting", "reconnecting"]);
          if (health && reusedStates.has(health.engine_state) && health.protocol_version === 1) {
            port = value;
            break;
          }
        }
      } catch { /* retry */ }
    }
    await new Promise((resolve) => setTimeout(resolve, 60));
  }
  if (!port) {
    try { child.kill(); } catch { /* ignore */ }
    throw new Error(`engine did not become ready: ${stderr}`);
  }
  return {
    temp, dataRoot, paramsPath, configPath, port, portFile, child,
    stop() {
      return new Promise((resolve) => {
        if (child.exitCode !== null) { resolve(); return; }
        child.once("exit", () => resolve());
        try { child.kill(); } catch { resolve(); }
        setTimeout(() => { try { child.kill("SIGKILL"); } catch { /* ignore */ } resolve(); }, 3000).unref();
      });
    },
  };
}
