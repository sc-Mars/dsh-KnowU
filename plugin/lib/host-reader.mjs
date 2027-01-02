// DSH host-original reader bridge: a loopback-only HTTP endpoint owned by the
// plugin host. It uses the official ctx.sessions (live snapshot) and
// ctx.sessionData (read-only persisted open) services to serve session-log
// slices addressed by the frozen OriginalPointer shape
// ({host, session, turn, offset:{start,end}, sha256}); offsets are Unicode
// code points. The engine-side HostOriginalReader calls this endpoint; without
// it verify_host fails closed with reference_host_unavailable.
//
// Source filtering is NOT duplicated here: both indexing (originals-indexer)
// and readback use isGenuineUserAppendEvent / extractUserOriginalTurns from
// host-originals.mjs.
//
// Descriptor v2 ({data_root}/connect/host-reader.json) additionally publishes
// originals: {enabled, generation, cause, updated_at}. It starts closed
// (enabled:false) unless the caller passes an explicit boolean; every
// setOriginalsState() atomically rewrites the descriptor (0600) and advances
// generation monotonically. The descriptor never contains original text.
import crypto from "node:crypto";
import fs from "node:fs";
import http from "node:http";

import { atomicWriteJson } from "./fs-atomic.mjs";
import { extractUserOriginalTurns } from "./host-originals.mjs";

export const MAX_SLICE_CODEPOINTS = 8192;
export const HOST_READER_DESCRIPTOR_VERSION = 2;

const KNOWN_CODES = new Set([
  "reference_pointer_not_found",
  "reference_pointer_out_of_range",
  "reference_host_unavailable",
  "reference_readback_failed",
]);

function fail(code, message) {
  const error = new Error(message);
  error.code = code;
  throw error;
}

// Extract the original text of one turn: genuine user-appended text blocks
// from the turn's committed events, joined by LF in seq order. Filtering is
// shared with the indexer via extractUserOriginalTurns. A turn that exists but
// has no genuine user text yields "" (v5.1.1 compatibility); an unknown turn
// fails with reference_pointer_not_found.
export function extractTurnText(events, turn) {
  const wanted = typeof turn === "number"
    ? turn
    : (typeof turn === "string" && /^[0-9]+$/.test(turn) ? Number(turn) : Number.NaN);
  if (!Number.isInteger(wanted) || wanted < 0) {
    fail("reference_pointer_not_found", "turn 不是合法数字");
  }
  let foundTurn = false;
  if (Array.isArray(events)) {
    for (const event of events) {
      if (event?.type === "turn/start" && Number(event.data?.turn) === wanted) { foundTurn = true; break; }
    }
  }
  if (!foundTurn) fail("reference_pointer_not_found", "未找到指定 turn");
  const extracted = extractUserOriginalTurns(events).find((item) => item.turn === String(wanted));
  return extracted ? extracted.text : "";
}

export function sliceCodepoints(text, start, end, maxSpan = MAX_SLICE_CODEPOINTS) {
  const points = Array.from(text);
  if (!Number.isInteger(start) || !Number.isInteger(end) || start < 0 || end <= start) {
    fail("reference_pointer_out_of_range", "offset 必须是有效的 code point 半开区间");
  }
  if (!Number.isInteger(maxSpan) || maxSpan < 1) {
    fail("reference_pointer_out_of_range", "offset 跨度上限无效");
  }
  if (end - start > maxSpan) {
    fail("reference_pointer_out_of_range", `offset 跨度超过 ${maxSpan} 码点上限`);
  }
  if (end > points.length) fail("reference_pointer_out_of_range", "offset 超出原文长度");
  return points.slice(start, end).join("");
}

// Resolve the ctx service. Cordis exposes services both via ctx.get(name) and
// as properties; accept either without assuming one shape.
function serviceOf(ctx, name) {
  try {
    const viaGet = ctx?.get?.(name);
    if (viaGet) return viaGet;
  } catch { /* fall through to property access */ }
  try {
    const direct = ctx?.[name];
    if (direct) return direct;
  } catch { /* ignore */ }
  return undefined;
}

// Readback source: the live session snapshot is preferred (it reflects already
// committed events even before/around persistence); otherwise open the
// persisted session read-only. The indexer only uses persisted snapshots; that
// constraint lives in originals-indexer.mjs.
export async function resolveSessionEvents(ctx, sessionId) {
  if (typeof sessionId !== "string" || !sessionId.trim()) {
    fail("reference_pointer_not_found", "缺少会话标识");
  }
  const sessions = serviceOf(ctx, "sessions");
  if (sessions && typeof sessions.get === "function") {
    let live;
    try { live = sessions.get(sessionId); } catch { live = undefined; }
    if (live && typeof live.snapshotEvents === "function") {
      try {
        let events = live.snapshotEvents();
        if (events && typeof events.then === "function") events = await events;
        if (Array.isArray(events)) return events;
      } catch { /* fall back to persisted data */ }
    }
  }

  const sessionData = serviceOf(ctx, "sessionData");
  if (!sessionData || typeof sessionData.open !== "function") {
    fail("reference_host_unavailable", "DSH sessionData 服务不可用，无法读取宿主原文");
  }
  let data;
  try {
    data = await sessionData.open(sessionId, { mode: "read" });
  } catch (error) {
    const code = String(error?.code || "");
    if (/NOT_FOUND/i.test(code) || /not found/i.test(String(error?.message))) {
      fail("reference_pointer_not_found", "未找到指定会话");
    }
    fail("reference_host_unavailable", "宿主会话日志不可读");
  }
  let events;
  try {
    events = typeof data?.snapshotEvents === "function" ? data.snapshotEvents() : await data?.readEvents?.();
    if (events && typeof events.then === "function") events = await events;
  } catch {
    fail("reference_readback_failed", "宿主会话日志读取失败");
  }
  if (!Array.isArray(events)) fail("reference_readback_failed", "宿主会话日志读取失败");
  return events;
}

async function readHostSlice(ctx, pointer) {
  if (!pointer || typeof pointer !== "object" || Array.isArray(pointer)) {
    fail("reference_pointer_not_found", "pointer 必须是对象");
  }
  if (pointer.host !== "dsh") fail("reference_pointer_not_found", "不支持的宿主标识");
  if (typeof pointer.session !== "string" || !pointer.session.trim()) {
    fail("reference_pointer_not_found", "缺少会话标识");
  }
  const start = pointer.offset?.start;
  const end = pointer.offset?.end;
  if (!Number.isInteger(start) || !Number.isInteger(end) || start < 0 || end <= start) {
    fail("reference_pointer_out_of_range", "offset 必须是有效的 code point 半开区间");
  }
  if (end - start > MAX_SLICE_CODEPOINTS) {
    fail("reference_pointer_out_of_range", `offset 跨度超过 ${MAX_SLICE_CODEPOINTS} 码点上限`);
  }
  const events = await resolveSessionEvents(ctx, pointer.session);
  const turnText = extractTurnText(events, pointer.turn);
  return sliceCodepoints(turnText, start, end);
}

function previousGeneration(hostReaderFile) {
  try {
    const raw = JSON.parse(fs.readFileSync(hostReaderFile, "utf8"));
    const generation = raw?.originals?.generation;
    return Number.isInteger(generation) && generation >= 0 ? generation : null;
  } catch {
    return null;
  }
}

function nonEmptyString(value) {
  return typeof value === "string" && value !== "";
}

export function startHostReader({ ctx, paths, initialOriginals } = {}) {
  const token = crypto.randomBytes(24).toString("hex");
  const server = http.createServer((request, response) => {
    const respond = (status, payload) => {
      const body = Buffer.from(JSON.stringify(payload), "utf8");
      response.writeHead(status, { "Content-Type": "application/json; charset=utf-8", "Content-Length": body.length, Connection: "close" });
      response.end(body);
    };
    try {
      if (request.method !== "POST" || request.url !== "/host-original/slice") {
        respond(404, { ok: false, error: { code: "reference_pointer_not_found", message: "未知路径" } });
        return;
      }
      const expected = Buffer.from(`Bearer ${token}`, "utf8");
      const provided = Buffer.from(String(request.headers.authorization || ""), "utf8");
      if (provided.length !== expected.length || !crypto.timingSafeEqual(provided, expected)) {
        respond(401, { ok: false, error: { code: "reference_host_unavailable", message: "宿主原文桥鉴权失败" } });
        return;
      }
      const chunks = [];
      let size = 0;
      request.on("data", (chunk) => {
        size += chunk.length;
        if (size > 65536) { request.destroy(); return; }
        chunks.push(chunk);
      });
      request.on("end", async () => {
        try {
          let pointer;
          try { pointer = JSON.parse(Buffer.concat(chunks).toString("utf8")); } catch { fail("reference_pointer_not_found", "pointer 不是合法 JSON"); }
          const text = await readHostSlice(ctx, pointer);
          respond(200, { ok: true, text });
        } catch (error) {
          const code = KNOWN_CODES.has(error?.code) ? error.code : "reference_readback_failed";
          respond(200, { ok: false, error: { code, message: error?.message || "宿主原文读取失败" } });
        }
      });
      request.on("error", () => { /* connection aborted */ });
    } catch {
      try { respond(500, { ok: false, error: { code: "reference_readback_failed", message: "宿主原文桥内部错误" } }); } catch { /* ignore */ }
    }
  });
  return new Promise((resolve, reject) => {
    server.once("error", reject);
    server.listen(0, "127.0.0.1", () => {
      const address = server.address();
      const port = typeof address === "object" && address ? address.port : 0;
      const startedAt = new Date().toISOString();

      // Fail closed: missing/non-boolean initial state means disabled.
      const enabled = typeof initialOriginals?.enabled === "boolean" ? initialOriginals.enabled : false;
      const cause = nonEmptyString(initialOriginals?.cause) ? initialOriginals.cause : "migration_pending";
      const seeded = previousGeneration(paths.hostReaderFile);
      const requestedGeneration = Number.isInteger(initialOriginals?.generation) && initialOriginals.generation >= 0
        ? initialOriginals.generation
        : 0;
      // Monotonic across process restarts sharing the same descriptor: never go
      // below a generation already published there. First start without a prior
      // descriptor is 0.
      const generation = Math.max(seeded === null ? 0 : seeded + 1, requestedGeneration);

      const record = {
        version: HOST_READER_DESCRIPTOR_VERSION,
        url: `http://127.0.0.1:${port}`,
        token,
        pid: process.pid,
        host_instance_id: paths.hostInstanceId,
        started_at: startedAt,
        originals: {
          enabled,
          generation,
          cause,
          updated_at: startedAt,
        },
      };

      const writeDescriptor = (nextRecord) => {
        atomicWriteJson(paths.hostReaderFile, nextRecord, { mode: 0o600 });
      };

      try {
        writeDescriptor(record);
      } catch (error) {
        server.close();
        reject(error);
        return;
      }

      // Every call publishes a new, strictly greater generation, even when
      // enabled/cause are unchanged. The in-memory record only changes after the
      // atomic write succeeded, so a failed write consumes no generation.
      const setOriginalsState = (state = {}) => {
        if (!state || typeof state !== "object" || Array.isArray(state)) {
          throw new TypeError("setOriginalsState: state 必须是对象");
        }
        if (typeof state.enabled !== "boolean") {
          throw new TypeError("setOriginalsState: enabled 必须是布尔值");
        }
        const previous = record.originals;
        const requested = Number.isInteger(state.generation) && state.generation >= 0 ? state.generation : 0;
        const next = {
          enabled: state.enabled,
          generation: Math.max(previous.generation + 1, requested),
          cause: nonEmptyString(state.cause) ? state.cause : previous.cause,
          updated_at: new Date().toISOString(),
        };
        const nextRecord = { ...record, originals: next };
        writeDescriptor(nextRecord);
        record.originals = next;
        return { ...next };
      };

      resolve({
        server,
        record,
        setOriginalsState,
        close() {
          try { server.close(); } catch { /* ignore */ }
          try {
            const current = JSON.parse(fs.readFileSync(paths.hostReaderFile, "utf8"));
            if (current.token === token) fs.rmSync(paths.hostReaderFile, { force: true });
          } catch { /* ignore */ }
        },
      });
    });
  });
}
