import assert from "node:assert/strict";
import fs from "node:fs";
import path from "node:path";
import test from "node:test";

import { extractTurnText, sliceCodepoints, startHostReader } from "../../plugin/lib/host-reader.mjs";
import { rmrf, tempDir } from "./helpers.mjs";

const EVENTS = [
  { type: "turn/start", seq: 0, data: { turn: 0 } },
  { type: "user/message", seq: 1, data: { message: { role: "user", content: [{ type: "text", text: "第一轮问题：你好🙂" }] } } },
  { type: "assistant/message", seq: 2, data: { message: { role: "assistant", content: [{ type: "text", text: "回答不应进入用户原文" }] } } },
  { type: "turn/end", seq: 3, data: { turn: 0 } },
  { type: "turn/start", seq: 4, data: { turn: 1 } },
  { type: "user/message", seq: 5, data: { message: { role: "user", content: [{ type: "text", text: "甲" }, { type: "text", text: "乙😀丙" }] } } },
  { type: "user/message", seq: 6, data: { message: { role: "user", content: [{ type: "text", text: "第二条" }] } } },
  { type: "assistant/message", seq: 7, data: { message: { role: "assistant", content: [{ type: "text", text: "回答" }] } } },
  { type: "turn/end", seq: 8, data: { turn: 1 } },
];

test("extractTurnText joins user-message text blocks by LF in seq order (codepoints)", () => {
  assert.equal(extractTurnText(EVENTS, 0), "第一轮问题：你好🙂");
  assert.equal(extractTurnText(EVENTS, "1"), "甲\n乙😀丙\n第二条");
  assert.throws(() => extractTurnText(EVENTS, 9), (error) => error.code === "reference_pointer_not_found");
  const text = extractTurnText(EVENTS, 1);
  const points = Array.from(text);
  assert.equal(sliceCodepoints(text, 0, 1), "甲");
  assert.equal(points[2], "乙");
  assert.equal(points[3], "😀");
  assert.equal(sliceCodepoints(text, 2, 5), "乙😀丙");
  assert.throws(() => sliceCodepoints(text, 0, points.length + 1), (error) => error.code === "reference_pointer_out_of_range");
  assert.throws(() => sliceCodepoints(text, 3, 3), (error) => error.code === "reference_pointer_out_of_range");
  assert.throws(() => sliceCodepoints(text, -1, 2), (error) => error.code === "reference_pointer_out_of_range");
});

test("host reader bridge serves authenticated codepoint slices from ctx.sessionData", async () => {
  const dir = tempDir("knowu-hostreader-");
  const descriptor = path.join(dir, "connect", "host-reader.json");
  const paths = { hostReaderFile: descriptor, hostInstanceId: "dsh-test" };
  const opens = [];
  const fakeCtx = {
    get(name) {
      if (name !== "sessionData") return undefined;
      return {
        async open(sessionId, options) {
          opens.push([sessionId, options]);
          if (sessionId !== "session-1") throw Object.assign(new Error("not found"), { code: "SESSION_NOT_FOUND" });
          return { async readEvents() { return EVENTS; } };
        },
      };
    },
  };
  const handle = await startHostReader({ ctx: fakeCtx, paths });
  try {
    const record = JSON.parse(fs.readFileSync(descriptor, "utf8"));
    assert.equal(record.url, handle.record.url);
    assert.match(record.url, /^http:\/\/127\.0\.0\.1:\d+$/);
    const end = handle.record.url.length;
    const base = handle.record.url;
    const text = extractTurnText(EVENTS, 1);
    const sliceEnd = Array.from(text).indexOf("😀") + 1;
    const pointer = { host: "dsh", session: "session-1", turn: "1", offset: { start: 0, end: sliceEnd }, sha256: "x" };
    const ok = await fetch(`${base}/host-original/slice`, {
      method: "POST",
      headers: { "Content-Type": "application/json", Authorization: `Bearer ${record.token}` },
      body: JSON.stringify(pointer),
    });
    assert.equal(ok.status, 200);
    const okPayload = await ok.json();
    assert.equal(okPayload.ok, true);
    assert.equal(okPayload.text, "甲\n乙😀");
    assert.deepEqual(opens[0], ["session-1", { mode: "read" }]);

    const unauthorized = await fetch(`${base}/host-original/slice`, {
      method: "POST", headers: { "Content-Type": "application/json", Authorization: "Bearer wrong" }, body: JSON.stringify(pointer),
    });
    assert.equal(unauthorized.status, 401);

    const missing = await fetch(`${base}/host-original/slice`, {
      method: "POST",
      headers: { "Content-Type": "application/json", Authorization: `Bearer ${record.token}` },
      body: JSON.stringify({ ...pointer, session: "unknown" }),
    });
    assert.deepEqual((await missing.json()).error.code, "reference_pointer_not_found");

    const outOfRange = await fetch(`${base}/host-original/slice`, {
      method: "POST",
      headers: { "Content-Type": "application/json", Authorization: `Bearer ${record.token}` },
      body: JSON.stringify({ ...pointer, offset: { start: 0, end: 999 } }),
    });
    assert.equal((await outOfRange.json()).error.code, "reference_pointer_out_of_range");
  } finally {
    handle.close();
    assert.equal(fs.existsSync(descriptor), false);
    rmrf(dir);
  }
});

test("host reader fails closed with reference_host_unavailable without sessionData", async () => {
  const dir = tempDir("knowu-hostreader-");
  const paths = { hostReaderFile: path.join(dir, "connect", "host-reader.json"), hostInstanceId: "dsh-test" };
  const handle = await startHostReader({ ctx: { get: () => undefined }, paths });
  try {
    const record = JSON.parse(fs.readFileSync(paths.hostReaderFile, "utf8"));
    const response = await fetch(`${record.url}/host-original/slice`, {
      method: "POST",
      headers: { "Content-Type": "application/json", Authorization: `Bearer ${record.token}` },
      body: JSON.stringify({ host: "dsh", session: "s", turn: 0, offset: { start: 0, end: 1 }, sha256: "x" }),
    });
    const payload = await response.json();
    assert.equal(payload.ok, false);
    assert.equal(payload.error.code, "reference_host_unavailable");
  } finally {
    handle.close();
    rmrf(dir);
  }
});
