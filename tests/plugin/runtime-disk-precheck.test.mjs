// Runtime disk-space precheck must run when runtimeDir does not exist yet
// (statfsSync ENOENT used to be swallowed -> download started despite insufficient space).
import assert from "node:assert/strict";
import fs from "node:fs";
import http from "node:http";
import path from "node:path";
import test from "node:test";

import { createParams } from "../../plugin/lib/params.mjs";
import { ensureRuntimeInstalled, platformTag } from "../../plugin/lib/runtime-bootstrap.mjs";
import { buildZip, rmrf, sha256, tempDir, writeFile } from "./helpers.mjs";

const PARAMS = createParams({ overridesFile: null });

function serveCounting(bytes) {
  const state = { requests: 0 };
  return new Promise((resolve) => {
    const server = http.createServer((request, response) => {
      state.requests += 1;
      response.writeHead(200, { "Content-Type": "application/octet-stream", "Content-Length": bytes.length });
      response.end(bytes);
    });
    server.listen(0, "127.0.0.1", () => resolve({ server, state, url: `http://127.0.0.1:${server.address().port}/runtime.zip` }));
  });
}

function manifestFor({ archiveBytes, files, url, archiveSize = archiveBytes.length, archiveName = "runtime.zip" }) {
  const specs = Object.entries(files).map(([file, data]) => ({ path: file, size: Buffer.byteLength(data), sha256: sha256(data) }));
  return {
    schema_version: 1,
    manifest_version: "t1784-runtime-1",
    targets: {
      [platformTag()]: {
        version: "5.0.0-t1784",
        archive: { name: archiveName, format: "zip", size: archiveSize, sha256: sha256(archiveBytes), urls: [url], mirrors: [] },
        python_executable: "python/python.exe",
        files: specs,
      },
    },
  };
}

test("missing runtimeDir with huge archive size fails DISK_SPACE_INSUFFICIENT before any download", async () => {
  assert.equal(typeof fs.statfsSync, "function", "fs.statfsSync must exist on the supported Node runtime");
  const dir = tempDir("knowu-t1784-missing-");
  const files = { "python/python.exe": Buffer.from("fake-python"), "lib/data.txt": Buffer.from("payload") };
  const archive = buildZip(files);
  const served = await serveCounting(archive);
  try {
    const manifestPath = path.join(dir, "manifest.json");
    writeFile(manifestPath, JSON.stringify(manifestFor({ archiveBytes: archive, files, url: served.url, archiveSize: 1e15 })));
    const runtimeDir = path.join(dir, "does", "not", "exist", "runtime");
    assert.equal(fs.existsSync(runtimeDir), false);
    await assert.rejects(
      () => ensureRuntimeInstalled({ manifestPath, runtimeDir, params: PARAMS }),
      (error) => error.code === "DISK_SPACE_INSUFFICIENT",
    );
    assert.equal(served.state.requests, 0, "insufficient space must not issue a download request");
    assert.equal(fs.existsSync(path.join(runtimeDir, "5.0.0-t1784")), false);
    assert.equal(fs.existsSync(path.join(runtimeDir, ".downloads")), false);
  } finally {
    served.server.close();
    rmrf(dir);
  }
});

test("existing runtimeDir keeps the same precheck behavior (zero downloads on insufficient space)", async () => {
  const dir = tempDir("knowu-t1784-existing-");
  const files = { "python/python.exe": Buffer.from("fake-python") };
  const archive = buildZip(files);
  const served = await serveCounting(archive);
  try {
    const manifestPath = path.join(dir, "manifest.json");
    writeFile(manifestPath, JSON.stringify(manifestFor({ archiveBytes: archive, files, url: served.url, archiveSize: 1e15 })));
    const runtimeDir = path.join(dir, "runtime");
    fs.mkdirSync(runtimeDir, { recursive: true });
    await assert.rejects(
      () => ensureRuntimeInstalled({ manifestPath, runtimeDir, params: PARAMS }),
      (error) => error.code === "DISK_SPACE_INSUFFICIENT",
    );
    assert.equal(served.state.requests, 0);
    assert.equal(fs.existsSync(path.join(runtimeDir, ".downloads")), false);
  } finally {
    served.server.close();
    rmrf(dir);
  }
});

test("normal first boot still creates runtimeDir, downloads, extracts and verifies", async () => {
  const dir = tempDir("knowu-t1784-normal-");
  const files = { "python/python.exe": Buffer.from("normal-python"), "lib/data.txt": Buffer.from("normal payload") };
  const archive = buildZip(files);
  const served = await serveCounting(archive);
  try {
    const manifestPath = path.join(dir, "manifest.json");
    writeFile(manifestPath, JSON.stringify(manifestFor({ archiveBytes: archive, files, url: served.url })));
    const runtimeDir = path.join(dir, "new", "runtime");
    assert.equal(fs.existsSync(runtimeDir), false);
    const installed = await ensureRuntimeInstalled({ manifestPath, runtimeDir, params: PARAMS });
    assert.equal(installed.version, "5.0.0-t1784");
    assert.equal(installed.filesVerified, 2);
    assert.equal(served.state.requests, 1);
    assert.equal(fs.readFileSync(path.join(installed.root, "lib", "data.txt"), "utf8"), "normal payload");
    assert.equal(JSON.parse(fs.readFileSync(path.join(installed.root, "runtime-install.json"), "utf8")).files_verified, 2);
  } finally {
    served.server.close();
    rmrf(dir);
  }
});
