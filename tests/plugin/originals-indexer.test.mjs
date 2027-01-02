// L-E (T-1853) component tests for OriginalsIndexer and callInternalLogLayer.
// Everything runs against isolated temp dirs and injected fakes; no real user
// session, ~/.dsh, .dsh-dev or production data root is ever touched.
import assert from "node:assert/strict";
import fs from "node:fs";
import http from "node:http";
import path from "node:path";
import test from "node:test";

import {
  HOST,
  INDEXER_STATE_FILENAME,
  OriginalsIndexer,
  nextRetryDelayMs,
  normalizeOriginalTurns,
  planSyncBatches,
} from "../../plugin/lib/originals-indexer.mjs";
import { callInternalLogLayer } from "../../plugin/lib/engine-client.mjs";
import { rmrf, sha256, tempDir } from "./helpers.mjs";

const EVIDENCE_DIR = process.env.KNOWU_LE_EVIDENCE_DIR || "";

function writeEvidence(name, value) {
  if (!EVIDENCE_DIR) return;
  fs.mkdirSync(EVIDENCE_DIR, { recursive: true });
  fs.writeFileSync(path.join(EVIDENCE_DIR, name), `${JSON.stringify(value, null, 2)}\n`, "utf8");
}

function fakeParams(overrides = {}) {
  return { get(key) { return overrides[key]; } };
}

function deferred() {
  let resolve;
  let reject;
  const promise = new Promise((res, rej) => { resolve = res; reject = rej; });
  return { promise, resolve, reject };
}

async function waitFor(predicate, timeoutMs = 2000) {
  const deadline = Date.now() + timeoutMs;
  while (Date.now() < deadline) {
    if (predicate()) return true;
    await new Promise((resolve) => setTimeout(resolve, 2));
  }
  return predicate();
}

function syncOk(payload) {
  return {
    results: payload.turns.map((turn) => ({
      turn: turn.turn,
      status: "indexed",
      indexed: turn.pointers.length,
      unchanged: 0,
      removed: 0,
      failed: [],
    })),
  };
}

function createFakeEngine(rules) {
  const calls = { status: 0, sync: [], purge: [] };
  const call = async ({ requestPath, payload }) => {
    if (requestPath === "/internal/log-layer/status") {
      calls.status += 1;
      if (rules.statusError) {
        throw Object.assign(new Error("status failed"), { code: rules.statusError.code || "status_failed" });
      }
      return { enabled: true, available: true, index: { schema_version: 2, instance_id: rules.instanceId ?? "idx-1" } };
    }
    if (requestPath === "/internal/log-layer/sync") {
      calls.sync.push(payload);
      if (typeof rules.onSync === "function") {
        const custom = await rules.onSync(payload, calls);
        if (custom !== undefined) return custom;
      }
      return syncOk(payload);
    }
    if (requestPath === "/internal/log-layer/purge-session") {
      calls.purge.push(payload);
      if (typeof rules.onPurge === "function") {
        const custom = await rules.onPurge(payload, calls);
        if (custom !== undefined) return custom;
      }
      return { removed_segments: 0, removed_turns: 0, removed_terms: 0 };
    }
    throw Object.assign(new Error("unexpected route"), { code: "invalid_request_path" });
  };
  return { call, calls };
}

function createFakeHost() {
  const state = {
    snapshots: new Map(),
    sessions: new Map(),
    statErrors: new Map(),
    listError: null,
    listOverride: null,
    realDsh: false,
    unmaterialized: new Set(),
    openHook: null,
  };
  const calls = { list: 0, stat: [], open: [], flush: 0, drainFlushed: 0 };
  // DSH 0.4.0-rc.2 wire shape: {header:{id,cwd,...}, formatStatus, revision,
  // sizeBytes, location}; there is no top-level id and the store identity lives
  // on the persistence service (`persistence.persistenceId`), not the snapshot.
  const wire = (snapshot) => {
    if (!state.realDsh) return { ...snapshot };
    const session = state.sessions.get(snapshot.sessionId);
    if (state.unmaterialized.has(snapshot.sessionId)) {
      // DSH 0.4.0-rc.2 list()/stat() for a created-but-unmaterialized session.
      return { header: { id: snapshot.sessionId, cwd: session?.cwd ?? null }, revision: snapshot.revision };
    }
    return {
      header: { id: snapshot.sessionId, cwd: session?.cwd ?? null },
      ...(snapshot.formatStatus == null ? {} : { formatStatus: snapshot.formatStatus }),
      revision: snapshot.revision,
      sizeBytes: 1024,
      location: { kind: "jsonl", path: `sessions/${snapshot.sessionId}/session.v4.jsonl.zstd` },
    };
  };
  const persistence = {
    async list() {
      calls.list += 1;
      if (state.listError) throw state.listError;
      if (typeof state.listOverride === "function") return state.listOverride();
      return [...state.snapshots.values()].map(wire);
    },
    async stat(id) {
      calls.stat.push(id);
      if (state.statErrors.has(id)) throw state.statErrors.get(id);
      const snapshot = state.snapshots.get(id);
      return snapshot ? wire(snapshot) : null;
    },
  };
  const sessionData = {
    async open(id, options) {
      calls.open.push({ id, options });
      if (typeof state.openHook === "function") await state.openHook(id);
      const session = state.sessions.get(id);
      if (!session) {
        const error = new Error("session not found");
        error.code = "NOT_FOUND";
        throw error;
      }
      if (session.openError) {
        const error = new Error("open failed");
        error.code = session.openError;
        throw error;
      }
      return { header: { cwd: session.cwd }, snapshotEvents: () => session.events };
    },
  };
  // Spies proving that neither drainFlushed() nor flush() is treated as a
  // barrier by the indexer (they must never be called at all).
  persistence.flush = async () => { calls.flush += 1; };
  persistence.drainFlushed = async () => { calls.drainFlushed += 1; };
  return { state, calls, persistence, sessionData };
}

// Fake extractor: events are a simple {turns:[{turn, ts?, text}]} fixture here;
// the production path uses host-originals via its own integration test below.
function fakeExtract(events, context) {
  const list = Array.isArray(events?.turns) ? events.turns : [];
  return list.map((turn) => {
    const text = typeof turn.text === "string" ? turn.text : `turn ${turn.turn}`;
    const pointers = Array.isArray(turn.pointers) ? turn.pointers : [{
      host: HOST,
      session: context.sessionId,
      turn: String(turn.turn),
      offset: { start: 0, end: Array.from(text).length },
      sha256: sha256(text),
    }];
    const entry = { turn: turn.turn, pointers };
    if (typeof turn.ts === "number" && Number.isFinite(turn.ts)) entry.ts = turn.ts;
    return entry;
  });
}

function setup(t, options = {}) {
  const tmp = tempDir("knowu-le-");
  const workdir = path.join(tmp, "work");
  fs.mkdirSync(workdir, { recursive: true });
  const stateFile = path.join(tmp, "connect", INDEXER_STATE_FILENAME);
  const host = createFakeHost();
  const rules = {
    instanceId: "idx-1",
    statusError: null,
    onSync: null,
    onPurge: null,
    ...(options.engine || {}),
  };
  if (options.realShape === true) {
    host.state.realDsh = true;
    host.persistence.persistenceId = JSON.stringify(["jsonl", path.join(tmp, "sessions")]);
  }
  const fakeEngine = createFakeEngine(rules);
  const indexerOptions = options.indexerOptions || {};
  const extractTurns = options.useDefaultExtractor
    ? undefined
    : (typeof options.extractTurns === "function" ? options.extractTurns : fakeExtract);
  const indexer = new OriginalsIndexer({
    stateFile,
    sessionPersistence: host.persistence,
    sessionData: host.sessionData,
    extractTurns,
    callInternalLogLayer: fakeEngine.call,
    params: fakeParams({ "engine.request_timeout_ms": 5000 }),
    retryBaseMs: 5,
    retryMaxMs: 20,
    maxAttempts: 3,
    ...indexerOptions,
  });
  t.after(() => {
    try { indexer.dispose(); } catch { /* best effort */ }
    rmrf(tmp);
  });
  return { tmp, workdir, stateFile, host, rules, engine: fakeEngine, indexer };
}

function addSession(env, id, options = {}) {
  const snapshot = { sessionId: id, revision: options.revision ?? 1 };
  const persistenceId = options.persistenceId === undefined ? `persist-${id}` : options.persistenceId;
  if (persistenceId !== null) snapshot.persistenceId = persistenceId;
  if (options.eventCount !== undefined) snapshot.eventCount = options.eventCount;
  const formatStatus = options.formatStatus === undefined ? "current" : options.formatStatus;
  if (formatStatus !== null) snapshot.formatStatus = formatStatus;
  env.host.state.snapshots.set(id, snapshot);
  const events = options.events !== undefined
    ? options.events
    : { turns: options.turns ?? [{ turn: 1, text: `original-${id}` }] };
  env.host.state.sessions.set(id, { cwd: options.cwd ?? env.workdir, events, openError: options.openError });
  return snapshot;
}

function readState(env) {
  return JSON.parse(fs.readFileSync(env.stateFile, "utf8"));
}

async function enable(env, generation = 1) {
  env.indexer.start();
  env.indexer.setGate(true, generation);
  return env.indexer.whenIdle({ timeoutMs: 5000 });
}

// ---------------------------------------------------------------------------

test("persisted-snapshot reconcile builds pointers and never uses flush barriers or scan hooks", async (t) => {
  const env = setup(t);
  const text = "中文🙂原样\r\n第二行 marker-用户原文";
  addSession(env, "s-persist", { turns: [{ turn: 1, ts: 1.5, text }] });
  assert.equal(await enable(env), true);
  assert.equal(env.host.calls.list, 1);
  assert.equal(env.host.calls.open.length, 1);
  assert.deepEqual(env.host.calls.open[0].options, { mode: "read" });
  assert.equal(env.engine.calls.status, 1);
  assert.equal(env.engine.calls.sync.length, 1);
  const payload = env.engine.calls.sync[0];
  assert.equal(payload.schema_version, 1);
  assert.equal(payload.host, "dsh");
  assert.equal(payload.generation, 1);
  assert.equal(payload.session, "s-persist");
  assert.equal(payload.cwd, env.workdir);
  assert.equal(payload.turns.length, 1);
  assert.equal(payload.turns[0].turn, "1");
  assert.equal(payload.turns[0].ts, 1.5);
  assert.deepEqual(payload.turns[0].pointers[0], {
    host: "dsh",
    session: "s-persist",
    turn: "1",
    offset: { start: 0, end: Array.from(text).length },
    sha256: sha256(text),
  });
  // The pointer carries no text; the state file carries no original text.
  assert.equal("text" in payload.turns[0].pointers[0], false);
  const stateText = fs.readFileSync(env.stateFile, "utf8");
  assert.equal(stateText.includes("marker-用户原文"), false);
  const state = JSON.parse(stateText);
  assert.equal(state.schema_version, 1);
  assert.equal(state.index_instance_id, "idx-1");
  assert.equal(state.sessions["s-persist"].revision, 1);
  assert.equal(state.sessions["s-persist"].persistence_id, "persist-s-persist");
  assert.equal(state.sessions["s-persist"].event_count, undefined);
  assert.equal(state.sessions["s-persist"].format_status, "current");
  assert.equal(state.sessions["s-persist"].last_error, null);
  assert.equal(typeof state.sessions["s-persist"].indexed_at, "string");
  // No flush barrier / drainFlushed / filesystem scan path was used.
  assert.equal(env.host.calls.flush, 0);
  assert.equal(env.host.calls.drainFlushed, 0);
  assert.equal(env.indexer.stats().queue_idle, true);
});

test("revision/persistenceId/eventCount change detection skips unchanged snapshots without opening", async (t) => {
  const env = setup(t);
  addSession(env, "s1", { revision: 1, eventCount: 5 });
  assert.equal(await enable(env), true);
  assert.equal(env.host.calls.open.length, 1);
  assert.equal(env.engine.calls.sync.length, 1);

  // Unchanged full reconcile: list only, no open/sync.
  await env.indexer.reconcileAll();
  assert.equal(env.host.calls.list, 2);
  assert.equal(env.host.calls.open.length, 1);
  assert.equal(env.engine.calls.sync.length, 1);
  assert.ok(env.indexer.stats().counters.skippedUnchanged >= 1);

  // Unchanged flush notification: stat only, no open/sync.
  env.indexer.onPersistedSessions(["s1"]);
  assert.equal(await env.indexer.whenIdle(), true);
  assert.equal(env.host.calls.stat.filter((id) => id === "s1").length, 1);
  assert.equal(env.host.calls.open.length, 1);
  assert.equal(env.engine.calls.sync.length, 1);

  // Changed revision: reopen + resync.
  env.host.state.snapshots.get("s1").revision = 2;
  env.indexer.onPersistedSessions(["s1"]);
  assert.equal(await env.indexer.whenIdle(), true);
  assert.equal(env.host.calls.open.length, 2);
  assert.equal(env.engine.calls.sync.length, 2);

  // eventCount: both provided and different → process; missing on one side → ignored.
  const s2 = addSession(env, "s2", { revision: 1, eventCount: 5 });
  env.indexer.onPersistedSessions(["s2"]);
  assert.equal(await env.indexer.whenIdle(), true);
  const opensS2 = () => env.host.calls.open.filter((call) => call.id === "s2").length;
  assert.equal(opensS2(), 1);
  s2.eventCount = 6;
  env.indexer.onPersistedSessions(["s2"]);
  assert.equal(await env.indexer.whenIdle(), true);
  assert.equal(opensS2(), 2);
  delete s2.eventCount;
  env.indexer.onPersistedSessions(["s2"]);
  assert.equal(await env.indexer.whenIdle(), true);
  assert.equal(opensS2(), 2, "missing eventCount is ignored; revision+persistenceId still skip");

  // persistenceId missing on the snapshot: never skip across instances.
  const s3 = addSession(env, "s3", { revision: 1, persistenceId: null });
  env.indexer.onPersistedSessions(["s3"]);
  assert.equal(await env.indexer.whenIdle(), true);
  const opensS3 = () => env.host.calls.open.filter((call) => call.id === "s3").length;
  assert.equal(opensS3(), 1);
  env.indexer.onPersistedSessions(["s3"]);
  assert.equal(await env.indexer.whenIdle(), true);
  assert.equal(opensS3(), 2);
  await env.indexer.reconcileAll();
  assert.equal(opensS3(), 3, "full reconcile must also process snapshots without persistenceId");
  // persistenceId changes: process again.
  s3.persistenceId = "persist-s3-new";
  env.indexer.onPersistedSessions(["s3"]);
  assert.equal(await env.indexer.whenIdle(), true);
  assert.equal(opensS3(), 4);
});

// DSH 0.4.0-rc.2 returns `{header:{id,cwd,...}, formatStatus, revision, ...}`
// from sessionPersistence.list()/stat(); revision is an opaque string and the
// store identity sits on the persistence service. These tests use that exact
// wire shape (no top-level sessionId/persistenceId) so a regression of the
// T-1853 T12 restart purge cannot hide behind flat mocks again.
function opaqueRevision(tick) {
  return `268628512:2814749767375448:${tick}:1798841625439286100:1798841625439286100`;
}

function createIndexerFor(env, overrides = {}) {
  return new OriginalsIndexer({
    stateFile: env.stateFile,
    sessionPersistence: env.host.persistence,
    sessionData: env.host.sessionData,
    extractTurns: fakeExtract,
    callInternalLogLayer: env.engine.call,
    params: fakeParams({ "engine.request_timeout_ms": 5000 }),
    retryBaseMs: 5,
    retryMaxMs: 20,
    maxAttempts: 3,
    ...overrides,
  });
}

test("DSH 0.4.0-rc.2 snapshots: restart/re-enable auto-backfills persisted sessions and never purges them", async (t) => {
  const env = setup(t, { realShape: true });
  addSession(env, "s-old-a", { revision: opaqueRevision(11) });
  addSession(env, "s-old-b", { revision: opaqueRevision(22) });
  assert.equal(await enable(env), true);
  assert.equal(env.host.calls.list, 1);
  assert.equal(env.host.calls.open.length, 2);
  assert.equal(env.engine.calls.sync.length, 2);
  assert.equal(env.engine.calls.purge.length, 0);
  let state = readState(env);
  assert.equal(state.sessions["s-old-a"].revision, opaqueRevision(11), "opaque revision kept verbatim");
  assert.equal(state.sessions["s-old-a"].persistence_id, env.host.persistence.persistenceId,
    "store identity comes from the persistence service when the snapshot lacks it");

  // Restart: a new indexer over the same state file and persistence snapshots.
  env.indexer.dispose();
  const restarted = createIndexerFor(env);
  t.after(() => restarted.dispose());
  restarted.start();
  restarted.setGate(true, 2);
  assert.equal(await restarted.whenIdle({ timeoutMs: 5000 }), true);
  assert.equal(env.host.calls.list, 2);
  assert.equal(env.host.calls.open.length, 2, "unchanged persisted sessions are not reopened after restart");
  assert.equal(env.engine.calls.sync.length, 2);
  assert.equal(env.engine.calls.purge.length, 0, "restart must never purge persisted sessions");
  state = readState(env);
  assert.deepEqual(Object.keys(state.sessions).sort(), ["s-old-a", "s-old-b"]);

  // A persisted session absent from the checkpoint (state lost/older) is
  // auto-indexed when the gate opens again — no manual open/flush required.
  addSession(env, "s-old-c", { revision: opaqueRevision(33) });
  restarted.setGate(false, 3);
  restarted.setGate(true, 4);
  assert.equal(await restarted.whenIdle({ timeoutMs: 5000 }), true);
  assert.equal(env.host.calls.open.filter((call) => call.id === "s-old-c").length, 1);
  assert.equal(env.engine.calls.sync.filter((payload) => payload.session === "s-old-c").length, 1);
  assert.equal(env.host.calls.stat.length, 0, "auto-backfill came from list(), not a flush/stat notification");
  assert.equal(env.engine.calls.purge.length, 0);
  state = readState(env);
  assert.deepEqual(Object.keys(state.sessions).sort(), ["s-old-a", "s-old-b", "s-old-c"]);

  // A temporarily empty list is not mass deletion: every checkpoint is
  // confirmed with point stat(), which still finds the sessions.
  env.host.state.listOverride = () => [];
  restarted.setGate(false, 5);
  restarted.setGate(true, 6);
  assert.equal(await restarted.whenIdle({ timeoutMs: 5000 }), true);
  assert.equal(env.engine.calls.purge.length, 0, "an empty list never purges state");
  assert.equal(env.host.calls.stat.length, 3, "each state id is confirmed via stat");
  assert.equal(env.engine.calls.sync.length, 3, "unchanged point snapshots are skipped");
  state = readState(env);
  assert.deepEqual(Object.keys(state.sessions).sort(), ["s-old-a", "s-old-b", "s-old-c"]);

  // Only an explicit absence from stat() is a trusted list-derived deletion.
  env.host.state.snapshots.delete("s-old-b");
  env.host.state.sessions.delete("s-old-b");
  restarted.setGate(false, 7);
  restarted.setGate(true, 8);
  assert.equal(await restarted.whenIdle({ timeoutMs: 5000 }), true);
  assert.equal(env.engine.calls.purge.length, 1);
  assert.equal(env.engine.calls.purge[0].session, "s-old-b");
  state = readState(env);
  assert.equal("s-old-b" in state.sessions, false);
  assert.equal("s-old-a" in state.sessions, true);
  assert.equal("s-old-c" in state.sessions, true);
});

test("in-process unmaterialized entries are deferred until the materialization flush", async (t) => {
  const env = setup(t, { realShape: true });
  addSession(env, "s-persisted", { revision: opaqueRevision(51) });
  addSession(env, "s-pending", { revision: opaqueRevision(52) });
  env.host.state.unmaterialized.add("s-pending");
  assert.equal(await enable(env), true);
  assert.equal(env.host.calls.open.filter((call) => call.id === "s-pending").length, 0,
    "pending session must not be read from in-memory events");
  assert.equal(env.engine.calls.sync.filter((payload) => payload.session === "s-pending").length, 0);
  assert.equal(env.engine.calls.purge.length, 0);
  let state = readState(env);
  assert.equal("s-pending" in state.sessions, false);
  assert.equal("s-persisted" in state.sessions, true);
  assert.ok(env.indexer.stats().counters.skippedUnmaterialized >= 1);

  // Materialization flush: stat now returns the durable snapshot.
  env.host.state.unmaterialized.delete("s-pending");
  env.indexer.onPersistedSessions(["s-pending"]);
  assert.equal(await env.indexer.whenIdle({ timeoutMs: 5000 }), true);
  assert.equal(env.host.calls.open.filter((call) => call.id === "s-pending").length, 1);
  assert.equal(env.engine.calls.sync.filter((payload) => payload.session === "s-pending").length, 1);
  state = readState(env);
  assert.equal("s-pending" in state.sessions, true);
  assert.equal(env.engine.calls.purge.length, 0);

  // A listed-but-pending entry is still "present": its checkpoint survives.
  env.host.state.unmaterialized.add("s-pending");
  await env.indexer.reconcileAll();
  assert.equal(env.engine.calls.purge.length, 0);
  assert.equal("s-pending" in readState(env).sessions, true);
});

test("a temporarily empty list still auto-backfills known persisted sessions from point stat", async (t) => {
  const env = setup(t, { realShape: true });
  addSession(env, "s-known-a", { revision: opaqueRevision(41) });
  addSession(env, "s-known-b", { revision: opaqueRevision(42) });
  // Checkpoint from a previous run that never advanced (e.g. the engine was
  // still warming up when sync was first attempted); list is currently empty.
  const stateFile = path.join(env.tmp, "connect", "originals-indexer-state-restart.json");
  fs.mkdirSync(path.dirname(stateFile), { recursive: true });
  fs.writeFileSync(stateFile, JSON.stringify({
    schema_version: 1,
    index_instance_id: "idx-1",
    sessions: {
      "s-known-a": { format_status: "current", last_error: "engine_request_failed" },
      "s-known-b": { format_status: "current", last_error: "engine_request_failed" },
    },
  }), "utf8");
  env.host.state.listOverride = () => [];
  const restarted = createIndexerFor(env, { stateFile });
  t.after(() => restarted.dispose());
  restarted.start();
  restarted.setGate(true, 1);
  assert.equal(await restarted.whenIdle({ timeoutMs: 5000 }), true);
  assert.equal(env.host.calls.list, 1);
  assert.equal(env.host.calls.stat.length, 2);
  assert.equal(env.host.calls.open.length, 2);
  assert.equal(env.engine.calls.purge.length, 0);
  assert.equal(env.engine.calls.sync.length, 2);
  const state = JSON.parse(fs.readFileSync(stateFile, "utf8"));
  assert.deepEqual(Object.keys(state.sessions).sort(), ["s-known-a", "s-known-b"]);
  assert.equal(state.sessions["s-known-a"].revision, opaqueRevision(41));
  assert.equal(state.sessions["s-known-a"].persistence_id, env.host.persistence.persistenceId);
  assert.equal(state.sessions["s-known-a"].last_error, null);
});

test("unidentifiable list snapshots preserve every checkpoint and retry, never mass-purge", async (t) => {
  const env = setup(t, { indexerOptions: { maxAttempts: 3 } });
  addSession(env, "s-one", {});
  addSession(env, "s-two", {});
  assert.equal(await enable(env), true);
  const syncBefore = env.engine.calls.sync.length;
  env.host.state.listOverride = () => [
    { revision: 7, formatStatus: "current" },
    { header: {}, revision: 8, formatStatus: "current" },
  ];
  await env.indexer.reconcileAll();
  assert.equal(await env.indexer.whenIdle({ timeoutMs: 5000 }), true);
  assert.equal(env.engine.calls.purge.length, 0, "unrecognized snapshots are never read as deletions");
  assert.equal(env.host.calls.stat.length, 0);
  const state = readState(env);
  assert.deepEqual(Object.keys(state.sessions).sort(), ["s-one", "s-two"]);
  assert.equal(env.indexer.stats().last_error_code, "host_persistence_list_unrecognized");
  assert.ok(env.indexer.stats().counters.reconcileFailures >= 1);
  // Restoring the real enumeration keeps the checkpoints valid: no reopens.
  env.host.state.listOverride = null;
  await env.indexer.reconcileAll();
  assert.equal(env.host.calls.open.length, 2);
  assert.equal(env.engine.calls.sync.length, syncBefore);
});

test("orphan reconcile confirms absence via stat; transient stat errors preserve checkpoints", async (t) => {
  const env = setup(t, { realShape: true, indexerOptions: { maxAttempts: 2 } });
  addSession(env, "s-keep", { revision: opaqueRevision(1) });
  addSession(env, "s-gone", { revision: opaqueRevision(2) });
  assert.equal(await enable(env), true);
  env.host.state.listOverride = () => [];
  env.host.state.statErrors.set("s-keep", Object.assign(new Error("busy"), { code: "host_stat_busy" }));
  env.host.state.snapshots.delete("s-gone");
  env.host.state.sessions.delete("s-gone");
  await env.indexer.reconcileAll();
  assert.equal(await env.indexer.whenIdle({ timeoutMs: 5000 }), true);
  assert.equal(env.engine.calls.purge.length, 1);
  assert.equal(env.engine.calls.purge[0].session, "s-gone");
  const state = readState(env);
  assert.equal("s-keep" in state.sessions, true, "a stat error never deletes a checkpoint");
  assert.equal("s-gone" in state.sessions, false);
  const keepStats = () => env.host.calls.stat.filter((id) => id === "s-keep").length;
  assert.equal(keepStats(), 2, "initial try + one bounded reconcile retry");
  env.host.state.statErrors.delete("s-keep");
  env.host.state.listOverride = null;
  await env.indexer.reconcileAll();
  assert.equal(keepStats(), 2, "listed again: no orphan stat");
  assert.equal("s-keep" in readState(env).sessions, true);
  assert.equal(env.engine.calls.purge.length, 1);
});

test("reconcile retries while sessionPersistence is not yet mounted, then auto-backfills", async (t) => {
  const tmp = tempDir("knowu-le-ctx-ready-");
  t.after(() => rmrf(tmp));
  const workdir = path.join(tmp, "work");
  fs.mkdirSync(workdir, { recursive: true });
  const host = createFakeHost();
  host.state.realDsh = true;
  host.persistence.persistenceId = JSON.stringify(["jsonl", path.join(tmp, "sessions")]);
  host.state.snapshots.set("s-ready", { sessionId: "s-ready", revision: opaqueRevision(9), formatStatus: "current" });
  host.state.sessions.set("s-ready", { cwd: workdir, events: { turns: [{ turn: 1, text: "ready text" }] } });
  let mounted = false;
  const ctx = {
    on() { return () => {}; },
    get(name) {
      if (name === "sessionPersistence") return mounted ? host.persistence : null;
      if (name === "sessionData") return mounted ? host.sessionData : null;
      return null;
    },
  };
  const fakeEngine = createFakeEngine({ instanceId: "idx-1" });
  const indexer = new OriginalsIndexer({
    ctx,
    stateFile: path.join(tmp, "connect", INDEXER_STATE_FILENAME),
    extractTurns: fakeExtract,
    callInternalLogLayer: fakeEngine.call,
    params: fakeParams({ "engine.request_timeout_ms": 5000 }),
    retryBaseMs: 10,
    retryMaxMs: 20,
    maxAttempts: 5,
  });
  t.after(() => indexer.dispose());
  indexer.start();
  indexer.setGate(true, 1);
  assert.equal(await waitFor(() => indexer.stats().counters.reconcilePasses >= 2), true,
    "a missing sessionPersistence service is retried, not silently dropped");
  assert.equal(indexer.stats().last_error_code, "host_reader_unavailable");
  assert.equal(host.calls.list, 0);
  mounted = true;
  assert.equal(await waitFor(() => indexer.stats().indexed_sessions === 1, 3000), true,
    "the retry reconciles once the service is available");
  assert.equal(await indexer.whenIdle({ timeoutMs: 3000 }), true);
  assert.equal(host.calls.list, 1);
  assert.equal(host.calls.open.length, 1);
  assert.equal(fakeEngine.calls.sync.length, 1);
  assert.equal(fakeEngine.calls.purge.length, 0);
});

test("a transiently empty list at startup is rechecked boundedly until sessions are enumerated", async (t) => {
  const env = setup(t, { indexerOptions: { maxAttempts: 4 } });
  addSession(env, "s-delayed", {});
  let lists = 0;
  env.host.state.listOverride = () => {
    lists += 1;
    if (lists < 3) return [];
    env.host.state.listOverride = null;
    return [...env.host.state.snapshots.values()].map((snapshot) => ({ ...snapshot }));
  };
  env.indexer.start();
  env.indexer.setGate(true, 1);
  assert.equal(await env.indexer.whenIdle({ timeoutMs: 5000 }), true);
  assert.equal(env.host.calls.list, 3, "empty enumeration is retried until sessions appear");
  assert.equal(env.host.calls.open.length, 1);
  assert.equal(env.engine.calls.sync.length, 1);
  assert.equal(env.engine.calls.purge.length, 0);
  assert.equal("s-delayed" in readState(env).sessions, true);
});

test("formatStatus: current/migration-required/unknown/missing follow the fixed rules", async (t) => {
  const env = setup(t, { indexerOptions: { maxAttempts: 2 } });
  addSession(env, "s-current", {});
  addSession(env, "s-mig", { formatStatus: "migration-required" });
  addSession(env, "s-unknown", { formatStatus: "future-format-v9" });
  addSession(env, "s-missing-bad", { formatStatus: null, openError: "NOT_FOUND" });
  addSession(env, "s-missing-ok", { formatStatus: null });
  env.indexer.start();
  env.indexer.setGate(true, 1);
  assert.equal(await env.indexer.whenIdle({ timeoutMs: 5000 }), true);

  const openIds = env.host.calls.open.map((call) => call.id);
  assert.equal(openIds.includes("s-mig"), false, "migration-required must not open");
  assert.equal(openIds.includes("s-unknown"), false, "unknown formatStatus must not open");
  assert.equal(openIds.filter((id) => id === "s-missing-bad").length, 2, "initial try + one bounded retry");
  assert.equal(openIds.filter((id) => id === "s-missing-ok").length, 1);
  assert.deepEqual(
    env.engine.calls.sync.map((payload) => payload.session).sort(),
    ["s-current", "s-missing-ok"],
  );
  const state = readState(env);
  assert.equal(state.sessions["s-mig"].last_error, "session_format_migration_required");
  assert.equal(state.sessions["s-mig"].indexed_at, undefined);
  assert.equal(state.sessions["s-mig"].revision, undefined);
  assert.equal(state.sessions["s-unknown"].last_error, "session_format_unknown");
  assert.equal(state.sessions["s-unknown"].indexed_at, undefined);
  assert.equal(state.sessions["s-missing-bad"].last_error, "session_not_found");
  assert.equal(state.sessions["s-missing-bad"].indexed_at, undefined);
  assert.equal(state.sessions["s-missing-bad"].revision, undefined);
  assert.equal(state.sessions["s-missing-ok"].revision, 1);
  assert.ok(env.indexer.stats().counters.skippedFormat >= 2);

  // A previously indexed session that turns migration-required keeps its old
  // checkpoint (not advanced, not erased) and is not opened again.
  env.host.state.snapshots.get("s-current").formatStatus = "migration-required";
  await env.indexer.reconcileAll();
  const opensCurrent = () => env.host.calls.open.filter((call) => call.id === "s-current").length;
  assert.equal(opensCurrent(), 1);
  const state2 = readState(env);
  assert.equal(state2.sessions["s-current"].revision, 1);
  assert.equal(typeof state2.sessions["s-current"].indexed_at, "string");
  assert.equal(state2.sessions["s-current"].last_error, "session_format_migration_required");
  // Back to current with the same revision: unchanged → no open.
  env.host.state.snapshots.get("s-current").formatStatus = "current";
  await env.indexer.reconcileAll();
  assert.equal(opensCurrent(), 1);
});

test("setGate(false) clears queued work without starting a worker; repeated setGate does not duplicate it", async (t) => {
  const env = setup(t);
  addSession(env, "s-a", {});
  addSession(env, "s-b", {});
  env.indexer.start();
  env.indexer.setGate(true, 1);
  env.indexer.setGate(false, 1);
  await new Promise((resolve) => setTimeout(resolve, 40));
  assert.equal(env.host.calls.list, 0);
  assert.equal(env.host.calls.open.length, 0);
  assert.equal(env.engine.calls.sync.length, 0);
  assert.equal(fs.existsSync(env.stateFile), false);
  assert.equal(env.indexer.stats().queue_idle, true);

  env.indexer.setGate(true, 2);
  assert.equal(await env.indexer.whenIdle(), true);
  assert.equal(env.host.calls.list, 1);
  assert.equal(env.host.calls.open.length, 2);
  assert.equal(env.engine.calls.sync.length, 2);
  const before = env.indexer.stats();
  for (let i = 0; i < 5; i += 1) env.indexer.setGate(true, 2);
  await new Promise((resolve) => setTimeout(resolve, 30));
  const after = env.indexer.stats();
  assert.equal(after.counters.workerWakes, before.counters.workerWakes);
  assert.equal(after.counters.listCalls, before.counters.listCalls);
  assert.equal(after.counters.openCalls, before.counters.openCalls);
  assert.equal(after.counters.syncCalls, before.counters.syncCalls);
});

test("gate close mid-open aborts without reading events or writing checkpoints; re-enable resumes", async (t) => {
  const env = setup(t);
  addSession(env, "s-a", {});
  addSession(env, "s-b", {});
  const openGate = deferred();
  env.host.state.openHook = async (id) => { if (id === "s-a") await openGate.promise; };
  env.indexer.start();
  env.indexer.setGate(true, 1);
  assert.equal(await waitFor(() => env.host.calls.open.length === 1), true);
  env.indexer.setGate(false, 1);
  openGate.resolve();
  await new Promise((resolve) => setTimeout(resolve, 40));
  assert.equal(env.host.calls.open.length, 1, "second session must not be opened after gate=false");
  assert.equal(env.engine.calls.sync.length, 0, "no sync from the aborted session");
  const stateAfterAbort = fs.existsSync(env.stateFile) ? readState(env) : { sessions: {} };
  assert.deepEqual(stateAfterAbort.sessions, {}, "aborted session must not write a checkpoint");

  env.indexer.setGate(true, 2);
  assert.equal(await env.indexer.whenIdle(), true);
  assert.equal(env.host.calls.open.length, 3);
  assert.equal(env.engine.calls.sync.length, 2);
  assert.equal(env.engine.calls.sync.every((payload) => payload.generation === 2), true);
  const state = readState(env);
  assert.equal(state.sessions["s-a"].revision, 1);
  assert.equal(state.sessions["s-b"].revision, 1);
});

test("late sync result from an old generation is discarded; the new generation checkpoint wins", async (t) => {
  const env = setup(t);
  addSession(env, "s-late", {});
  const first = deferred();
  const second = deferred();
  let calls = 0;
  env.rules.onSync = async (payload) => {
    calls += 1;
    if (calls === 1) return first.promise;
    if (calls === 2) return second.promise;
    return syncOk(payload);
  };
  env.indexer.start();
  env.indexer.setGate(true, 1);
  assert.equal(await waitFor(() => env.engine.calls.sync.length === 1), true);
  env.indexer.setGate(true, 2);
  assert.equal(await waitFor(() => env.engine.calls.sync.length === 2), true);
  // Resolve the old-generation response: it must be ignored (no checkpoint).
  first.resolve(syncOk(env.engine.calls.sync[0]));
  await new Promise((resolve) => setTimeout(resolve, 30));
  const mid = fs.existsSync(env.stateFile) ? readState(env) : { sessions: {} };
  assert.equal(mid.sessions["s-late"], undefined, "old-generation result must not be persisted");
  // Resolve the current-generation response: checkpoint is written.
  second.resolve(syncOk(env.engine.calls.sync[1]));
  assert.equal(await env.indexer.whenIdle(), true);
  const state = readState(env);
  assert.equal(state.sessions["s-late"].revision, 1);
  assert.equal(typeof state.sessions["s-late"].indexed_at, "string");
  assert.equal(env.host.calls.open.length, 2);
  assert.equal(env.engine.calls.sync.length, 2);
});

test("workspace/session-deleted purges every id asynchronously, idempotently and gate-independently", async (t) => {
  const env = setup(t);
  for (const id of ["s-a", "s-b", "s-c"]) addSession(env, id, {});
  assert.equal(await enable(env), true);
  assert.equal(env.engine.calls.sync.length, 3);
  env.indexer.setGate(false, 2);
  const openBefore = env.host.calls.open.length;
  const statBefore = env.host.calls.stat.length;
  let bFailures = 0;
  env.rules.onPurge = async (payload) => {
    if (payload.session === "s-b" && bFailures === 0) {
      bFailures += 1;
      throw Object.assign(new Error("busy"), { code: "purge_temporary_unavailable" });
    }
    return { removed_segments: 0, removed_turns: 0, removed_terms: 0 };
  };
  const returned = env.indexer.onSessionsDeleted({ sessionIds: ["s-a", "s-b", "s-c"] });
  assert.equal(returned, undefined);
  assert.equal(env.engine.calls.purge.length, 0, "delete handler must only enqueue, never await the engine");
  assert.equal(env.indexer.stats().enabled, false);
  assert.equal(await env.indexer.whenIdle({ timeoutMs: 5000 }), true);
  const ids = env.engine.calls.purge.map((payload) => payload.session);
  assert.ok(ids.includes("s-a") && ids.includes("s-b") && ids.includes("s-c"));
  assert.equal(ids.filter((id) => id === "s-a").length, 1);
  assert.equal(ids.filter((id) => id === "s-c").length, 1);
  assert.equal(ids.filter((id) => id === "s-b").length, 2, "failing id retried; others unaffected");
  for (const payload of env.engine.calls.purge) {
    assert.deepEqual(Object.keys(payload).sort(), ["host", "schema_version", "session"]);
    assert.equal(payload.host, "dsh");
    assert.equal(payload.schema_version, 1);
    assert.equal("generation" in payload, false);
  }
  // Idempotent repeat: engine is called again for the id and answers zero counts.
  env.indexer.onSessionsDeleted({ sessionIds: ["s-a"] });
  assert.equal(await env.indexer.whenIdle({ timeoutMs: 5000 }), true);
  assert.equal(env.engine.calls.purge.filter((payload) => payload.session === "s-a").length, 2);
  assert.equal(env.engine.calls.purge.length, 5);
  const state = readState(env);
  for (const id of ["s-a", "s-b", "s-c"]) assert.equal(id in state.sessions, false);
  assert.equal(env.host.calls.open.length, openBefore, "purge never reads original text");
  assert.equal(env.host.calls.stat.length, statBefore);
  assert.equal(env.engine.calls.sync.length, 3);
  assert.equal(env.indexer.stats().queue_idle, true);
});

test("failed purge retries boundedly and reconcile falls back to purging orphans", async (t) => {
  const env = setup(t, { indexerOptions: { maxAttempts: 3 } });
  addSession(env, "s-orphan", {});
  assert.equal(await enable(env), true);
  env.indexer.setGate(false, 2);
  env.rules.onPurge = async () => {
    throw Object.assign(new Error("down"), { code: "purge_unavailable" });
  };
  env.indexer.onSessionsDeleted({ sessionIds: ["s-orphan"] });
  assert.equal(await env.indexer.whenIdle({ timeoutMs: 5000 }), true);
  assert.equal(env.engine.calls.purge.length, 3, "maxAttempts counts all tries");
  assert.equal("s-orphan" in readState(env).sessions, true, "state record survives failed purge");
  assert.equal(env.indexer.stats().last_error_code, "purge_unavailable");

  // The host session disappears while we were not listening; the next list()
  // reconcile sees it in our state but not in list() and purges it.
  env.host.state.snapshots.delete("s-orphan");
  env.host.state.sessions.delete("s-orphan");
  env.rules.onPurge = async () => ({ removed_segments: 0, removed_turns: 0, removed_terms: 0 });
  env.indexer.setGate(true, 3);
  assert.equal(await env.indexer.whenIdle({ timeoutMs: 5000 }), true);
  assert.equal(env.engine.calls.purge.length, 4);
  assert.equal("s-orphan" in readState(env).sessions, false);
  assert.equal(env.host.calls.open.length, 1, "orphan purge does not open the deleted session");
});

test("flush stat: explicit absence purges; transient stat errors retry boundedly and recover", async (t) => {
  const env = setup(t, { indexerOptions: { maxAttempts: 2 } });
  addSession(env, "s-gone", {});
  assert.equal(await enable(env), true);
  env.host.state.snapshots.delete("s-gone");
  env.host.state.sessions.delete("s-gone");
  env.indexer.onPersistedSessions(["s-gone"]);
  assert.equal(await env.indexer.whenIdle(), true);
  assert.equal(env.engine.calls.purge.length, 1);
  assert.equal(env.engine.calls.purge[0].session, "s-gone");
  assert.equal("s-gone" in readState(env).sessions, false);

  addSession(env, "s-stat-err", {});
  env.host.state.statErrors.set("s-stat-err", Object.assign(new Error("busy"), { code: "host_stat_busy" }));
  env.indexer.onPersistedSessions(["s-stat-err"]);
  assert.equal(await env.indexer.whenIdle({ timeoutMs: 5000 }), true);
  assert.equal(env.host.calls.stat.filter((id) => id === "s-stat-err").length, 2);
  assert.equal(env.host.calls.open.filter((call) => call.id === "s-stat-err").length, 0);
  assert.equal(readState(env).sessions["s-stat-err"].last_error, "host_stat_busy");
  env.host.state.statErrors.delete("s-stat-err");
  env.indexer.onPersistedSessions(["s-stat-err"]);
  assert.equal(await env.indexer.whenIdle(), true);
  assert.equal(env.host.calls.open.filter((call) => call.id === "s-stat-err").length, 1);
  assert.equal(env.engine.calls.sync.filter((payload) => payload.session === "s-stat-err").length, 1);
});

test("200-turn synthetic session fills within 60s without >250ms blocking; unchanged refresh reopens nothing", async (t) => {
  const env = setup(t);
  const sessionId = "s-200";
  const turns = Array.from({ length: 200 }, (_, index) => ({
    turn: index + 1,
    ts: 1000 + index,
    text: `turn-${index + 1} synthetic-user-original-marker`,
  }));
  addSession(env, sessionId, { events: { turns } });
  env.rules.onSync = async (payload) => {
    await new Promise((resolve) => setTimeout(resolve, 2));
    return syncOk(payload);
  };
  const gaps = [];
  let last = performance.now();
  const monitor = setInterval(() => {
    const now = performance.now();
    gaps.push(now - last);
    last = now;
  }, 5);
  env.indexer.start();
  const started = performance.now();
  env.indexer.setGate(true, 1);
  const idle = await env.indexer.whenIdle({ timeoutMs: 60000 });
  const elapsedMs = performance.now() - started;
  clearInterval(monitor);
  assert.equal(idle, true, "queue must drain within 60s");
  assert.ok(elapsedMs <= 60000, `elapsed ${elapsedMs}ms exceeds 60s`);
  const maxGapMs = Math.max(0, ...gaps);
  assert.ok(maxGapMs <= 250, `max event-loop gap ${maxGapMs}ms exceeds 250ms`);
  const payloads = env.engine.calls.sync;
  assert.equal(payloads.length, 13, "200 turns in batches of at most 16");
  assert.equal(payloads.reduce((sum, payload) => sum + payload.turns.length, 0), 200);
  for (const payload of payloads) {
    assert.ok(payload.turns.length <= 16);
    assert.ok(payload.turns.reduce((sum, turn) => sum + turn.pointers.length, 0) <= 128);
    assert.ok(Buffer.byteLength(JSON.stringify(payload), "utf8") <= 256 * 1024);
    assert.equal(payload.generation, 1);
  }
  assert.equal(env.host.calls.open.length, 1);
  // Unchanged refresh (full reconcile + flush notification) reopens nothing.
  await env.indexer.reconcileAll();
  assert.equal(env.host.calls.open.length, 1);
  assert.equal(env.engine.calls.sync.length, 13);
  env.indexer.onPersistedSessions([sessionId]);
  assert.equal(await env.indexer.whenIdle({ timeoutMs: 5000 }), true);
  assert.equal(env.host.calls.open.length, 1);
  assert.equal(env.host.calls.stat.filter((id) => id === sessionId).length, 1);
  assert.equal(env.engine.calls.sync.length, 13);
  assert.equal(readState(env).sessions[sessionId].revision, 1);
  const record = {
    turns: 200,
    syncRequests: payloads.length,
    syncTurns: payloads.reduce((sum, payload) => sum + payload.turns.length, 0),
    maxTurnsPerRequest: Math.max(...payloads.map((payload) => payload.turns.length)),
    maxPointersPerRequest: Math.max(...payloads.map((payload) => payload.turns.reduce((sum, turn) => sum + turn.pointers.length, 0))),
    elapsedMs: Math.round(elapsedMs * 10) / 10,
    maxEventLoopGapMs: Math.round(maxGapMs * 10) / 10,
    intervalSamples: gaps.length,
    openCallsAfterEnable: 1,
    openCallsAfterUnchangedRefresh: env.host.calls.open.length,
    syncCallsAfterUnchangedRefresh: env.engine.calls.sync.length,
    yieldCount: env.indexer.stats().counters.yields,
    budgetMs: 60000,
    blockingBudgetMs: 250,
    pass: elapsedMs <= 60000 && maxGapMs <= 250 && env.indexer.stats().queue_idle === true,
    measuredAt: new Date().toISOString(),
  };
  assert.equal(record.pass, true);
  writeEvidence("perf-200turns.json", record);
  console.log(`[l-e][200-turn] ${JSON.stringify(record)}`);
});

test("sync errors retry boundedly and never log or persist original text", async (t) => {
  const logs = [];
  const statuses = [];
  const env = setup(t, {
    indexerOptions: {
      maxAttempts: 2,
      retryBaseMs: 3,
      retryMaxMs: 6,
      log: (line) => logs.push(String(line)),
      onError: (entry) => statuses.push(entry),
    },
  });
  const secret = "SECRET-ORIGINAL-TEXT-l-e-9f3a7c";
  addSession(env, "s-fail", { turns: [{ turn: 1, text: secret }] });
  addSession(env, "s-retry", { turns: [{ turn: 1, text: `retry ${secret}` }] });
  let retryFailures = 0;
  env.rules.onSync = async (payload) => {
    if (payload.session === "s-fail") {
      throw Object.assign(new Error(`engine failed while handling ${secret}`), { code: "engine_request_failed" });
    }
    if (payload.session === "s-retry" && retryFailures === 0) {
      retryFailures += 1;
      throw Object.assign(new Error(`transient ${secret}`), { code: "engine_busy" });
    }
    return syncOk(payload);
  };
  assert.equal(await enable(env), true);
  const failAttempts = env.engine.calls.sync.filter((payload) => payload.session === "s-fail").length;
  const retryAttempts = env.engine.calls.sync.filter((payload) => payload.session === "s-retry").length;
  assert.equal(failAttempts, 2, "maxAttempts=2 counts initial try + one retry");
  assert.equal(retryAttempts, 2);
  const stateText = fs.readFileSync(env.stateFile, "utf8");
  assert.equal(stateText.includes(secret), false);
  assert.equal(logs.join("\n").includes(secret), false);
  assert.equal(JSON.stringify(statuses).includes(secret), false);
  assert.ok(statuses.length >= 1 && statuses.length <= 3, `bounded structured error callbacks: ${JSON.stringify(statuses)}`);
  assert.equal(statuses.every((entry) => /^[A-Za-z0-9_.:-]+$/.test(entry.code)), true);
  const state = JSON.parse(stateText);
  assert.equal(state.sessions["s-fail"].last_error, "engine_request_failed");
  assert.equal(state.sessions["s-fail"].indexed_at, undefined);
  assert.equal(state.sessions["s-retry"].last_error, null);
  assert.equal(state.sessions["s-retry"].revision, 1);
  assert.equal(env.indexer.stats().queue_idle, true);
  assert.equal(env.indexer.stats().last_error_code, "engine_request_failed");
  writeEvidence("retry-and-privacy.json", {
    markerPersisted: false,
    markerLogged: false,
    failSyncAttempts: failAttempts,
    retrySyncAttempts: retryAttempts,
    maxAttempts: 2,
    structuredErrorCodes: statuses.map((entry) => entry.code),
    logLineCount: logs.length,
  });
});

test("list() failures degrade and retry boundedly; list() is the only enumeration source", async (t) => {
  const env = setup(t, { indexerOptions: { maxAttempts: 2 } });
  addSession(env, "s-l", {});
  env.host.state.listError = Object.assign(new Error("busy"), { code: "host_busy" });
  env.indexer.start();
  env.indexer.setGate(true, 1);
  assert.equal(await env.indexer.whenIdle({ timeoutMs: 5000 }), true);
  assert.equal(env.host.calls.list, 2);
  assert.equal(env.host.calls.open.length, 0);
  assert.equal(env.indexer.stats().last_error_code, "host_busy");
  env.host.state.listError = null;
  await env.indexer.reconcileAll();
  assert.equal(env.host.calls.list, 3);
  assert.equal(env.host.calls.open.length, 1);
  assert.equal(env.engine.calls.sync.length, 1);
});

test("index_instance_id change invalidates checkpoints; status failure does not wipe state", async (t) => {
  const env = setup(t);
  addSession(env, "s-inst", {});
  assert.equal(await enable(env), true);
  assert.equal(env.host.calls.open.length, 1);
  assert.equal(env.engine.calls.status, 1);
  env.rules.instanceId = "idx-2";
  await env.indexer.reconcileAll();
  assert.equal(env.host.calls.open.length, 2, "new index instance re-opens the session");
  assert.equal(env.engine.calls.sync.length, 2);
  assert.equal(readState(env).index_instance_id, "idx-2");
  assert.equal(readState(env).sessions["s-inst"].revision, 1);
  env.rules.statusError = { code: "log_layer_status_unavailable" };
  await env.indexer.reconcileAll();
  assert.equal(readState(env).index_instance_id, "idx-2");
  assert.equal(env.host.calls.open.length, 2);
  assert.equal(env.indexer.stats().last_error_code, "log_layer_status_unavailable");
});

test("planSyncBatches enforces turn/pointer/body limits without splitting a turn", () => {
  const pointer = (turn) => ({
    host: HOST,
    session: "s",
    turn: String(turn),
    offset: { start: 0, end: 1 },
    sha256: "a".repeat(64),
  });
  const turns = Array.from({ length: 33 }, (_, index) => ({ turn: String(index + 1), ts: index, pointers: [pointer(index + 1)] }));
  const { batches, oversized } = planSyncBatches({ session: "s", cwd: "C:/w", generation: 7, turns });
  assert.equal(oversized.length, 0);
  assert.deepEqual(batches.map((batch) => batch.turns.length), [16, 16, 1]);
  assert.equal(batches.every((batch) => batch.schema_version === 1 && batch.host === "dsh" && batch.generation === 7
    && batch.session === "s" && batch.cwd === "C:/w"), true);
  assert.equal(batches[0].turns[0].ts, 0);

  // A single turn with more pointers than allowed is reported, never truncated.
  const many = Array.from({ length: 130 }, (_, index) => ({
    host: HOST,
    session: "s",
    turn: "1",
    offset: { start: index, end: index + 1 },
    sha256: "b".repeat(64),
  }));
  const pointerPlan = planSyncBatches({
    session: "s",
    cwd: "C:/w",
    generation: 1,
    turns: [
      { turn: "1", pointers: many },
      { turn: "2", pointers: many.slice(0, 128) },
      { turn: "3", pointers: many.slice(0, 1) },
    ],
  });
  assert.deepEqual(pointerPlan.oversized, ["1"]);
  assert.equal(pointerPlan.batches.length, 2, "128+1 pointers cannot share a request");
  assert.deepEqual(pointerPlan.batches.map((batch) => batch.turns.map((turn) => turn.turn)), [["2"], ["3"]]);
  assert.ok(pointerPlan.batches.every((batch) => batch.turns.reduce((sum, turn) => sum + turn.pointers.length, 0) <= 128));

  // Body limit: each heavy turn fits alone but not two together → one turn per batch.
  const heavyTurns = [0, 1, 2].map((index) => ({
    turn: String(index + 1),
    pointers: [{
      host: HOST,
      session: "s",
      turn: String(index + 1),
      offset: { start: 0, end: 1 },
      sha256: "c".repeat(64),
      message_id: "x".repeat(400),
    }],
  }));
  const base = { schema_version: 1, host: HOST, generation: 1, session: "s", cwd: "C:/w" };
  const singleBytes = Buffer.byteLength(JSON.stringify({ ...base, turns: [heavyTurns[0]] }), "utf8");
  const bodyPlan = planSyncBatches({ session: "s", cwd: "C:/w", generation: 1, turns: heavyTurns, maxBodyBytes: singleBytes + 40 });
  assert.deepEqual(bodyPlan.batches.map((batch) => batch.turns.length), [1, 1, 1]);
  assert.equal(bodyPlan.oversized.length, 0);
  const tinyPlan = planSyncBatches({ session: "s", cwd: "C:/w", generation: 1, turns: heavyTurns, maxBodyBytes: singleBytes - 1 });
  assert.deepEqual(tinyPlan.batches, []);
  assert.deepEqual(tinyPlan.oversized, ["1", "2", "3"]);

  // normalizeOriginalTurns sorts numerically and drops non-canonical ids.
  const normalized = normalizeOriginalTurns([
    { turn: "10", pointers: [{}] },
    { turn: 2, pointers: [{}] },
    { turn: "01", pointers: [{}] },
    { turn: "3", pointers: [] },
  ]);
  assert.deepEqual(normalized.map((turn) => turn.turn), ["2", "3", "10"]);
});

test("default extractor delegates to host-originals (append-only source, code-point offsets, shared sha)", async (t) => {
  const env = setup(t, { useDefaultExtractor: true });
  const first = "中文🙂 第一行\n第二行";
  const second = "第二消息 ABC";
  const assistantMarker = "ASSISTANT-MARKER-l-e";
  const injectMarker = "INJECT-MARKER-l-e";
  const replaceMarker = "REPLACE-MARKER-l-e";
  const events = [
    { type: "turn/start", data: { turn: 1 }, time: 1000 },
    {
      type: "user/message", seq: 1, time: 1500, surfaceOp: "append",
      data: { role: "user", source: { kind: "user" }, id: "m-1", content: [{ type: "text", text: first }] },
    },
    {
      type: "user/message", seq: 2, time: 1600,
      data: { role: "user", source: { kind: "user" }, content: [{ type: "text", text: second }] },
    },
    {
      type: "user/message", seq: 3, time: 1700,
      data: { role: "assistant", source: { kind: "assistant" }, content: [{ type: "text", text: assistantMarker }] },
    },
    {
      type: "user/message", seq: 4, time: 1750,
      data: { role: "user", source: { kind: "plugin" }, content: [{ type: "text", text: injectMarker }] },
    },
    {
      type: "user/message", seq: 5, time: 1800, surfaceOp: { op: "replace", startSeq: 1, endSeq: 2 },
      data: { role: "user", source: { kind: "user" }, content: [{ type: "text", text: replaceMarker }] },
    },
    { type: "turn/end", data: { turn: 1 }, time: 2000 },
  ];
  addSession(env, "s-real", { events });
  assert.equal(await enable(env), true);
  assert.equal(env.engine.calls.sync.length, 1);
  const payload = env.engine.calls.sync[0];
  assert.equal(payload.turns.length, 1);
  const turn = payload.turns[0];
  assert.equal(turn.turn, "1");
  assert.equal(turn.ts, 1.5);
  assert.equal(turn.pointers.length, 2, "one fragment per user message, no cross-message segment");
  const len1 = Array.from(first).length;
  const len2 = Array.from(second).length;
  assert.deepEqual(turn.pointers[0], {
    host: "dsh", session: "s-real", turn: "1", offset: { start: 0, end: len1 }, sha256: sha256(first),
    message_id: "m-1", seq: 1, part: 0,
  });
  assert.deepEqual(turn.pointers[1], {
    host: "dsh", session: "s-real", turn: "1", offset: { start: len1 + 1, end: len1 + 1 + len2 }, sha256: sha256(second),
    seq: 2, part: 0,
  });
  const serialized = JSON.stringify(payload);
  for (const marker of [assistantMarker, injectMarker, replaceMarker]) {
    assert.equal(serialized.includes(marker), false, `${marker} must not be indexed`);
  }
  assert.equal(serialized.includes(first), false, "pointers never carry original text");
  const stateText = fs.readFileSync(env.stateFile, "utf8");
  assert.equal(stateText.includes("中文🙂"), false);
});

test("ctx registration listens only to flush/session-deleted; handlers only enqueue and never throw", async (t) => {
  const tmp = tempDir("knowu-le-ctx-");
  t.after(() => rmrf(tmp));
  const host = createFakeHost();
  const rules = { instanceId: "idx-1" };
  const fakeEngine = createFakeEngine(rules);
  const handlers = new Map();
  const disposed = [];
  const ctx = {
    on(name, fn) { handlers.set(name, fn); return () => disposed.push(name); },
    get(name) {
      if (name === "sessionPersistence") return host.persistence;
      if (name === "sessionData") return host.sessionData;
      return null;
    },
  };
  const indexer = new OriginalsIndexer({
    ctx,
    paths: { connectDir: path.join(tmp, "connect") },
    params: fakeParams({ "engine.request_timeout_ms": 1000 }),
    extractTurns: fakeExtract,
    callInternalLogLayer: fakeEngine.call,
    retryBaseMs: 5,
    retryMaxMs: 10,
  });
  t.after(() => indexer.dispose());
  const workdir = path.join(tmp, "work");
  fs.mkdirSync(workdir, { recursive: true });
  host.state.snapshots.set("s-evt", { sessionId: "s-evt", persistenceId: "p", revision: 1, formatStatus: "current" });
  host.state.sessions.set("s-evt", { cwd: workdir, events: { turns: [{ turn: 1, text: "ctx event text" }] } });
  indexer.start();
  assert.deepEqual([...handlers.keys()].sort(), ["session-persistence/flush", "workspace/session-deleted"]);
  assert.equal(handlers.has("session/event"), false, "session/event must not be subscribed for content scanning");

  // Gate closed: a flush notification is ignored (no stat/open).
  handlers.get("session-persistence/flush")(["s-evt"]);
  await new Promise((resolve) => setTimeout(resolve, 20));
  assert.equal(host.calls.stat.length, 0);
  assert.equal(host.calls.open.length, 0);

  indexer.setGate(true, 1);
  assert.equal(await indexer.whenIdle(), true);
  assert.equal(host.calls.open.length, 1);
  handlers.get("session-persistence/flush")(["s-evt"]);
  assert.equal(host.calls.stat.length, 0, "flush handler returns before the worker calls stat");
  assert.equal(await indexer.whenIdle(), true);
  assert.equal(host.calls.stat.length, 1);
  assert.equal(host.calls.open.length, 1, "unchanged session is not reopened");

  // Malformed delete payloads never throw into the host event bus.
  for (const payload of [undefined, null, {}, { sessionIds: "x" }, { sessionIds: [null, 42] }]) {
    assert.doesNotThrow(() => handlers.get("workspace/session-deleted")(payload));
  }
  assert.equal(await indexer.whenIdle({ timeoutMs: 1000 }), true);
  indexer.dispose();
  assert.deepEqual(disposed.sort(), ["session-persistence/flush", "workspace/session-deleted"]);
});

test("callInternalLogLayer uses loopback token, engine.request_timeout_ms and returns structured data only", async (t) => {
  const temp = tempDir("knowu-le-engine-client-");
  t.after(() => rmrf(temp));
  const requests = [];
  const server = http.createServer((req, res) => {
    const chunks = [];
    req.on("data", (chunk) => chunks.push(chunk));
    req.on("end", () => {
      const raw = Buffer.concat(chunks).toString("utf8");
      let body = null;
      try { body = raw ? JSON.parse(raw) : null; } catch { body = null; }
      requests.push({ method: req.method, url: req.url, headers: req.headers, body });
      const respond = (status, payload) => {
        if (res.destroyed) return;
        const buffer = Buffer.from(JSON.stringify(payload), "utf8");
        res.writeHead(status, { "Content-Type": "application/json; charset=utf-8", "Content-Length": buffer.length });
        res.end(buffer);
      };
      if (req.url === "/internal/log-layer/status") {
        respond(200, { ok: true, data: { enabled: true, generation: 4, index: { schema_version: 2, instance_id: "idx-http" } } });
        return;
      }
      if (req.url === "/internal/log-layer/sync") {
        if (body?.session === "slow") {
          setTimeout(() => respond(200, { ok: true, data: { results: [] } }), 400);
          return;
        }
        if (body?.session === "bad") {
          respond(200, { ok: false, error: { code: "scene_unresolved", message: "不能解析场景", details: { field: "cwd" } } });
          return;
        }
        respond(200, { ok: true, data: { results: [{ turn: "1", status: "unchanged", failed: [] }] }, transportOnly: "dropped" });
        return;
      }
      if (req.url === "/internal/log-layer/purge-session") {
        respond(200, { ok: true, data: { removed_segments: 2, removed_turns: 1, removed_terms: 5 } });
        return;
      }
      respond(404, { ok: false, error: { code: "not_found", message: "no route" } });
    });
  });
  await new Promise((resolve) => server.listen(0, "127.0.0.1", resolve));
  t.after(() => {
    try { server.closeAllConnections?.(); } catch { /* ignore */ }
    server.close();
  });
  const port = server.address().port;
  const connectDir = path.join(temp, "connect");
  fs.mkdirSync(connectDir, { recursive: true });
  const portFile = path.join(connectDir, "engine_port");
  const tokenFile = path.join(connectDir, "internal_token");
  fs.writeFileSync(portFile, `${port}\n`);
  fs.writeFileSync(tokenFile, "l-e-internal-token\n");
  const params = fakeParams({ "engine.request_timeout_ms": 120 });
  const paths = { portFile, tokenFile };

  const status = await callInternalLogLayer({ paths, params, requestPath: "/internal/log-layer/status", payload: {} });
  assert.deepEqual(status, { enabled: true, generation: 4, index: { schema_version: 2, instance_id: "idx-http" } });
  const syncPayload = { schema_version: 1, host: "dsh", generation: 4, session: "s-http", cwd: temp, turns: [] };
  const synced = await callInternalLogLayer({ paths, params, requestPath: "/internal/log-layer/sync", payload: syncPayload });
  assert.deepEqual(synced, { results: [{ turn: "1", status: "unchanged", failed: [] }] });
  const purged = await callInternalLogLayer({
    paths, params, requestPath: "/internal/log-layer/purge-session",
    payload: { schema_version: 1, host: "dsh", session: "s-http" },
  });
  assert.deepEqual(purged, { removed_segments: 2, removed_turns: 1, removed_terms: 5 });
  assert.equal(requests.length, 3);
  for (const request of requests) {
    assert.equal(request.method, "POST");
    assert.equal(request.headers["x-knowu-internal"], "l-e-internal-token");
    assert.equal(request.headers["x-knowu-mcp-session"], undefined);
    assert.equal(request.headers.authorization, undefined);
  }
  assert.deepEqual(requests[1].body, syncPayload);
  assert.deepEqual(requests[2].body, { schema_version: 1, host: "dsh", session: "s-http" });

  // Structured engine error envelope: code/details preserved, no token leaked.
  await assert.rejects(
    () => callInternalLogLayer({ paths, params, requestPath: "/internal/log-layer/sync", payload: { session: "bad" } }),
    (error) => error.code === "scene_unresolved" && error.details?.field === "cwd"
      && !JSON.stringify(error.details).includes("l-e-internal-token"),
  );
  // Timeout comes from engine.request_timeout_ms (120ms).
  const timeoutStart = performance.now();
  await assert.rejects(
    () => callInternalLogLayer({ paths, params, requestPath: "/internal/log-layer/sync", payload: { session: "slow" } }),
    (error) => error.code === "timeout",
  );
  const timeoutElapsedMs = performance.now() - timeoutStart;
  assert.ok(timeoutElapsedMs >= 80 && timeoutElapsedMs < 2000, `timeout elapsed ${timeoutElapsedMs}ms`);
  // Unknown route is rejected before any HTTP request.
  const hitsBefore = requests.length;
  await assert.rejects(
    () => callInternalLogLayer({ paths, params, requestPath: "/mcp", payload: {} }),
    (error) => error.code === "invalid_request_path",
  );
  assert.equal(requests.length, hitsBefore);
  // Missing token / missing port file fail closed with structured codes.
  fs.rmSync(tokenFile, { force: true });
  await assert.rejects(
    () => callInternalLogLayer({ paths, params, requestPath: "/internal/log-layer/status", payload: {} }),
    (error) => error.code === "internal_auth_missing",
  );
  assert.equal(requests.length, hitsBefore);
  fs.writeFileSync(tokenFile, "l-e-internal-token\n");
  fs.rmSync(portFile, { force: true });
  await assert.rejects(
    () => callInternalLogLayer({ paths, params, requestPath: "/internal/log-layer/status", payload: {} }),
    (error) => error.code === "port_file_missing",
  );
  writeEvidence("engine-client.json", {
    routes: requests.map((request) => request.url),
    allPost: requests.every((request) => request.method === "POST"),
    allInternalToken: requests.every((request) => request.headers["x-knowu-internal"] === "l-e-internal-token"),
    authorizationAbsent: requests.every((request) => request.headers.authorization === undefined),
    timeoutMs: 120,
    timeoutElapsedMs: Math.round(timeoutElapsedMs),
    structuredErrorCode: "scene_unresolved",
    extraOuterFieldDropped: true,
  });
  console.log(`[l-e][engine-client] requests=${requests.length} timeoutMs=120 timeoutElapsedMs=${Math.round(timeoutElapsedMs)}`);
});
