// L-D (T-1857) Config declaration + index.mjs apply wiring tests.
// Uses isolated temp dirs and injected fake ctx/services; never loads or
// writes a real profile, ~/.dsh, .dsh-dev or production data root.
import assert from "node:assert/strict";
import fs from "node:fs";
import http from "node:http";
import path from "node:path";
import test from "node:test";

import plugin, { Config, PLUGIN_ENTRY_ID, apply, name } from "../../index.mjs";
import { fingerprintParametersPath } from "../../plugin/lib/originals-config.mjs";
import { rmrf, tempDir, writeFile } from "./helpers.mjs";

const FIELD = "dshSourceLogEnabled";
const EXISTING_KEYS = ["dshHome", "profileDir", "dataRoot", "pluginDataDir", "runtimeManifest"];

const ENV_KEYS = [
  "DSH_HOME", "DSH_PROFILE_DIR", "DSH_PROFILE", "KNOWU_HOME",
  "KNOWU_DATA_ROOT", "KNOWU_PLUGIN_DIR", "KNOWU_PARAMETERS_FILE",
  "KNOWU_PORT_FILE", "KNOWU_DSH_SERVER_SESSION",
];

function withEnv(overrides, fn) {
  const saved = {};
  for (const key of ENV_KEYS) saved[key] = process.env[key];
  for (const [key, value] of Object.entries(overrides)) {
    if (value === undefined) delete process.env[key];
    else process.env[key] = value;
  }
  return Promise.resolve().then(fn).finally(() => {
    for (const key of ENV_KEYS) {
      if (saved[key] === undefined) delete process.env[key];
      else process.env[key] = saved[key];
    }
  });
}

async function waitFor(predicate, timeoutMs = 4000) {
  const deadline = Date.now() + timeoutMs;
  while (Date.now() < deadline) {
    if (predicate()) return true;
    await new Promise((resolve) => setTimeout(resolve, 10));
  }
  return predicate();
}

function readReader(dataRoot) {
  try {
    return JSON.parse(fs.readFileSync(path.join(dataRoot, "connect", "host-reader.json"), "utf8"));
  } catch {
    return null;
  }
}

function pendingManifest(dir) {
  const file = path.join(dir, "runtime_manifest.pending.json");
  writeFile(file, JSON.stringify({ schema_version: 1, manifest_version: "test-pending", targets: {} }));
  return file;
}

function fakeLayeredServices({ override = {}, inherited = {}, effective, id = "dsh-knowu" } = {}) {
  const state = { edits: 0, editArgs: [], configCalls: 0 };
  const entry = {
    options: {
      id,
      name: "dsh-knowu",
      config: effective !== undefined ? effective : { ...inherited, ...override },
    },
  };
  const row = { entry, inherited, override, inserted: false };
  const configEditor = {
    configuration() { state.configCalls += 1; return [row]; },
    async edit(target, change) {
      state.edits += 1;
      const current = target.options.config ?? {};
      const next = change(current, row.inherited ?? {});
      state.editArgs.push({ current, next });
      row.override = next;
      row.entry.options.config = next;
      return undefined;
    },
  };
  return { state, row, entry, services: { settings: {}, configEditor } };
}

function createHost({ services = null } = {}) {
  const listeners = new Map();
  const injected = [];
  let cleanup = null;
  const ctx = {
    on(event, handler) {
      if (!listeners.has(event)) listeners.set(event, []);
      listeners.get(event).push(handler);
      return () => {
        const list = listeners.get(event) || [];
        const index = list.indexOf(handler);
        if (index >= 0) list.splice(index, 1);
      };
    },
    effect(fn) { cleanup = fn(); },
    get(serviceName) {
      if (!services) return undefined;
      return services[serviceName];
    },
    inject(deps, callback) { injected.push({ deps, callback }); },
  };
  return {
    ctx,
    injected,
    cleanup: () => cleanup?.(),
    emit(event, ...args) {
      for (const handler of [...(listeners.get(event) || [])]) handler(...args);
    },
    listenerCount(event) { return (listeners.get(event) || []).length; },
  };
}

// ---------------------------------------------------------------- Config (T16)

test("T16 Config: declares the 5 existing optional string keys (non-volatile) and the only volatile boolean switch (default true)", () => {
  assert.equal(name, "dsh-knowu");
  assert.equal(PLUGIN_ENTRY_ID, "dsh-knowu");
  assert.equal(Config.type, "object");
  const fields = Config.dict;
  assert.ok(fields && typeof fields === "object", "object schema exposes its dict");
  assert.deepEqual(Object.keys(fields).sort(), [...EXISTING_KEYS, FIELD].sort());

  for (const key of EXISTING_KEYS) {
    const field = fields[key];
    assert.equal(field.type, "string", `${key} is a string`);
    assert.ok(!field.meta?.volatile, `${key} is not volatile`);
    assert.notEqual(field.meta?.required, true, `${key} stays optional`);
    assert.equal(field.meta?.default, undefined, `${key} keeps its existing fallback semantics`);
    assert.equal(typeof field.meta?.description, "string", `${key} has a description`);
  }

  const flag = fields[FIELD];
  assert.equal(flag.type, "boolean");
  assert.equal(flag.meta?.default, true);
  assert.equal(flag.meta?.volatile, true);
  assert.notEqual(flag.meta?.required, true);
  assert.match(String(flag.meta?.description || ""), /DSH 会话文本/);
  const volatileKeys = Object.entries(fields).filter(([, field]) => field.meta?.volatile === true).map(([key]) => key);
  assert.deepEqual(volatileKeys, [FIELD], "only dshSourceLogEnabled is volatile");

  // DSH's loader unwraps `exports.default ?? exports`; Config must be on both.
  assert.equal(plugin.Config, Config);
  assert.equal(typeof plugin.apply, "function");
  assert.equal(plugin.name, "dsh-knowu");
});

test("T16 apply: a row carrying all five existing keys activates and resolves dataRoot/runtimeManifest/pluginDataDir from config", async () => {
  const dir = tempDir("knowu-ld-t16-apply-");
  try {
    await withEnv({ DSH_HOME: path.join(dir, "safe-env-dsh"), DSH_PROFILE_DIR: undefined, KNOWU_DATA_ROOT: undefined, KNOWU_PLUGIN_DIR: undefined, KNOWU_PARAMETERS_FILE: undefined, KNOWU_PORT_FILE: undefined }, async () => {
      const manifest = pendingManifest(dir);
      const dataRoot = path.join(dir, "custom-data");
      const pluginDataDir = path.join(dir, "custom-plugin-data");
      const paramsFile = path.join(pluginDataDir, "config", "parameters.json");
      writeFile(paramsFile, JSON.stringify({ schema_version: 1, overrides: {} }));
      const paramsBefore = fs.readFileSync(paramsFile, "utf8");
      const fake = fakeLayeredServices({ override: { [FIELD]: true }, inherited: {} });
      const host = createHost({ services: fake.services });
      apply(host.ctx, {
        dshHome: path.join(dir, "dsh-home"),
        profileDir: path.join(dir, "dsh-home", "profiles", "p1"),
        dataRoot,
        pluginDataDir,
        runtimeManifest: manifest,
        [FIELD]: { get: () => true },
      });
      assert.equal(typeof host.cleanup, "function");
      assert.ok(host.listenerCount("agent/pre-step") >= 1);
      assert.ok(host.listenerCount("settings/document-updated") >= 1);

      assert.ok(await waitFor(() => readReader(dataRoot)?.originals?.enabled === true), "explicit true opens the gate");
      const reader = readReader(dataRoot);
      assert.equal(reader.version, 2);
      assert.equal(reader.originals.enabled, true);
      assert.equal(reader.originals.cause, "user");
      assert.match(reader.url, /^http:\/\/127\.0\.0\.1:\d+$/);
      assert.equal(reader.token.length, 48);

      // config.dataRoot wins over the env default; pluginState lives under it.
      assert.ok(fs.existsSync(path.join(dataRoot, "connect", "plugin-state.json")));
      // config.runtimeManifest (pending) is used by ensureEngine.
      assert.ok(await waitFor(() => fs.existsSync(path.join(dataRoot, "connect", "plugin-engine.json"))));
      const engineState = JSON.parse(fs.readFileSync(path.join(dataRoot, "connect", "plugin-engine.json"), "utf8"));
      assert.equal(engineState.reason_code, "runtime_manifest_pending");
      // pluginDataDir drives the plugin parameter file; the old file is untouched.
      assert.equal(fs.readFileSync(paramsFile, "utf8"), paramsBefore);
      assert.equal(fake.state.edits, 0);

      host.cleanup();
      assert.ok(await waitFor(() => fs.existsSync(path.join(dataRoot, "connect", "plugin-state.json"))
        && JSON.parse(fs.readFileSync(path.join(dataRoot, "connect", "plugin-state.json"), "utf8")).state === "stopped"));
      assert.ok(await waitFor(() => !fs.existsSync(path.join(dataRoot, "connect", "host-reader.json"))), "reader descriptor removed on close");
    });
  } finally {
    rmrf(dir);
  }
});

test("T16 apply: config.pluginDataDir + no env resolves the legacy parameters file (corrupt JSON -> legacy_settings_unreadable, no write)", async () => {
  const dir = tempDir("knowu-ld-plugin-data-");
  try {
    await withEnv({ DSH_HOME: path.join(dir, "safe-env-dsh"), DSH_PROFILE_DIR: undefined, KNOWU_DATA_ROOT: undefined, KNOWU_PLUGIN_DIR: undefined, KNOWU_PARAMETERS_FILE: undefined, KNOWU_PORT_FILE: undefined }, async () => {
      const manifest = pendingManifest(dir);
      const dataRoot = path.join(dir, "data");
      const pluginDataDir = path.join(dir, "plugin-data");
      const paramsFile = path.join(pluginDataDir, "config", "parameters.json");
      writeFile(paramsFile, "{ corrupt");
      const before = fs.readFileSync(paramsFile, "utf8");
      const fake = fakeLayeredServices({ override: {}, inherited: {} });
      const host = createHost();
      apply(host.ctx, {
        dshHome: path.join(dir, "dsh-home"),
        profileDir: path.join(dir, "dsh-home", "profiles", "p1"),
        dataRoot,
        pluginDataDir,
        runtimeManifest: manifest,
        [FIELD]: { get: () => true }, // schema default; must not be treated as explicit
      });
      host.injected[0].callback(fake.services);
      assert.ok(await waitFor(() => readReader(dataRoot)?.originals?.cause === "legacy_settings_unreadable"), "legacy JSON read from config.pluginDataDir");
      const reader = readReader(dataRoot);
      assert.equal(reader.originals.enabled, false);
      assert.equal(fake.state.edits, 0);
      assert.equal(fs.readFileSync(paramsFile, "utf8"), before);
      host.cleanup();
      assert.ok(await waitFor(() => !fs.existsSync(path.join(dataRoot, "connect", "host-reader.json"))));
    });
  } finally {
    rmrf(dir);
  }
});

test("T16 apply: legacy explicit false with an unavailable engine stays closed (legacy_params_unconfirmed), no migration write", async () => {
  const dir = tempDir("knowu-ld-unconfirmed-");
  try {
    await withEnv({ DSH_HOME: path.join(dir, "safe-env-dsh"), DSH_PROFILE_DIR: undefined, KNOWU_DATA_ROOT: undefined, KNOWU_PLUGIN_DIR: undefined, KNOWU_PARAMETERS_FILE: undefined, KNOWU_PORT_FILE: undefined }, async () => {
      const manifest = pendingManifest(dir);
      const dataRoot = path.join(dir, "data");
      const pluginDataDir = path.join(dir, "plugin-data");
      const paramsFile = path.join(pluginDataDir, "config", "parameters.json");
      writeFile(paramsFile, JSON.stringify({ schema_version: 1, overrides: { "capture.log_layer": false } }));
      const before = fs.readFileSync(paramsFile, "utf8");
      const fake = fakeLayeredServices({ override: {}, inherited: {} });
      const host = createHost();
      apply(host.ctx, {
        dshHome: path.join(dir, "dsh-home"),
        profileDir: path.join(dir, "dsh-home", "profiles", "p1"),
        dataRoot,
        pluginDataDir,
        runtimeManifest: manifest,
        [FIELD]: { get: () => true },
      });
      host.injected[0].callback(fake.services);
      assert.ok(await waitFor(() => readReader(dataRoot)?.originals?.cause === "legacy_params_unconfirmed"), "engine confirmation required before migration");
      const reader = readReader(dataRoot);
      assert.equal(reader.originals.enabled, false);
      assert.equal(fake.state.edits, 0, "never writes without engine confirmation");
      assert.equal(fs.readFileSync(paramsFile, "utf8"), before, "old parameters file unchanged");
      host.cleanup();
      assert.ok(await waitFor(() => !fs.existsSync(path.join(dataRoot, "connect", "host-reader.json"))));
    });
  } finally {
    rmrf(dir);
  }
});

// ---------------------------------------------------------------- apply gate wiring

test("apply without settings/configEditor services fails closed with settings_unavailable and never opens", async () => {
  const dir = tempDir("knowu-ld-noservices-");
  try {
    await withEnv({ DSH_HOME: path.join(dir, "safe-env-dsh"), KNOWU_DATA_ROOT: path.join(dir, "data"), KNOWU_PLUGIN_DIR: path.join(dir, "plugin"), KNOWU_PARAMETERS_FILE: path.join(dir, "params.json"), DSH_PROFILE_DIR: undefined, KNOWU_PORT_FILE: undefined }, async () => {
      const dataRoot = path.join(dir, "data");
      const host = createHost();
      apply(host.ctx, { runtimeManifest: pendingManifest(dir), [FIELD]: { get: () => true } });
      assert.ok(await waitFor(() => readReader(dataRoot)?.originals?.cause === "settings_unavailable"));
      const reader = readReader(dataRoot);
      assert.equal(reader.originals.enabled, false, "default true never opens without a confirmed decision");
      host.cleanup();
      assert.ok(await waitFor(() => !fs.existsSync(path.join(dataRoot, "connect", "host-reader.json"))));
    });
  } finally {
    rmrf(dir);
  }
});

test("apply wiring: starts closed -> services explicit true opens -> settings/document-updated reads config.get() to close/reopen; other namespaces ignored; cleanup stops indexer then closes reader", async () => {
  const dir = tempDir("knowu-ld-wiring-");
  try {
    await withEnv({ DSH_HOME: path.join(dir, "safe-env-dsh"), KNOWU_DATA_ROOT: path.join(dir, "data"), KNOWU_PLUGIN_DIR: path.join(dir, "plugin"), KNOWU_PARAMETERS_FILE: path.join(dir, "params.json"), DSH_PROFILE_DIR: undefined, KNOWU_PORT_FILE: undefined }, async () => {
      const dataRoot = path.join(dir, "data");
      const fake = fakeLayeredServices({ override: { [FIELD]: true }, inherited: {} });
      const host = createHost(); // ctx.get returns undefined: inject callback supplies services later
      let current = true;
      apply(host.ctx, { runtimeManifest: pendingManifest(dir), [FIELD]: { get: () => current } });

      assert.ok(await waitFor(() => readReader(dataRoot)?.originals?.cause === "settings_unavailable"), "starts closed before services are ready");
      assert.equal(readReader(dataRoot).originals.enabled, false);
      assert.equal(host.injected.length, 1);
      assert.deepEqual(host.injected[0].deps, ["settings", "configEditor"]);
      assert.ok(host.listenerCount("session-persistence/flush") >= 1, "indexer registered official listeners while closed");

      host.injected[0].callback(fake.services);
      assert.ok(await waitFor(() => readReader(dataRoot)?.originals?.enabled === true), "layered explicit true opens the gate");
      let reader = readReader(dataRoot);
      assert.equal(reader.originals.cause, "user");
      const openGeneration = reader.originals.generation;

      // Another plugin's settings update must not change this gate.
      host.emit("settings/document-updated", "some-other-plugin", 9);
      await new Promise((resolve) => setTimeout(resolve, 30));
      reader = readReader(dataRoot);
      assert.equal(reader.originals.enabled, true);
      assert.equal(reader.originals.generation, openGeneration, "unrelated namespace ignored");

      // Our own namespace with the same Host value is a no-op (no generation bump).
      host.emit("settings/document-updated", "dsh-knowu", 9);
      await new Promise((resolve) => setTimeout(resolve, 30));
      reader = readReader(dataRoot);
      assert.equal(reader.originals.enabled, true);
      assert.equal(reader.originals.generation, openGeneration, "same value does not bump the generation");

      // Host commits false: volatile reference returns false; event applies it.
      current = false;
      fake.row.override = { [FIELD]: false };
      fake.row.entry.options.config = { [FIELD]: false };
      host.emit("settings/document-updated", "dsh-knowu", 10);
      assert.ok(await waitFor(() => readReader(dataRoot)?.originals?.enabled === false), "settings event applied config.get()=false");
      reader = readReader(dataRoot);
      assert.equal(reader.originals.cause, "user");
      const closedGeneration = reader.originals.generation;
      assert.ok(closedGeneration > openGeneration, "generation monotonically advances");

      current = true;
      fake.row.override = { [FIELD]: true };
      fake.row.entry.options.config = { [FIELD]: true };
      host.emit("settings/document-updated", "dsh-knowu", 11);
      assert.ok(await waitFor(() => readReader(dataRoot)?.originals?.enabled === true), "re-open applies config.get()=true");
      reader = readReader(dataRoot);
      assert.ok(reader.originals.generation > closedGeneration);

      // Cleanup: indexer listeners are removed by indexer.dispose before the reader closes.
      host.cleanup();
      assert.equal(host.listenerCount("session-persistence/flush"), 0, "indexer stopped (flush listener removed)");
      assert.equal(host.listenerCount("workspace/session-deleted"), 0, "indexer stopped (delete listener removed)");
      assert.ok(await waitFor(() => !fs.existsSync(path.join(dataRoot, "connect", "host-reader.json"))), "reader descriptor removed");
      const state = JSON.parse(fs.readFileSync(path.join(dataRoot, "connect", "plugin-state.json"), "utf8"));
      assert.equal(state.state, "stopped");
    });
  } finally {
    rmrf(dir);
  }
});

test("apply wiring: a settings event arriving during the initial decision cannot open early; the latest Host value is applied before the single publish", async () => {
  const dir = tempDir("knowu-ld-inflight-");
  try {
    await withEnv({ DSH_HOME: path.join(dir, "safe-env-dsh"), KNOWU_DATA_ROOT: path.join(dir, "data"), KNOWU_PLUGIN_DIR: path.join(dir, "plugin"), KNOWU_PARAMETERS_FILE: path.join(dir, "params.json"), DSH_PROFILE_DIR: undefined, KNOWU_PORT_FILE: undefined }, async () => {
      const dataRoot = path.join(dir, "data");
      // Startup reads ctx.get("settings"/"configEditor") directly, so the first
      // decision is in flight when we return from apply().
      const fake = fakeLayeredServices({ override: { [FIELD]: true }, inherited: {} });
      const host = createHost({ services: fake.services });
      let current = true;
      apply(host.ctx, { runtimeManifest: pendingManifest(dir), [FIELD]: { get: () => current } });

      // The Host commits false and notifies while the initial decision is in flight.
      current = false;
      fake.row.override = { [FIELD]: false };
      fake.row.entry.options.config = { [FIELD]: false };
      host.emit("settings/document-updated", "dsh-knowu", 1);

      assert.ok(await waitFor(() => readReader(dataRoot)?.originals?.cause === "user"), "decision published");
      const reader = readReader(dataRoot);
      assert.equal(reader.originals.enabled, false, "latest Host value (false) applied, not the stale explicit true");
      assert.equal(reader.originals.generation, 1, "exactly one decision publication after the initial closed/pending descriptor");
      host.cleanup();
      assert.ok(await waitFor(() => !fs.existsSync(path.join(dataRoot, "connect", "host-reader.json"))));
    });
  } finally {
    rmrf(dir);
  }
});

test("apply wiring: a non-boolean volatile value is treated as unset (re-runs layered rules, never stays open by guess)", async () => {
  const dir = tempDir("knowu-ld-nonboolean-");
  try {
    await withEnv({ DSH_HOME: path.join(dir, "safe-env-dsh"), KNOWU_DATA_ROOT: path.join(dir, "data"), KNOWU_PLUGIN_DIR: path.join(dir, "plugin"), KNOWU_PARAMETERS_FILE: path.join(dir, "params.json"), DSH_PROFILE_DIR: undefined, KNOWU_PORT_FILE: undefined }, async () => {
      const dataRoot = path.join(dir, "data");
      const fake = fakeLayeredServices({ override: { [FIELD]: true }, inherited: {} });
      const host = createHost({ services: fake.services });
      let value = true;
      apply(host.ctx, { runtimeManifest: pendingManifest(dir), [FIELD]: { get: () => value } });
      assert.ok(await waitFor(() => readReader(dataRoot)?.originals?.enabled === true));

      // Layers are now unset and the volatile reference is malformed. The
      // resolver must recompute (unset + no legacy file -> engine confirmation
      // unavailable -> closed), not keep the gate open from "true" state.
      value = "true";
      fake.row.override = {};
      fake.row.entry.options.config = {};
      host.emit("settings/document-updated", "dsh-knowu", 2);
      assert.ok(await waitFor(() => readReader(dataRoot)?.originals?.enabled === false), "non-boolean does not count as explicit true");
      const reader = readReader(dataRoot);
      assert.equal(reader.originals.cause, "legacy_params_unconfirmed");
      host.cleanup();
      assert.ok(await waitFor(() => !fs.existsSync(path.join(dataRoot, "connect", "host-reader.json"))));
    });
  } finally {
    rmrf(dir);
  }
});

test("apply wiring: the inject callback with the same services already used at startup does not run a second decision", async () => {
  const dir = tempDir("knowu-ld-same-services-");
  try {
    await withEnv({ DSH_HOME: path.join(dir, "safe-env-dsh"), KNOWU_DATA_ROOT: path.join(dir, "data"), KNOWU_PLUGIN_DIR: path.join(dir, "plugin"), KNOWU_PARAMETERS_FILE: path.join(dir, "params.json"), DSH_PROFILE_DIR: undefined, KNOWU_PORT_FILE: undefined }, async () => {
      const dataRoot = path.join(dir, "data");
      const fake = fakeLayeredServices({ override: { [FIELD]: true }, inherited: {} });
      const host = createHost({ services: fake.services });
      apply(host.ctx, { runtimeManifest: pendingManifest(dir), [FIELD]: { get: () => true } });
      assert.ok(await waitFor(() => readReader(dataRoot)?.originals?.enabled === true));
      assert.equal(fake.state.configCalls, 1, "startup judged once");
      const generation = readReader(dataRoot).originals.generation;

      // Real DSH invokes the optional-service callback with the same mounted
      // service objects; this must not re-run the layered decision.
      host.injected[0].callback(fake.services);
      await new Promise((resolve) => setTimeout(resolve, 60));
      assert.equal(fake.state.configCalls, 1, "same service objects: no second decision");
      assert.equal(readReader(dataRoot).originals.generation, generation);
      host.cleanup();
      assert.ok(await waitFor(() => !fs.existsSync(path.join(dataRoot, "connect", "host-reader.json"))));
    });
  } finally {
    rmrf(dir);
  }
});

test("apply wiring: engine readiness after a legacy_params_unconfirmed first decision retries exactly once, then migrates and stays closed", async () => {
  const dir = tempDir("knowu-ld-engine-retry-");
  let server = null;
  let port = 0;
  let healthCalls = 0;
  let statusCalls = 0;
  let statusPayloads = [];
  try {
    await withEnv({ DSH_HOME: path.join(dir, "safe-env-dsh"), DSH_PROFILE_DIR: undefined, KNOWU_DATA_ROOT: undefined, KNOWU_PLUGIN_DIR: undefined, KNOWU_PARAMETERS_FILE: undefined, KNOWU_PORT_FILE: undefined }, async () => {
      const dataRoot = path.join(dir, "data");
      const pluginDataDir = path.join(dir, "plugin-data");
      const paramsFile = path.join(pluginDataDir, "config", "parameters.json");
      const expectedFingerprint = fingerprintParametersPath(paramsFile);
      writeFile(paramsFile, JSON.stringify({
        schema_version: 1,
        overrides: {
          "capture.log_layer": false,
          "engine.connect_timeout_ms": 500,
          "engine.retry_interval_ms": 20,
          "engine.wake_timeout_ms": 2000,
          "engine.discovery_timeout_ms": 500,
        },
      }));
      const paramsBefore = fs.readFileSync(paramsFile, "utf8");

      server = http.createServer((request, response) => {
        const chunks = [];
        request.on("data", (chunk) => chunks.push(chunk));
        request.on("end", () => {
          const send = (status, payload) => {
            const body = Buffer.from(JSON.stringify(payload), "utf8");
            response.writeHead(status, { "Content-Type": "application/json; charset=utf-8", "Content-Length": body.length, Connection: "close" });
            response.end(body);
          };
          if (request.method === "GET" && request.url === "/health") {
            healthCalls += 1;
            // Compatible but not ready on the first two polls; ready afterwards.
            send(200, {
              status: "ok",
              model_ready: true,
              warmup: false,
              port,
              engine_state: healthCalls >= 3 ? "running" : "starting",
              protocol_version: 1,
            });
            return;
          }
          if (request.method === "POST" && request.url === "/internal/log-layer/status") {
            statusCalls += 1;
            let payload = {};
            try { payload = JSON.parse(Buffer.concat(chunks).toString("utf8")); } catch { /* empty */ }
            statusPayloads.push(payload);
            send(200, {
              ok: true,
              data: {
                enabled: false,
                available: false,
                reason: null,
                disabled_cause: "migration_pending",
                generation: 0,
                index: { schema_version: 2, instance_id: "idx-fake" },
                // First legacy check arrives before the engine is ready and
                // reports unconfirmed; the post-ready retry is confirmed.
                legacy_source: {
                  parameters_file_confirmed: statusCalls > 1
                    && payload.candidate_parameters_fingerprint === expectedFingerprint,
                },
              },
            });
            return;
          }
          if (request.method === "POST" && request.url === "/mcp") {
            send(200, { jsonrpc: "2.0", id: 1, result: { tools: [] } });
            return;
          }
          send(404, { ok: false, error: { code: "not_found", message: "not found" } });
        });
      });
      await new Promise((resolve) => server.listen(0, "127.0.0.1", resolve));
      port = server.address().port;

      // The engine's port/token files make the internal status call reachable.
      writeFile(path.join(dataRoot, "engine_port"), String(port));
      writeFile(path.join(dataRoot, "internal_token"), "ld-test-internal-token");

      const fake = fakeLayeredServices({ override: {}, inherited: {} });
      const host = createHost({ services: fake.services });
      // The volatile reference reflects the Host's committed raw config, as it
      // does in DSH after configEditor.edit reconciles a volatile-only change.
      const readCommitted = () => (Object.hasOwn(fake.row.override, FIELD) ? fake.row.override[FIELD] : true);
      apply(host.ctx, {
        dshHome: path.join(dir, "dsh-home"),
        profileDir: path.join(dir, "dsh-home", "profiles", "p1"),
        dataRoot,
        pluginDataDir,
        runtimeManifest: pendingManifest(dir),
        [FIELD]: { get: readCommitted },
      });

      assert.ok(await waitFor(() => readReader(dataRoot)?.originals?.cause === "legacy_migrated"), "post-ready retry migrated the explicit legacy false");
      const reader = readReader(dataRoot);
      assert.equal(reader.originals.enabled, false, "migrated closed");
      assert.equal(fake.state.edits, 1, "exactly one migration write");
      assert.deepEqual(fake.state.editArgs[0].next, { [FIELD]: false });
      assert.equal(statusCalls, 2, "one failed confirmation + one successful retry");
      assert.ok(healthCalls >= 3, "engine health transitioned starting -> running");
      assert.equal(statusPayloads[0].candidate_parameters_fingerprint, expectedFingerprint);
      assert.equal(statusPayloads[1].candidate_parameters_fingerprint, expectedFingerprint);
      assert.equal(fs.readFileSync(paramsFile, "utf8"), paramsBefore, "old parameters file untouched");

      // A later settings notification with the same committed value is a no-op:
      // the migration cause/generation are preserved.
      const migratedGeneration = readReader(dataRoot).originals.generation;
      host.emit("settings/document-updated", "dsh-knowu", 99);
      await new Promise((resolve) => setTimeout(resolve, 60));
      assert.equal(readReader(dataRoot).originals.cause, "legacy_migrated");
      assert.equal(readReader(dataRoot).originals.generation, migratedGeneration);

      // Retry-once: after the confirmed migration no further decision attempts occur.
      await new Promise((resolve) => setTimeout(resolve, 150));
      assert.equal(statusCalls, 2);
      assert.equal(fake.state.edits, 1);
      assert.equal(readReader(dataRoot).originals.cause, "legacy_migrated");

      host.cleanup();
      assert.ok(await waitFor(() => !fs.existsSync(path.join(dataRoot, "connect", "host-reader.json"))));
    });
  } finally {
    if (server) await new Promise((resolve) => server.close(resolve));
    rmrf(dir);
  }
});
