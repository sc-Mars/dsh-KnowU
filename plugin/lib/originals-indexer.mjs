// OriginalsIndexer — pointer indexer for the DSH original-log layer (v5.1.2).
//
// Contract (design-log-layer.md §5.1–§5.4, §8.2):
//   * Pointers are built ONLY from persisted snapshots: sessionPersistence.list/stat
//     + sessionData.open(id, {mode:"read"}) and the shared host-originals source
//     judgement (extractUserOriginalTurns/buildTurnFragments/digestTurnPointers).
//     DSH 0.4.0-rc.2 snapshots are `{header:{id,cwd,...}, formatStatus, revision,
//     sizeBytes?, location?}` and `revision` is an opaque change token; both the
//     snapshot-level flat shape (persistenceId/sessionId) and the real header
//     shape are accepted. Active in-memory logs are never used to build pointers,
//     the filesystem is never scanned, and session/event is never subscribed for
//     content scanning.
//   * drainFlushed() is NOT a flush barrier and is never called here. No strong
//     barrier (sessionPersistence.flush()) is invoked from event callbacks or
//     the main thread; reconciliation trusts list()/stat() enumerable snapshots.
//   * One serial worker; event callbacks only enqueue (microtask wake) and do no
//     sync I/O, hashing, open or embedding. Work yields between batches/sessions.
//   * setGate(false, generation) invalidates the epoch: abort signal, all queues
//     and retry timers cleared, no new open/sync/state checkpoint, late results
//     discarded. Repeated setGate with the same value never starts another worker.
//   * workspace/session-deleted({sessionIds}) purges every id asynchronously and
//     idempotently, independent of the gate/generation, without blocking the
//     host delete and without reading original text. A session that merely
//     stopped being enumerated is never purged directly: absence from list() is
//     confirmed with the point lookup `sessionPersistence.stat(id)` first. A
//     temporarily empty/partial list therefore cannot delete derived rows; when
//     stat still finds the session it is indexed from that authoritative point
//     snapshot (auto-backfill of persisted sessions on restart/re-enable).
//   * Errors are structured (code only, never text/query/original content) and
//     retried a bounded number of times with exponential backoff capped at 30s.
//
// Wiring for index.mjs (L-D): pass { ctx, paths, params } (services are resolved
// lazily from ctx.get("sessionPersistence")/ctx.get("sessionData")) OR inject
// { sessionPersistence, sessionData, extractTurns, callInternalLogLayer }.
// start() registers ctx.on("session-persistence/flush") and
// ctx.on("workspace/session-deleted") when ctx is given; otherwise call
// indexer.onPersistedSessions(ids) / indexer.onSessionsDeleted(payload) from the
// plugin's own listeners. Call setGate(enabled, generation) after the gate
// decision; start() alone stays closed (gate.enabled=false default).
import crypto from "node:crypto";
import path from "node:path";

import { atomicWriteJson } from "./fs-atomic.mjs";
import { callInternalLogLayer as engineCallInternalLogLayer } from "./engine-client.mjs";

export const HOST = "dsh";
export const INDEXER_STATE_FILENAME = "originals-indexer-state.json";
export const DEFAULT_MAX_SLICE_CHARS = 2000;
export const DEFAULT_MAX_ATTEMPTS = 6;
export const DEFAULT_RETRY_BASE_MS = 1000;
export const DEFAULT_RETRY_MAX_MS = 30000;
export const SYNC_LIMITS = Object.freeze({ maxTurns: 16, maxPointers: 128, maxBodyBytes: 256 * 1024 });

const STATE_SCHEMA_VERSION = 1;
const SYNC_PATH = "/internal/log-layer/sync";
const PURGE_PATH = "/internal/log-layer/purge-session";
const STATUS_PATH = "/internal/log-layer/status";

// Errors that a retry cannot fix by itself (gate mismatch, unsupported host,
// permanently oversized turn). They are recorded and resolve on the next gate
// transition / flush / reconcile instead of spinning a timer.
const NON_RETRYABLE_CODES = new Set([
  "log_layer_disabled",
  "log_layer_gate_changed",
  "host_reader_unavailable",
  "host_not_supported",
  "host_originals_unavailable",
  "invalid_request_path",
  "turn_exceeds_sync_limits",
]);

function positiveInt(value, fallback) {
  const number = Number(value);
  return Number.isFinite(number) && number > 0 ? Math.floor(number) : fallback;
}

export function nextRetryDelayMs(attempt, baseMs = DEFAULT_RETRY_BASE_MS, maxMs = DEFAULT_RETRY_MAX_MS) {
  const base = positiveInt(baseMs, DEFAULT_RETRY_BASE_MS);
  const cap = positiveInt(maxMs, DEFAULT_RETRY_MAX_MS);
  const exponent = Math.max(0, Math.min(30, Math.floor(Number(attempt) || 1) - 1));
  return Math.min(cap, base * (2 ** exponent));
}

// Only an allowlisted, bounded code is ever kept/logged; free-form error
// messages may contain text and are deliberately dropped here.
export function normalizeErrorCode(code, fallback = "indexer_error") {
  const raw = typeof code === "string" ? code.trim() : "";
  if (!raw) return fallback;
  const safe = raw.replace(/[^A-Za-z0-9_.:-]/g, "_").slice(0, 64);
  return safe || fallback;
}

function safeErrorCode(error, fallback) {
  const raw = error && typeof error.code === "string" ? error.code : "";
  return normalizeErrorCode(raw, fallback);
}

function sessionHint(sessionId) {
  try {
    return crypto.createHash("sha256").update(String(sessionId)).digest("hex").slice(0, 8);
  } catch {
    return "unknown";
  }
}

function isNotFoundError(error) {
  const code = String(error?.code ?? "");
  const message = String(error?.message ?? "");
  return /NOT_FOUND|ENOENT|NO_SUCH_SESSION/i.test(code) || /not\s*found|不存在|未找到/i.test(message);
}

export function canonicalTurnId(value) {
  if (typeof value === "number" && Number.isInteger(value) && value >= 0) return String(value);
  if (typeof value === "string" && /^(0|[1-9]\d*)$/.test(value)) return value;
  return null;
}

function snapshotId(snap) {
  // DSH 0.4.0-rc.2: SessionPersistenceSnapshot.header.id. Older/flat test
  // providers may put the id at the top level; accept both.
  const id = snap?.header?.id ?? snap?.sessionId ?? snap?.session_id ?? snap?.id;
  return typeof id === "string" && id ? id : null;
}

function snapshotPersistenceId(snap) {
  const value = snap?.persistenceId ?? snap?.persistence_id;
  return typeof value === "string" && value ? value : null;
}

function snapshotRevision(snap) {
  const value = snap?.revision;
  if (typeof value === "number" && Number.isFinite(value)) return value;
  // DSH 0.4.0-rc.2 revisions are opaque strings such as
  // "268628512:2814749767375448:439:1798841625439286100:1798841625439286100".
  // They are compared for equality only; never coerce them to a number.
  if (typeof value === "string" && value.trim() !== "") return value;
  return null;
}

function snapshotEventCount(snap) {
  const value = snap?.eventCount ?? snap?.event_count;
  return typeof value === "number" && Number.isFinite(value) ? value : null;
}

function snapshotFormatStatus(snap) {
  return snap?.formatStatus ?? snap?.format_status;
}

// DSH 0.4.0-rc.2's JSONL list() also reports this process's created-but-not-yet
// materialized sessions as bare `{header, revision}` entries (no formatStatus,
// no location). The design only builds pointers from persisted snapshots, so
// such entries are counted as present (never purged) but deferred until the
// materialization flush notification. Flat provider snapshots without a
// formatStatus keep the "try open" rule.
function snapshotIsMaterialized(snap) {
  const nested = snap?.header && typeof snap.header === "object" && typeof snap.header.id === "string";
  if (!nested) return true;
  const format = snapshotFormatStatus(snap);
  if (format !== undefined && format !== null) return true;
  return snap.location !== undefined && snap.location !== null;
}

function snapshotList(value) {
  if (Array.isArray(value)) return value;
  if (value instanceof Map) return [...value.values()];
  if (value && Array.isArray(value.sessions)) return value.sessions;
  if (value && Array.isArray(value.items)) return value.items;
  if (value && typeof value[Symbol.iterator] === "function" && typeof value !== "string") {
    try { return [...value]; } catch { return null; }
  }
  return null;
}

function snapshotCwd(data, snap) {
  const candidates = [
    data?.header?.cwd,
    data?.cwd,
    data?.meta?.cwd,
    data?.snapshot?.cwd,
    snap?.header?.cwd,
    snap?.cwd,
  ];
  for (const candidate of candidates) {
    if (typeof candidate === "string" && candidate.trim() !== "") return candidate;
  }
  return null;
}

// Normalize injected extractor output into [{turn, ts?, pointers}], numeric turn
// ascending. Invalid turn ids are dropped (no pointer without a valid turn).
export function normalizeOriginalTurns(raw) {
  const list = Array.isArray(raw) ? raw : Array.isArray(raw?.turns) ? raw.turns : [];
  const byTurn = new Map();
  for (const item of list) {
    const turn = canonicalTurnId(item?.turn);
    if (turn === null) continue;
    const pointers = Array.isArray(item?.pointers)
      ? item.pointers.filter((pointer) => pointer && typeof pointer === "object")
      : [];
    const entry = { turn, pointers };
    if (typeof item?.ts === "number" && Number.isFinite(item.ts)) entry.ts = item.ts;
    byTurn.set(turn, entry);
  }
  return [...byTurn.values()].sort((a, b) => Number(a.turn) - Number(b.turn));
}

// Build sync request payloads respecting the hard protocol limits: ≤16 turns per
// request, ≤128 pointers per request, ≤256 KiB JSON body. A single turn never
// spans requests (sync replaces whole turns); turns that cannot fit alone are
// reported as oversized instead of being truncated or sending a partial turn.
export function planSyncBatches({
  session,
  cwd,
  generation,
  turns,
  maxTurns = SYNC_LIMITS.maxTurns,
  maxPointers = SYNC_LIMITS.maxPointers,
  maxBodyBytes = SYNC_LIMITS.maxBodyBytes,
}) {
  const base = { schema_version: 1, host: HOST, generation, session, cwd };
  const batches = [];
  const oversized = [];
  let current = null;
  const flush = () => {
    if (current && current.turns.length) batches.push({ ...base, turns: current.turns });
    current = null;
  };
  for (const turn of turns) {
    const payloadTurn = { turn: turn.turn, pointers: Array.isArray(turn.pointers) ? turn.pointers : [] };
    if (typeof turn.ts === "number" && Number.isFinite(turn.ts)) payloadTurn.ts = turn.ts;
    const pointerCount = payloadTurn.pointers.length;
    if (pointerCount > maxPointers) { oversized.push(turn.turn); continue; }
    const aloneBytes = Buffer.byteLength(JSON.stringify({ ...base, turns: [payloadTurn] }), "utf8");
    if (aloneBytes > maxBodyBytes) { oversized.push(turn.turn); continue; }
    if (current && (current.turns.length >= maxTurns || current.pointers + pointerCount > maxPointers)) flush();
    if (current) {
      const candidateBytes = Buffer.byteLength(JSON.stringify({ ...base, turns: [...current.turns, payloadTurn] }), "utf8");
      if (candidateBytes > maxBodyBytes) flush();
    }
    if (!current) current = { turns: [], pointers: 0 };
    current.turns.push(payloadTurn);
    current.pointers += pointerCount;
  }
  flush();
  return { batches, oversized };
}

function collectSyncFailures(data) {
  const failures = [];
  const collectItem = (item) => {
    if (!item || typeof item !== "object") return;
    if (Array.isArray(item.failed)) {
      for (const failed of item.failed) {
        if (typeof failed === "string") failures.push({ code: failed });
        else if (failed && typeof failed === "object") failures.push({ code: failed.code, ref_id: failed.ref_id });
      }
    }
    if (typeof item.error === "string") failures.push({ code: item.error });
    else if (item.error && typeof item.error === "object") failures.push({ code: item.error.code });
    if (item.status === "failed" || item.status === "error") failures.push({ code: item.code });
  };
  if (Array.isArray(data?.results)) data.results.forEach(collectItem);
  if (Array.isArray(data?.turns)) data.turns.forEach(collectItem);
  if (Array.isArray(data?.failed)) collectItem({ failed: data.failed });
  if (data?.error) collectItem(data);
  if (data?.status === "failed" || data?.status === "error") collectItem(data);
  return failures;
}

// Default extractor: delegates every source/offset/hash decision to the shared
// host-originals module (L-C), so indexer and host readback agree byte-for-byte.
async function defaultExtractTurns(events, context) {
  let originals;
  try {
    originals = await import("./host-originals.mjs");
  } catch {
    throw Object.assign(new Error("host originals module unavailable"), { code: "host_originals_unavailable" });
  }
  const { extractUserOriginalTurns, buildTurnFragments, digestTurnPointers } = originals;
  if (typeof extractUserOriginalTurns !== "function"
    || typeof buildTurnFragments !== "function"
    || typeof digestTurnPointers !== "function") {
    throw Object.assign(new Error("host originals module incomplete"), { code: "host_originals_unavailable" });
  }
  const extracted = extractUserOriginalTurns(events);
  const list = Array.isArray(extracted) ? extracted : Array.isArray(extracted?.turns) ? extracted.turns : [];
  const turns = [];
  for (const item of list) {
    if (!item || typeof item.text !== "string") continue;
    const fragments = buildTurnFragments(item.text, {
      ...(Array.isArray(item.messages) && item.messages.length ? { messages: item.messages } : {}),
      maxChars: context.maxSliceChars,
      preferNaturalBoundary: context.preferNaturalBoundary,
    });
    const pointers = digestTurnPointers(HOST, context.sessionId, item.turn, fragments);
    const turn = { turn: item.turn, pointers };
    if (typeof item.ts === "number" && Number.isFinite(item.ts)) turn.ts = item.ts;
    turns.push(turn);
  }
  return turns;
}

function changedStateEntry(previous, next) {
  return JSON.stringify(previous ?? null) !== JSON.stringify(next ?? null);
}

export class OriginalsIndexer {
  constructor(options = {}) {
    this._opts = { ...options };
    this.ctx = options.ctx ?? null;
    this.paths = options.paths ?? {};
    this.params = options.params ?? null;
    if (options.stateFile) this.stateFile = options.stateFile;
    else if (typeof this.paths.connectDir === "string" && this.paths.connectDir) {
      this.stateFile = path.join(this.paths.connectDir, INDEXER_STATE_FILENAME);
    } else {
      throw new Error("OriginalsIndexer requires paths.connectDir or stateFile");
    }
    this._extractTurns = typeof options.extractTurns === "function" ? options.extractTurns : defaultExtractTurns;
    this._callLogLayer = typeof options.callInternalLogLayer === "function"
      ? options.callInternalLogLayer : engineCallInternalLogLayer;
    // undefined → read index.instance_id from the engine status route; null → skip;
    // function → injected async () => string|null.
    this._getIndexInstanceId = options.getIndexInstanceId === undefined ? undefined : options.getIndexInstanceId;
    this._yieldFn = typeof options.yieldFn === "function" ? options.yieldFn : null;
    this._log = typeof options.log === "function" ? options.log : null;
    this._onError = typeof options.onError === "function" ? options.onError : null;
    this._now = typeof options.now === "function" ? options.now : () => Date.now();
    this.maxAttempts = positiveInt(options.maxAttempts, DEFAULT_MAX_ATTEMPTS);
    this.retryBaseMs = positiveInt(options.retryBaseMs, DEFAULT_RETRY_BASE_MS);
    this.retryMaxMs = positiveInt(options.retryMaxMs, DEFAULT_RETRY_MAX_MS);

    this.started = false;
    this.disposed = false;
    this._lifecycle = 0;
    this.gate = { enabled: false, generation: 0 };
    this.epoch = 0;
    this._abort = new AbortController();

    this._stateLoaded = false;
    this._stateLoadPromise = null;
    this.state = { index_instance_id: null, sessions: {} };

    this._dirty = new Set();
    this._reconcilePending = false;
    this._pumpPromise = null;
    this._wakeScheduled = false;
    this._retryAttempts = new Map();
    this._retryTimers = new Map();
    this._reconcileRetryAttempt = 0;
    this._reconcileRetryTimer = null;

    this._purgeOrder = [];
    this._purgePending = new Set();
    this._purgeInFlight = new Set();
    this._purgeTimers = new Map();
    this._purgeAttempts = new Map();
    this._purgePumpPromise = null;
    this._purgeScheduled = false;

    this._disposers = [];
    this._lastLoggedCode = null;
    this.lastError = null;
    this._idleWaiters = [];
    this.counters = {
      workerWakes: 0,
      yields: 0,
      listCalls: 0,
      statCalls: 0,
      reconcileStatCalls: 0,
      openCalls: 0,
      syncCalls: 0,
      syncTurns: 0,
      purgeCalls: 0,
      purgesSucceeded: 0,
      purgeFailures: 0,
      skippedUnchanged: 0,
      skippedFormat: 0,
      skippedUnmaterialized: 0,
      stateWrites: 0,
      retriesScheduled: 0,
      reconcilePasses: 0,
      reconcileFailures: 0,
      errors: 0,
    };
  }

  // ---------------------------------------------------------------- lifecycle

  start() {
    if (this.disposed || this.started) return;
    this.started = true;
    this._registerEvents();
    if (this.gate.enabled) {
      this._reconcilePending = true;
      this._scheduleWake();
    }
  }

  stop() {
    this.started = false;
    this._lifecycle += 1;
    this._teardownEvents();
    this._invalidateEpoch();
    this._purgeOrder.length = 0;
    this._purgePending.clear();
    for (const timer of this._purgeTimers.values()) clearTimeout(timer);
    this._purgeTimers.clear();
    this._purgeAttempts.clear();
    this._notifyIdle();
  }

  dispose() {
    if (this.disposed) return;
    this.stop();
    this.disposed = true;
    this._notifyIdle();
  }

  _registerEvents() {
    if (!this.ctx || typeof this.ctx.on !== "function" || this._disposers.length) return;
    const keep = (disposer) => {
      if (typeof disposer === "function") this._disposers.push(disposer);
      else if (disposer && typeof disposer.dispose === "function") this._disposers.push(() => disposer.dispose());
    };
    // Handlers only enqueue; all work happens asynchronously in the worker.
    keep(this.ctx.on("session-persistence/flush", (sessionIds) => {
      try { this.onPersistedSessions(sessionIds); } catch { /* never throw into the host event bus */ }
    }));
    keep(this.ctx.on("workspace/session-deleted", (payload) => {
      try { this.onSessionsDeleted(payload); } catch { /* never block host deletion */ }
    }));
  }

  _teardownEvents() {
    for (const disposer of this._disposers.splice(0)) {
      try { disposer(); } catch { /* best effort */ }
    }
  }

  // -------------------------------------------------------------------- gate

  setGate(enabled, generation) {
    const nextEnabled = enabled === true;
    const nextGeneration = Number.isFinite(Number(generation)) ? Number(generation) : 0;
    const previous = this.gate;
    if (previous.enabled === nextEnabled && previous.generation === nextGeneration) {
      return this.stats();
    }
    this.gate = { enabled: nextEnabled, generation: nextGeneration };
    // Every transition/generation change invalidates in-flight work: epoch++,
    // abort signal, clear dirty queue and index retry timers. Purge work is
    // intentionally left untouched (it is gate/generation independent).
    this._invalidateEpoch();
    if (nextEnabled && !this.disposed) {
      this._reconcilePending = true;
      if (this.started) this._scheduleWake();
    }
    return this.stats();
  }

  _active() {
    return this.started && !this.disposed && this.gate.enabled;
  }

  _gateActive(epoch, generation) {
    return this._active() && epoch === this.epoch && generation === this.gate.generation;
  }

  _invalidateEpoch() {
    this.epoch += 1;
    try { this._abort.abort(); } catch { /* ignore */ }
    this._abort = new AbortController();
    // Detach the worker promise that belongs to the old epoch. Its pending
    // await may still settle later, but every step after the await checks
    // _gateActive(epoch, generation) and discards its result. Detaching lets a
    // re-enabled gate start the new generation immediately instead of waiting
    // for an old (possibly slow) engine request to return first. The old
    // worker's finally only clears _pumpPromise when it still owns it.
    this._pumpPromise = null;
    this._dirty.clear();
    this._reconcilePending = false;
    this._clearAllSessionRetries();
    this._clearReconcileRetry();
  }

  // ------------------------------------------------------------- host events

  // session-persistence/flush handler: enqueue ids only (cheap, no I/O).
  onPersistedSessions(sessionIds) {
    try {
      if (!this._active()) return;
      const ids = Array.isArray(sessionIds)
        ? sessionIds
        : typeof sessionIds === "string" ? [sessionIds] : [];
      let added = false;
      for (const id of ids) {
        if (typeof id !== "string" || !id) continue;
        this._clearSessionRetry(id);
        this._dirty.add(id);
        added = true;
      }
      if (added) this._scheduleWake();
    } catch { /* event callbacks must never throw */ }
  }

  enqueue(sessionId) {
    this.onPersistedSessions(typeof sessionId === "string" ? [sessionId] : []);
  }

  // workspace/session-deleted({sessionIds}) handler: purge every id in the
  // background. Works regardless of gate; returns immediately and never throws.
  onSessionsDeleted(payload) {
    try {
      const ids = [];
      if (Array.isArray(payload)) ids.push(...payload);
      else if (payload && Array.isArray(payload.sessionIds)) ids.push(...payload.sessionIds);
      else if (payload && typeof payload.sessionId === "string") ids.push(payload.sessionId);
      else if (typeof payload === "string") ids.push(payload);
      for (const id of ids) {
        if (typeof id === "string" && id) this._enqueuePurge(id);
      }
    } catch { /* never block host deletion */ }
  }

  // ------------------------------------------------------------------ worker

  reconcileAll() {
    if (this.disposed || !this.gate.enabled) return Promise.resolve(this.stats());
    this._reconcilePending = true;
    this._scheduleWake();
    return this._wake().then(() => this.stats());
  }

  // Run the serial worker until no queued work remains (or the gate closes).
  async drainOnce() {
    if (!this._active()) return this.stats();
    await this._wake();
    return this.stats();
  }

  _hasWork() {
    return this._reconcilePending || this._dirty.size > 0;
  }

  _scheduleWake() {
    if (!this._active() || this._wakeScheduled) return;
    this._wakeScheduled = true;
    queueMicrotask(() => {
      this._wakeScheduled = false;
      if (!this._active() || !this._hasWork()) return;
      this._wake().catch(() => { /* errors are recorded inside the worker */ });
    });
  }

  _wake() {
    if (!this._active()) return Promise.resolve();
    if (this._pumpPromise) return this._pumpPromise;
    if (!this._hasWork()) return Promise.resolve();
    let promise;
    promise = (async () => {
      try {
        await this._pump();
      } catch (error) {
        this._recordError(safeErrorCode(error, "indexer_worker_failed"));
      } finally {
        if (this._pumpPromise === promise) this._pumpPromise = null;
        if (this._active() && this._hasWork()) this._scheduleWake();
        this._notifyIdle();
      }
    })();
    this._pumpPromise = promise;
    return promise;
  }

  async _pump() {
    this.counters.workerWakes += 1;
    await this._ensureStateLoaded();
    while (this._active()) {
      const epoch = this.epoch;
      const generation = this.gate.generation;
      if (this._reconcilePending) {
        this._reconcilePending = false;
        await this._reconcileOnce(epoch, generation);
        if (!this._gateActive(epoch, generation)) break;
        await this._yield();
        continue;
      }
      const next = this._dirty.values().next();
      if (next.done) break;
      this._dirty.delete(next.value);
      await this._processIncremental(next.value, epoch, generation);
      if (!this._gateActive(epoch, generation)) break;
      await this._yield();
    }
  }

  async _yield() {
    if (this._yieldFn) await this._yieldFn();
    else await new Promise((resolve) => setImmediate(resolve));
    this.counters.yields += 1;
  }

  // ---------------------------------------------------------------- services

  _service(name) {
    const direct = this._opts[name];
    if (direct && typeof direct === "object") return direct;
    const ctx = this.ctx;
    if (!ctx) return null;
    try {
      if (typeof ctx.get === "function") {
        const service = ctx.get(name);
        if (service) return service;
      }
    } catch { /* fall through */ }
    try { return ctx[name] ?? null; } catch { return null; }
  }

  _param(key, fallback) {
    if (this.params && typeof this.params.get === "function") {
      try {
        const value = this.params.get(key);
        if (value !== undefined && value !== null) return value;
      } catch { /* fall through */ }
    }
    return fallback;
  }

  _sliceOptions() {
    const maxRaw = this._opts.maxSliceChars !== undefined
      ? this._opts.maxSliceChars : this._param("reference.slice.max_chars", DEFAULT_MAX_SLICE_CHARS);
    const maxNumber = Number(maxRaw);
    const maxSliceChars = Number.isFinite(maxNumber) && maxNumber > 0 ? Math.floor(maxNumber) : DEFAULT_MAX_SLICE_CHARS;
    const boundaryRaw = this._opts.preferNaturalBoundary !== undefined
      ? this._opts.preferNaturalBoundary : this._param("reference.slice.prefer_natural_boundary", true);
    const preferNaturalBoundary = typeof boundaryRaw === "boolean"
      ? boundaryRaw : !(boundaryRaw === "false" || boundaryRaw === 0 || boundaryRaw === "0");
    return { maxSliceChars, preferNaturalBoundary };
  }

  // ------------------------------------------------------------------- state

  async _ensureStateLoaded() {
    if (this._stateLoaded) return;
    if (this._stateLoadPromise) return this._stateLoadPromise;
    this._stateLoadPromise = (async () => {
      try {
        const fs = await import("node:fs/promises");
        const text = await fs.readFile(this.stateFile, "utf8");
        const parsed = JSON.parse(text);
        if (!parsed || typeof parsed !== "object" || !parsed.sessions || typeof parsed.sessions !== "object") {
          throw Object.assign(new Error("invalid state"), { code: "state_invalid" });
        }
        this.state = {
          index_instance_id: typeof parsed.index_instance_id === "string" ? parsed.index_instance_id : null,
          sessions: { ...parsed.sessions },
        };
      } catch (error) {
        if (error?.code !== "ENOENT") this._recordError(safeErrorCode(error, "state_read_failed"));
        this.state = { index_instance_id: null, sessions: {} };
      } finally {
        this._stateLoaded = true;
        this._stateLoadPromise = null;
      }
    })();
    return this._stateLoadPromise;
  }

  async _persistState() {
    try {
      atomicWriteJson(this.stateFile, {
        schema_version: STATE_SCHEMA_VERSION,
        index_instance_id: this.state.index_instance_id ?? null,
        sessions: this.state.sessions,
      }, { mode: 0o600 });
      this.counters.stateWrites += 1;
      return true;
    } catch (error) {
      this._recordError(safeErrorCode(error, "state_write_failed"));
      return false;
    }
  }

  // ------------------------------------------------------------------ errors

  _recordError(code, sessionId = null) {
    const safe = normalizeErrorCode(code);
    const hint = sessionId ? sessionHint(sessionId) : null;
    this.lastError = { code: safe, at: new Date(this._now()).toISOString(), ...(hint ? { session_hint: hint } : {}) };
    this.counters.errors += 1;
    if (this._lastLoggedCode !== safe) {
      this._lastLoggedCode = safe;
      try { this._log?.(`originals-indexer: ${safe}${hint ? ` session=${hint}` : ""}`); } catch { /* ignore */ }
      try { this._onError?.({ ...this.lastError }); } catch { /* ignore */ }
    }
  }

  _clearSessionRetryTimer(id) {
    const timer = this._retryTimers.get(id);
    if (timer) clearTimeout(timer);
    this._retryTimers.delete(id);
  }

  _clearSessionRetry(id) {
    this._clearSessionRetryTimer(id);
    this._retryAttempts.delete(id);
  }

  _clearAllSessionRetries() {
    for (const timer of this._retryTimers.values()) clearTimeout(timer);
    this._retryTimers.clear();
    this._retryAttempts.clear();
  }

  _clearReconcileRetry() {
    if (this._reconcileRetryTimer) clearTimeout(this._reconcileRetryTimer);
    this._reconcileRetryTimer = null;
    this._reconcileRetryAttempt = 0;
  }

  _scheduleSessionRetry(id) {
    if (!this._active()) return;
    const attempts = (this._retryAttempts.get(id) ?? 0) + 1;
    this._retryAttempts.set(id, attempts);
    // maxAttempts counts every try of the failing session (initial try included).
    if (attempts >= this.maxAttempts) {
      this._retryAttempts.delete(id);
      this._clearSessionRetryTimer(id);
      return;
    }
    const delay = nextRetryDelayMs(attempts, this.retryBaseMs, this.retryMaxMs);
    this._clearSessionRetryTimer(id);
    const timer = setTimeout(() => {
      this._retryTimers.delete(id);
      if (!this._active()) return;
      this._dirty.add(id);
      this._scheduleWake();
    }, delay);
    if (typeof timer.unref === "function") timer.unref();
    this._retryTimers.set(id, timer);
    this.counters.retriesScheduled += 1;
  }

  _scheduleReconcileRetry() {
    if (!this._active() || this._reconcileRetryTimer) return;
    const attempts = this._reconcileRetryAttempt + 1;
    this._reconcileRetryAttempt = attempts;
    // maxAttempts counts every list() try (initial try included).
    if (attempts >= this.maxAttempts) return;
    const delay = nextRetryDelayMs(this._reconcileRetryAttempt, this.retryBaseMs, this.retryMaxMs);
    const timer = setTimeout(() => {
      this._reconcileRetryTimer = null;
      if (!this._active()) return;
      this._reconcilePending = true;
      this._scheduleWake();
    }, delay);
    if (typeof timer.unref === "function") timer.unref();
    this._reconcileRetryTimer = timer;
    this.counters.retriesScheduled += 1;
  }

  // -------------------------------------------------------------- reconcile

  async _reconcileOnce(epoch, generation) {
    this.counters.reconcilePasses += 1;
    this._clearAllSessionRetries();
    if (!this._gateActive(epoch, generation)) return;
    const persistence = this._service("sessionPersistence");
    if (!persistence || typeof persistence.list !== "function") {
      // DSH mounts session-persistence-jsonl asynchronously at startup. A
      // reconcile that races service publication must retry, never stop
      // silently; closing the gate still cancels these retries.
      this._recordError("host_reader_unavailable");
      this._scheduleReconcileRetry();
      return;
    }
    this.counters.listCalls += 1;
    let raw;
    try {
      raw = await persistence.list();
    } catch (error) {
      if (!this._gateActive(epoch, generation)) return;
      this.counters.reconcileFailures += 1;
      this._recordError(safeErrorCode(error, "host_persistence_list_failed"));
      this._scheduleReconcileRetry();
      return;
    }
    if (!this._gateActive(epoch, generation)) return;
    const snaps = snapshotList(raw);
    if (snaps === null) {
      this._recordError("host_persistence_list_invalid");
      this._scheduleReconcileRetry();
      return;
    }
    await this._refreshIndexInstance(epoch, generation);
    if (!this._gateActive(epoch, generation)) return;
    const listed = new Set();
    let unrecognized = 0;
    for (const snap of snaps) {
      if (!this._gateActive(epoch, generation)) return;
      const id = snapshotId(snap);
      if (!id) {
        // A snapshot we cannot identify makes the enumeration untrustworthy:
        // it must never be read as "every other session was deleted".
        unrecognized += 1;
        continue;
      }
      listed.add(id);
      if (!snapshotIsMaterialized(snap)) {
        // In-process pending session: visible in list() but not persisted yet.
        // Wait for the materialization flush; never read it from memory here.
        this.counters.skippedUnmaterialized += 1;
        continue;
      }
      await this._handleSnapshot(snap, epoch, generation);
      if (!this._gateActive(epoch, generation)) return;
      await this._yield();
    }
    if (!this._gateActive(epoch, generation)) return;
    if (unrecognized > 0) {
      this.counters.reconcileFailures += 1;
      this._recordError("host_persistence_list_unrecognized");
      this._scheduleReconcileRetry();
      return;
    }
    const missing = Object.keys(this.state.sessions).filter((id) => !listed.has(id));
    let clean = true;
    if (missing.length) {
      clean = await this._reconcileMissingSnapshots(missing, persistence, epoch, generation);
      if (!this._gateActive(epoch, generation)) return;
    }
    if (snaps.length === 0 && listed.size === 0 && Object.keys(this.state.sessions).length === 0) {
      // A startup enumeration can be transiently empty before the host has
      // loaded its persisted sessions. Nothing was purged (there were no
      // state ids to compare), but an empty-looking result must not end the
      // only chance to auto-backfill: re-check a bounded number of times while
      // the gate stays open. A genuinely empty store simply exhausts the
      // small retry budget without any reads.
      this._scheduleReconcileRetry();
      clean = false;
    }
    if (clean) {
      // Only a completely handled pass resets the bounded retry budget; a
      // pass that asked for another try must keep counting or an unreadable
      // provider would retry forever.
      this._reconcileRetryAttempt = 0;
      if (this._reconcileRetryTimer) {
        clearTimeout(this._reconcileRetryTimer);
        this._reconcileRetryTimer = null;
      }
    }
  }

  // A session present in our state but absent from list() is NOT purged on that
  // observation alone. DSH 0.4.0-rc.2's list() is the authoritative enumeration
  // of persisted serializations, but a caller can still observe a temporarily
  // empty/partial list while the host is starting up. The host's own guidance
  // for derived indexes is to reconcile by point `stat`: only an explicit
  // absence from stat() (undefined / NOT_FOUND) is a trusted deletion signal.
  // When stat still finds the session, the point snapshot is indexed instead,
  // so restart/re-enable auto-backfills persisted sessions without any manual
  // open or flush event.
  async _reconcileMissingSnapshots(ids, persistence, epoch, generation) {
    if (!persistence || typeof persistence.stat !== "function") {
      // Without a point lookup, absence from one list() can never prove
      // deletion. Keep the checkpoint and retry the enumeration later.
      this._recordError("host_persistence_stat_unavailable");
      this._scheduleReconcileRetry();
      return false;
    }
    let retry = false;
    for (const id of ids) {
      if (!this._gateActive(epoch, generation)) return;
      this.counters.reconcileStatCalls += 1;
      let snap;
      try {
        snap = await persistence.stat(id);
      } catch (error) {
        if (!this._gateActive(epoch, generation)) return;
        if (isNotFoundError(error)) {
          this._recordError("session_missing_purge", id);
          this._enqueuePurge(id);
          continue;
        }
        retry = true;
        this._recordError(safeErrorCode(error, "host_orphan_stat_failed"), id);
        continue;
      }
      if (!this._gateActive(epoch, generation)) return;
      if (snap === null || snap === undefined) {
        // stat explicitly reports the persisted session is gone: idempotent
        // purge of derived rows (never touches node/memory data).
        this._recordError("session_missing_purge", id);
        this._enqueuePurge(id);
        continue;
      }
      if (!snapshotIsMaterialized(snap)) {
        // Still only an in-process pending entry: present, so not an orphan,
        // but not persisted yet. Wait for its materialization flush.
        this.counters.skippedUnmaterialized += 1;
        continue;
      }
      // Still persisted: list() was incomplete. Index from the authoritative
      // point snapshot (same snapshot shape as list()).
      const effective = snapshotId(snap) ? snap : { ...snap, sessionId: id };
      await this._handleSnapshot(effective, epoch, generation);
      if (!this._gateActive(epoch, generation)) return;
      await this._yield();
    }
    if (retry) this._scheduleReconcileRetry();
    return !retry;
  }

  async _refreshIndexInstance(epoch, generation) {
    if (!this._gateActive(epoch, generation)) return;
    let instanceId = null;
    let failed = false;
    if (typeof this._getIndexInstanceId === "function") {
      try { instanceId = await this._getIndexInstanceId(); } catch (error) {
        if (!this._gateActive(epoch, generation)) return;
        failed = true;
        this._recordError(safeErrorCode(error, "log_layer_status_unavailable"));
      }
    } else if (this._getIndexInstanceId !== null) {
      try {
        const data = await this._callLogLayer({
          paths: this.paths,
          params: this.params,
          requestPath: STATUS_PATH,
          payload: {},
          signal: this._abort.signal,
        });
        const raw = data?.index?.instance_id;
        instanceId = typeof raw === "string" && raw ? raw : null;
      } catch (error) {
        if (!this._gateActive(epoch, generation)) return;
        failed = true;
        this._recordError(safeErrorCode(error, "log_layer_status_unavailable"));
      }
    }
    if (failed || !this._gateActive(epoch, generation)) return;
    if (typeof instanceId !== "string" || !instanceId) return;
    if (instanceId === this.state.index_instance_id) return;
    // The engine index was created/rebuilt under a new instance id: all cached
    // revision checkpoints are untrustworthy. Drop them and re-index everything.
    this.state.sessions = {};
    this.state.index_instance_id = instanceId;
    this._clearAllSessionRetries();
    await this._persistState();
  }

  _isUnchanged(id, snap) {
    const previous = this.state.sessions[id];
    if (!previous || typeof previous !== "object") return false;
    // DSH 0.4.0-rc.2 exposes the store identity on the persistence service
    // (`sessionPersistence.persistenceId`), not on each snapshot. Prefer the
    // snapshot value when a provider supplies one, else the service value.
    const persistenceId = snapshotPersistenceId(snap) ?? this._hostPersistenceId();
    // A temporary/in-memory backend without persistenceId cannot be trusted to
    // mean the same persisted instance across runs: always process it.
    if (!persistenceId) return false;
    if (typeof previous.persistence_id !== "string" || previous.persistence_id !== persistenceId) return false;
    const revision = snapshotRevision(snap);
    if (revision === null || previous.revision !== revision) return false;
    const snapshotCount = snapshotEventCount(snap);
    const previousCount = typeof previous.event_count === "number" ? previous.event_count : null;
    if (snapshotCount !== null && previousCount !== null && snapshotCount !== previousCount) return false;
    return true;
  }

  _hostPersistenceId() {
    try {
      const persistence = this._service("sessionPersistence");
      const value = persistence && persistence.persistenceId;
      return typeof value === "string" && value ? value : null;
    } catch {
      return null;
    }
  }

  _markSessionError(id, code) {
    const previous = this.state.sessions[id] ?? {};
    if (previous.last_error === code) return false;
    this.state.sessions[id] = { ...previous, last_error: code };
    return true;
  }

  async _recordSkip(id, code, format) {
    const previous = this.state.sessions[id] ?? {};
    const next = { ...previous, last_error: code };
    if (typeof format === "string" && format && format !== "current") next.format_status = format;
    if (changedStateEntry(previous, next)) {
      this.state.sessions[id] = next;
      await this._persistState();
    }
    this._recordError(code, id);
  }

  async _failSession(id, code, epoch, generation, { retry = true } = {}) {
    if (!this._gateActive(epoch, generation)) return { status: "aborted" };
    const safe = normalizeErrorCode(code);
    this._recordError(safe, id);
    if (this._markSessionError(id, safe)) await this._persistState();
    if (!this._gateActive(epoch, generation)) return { status: "aborted" };
    if (retry && !NON_RETRYABLE_CODES.has(safe)) this._scheduleSessionRetry(id);
    return { status: "failed", code: safe };
  }

  async _handleSnapshot(snap, epoch, generation) {
    const id = snapshotId(snap);
    if (!id) return;
    const format = snapshotFormatStatus(snap);
    if (format === "migration-required") {
      this.counters.skippedFormat += 1;
      await this._recordSkip(id, "session_format_migration_required", format);
      return;
    }
    if (format !== undefined && format !== null && format !== "current") {
      this.counters.skippedFormat += 1;
      await this._recordSkip(id, "session_format_unknown", typeof format === "string" ? format : "unknown");
      return;
    }
    // formatStatus missing → do not skip; try opening the persisted snapshot.
    if (this._isUnchanged(id, snap)) {
      this.counters.skippedUnchanged += 1;
      return;
    }
    await this._indexSnapshot(id, snap, epoch, generation);
  }

  async _processIncremental(id, epoch, generation) {
    if (!this._gateActive(epoch, generation)) return;
    const persistence = this._service("sessionPersistence");
    if (!persistence || typeof persistence.stat !== "function") {
      if (persistence && typeof persistence.list === "function") {
        // Only list() is available: fall back to a full reconciliation pass.
        this._reconcilePending = true;
        return;
      }
      this._recordError("host_reader_unavailable");
      this._scheduleReconcileRetry();
      return;
    }
    this.counters.statCalls += 1;
    let snap;
    try {
      snap = await persistence.stat(id);
    } catch (error) {
      if (!this._gateActive(epoch, generation)) return;
      if (isNotFoundError(error)) {
        this._recordError("session_missing_purge", id);
        this._enqueuePurge(id);
        return;
      }
      await this._failSession(id, safeErrorCode(error, "host_stat_failed"), epoch, generation);
      return;
    }
    if (!this._gateActive(epoch, generation)) return;
    if (snap === null || snap === undefined) {
      // stat explicitly reports the session no longer exists: idempotent purge.
      this._recordError("session_missing_purge", id);
      this._enqueuePurge(id);
      return;
    }
    if (!snapshotIsMaterialized(snap) && snapshotId(snap)) {
      // Created in this process but not materialized yet: the flush event for
      // its materialization will bring it back. Do not read memory-only events.
      this.counters.skippedUnmaterialized += 1;
      return;
    }
    const effective = snapshotId(snap) ? snap : { ...snap, sessionId: id };
    await this._handleSnapshot(effective, epoch, generation);
  }

  async _indexSnapshot(id, snap, epoch, generation) {
    if (!this._gateActive(epoch, generation)) return;
    const sessionData = this._service("sessionData");
    if (!sessionData || typeof sessionData.open !== "function") {
      await this._failSession(id, "host_reader_unavailable", epoch, generation, { retry: false });
      return;
    }
    this.counters.openCalls += 1;
    let data;
    try {
      data = await sessionData.open(id, { mode: "read" });
    } catch (error) {
      if (!this._gateActive(epoch, generation)) return;
      const code = isNotFoundError(error) ? "session_not_found" : safeErrorCode(error, "session_open_failed");
      await this._failSession(id, code, epoch, generation);
      return;
    }
    if (!this._gateActive(epoch, generation)) return;
    let events;
    try {
      if (data && typeof data.snapshotEvents === "function") events = data.snapshotEvents();
      else if (data && typeof data.readEvents === "function") events = await data.readEvents();
      else if (Array.isArray(data?.events)) events = data.events;
      else throw Object.assign(new Error("events unavailable"), { code: "session_events_unavailable" });
    } catch (error) {
      if (!this._gateActive(epoch, generation)) return;
      await this._failSession(id, safeErrorCode(error, "session_events_unreadable"), epoch, generation);
      return;
    }
    if (!this._gateActive(epoch, generation)) return;
    const cwd = snapshotCwd(data, snap);
    if (!cwd) {
      await this._failSession(id, "session_cwd_missing", epoch, generation, { retry: false });
      return;
    }
    let extracted;
    try {
      extracted = await this._extractTurns(events, { sessionId: id, cwd, ...this._sliceOptions() });
    } catch (error) {
      if (!this._gateActive(epoch, generation)) return;
      await this._failSession(id, safeErrorCode(error, "originals_extract_failed"), epoch, generation, {
        retry: !NON_RETRYABLE_CODES.has(safeErrorCode(error, "originals_extract_failed")),
      });
      return;
    }
    if (!this._gateActive(epoch, generation)) return;
    const turns = normalizeOriginalTurns(extracted);
    const hadInput = Array.isArray(extracted) ? extracted.length > 0 : Array.isArray(extracted?.turns) && extracted.turns.length > 0;
    if (hadInput && turns.length === 0) {
      await this._failSession(id, "originals_turns_invalid", epoch, generation);
      return;
    }
    if (!turns.length) {
      // No genuine append-origin user text in this snapshot: nothing to submit,
      // but the snapshot itself has been handled so the checkpoint may advance.
      if (!this._gateActive(epoch, generation)) return;
      this.state.sessions[id] = this._buildStateEntry(snap);
      this._clearSessionRetry(id);
      await this._persistState();
      return;
    }
    const { batches, oversized } = planSyncBatches({
      session: id,
      cwd,
      generation,
      turns,
    });
    let failure = null;
    for (const payload of batches) {
      if (!this._gateActive(epoch, generation)) return;
      this.counters.syncCalls += 1;
      this.counters.syncTurns += payload.turns.length;
      let dataSync;
      try {
        dataSync = await this._callLogLayer({
          paths: this.paths,
          params: this.params,
          requestPath: SYNC_PATH,
          payload,
          signal: this._abort.signal,
        });
      } catch (error) {
        if (!this._gateActive(epoch, generation)) return;
        failure = { code: safeErrorCode(error, "engine_request_failed") };
        break;
      }
      // Late responses after a gate/generation change are discarded: no state
      // checkpoint, no retry, no error record.
      if (!this._gateActive(epoch, generation)) return;
      if (dataSync === null || typeof dataSync !== "object") {
        failure = { code: "engine_response_invalid" };
        break;
      }
      const failures = collectSyncFailures(dataSync);
      if (failures.length) {
        failure = { code: normalizeErrorCode(failures[0]?.code, "log_layer_sync_partial_failure") };
        break;
      }
      // Yield between batches so a multi-batch session never monopolises the
      // event loop; the next iteration re-checks the gate after the yield.
      await this._yield();
      if (!this._gateActive(epoch, generation)) return;
    }
    if (!this._gateActive(epoch, generation)) return;
    if (failure) {
      await this._failSession(id, failure.code, epoch, generation, {
        retry: !NON_RETRYABLE_CODES.has(failure.code),
      });
      return;
    }
    if (oversized.length) {
      // A turn cannot fit the hard protocol limits; good turns were submitted
      // but the checkpoint must not advance (retrying would not shrink it).
      await this._failSession(id, "turn_exceeds_sync_limits", epoch, generation, { retry: false });
      return;
    }
    this.state.sessions[id] = this._buildStateEntry(snap);
    this._clearSessionRetry(id);
    await this._persistState();
  }

  _buildStateEntry(snap) {
    const entry = {};
    const persistenceId = snapshotPersistenceId(snap) ?? this._hostPersistenceId();
    if (persistenceId) entry.persistence_id = persistenceId;
    const revision = snapshotRevision(snap);
    if (revision !== null) entry.revision = revision;
    const eventCount = snapshotEventCount(snap);
    if (eventCount !== null) entry.event_count = eventCount;
    const format = snapshotFormatStatus(snap);
    if (typeof format === "string" && format) entry.format_status = format;
    entry.indexed_at = new Date(this._now()).toISOString();
    entry.last_error = null;
    return entry;
  }

  // -------------------------------------------------------------- purge path

  _enqueuePurge(id) {
    if (this.disposed || typeof id !== "string" || !id) return;
    if (this._purgePending.has(id) || this._purgeInFlight.has(id)) return;
    this._purgePending.add(id);
    this._purgeOrder.push(id);
    this._schedulePurge();
  }

  _schedulePurge() {
    if (this.disposed || this._purgeScheduled) return;
    this._purgeScheduled = true;
    queueMicrotask(() => {
      this._purgeScheduled = false;
      if (this.disposed) return;
      this._wakePurge().catch(() => { /* recorded inside */ });
    });
  }

  _wakePurge() {
    if (this.disposed) return Promise.resolve();
    if (this._purgePumpPromise) return this._purgePumpPromise;
    let promise;
    promise = (async () => {
      try {
        await this._purgeLoop();
      } finally {
        if (this._purgePumpPromise === promise) this._purgePumpPromise = null;
        if (!this.disposed && this._purgeOrder.length) this._schedulePurge();
        this._notifyIdle();
      }
    })();
    this._purgePumpPromise = promise;
    return promise;
  }

  async _purgeLoop() {
    const lifecycle = this._lifecycle;
    await this._ensureStateLoaded();
    while (!this.disposed && lifecycle === this._lifecycle && this._purgeOrder.length) {
      const id = this._purgeOrder.shift();
      this._purgePending.delete(id);
      if (this._purgeInFlight.has(id)) continue;
      this._purgeInFlight.add(id);
      this.counters.purgeCalls += 1;
      let succeeded = false;
      let code = null;
      try {
        // purge-session never carries generation and is not gated: deletion of
        // derived rows must work while capture is disabled.
        const data = await this._callLogLayer({
          paths: this.paths,
          params: this.params,
          requestPath: PURGE_PATH,
          payload: { schema_version: 1, host: HOST, session: id },
        });
        if (data && typeof data === "object") succeeded = true;
        else code = "engine_response_invalid";
      } catch (error) {
        code = safeErrorCode(error, "purge_request_failed");
      }
      this._purgeInFlight.delete(id);
      if (this.disposed || lifecycle !== this._lifecycle) break;
      if (succeeded) {
        this.counters.purgesSucceeded += 1;
        this._clearPurgeRetry(id);
        if (Object.prototype.hasOwnProperty.call(this.state.sessions, id)) {
          delete this.state.sessions[id];
          await this._persistState();
        }
      } else {
        this.counters.purgeFailures += 1;
        this._recordError(code, id);
        this._schedulePurgeRetry(id);
      }
      await this._yield();
    }
  }

  _clearPurgeRetry(id) {
    const timer = this._purgeTimers.get(id);
    if (timer) clearTimeout(timer);
    this._purgeTimers.delete(id);
    this._purgeAttempts.delete(id);
  }

  _schedulePurgeRetry(id) {
    if (this.disposed || this._purgeTimers.has(id)) return;
    const attempts = (this._purgeAttempts.get(id) ?? 0) + 1;
    this._purgeAttempts.set(id, attempts);
    // maxAttempts counts every try of the failing purge (initial try included).
    if (attempts >= this.maxAttempts) {
      this._purgeAttempts.delete(id);
      return;
    }
    const delay = nextRetryDelayMs(attempts, this.retryBaseMs, this.retryMaxMs);
    const timer = setTimeout(() => {
      this._purgeTimers.delete(id);
      if (this.disposed) return;
      if (this._purgePending.has(id) || this._purgeInFlight.has(id)) return;
      this._purgePending.add(id);
      this._purgeOrder.push(id);
      this._schedulePurge();
    }, delay);
    if (typeof timer.unref === "function") timer.unref();
    this._purgeTimers.set(id, timer);
    this.counters.retriesScheduled += 1;
  }

  // ------------------------------------------------------------------ status

  indexedSessions() {
    return Object.values(this.state.sessions).filter((entry) => entry && typeof entry.indexed_at === "string").length;
  }

  isIdle() {
    return this._pumpPromise == null
      && !this._reconcilePending
      && this._dirty.size === 0
      && this._retryTimers.size === 0
      && this._reconcileRetryTimer == null
      && this._purgePumpPromise == null
      && !this._purgeScheduled
      && this._purgeOrder.length === 0
      && this._purgeInFlight.size === 0
      && this._purgeTimers.size === 0;
  }

  stats() {
    return {
      enabled: this.gate.enabled,
      generation: this.gate.generation,
      epoch: this.epoch,
      started: this.started,
      last_error_code: this.lastError?.code ?? null,
      indexed_sessions: this.indexedSessions(),
      pending_sessions: this._dirty.size,
      reconcile_pending: this._reconcilePending,
      queue_idle: this.isIdle(),
      counters: { ...this.counters },
    };
  }

  _notifyIdle() {
    if (!this._idleWaiters.length || !this.isIdle()) return;
    const waiters = this._idleWaiters.splice(0);
    for (const wake of waiters) {
      try { wake(); } catch { /* ignore */ }
    }
  }

  whenIdle({ timeoutMs = 5000 } = {}) {
    if (this.isIdle()) return Promise.resolve(true);
    return new Promise((resolve) => {
      let settled = false;
      const timer = setTimeout(() => finish(false), Math.max(1, Number(timeoutMs) || 5000));
      if (typeof timer.unref === "function") timer.unref();
      const waiter = () => { if (this.isIdle()) finish(true); };
      const finish = (value) => {
        if (settled) return;
        settled = true;
        clearTimeout(timer);
        resolve(value);
      };
      this._idleWaiters.push(waiter);
    });
  }
}

export default OriginalsIndexer;
