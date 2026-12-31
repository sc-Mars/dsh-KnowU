import assert from "node:assert/strict";
import fs from "node:fs";
import http from "node:http";
import path from "node:path";
import test from "node:test";

import { createParams } from "../../plugin/lib/params.mjs";
import { ensureRuntimeInstalled, loadRuntimeManifest, platformTag, listZipMembers, RUNTIME_DOWNLOAD_USER_AGENT } from "../../plugin/lib/runtime-bootstrap.mjs";
import { REPO_ROOT, buildTarGz, buildZip, rmrf, sha256, tempDir, writeFile } from "./helpers.mjs";

const PARAMS = createParams({ overridesFile: null });

function serve(bytes) {
  return new Promise((resolve) => {
    const server = http.createServer((request, response) => {
      response.writeHead(200, { "Content-Type": "application/octet-stream", "Content-Length": bytes.length });
      response.end(bytes);
    });
    server.listen(0, "127.0.0.1", () => resolve({ server, url: `http://127.0.0.1:${server.address().port}/runtime` }));
  });
}

function manifestFor(archiveBytes, archiveName, format, files, url, platform = platformTag()) {
  const specs = Object.entries(files).map(([file, data]) => ({ path: file, size: Buffer.byteLength(data), sha256: sha256(data) }));
  return {
    schema_version: 1,
    manifest_version: "test-runtime-1",
    targets: {
      [platform]: {
        version: "5.0.0-test",
        archive: { name: archiveName, format, size: archiveBytes.length, sha256: sha256(archiveBytes), urls: [url], mirrors: [] },
        python_executable: "python/python.exe",
        files: specs,
      },
    },
  };
}

test("tar.gz runtime bootstrap: verify, extract, marker, idempotent reuse, failure modes", async () => {
  const dir = tempDir("knowu-runtime-");
  const files = { "python/python.exe": Buffer.from("fake-python-binary"), "lib/data.txt": Buffer.from("knowu payload") };
  const archive = buildTarGz(files);
  const served = await serve(archive);
  try {
    const manifestPath = path.join(dir, "runtime_manifest.json");
    writeFile(manifestPath, JSON.stringify(manifestFor(archive, "runtime.tar.gz", "tar.gz", files, served.url)));
    const runtimeDir = path.join(dir, "runtime");
    const installed = await ensureRuntimeInstalled({ manifestPath, runtimeDir, params: PARAMS });
    assert.equal(installed.version, "5.0.0-test");
    assert.equal(installed.filesVerified, 2);
    assert.ok(fs.existsSync(installed.pythonExecutable));
    assert.equal(fs.readFileSync(path.join(installed.root, "lib", "data.txt"), "utf8"), "knowu payload");
    const marker = JSON.parse(fs.readFileSync(path.join(installed.root, "runtime-install.json"), "utf8"));
    assert.equal(marker.schema_version, 1);
    assert.equal(marker.manifest_version, "test-runtime-1");
    assert.equal(marker.platform, platformTag());
    assert.equal(marker.version, "5.0.0-test");
    assert.equal(marker.archive_sha256, sha256(archive));
    assert.equal(marker.python_executable, "python/python.exe");
    assert.equal(marker.files_verified, 2);
    // second call must reuse the verified installation without any network access
    const reused = await ensureRuntimeInstalled({ manifestPath, runtimeDir, params: PARAMS });
    assert.equal(reused.root, installed.root);

    // tampered archive hash -> verification failure, no installation
    const badDir = path.join(dir, "bad-runtime");
    const badManifest = path.join(dir, "bad_manifest.json");
    const tampered = manifestFor(archive, "runtime.tar.gz", "tar.gz", files, served.url);
    tampered.targets[platformTag()].archive.sha256 = "0".repeat(64);
    writeFile(badManifest, JSON.stringify(tampered));
    await assert.rejects(
      () => ensureRuntimeInstalled({ manifestPath: badManifest, runtimeDir: badDir, params: PARAMS }),
      (error) => error.code === "RUNTIME_ARCHIVE_VERIFY_FAILED",
    );
    assert.equal(fs.existsSync(path.join(badDir, "5.0.0-test")), false);

    // extra archive member -> rejected before extraction
    const extraArchive = buildTarGz({ ...files, "extra/evil.txt": Buffer.from("x") });
    const extraServe = await serve(extraArchive);
    try {
      const extraManifest = path.join(dir, "extra_manifest.json");
      writeFile(extraManifest, JSON.stringify(manifestFor(extraArchive, "runtime.tar.gz", "tar.gz", files, extraServe.url)));
      await assert.rejects(
        () => ensureRuntimeInstalled({ manifestPath: extraManifest, runtimeDir: path.join(dir, "extra-runtime"), params: PARAMS }),
        (error) => error.code === "RUNTIME_ARCHIVE_EXTRA_MEMBER",
      );
    } finally {
      extraServe.server.close();
    }

    // empty targets -> pending
    const pendingManifest = path.join(dir, "pending.json");
    writeFile(pendingManifest, JSON.stringify({ schema_version: 1, manifest_version: "pending", targets: {} }));
    await assert.rejects(
      () => ensureRuntimeInstalled({ manifestPath: pendingManifest, runtimeDir: path.join(dir, "pending-runtime"), params: PARAMS }),
      (error) => error.code === "RUNTIME_MANIFEST_PENDING",
    );
    const unsupportedManifest = path.join(dir, "unsupported.json");
    writeFile(unsupportedManifest, JSON.stringify({ schema_version: 1, manifest_version: "x", targets: { "plan9-mips": { version: "1" } } }));
    await assert.rejects(
      () => ensureRuntimeInstalled({ manifestPath: unsupportedManifest, runtimeDir: path.join(dir, "u-runtime"), params: PARAMS }),
      (error) => error.code === "RUNTIME_PLATFORM_UNSUPPORTED",
    );
  } finally {
    served.server.close();
    rmrf(dir);
  }
});

test("zip runtime bootstrap extracts stored members and verifies hashes", async () => {
  const dir = tempDir("knowu-runtime-zip-");
  const files = { "python/python.exe": Buffer.from("zip-python"), "lib/data.txt": Buffer.from("zip payload") };
  const archive = buildZip(files);
  assert.deepEqual([...listZipMembers(archive).keys()].sort(), ["lib/data.txt", "python/python.exe"]);
  const served = await serve(archive);
  try {
    const manifestPath = path.join(dir, "runtime_manifest.json");
    writeFile(manifestPath, JSON.stringify(manifestFor(archive, "runtime.zip", "zip", files, served.url)));
    const installed = await ensureRuntimeInstalled({ manifestPath, runtimeDir: path.join(dir, "runtime"), params: PARAMS });
    assert.equal(fs.readFileSync(path.join(installed.root, "python", "python.exe"), "utf8"), "zip-python");
    assert.equal(installed.filesVerified, 2);
  } finally {
    served.server.close();
    rmrf(dir);
  }
});

test("runtime archive download uses the transfer/read timeout, not the tight connect timeout", async () => {
  const dir = tempDir("knowu-runtime-timeout-");
  const files = { "python/python.exe": Buffer.from("timeout-python") };
  const archive = buildZip(files);
  // Response headers arrive well after a 100ms connect budget would expire,
  // but inside the 2s read budget: a slow first byte must not fail the
  // fresh-machine runtime download.
  const server = http.createServer((request, response) => {
    setTimeout(() => {
      response.writeHead(200, { "Content-Type": "application/octet-stream", "Content-Length": archive.length });
      response.end(archive);
    }, 300);
  });
  await new Promise((resolve) => server.listen(0, "127.0.0.1", resolve));
  try {
    const manifestPath = path.join(dir, "runtime_manifest.json");
    writeFile(manifestPath, JSON.stringify(manifestFor(
      archive,
      "runtime.zip",
      "zip",
      files,
      `http://127.0.0.1:${server.address().port}/runtime.zip`,
    )));
    const paramsPath = path.join(dir, "parameters.json");
    writeFile(paramsPath, JSON.stringify({
      schema_version: 1,
      overrides: {
        "model.embedding.connect_timeout_ms": 100,
        "model.embedding.read_timeout_ms": 2000,
        "model.embedding.max_retries": 0,
      },
    }));
    const params = createParams({ overridesFile: paramsPath });
    const installed = await ensureRuntimeInstalled({ manifestPath, runtimeDir: path.join(dir, "runtime"), params });
    assert.equal(installed.filesVerified, 1);
    assert.equal(fs.readFileSync(path.join(installed.root, "python", "python.exe"), "utf8"), "timeout-python");
  } finally {
    server.close();
    rmrf(dir);
  }
});

test("package runtime manifest declares a third-party-only win-x64 runtime with public multi-source downloads", () => {
  const manifestPath = path.join(REPO_ROOT, "config", "runtime_manifest.json");
  const manifest = loadRuntimeManifest(manifestPath);
  assert.equal(manifest.schema_version, 1);
  assert.notEqual(manifest.manifest_version, "pending");
  const target = manifest.targets["win-x64"];
  assert.ok(target, "win-x64 runtime target is present");
  assert.match(target.version, /^5\.0\.0-/);
  assert.match(target.version, /-2$/);
  assert.equal(target.python_executable, "python.exe");
  assert.ok(target.files.length > 1000, "runtime manifest lists the full extracted file set");
  assert.equal(target.files.length, 26824);
  assert.equal(target.files.filter((item) => item.path.startsWith("engine_src/")).length, 0);
  assert.equal(target.archive.size, 270011845);
  assert.match(target.archive.sha256, /^[0-9a-f]{64}$/);
  assert.equal(target.archive.sha256, "9979bced324d19fff3a94d6976768c053be4d9fbe5dc4ffdbc2b774511354109");
  assert.deepEqual(target.archive.urls, [
    "https://www.modelscope.cn/datasets/scMars/knowu-runtime/resolve/master/knowu-runtime-5.0.0-win-x64.zip",
  ]);
  assert.deepEqual(target.archive.mirrors, [
    "https://github.com/sc-Mars/dsh-KnowU/releases/download/v5.0.0/knowu-runtime-5.0.0-win-x64.zip",
  ]);
});

test("runtime bootstrap sends a User-Agent on the first request and every redirect hop", async () => {
  const dir = tempDir("knowu-runtime-ua-");
  const files = { "python/python.exe": Buffer.from("fake-python"), "lib/data.txt": Buffer.from("ua payload") };
  const archive = buildZip(files);
  const seen = [];
  const server = http.createServer((request, response) => {
    seen.push({ url: request.url, userAgent: request.headers["user-agent"] });
    if (request.url === "/start") {
      response.writeHead(302, { Location: "/runtime" });
      response.end();
      return;
    }
    response.writeHead(200, { "Content-Type": "application/octet-stream", "Content-Length": archive.length });
    response.end(archive);
  });
  await new Promise((resolve) => server.listen(0, "127.0.0.1", resolve));
  const base = `http://127.0.0.1:${server.address().port}`;
  try {
    const manifestPath = path.join(dir, "runtime_manifest.json");
    const manifest = manifestFor(archive, "runtime.zip", "zip", files, `${base}/start`);
    manifest.targets[platformTag()].archive.urls = [`${base}/start`];
    writeFile(manifestPath, JSON.stringify(manifest));
    const installed = await ensureRuntimeInstalled({ manifestPath, runtimeDir: path.join(dir, "runtime"), params: PARAMS });
    assert.equal(installed.filesVerified, 2);
    assert.equal(seen.length, 2);
    assert.deepEqual(seen.map((item) => item.url), ["/start", "/runtime"]);
    for (const item of seen) assert.equal(item.userAgent, RUNTIME_DOWNLOAD_USER_AGENT);
    assert.equal(RUNTIME_DOWNLOAD_USER_AGENT, "dsh-knowu/5.0.1");
  } finally {
    server.close();
    rmrf(dir);
  }
});

test("runtime bootstrap rejects off-allowlist redirects and oversized responses", async () => {
  const dir = tempDir("knowu-runtime-redirect-");
  const files = { "python/python.exe": Buffer.from("fake-python"), "lib/data.txt": Buffer.from("guard payload") };
  const archive = buildZip(files);
  const redirectServer = http.createServer((request, response) => {
    response.writeHead(302, { Location: "https://evil.example/runtime.zip" });
    response.end();
  });
  const oversizedServer = http.createServer((request, response) => {
    const body = Buffer.concat([archive, Buffer.alloc(64, 0x41)]);
    if (request.url === "/chunked") {
      // No Content-Length -> chunked transfer encoding; exercises the streaming byte cap branch.
      response.writeHead(200, { "Content-Type": "application/octet-stream" });
      response.write(archive);
      response.write(Buffer.alloc(64, 0x41));
      response.end();
      return;
    }
    response.writeHead(200, { "Content-Type": "application/octet-stream", "Content-Length": body.length });
    response.end(body);
  });
  await new Promise((resolve) => redirectServer.listen(0, "127.0.0.1", resolve));
  await new Promise((resolve) => oversizedServer.listen(0, "127.0.0.1", resolve));
  try {
    const redirectManifest = path.join(dir, "redirect.json");
    writeFile(redirectManifest, JSON.stringify(manifestFor(
      archive,
      "runtime.zip",
      "zip",
      files,
      `http://127.0.0.1:${redirectServer.address().port}/start`,
    )));
    await assert.rejects(
      () => ensureRuntimeInstalled({ manifestPath: redirectManifest, runtimeDir: path.join(dir, "r1"), params: PARAMS }),
      (error) => error.code === "RUNTIME_SOURCE_NOT_ALLOWED",
    );
    const oversizedManifest = path.join(dir, "oversized.json");
    writeFile(oversizedManifest, JSON.stringify(manifestFor(
      archive,
      "runtime.zip",
      "zip",
      files,
      `http://127.0.0.1:${oversizedServer.address().port}/runtime.zip`,
    )));
    await assert.rejects(
      () => ensureRuntimeInstalled({ manifestPath: oversizedManifest, runtimeDir: path.join(dir, "r2"), params: PARAMS }),
      (error) => error.code === "RUNTIME_DOWNLOAD_TOO_LARGE",
    );
    const chunkedManifest = path.join(dir, "chunked.json");
    writeFile(chunkedManifest, JSON.stringify(manifestFor(
      archive,
      "runtime.zip",
      "zip",
      files,
      `http://127.0.0.1:${oversizedServer.address().port}/chunked`,
    )));
    await assert.rejects(
      () => ensureRuntimeInstalled({ manifestPath: chunkedManifest, runtimeDir: path.join(dir, "r3"), params: PARAMS }),
      (error) => error.code === "RUNTIME_DOWNLOAD_TOO_LARGE",
    );
  } finally {
    redirectServer.close();
    oversizedServer.close();
    rmrf(dir);
  }
});
