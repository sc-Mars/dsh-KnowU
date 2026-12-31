// DSH host-original reader bridge: a loopback-only HTTP endpoint owned by the
// plugin host. It uses the official ctx.sessionData service (read-only open)
// to serve session-log slices addressed by the frozen OriginalPointer shape
// ({host, session, turn, offset:{start,end}, sha256}); offsets are Unicode
// code points. The engine-side HostOriginalReader calls this endpoint; without
// it verify_host fails closed with reference_host_unavailable.
import crypto from "node:crypto";
import fs from "node:fs";
import http from "node:http";
import path from "node:path";

import { atomicWriteJson } from "./fs-atomic.mjs";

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

function textOfContent(content) {
  if (!Array.isArray(content)) return "";
  return content
    .filter((block) => block && block.type === "text" && typeof block.text === "string")
    .map((block) => block.text)
    .join("\n");
}

// Extract the original text of one turn: user-message text blocks from the
// turn's committed events, joined by LF in seq order.
export function extractTurnText(events, turn) {
  const wanted = Number(turn);
  if (!Number.isFinite(wanted)) fail("reference_pointer_not_found", "turn 不是合法数字");
  let startIndex = -1;
  let endIndex = events.length;
  for (let i = 0; i < events.length; i += 1) {
    const event = events[i];
    if (!event || typeof event !== "object") continue;
    if (event.type === "turn/start" && Number(event.data?.turn) === wanted) {
      startIndex = i;
      break;
    }
  }
  if (startIndex < 0) fail("reference_pointer_not_found", "未找到指定 turn");
  for (let i = startIndex + 1; i < events.length; i += 1) {
    const event = events[i];
    if (!event || typeof event !== "object") continue;
    if (event.type === "turn/start" && Number(event.data?.turn) !== wanted) { endIndex = i; break; }
    if (event.type === "turn/end" && Number(event.data?.turn) === wanted) { endIndex = i; break; }
  }
  const texts = [];
  for (let i = startIndex; i < endIndex; i += 1) {
    const event = events[i];
    if (event?.type === "user/message") {
      const text = textOfContent(event.data?.message?.content);
      if (text) texts.push(text);
    }
  }
  return texts.join("\n");
}

export function sliceCodepoints(text, start, end) {
  const points = Array.from(text);
  if (!Number.isInteger(start) || !Number.isInteger(end) || start < 0 || end <= start) {
    fail("reference_pointer_out_of_range", "offset 必须是有效的 code point 半开区间");
  }
  if (end > points.length) fail("reference_pointer_out_of_range", "offset 超出原文长度");
  return points.slice(start, end).join("");
}

async function readHostSlice(ctx, pointer) {
  if (!pointer || typeof pointer !== "object") fail("reference_pointer_not_found", "pointer 必须是对象");
  if (pointer.host !== "dsh") fail("reference_pointer_not_found", "不支持的宿主标识");
  if (typeof pointer.session !== "string" || !pointer.session.trim()) fail("reference_pointer_not_found", "缺少会话标识");
  const start = Number(pointer.offset?.start);
  const end = Number(pointer.offset?.end);
  const sessionData = ctx?.get?.("sessionData");
  if (!sessionData || typeof sessionData.open !== "function") {
    fail("reference_host_unavailable", "DSH sessionData 服务不可用，无法读取宿主原文");
  }
  let data;
  try {
    data = await sessionData.open(pointer.session, { mode: "read" });
  } catch (error) {
    const code = String(error?.code || "");
    if (/NOT_FOUND/i.test(code) || /not found/i.test(String(error?.message))) {
      fail("reference_pointer_not_found", "未找到指定会话");
    }
    fail("reference_host_unavailable", "宿主会话日志不可读");
  }
  let events;
  try {
    events = data.snapshotEvents ? data.snapshotEvents() : await data.readEvents();
  } catch {
    fail("reference_readback_failed", "宿主会话日志读取失败");
  }
  const turnText = extractTurnText(events, pointer.turn);
  return sliceCodepoints(turnText, start, end);
}

export function startHostReader({ ctx, paths }) {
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
      const record = {
        url: `http://127.0.0.1:${port}`,
        token,
        pid: process.pid,
        host_instance_id: paths.hostInstanceId,
        started_at: new Date().toISOString(),
        version: 1,
      };
      try {
        atomicWriteJson(paths.hostReaderFile, record);
      } catch (error) {
        server.close();
        reject(error);
        return;
      }
      resolve({
        server,
        record,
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
