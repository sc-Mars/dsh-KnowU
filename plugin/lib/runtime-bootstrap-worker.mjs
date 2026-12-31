// Worker-thread entry for portable runtime verification/extraction. Keeps the
// DSH host event loop responsive while the full per-file SHA-256 checks run.
import { parentPort, workerData } from "node:worker_threads";

import { extractArchiveTask, inspectInstalledTask, verifyRuntimeTreeTask } from "./runtime-bootstrap.mjs";

try {
  let result = null;
  if (workerData?.op === "inspect") result = inspectInstalledTask(workerData);
  else if (workerData?.op === "extract") result = extractArchiveTask(workerData);
  else if (workerData?.op === "verify") result = verifyRuntimeTreeTask(workerData);
  else throw Object.assign(new Error("unknown runtime worker op"), { code: "RUNTIME_INSTALL_FAILED" });
  parentPort.postMessage({ ok: true, result });
} catch (error) {
  parentPort.postMessage({
    ok: false,
    error: {
      code: error?.code || "RUNTIME_INSTALL_FAILED",
      message: String(error?.message || error).slice(0, 500),
    },
  });
}
