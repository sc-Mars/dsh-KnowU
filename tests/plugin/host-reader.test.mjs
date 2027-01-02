import assert from "node:assert/strict";
import fs from "node:fs";
import path from "node:path";
import test from "node:test";

import {
  extractTurnText,
  sliceCodepoints,
  startHostReader,
  resolveSessionEvents,
  MAX_SLICE_CODEPOINTS,
  HOST_READER_DESCRIPTOR_VERSION,
} from "../../plugin/lib/host-reader.mjs";
import { rmrf, tempDir } from "./helpers.mjs";

const FIXTURE = JSON.parse(
  fs.readFileSync(new URL("./fixtures/originals-vectors.json", import.meta.url), "utf8"),
);

function turnCase(name) {
  const item = FIXTURE.turn_cases.find((candidate) => candidate.name === name);
  assert.ok(item, `missing fixture turn case ${name}`);
  return item;
}

function descriptorPaths(dir, hostInstanceId = "dsh-test") {
  return {
    hostReaderFile: path.join(dir, "connect", "host-reader.json"),
    hostInstanceId,
  };
}

async function postSlice(base, token, body, { url = "/host-original/slice", method = "POST" } = {}) {
  const response = await fetch(`${base}${url}`, {
    method,
    headers: { "Content-Type": "application/json", Authorization: `Bearer ${token}` },
    body: method === "GET" ? undefined : JSON.stringify(body),
  });
  let payload = null;
  try { payload = await response.json(); } catch { /* non-JSON */ }
  return { status: response.status, payload };
}

test("extractTurnText reuses the shared genuine-user filter and matches indexer fixture text", () => {
  for (const item of FIXTURE.turn_cases) {
    for (const turn of item.expected_turns) {
      assert.equal(extractTurnText(item.events, turn.turn), turn.text, `${item.name} turn ${turn.turn}`);
      assert.equal(extractTurnText(item.events, Number(turn.turn)), turn.text, `${item.name} numeric turn`);
    }
  }
  const emptyExcluded = turnCase("empty_text_and_non_text_blocks_no_pointer");
  assert.equal(extractTurnText(emptyExcluded.events, 2), "");
  assert.equal(extractTurnText(emptyExcluded.events, 3), "");

  const replaceCase = turnCase("replace_object_and_unknown_surface_excluded");
  assert.equal(extractTurnText(replaceCase.events, 6), "真实保留");

  const legacy = turnCase("legacy_no_surface_op_and_legacy_envelope_included");
  assert.equal(extractTurnText(legacy.events, "4"), "旧事件直接形状\n旧事件包装形状");
  assert.equal(extractTurnText(legacy.events, 5), "无事件时间回退 turn/start");
  assert.throws(() => extractTurnText(legacy.events, 99), (error) => error.code === "reference_pointer_not_found");
  assert.throws(() => extractTurnText(legacy.events, "abc"), (error) => error.code === "reference_pointer_not_found");
  assert.throws(() => extractTurnText(legacy.events, 4.5), (error) => error.code === "reference_pointer_not_found");
  assert.throws(() => extractTurnText(legacy.events, ""), (error) => error.code === "reference_pointer_not_found");
  assert.throws(() => extractTurnText(legacy.events, null), (error) => error.code === "reference_pointer_not_found");
  assert.throws(() => extractTurnText(legacy.events, false), (error) => error.code === "reference_pointer_not_found");

  const twoTurns = turnCase("two_turns_in_order");
  assert.equal(extractTurnText(twoTurns.events, 9), "第9轮-甲\n第9轮-乙\n第9轮-丙");
  assert.equal(extractTurnText(twoTurns.events, 11), "");
});

test("sliceCodepoints matches shared slices and enforces the 8192 code-point cap", () => {
  assert.equal(MAX_SLICE_CODEPOINTS, 8192);
  assert.equal(FIXTURE.MAX_SLICE_CODEPOINTS, 8192);
  for (const item of FIXTURE.slice_cases) {
    assert.equal(sliceCodepoints(item.text, item.start, item.end), item.expected, item.name);
  }
  for (const item of FIXTURE.slice_error_cases) {
    assert.throws(() => sliceCodepoints(item.text, item.start, item.end),
      (error) => error.code === item.expected_error, item.name);
  }
  const emoji = "😀".repeat(8200);
  const maximum = sliceCodepoints(emoji, 0, 8192);
  assert.equal(Array.from(maximum).length, 8192);
  assert.equal(maximum, "😀".repeat(8192));
  assert.throws(() => sliceCodepoints(emoji, 0, 8193), (error) => error.code === "reference_pointer_out_of_range");
  assert.throws(() => sliceCodepoints(emoji, 1, 8194), (error) => error.code === "reference_pointer_out_of_range");
  assert.throws(() => sliceCodepoints(emoji, 0, 8200), (error) => error.code === "reference_pointer_out_of_range");
  assert.throws(() => sliceCodepoints("abc", 0.5, 2), (error) => error.code === "reference_pointer_out_of_range");
  assert.throws(() => sliceCodepoints("abc", 0, 4), (error) => error.code === "reference_pointer_out_of_range");
  assert.throws(() => sliceCodepoints("abc", 2, 2), (error) => error.code === "reference_pointer_out_of_range");
  assert.throws(() => sliceCodepoints("x".repeat(100), 0, 8192), (error) => error.code === "reference_pointer_out_of_range");
});

test("resolveSessionEvents prefers live session snapshots and falls back to persisted sessionData", async () => {
  const liveEvents = turnCase("multi_block_multi_message_seq_order").events;
  const persistedEvents = turnCase("replace_object_and_unknown_surface_excluded").events;
  const openCalls = [];

  const ctx = {
    sessions: {
      get(id) {
        return id === "live" ? { snapshotEvents: () => liveEvents } : undefined;
      },
    },
    sessionData: {
      async open(id, options) {
        openCalls.push([id, options]);
        if (id === "missing") {
          throw Object.assign(new Error("not found"), { code: "SESSION_NOT_FOUND" });
        }
        return { snapshotEvents: () => persistedEvents };
      },
    },
  };
  assert.equal(await resolveSessionEvents(ctx, "live"), liveEvents);
  assert.deepEqual(openCalls, [], "persisted open must not run when a live snapshot exists");
  assert.equal(await resolveSessionEvents(ctx, "persisted"), persistedEvents);
  assert.deepEqual(openCalls, [["persisted", { mode: "read" }]]);

  // Cordis-style ctx.get("sessions") works as well.
  const viaGet = {
    get(name) {
      if (name === "sessions") {
        return { get: (id) => (id === "live" ? { snapshotEvents: () => liveEvents } : undefined) };
      }
      if (name === "sessionData") {
        return { open: async () => { throw new Error("sessionData.open should not be called"); } };
      }
      return undefined;
    },
  };
  assert.equal(await resolveSessionEvents(viaGet, "live"), liveEvents);

  // Persisted data exposing only async readEvents() is also supported.
  const viaReadEvents = {
    get(name) {
      if (name !== "sessionData") return undefined;
      return {
        async open(id, options) {
          openCalls.push([id, options]);
          return { async readEvents() { return persistedEvents; } };
        },
      };
    },
  };
  assert.equal(await resolveSessionEvents(viaReadEvents, "persisted-read"), persistedEvents);

  // A failing live snapshot falls back to persisted data.
  const brokenLive = {
    sessions: { get: () => ({ snapshotEvents() { throw new Error("boom"); } }) },
    sessionData: { async open() { return { snapshotEvents: () => persistedEvents }; } },
  };
  assert.equal(await resolveSessionEvents(brokenLive, "live"), persistedEvents);

  await assert.rejects(() => resolveSessionEvents(ctx, "missing"),
    (error) => error.code === "reference_pointer_not_found");
  await assert.rejects(() => resolveSessionEvents({ get: () => undefined }, "x"),
    (error) => error.code === "reference_host_unavailable");
  await assert.rejects(() => resolveSessionEvents({}, ""),
    (error) => error.code === "reference_pointer_not_found");
});

test("startHostReader publishes descriptor v2 closed by default and setOriginalsState advances generation atomically", async () => {
  const dir = tempDir("knowu-hostreader-");
  const paths = descriptorPaths(dir, "dsh-test-instance");
  const descriptor = paths.hostReaderFile;
  const events = turnCase("multi_block_multi_message_seq_order").events;
  const fakeCtx = {
    get(name) {
      if (name !== "sessionData") return undefined;
      return { async open() { return { snapshotEvents: () => events }; } };
    },
  };
  const handle = await startHostReader({ ctx: fakeCtx, paths });
  try {
    const raw = fs.readFileSync(descriptor, "utf8");
    const record = JSON.parse(raw);
    assert.equal(record.version, 2);
    assert.equal(HOST_READER_DESCRIPTOR_VERSION, 2);
    assert.match(record.url, /^http:\/\/127\.0\.0\.1:\d+$/);
    assert.match(record.token, /^[0-9a-f]{48}$/);
    assert.equal(record.pid, process.pid);
    assert.equal(record.host_instance_id, "dsh-test-instance");
    assert.equal(Number.isNaN(Date.parse(record.started_at)), false);
    assert.deepEqual(record.originals, {
      enabled: false,
      generation: 0,
      cause: "migration_pending",
      updated_at: record.started_at,
    });
    assert.deepEqual(handle.record, record);
    assert.equal(raw.includes("第一行"), false, "descriptor must not contain original text");
    assert.deepEqual(fs.readdirSync(path.dirname(descriptor)), ["host-reader.json"]);
    if (process.platform !== "win32") {
      assert.equal(fs.statSync(descriptor).mode & 0o777, 0o600);
    }

    const first = handle.setOriginalsState({ enabled: true, cause: "default" });
    assert.equal(first.enabled, true);
    assert.equal(first.generation, 1);
    assert.equal(first.cause, "default");
    const afterFirst = JSON.parse(fs.readFileSync(descriptor, "utf8"));
    assert.deepEqual(afterFirst.originals, first);
    assert.equal(afterFirst.url, record.url);
    assert.equal(afterFirst.token, record.token);
    assert.equal(afterFirst.version, 2);
    assert.equal(afterFirst.started_at, record.started_at);
    assert.equal(afterFirst.host_instance_id, record.host_instance_id);
    assert.deepEqual(handle.record.originals, first);

    const second = handle.setOriginalsState({ enabled: true, cause: "user" });
    assert.equal(second.generation, 2, "same enabled state still advances generation");
    const third = handle.setOriginalsState({ enabled: false, cause: "disabled" });
    assert.equal(third.generation, 3);
    const fourth = handle.setOriginalsState({ enabled: false });
    assert.equal(fourth.generation, 4);
    assert.equal(fourth.cause, "disabled", "omitted cause keeps the previous cause");
    const fifth = handle.setOriginalsState({ enabled: true, cause: "user", generation: 1 });
    assert.equal(fifth.generation, 5, "caller generation cannot move the counter backwards");
    const sixth = handle.setOriginalsState({ enabled: true, cause: "user", generation: 20 });
    assert.equal(sixth.generation, 20);
    const seventh = handle.setOriginalsState({ enabled: false, cause: "disabled" });
    assert.equal(seventh.generation, 21);
    assert.deepEqual(JSON.parse(fs.readFileSync(descriptor, "utf8")).originals, seventh);
    assert.deepEqual(fs.readdirSync(path.dirname(descriptor)), ["host-reader.json"], "no temp leftovers after atomic writes");
    assert.equal(fs.readFileSync(descriptor, "utf8").includes("第一行"), false);

    const beforeInvalid = fs.readFileSync(descriptor, "utf8");
    assert.throws(() => handle.setOriginalsState({ enabled: "true" }), TypeError);
    assert.throws(() => handle.setOriginalsState({}), TypeError);
    assert.throws(() => handle.setOriginalsState(null), TypeError);
    assert.equal(fs.readFileSync(descriptor, "utf8"), beforeInvalid, "invalid set must not rewrite the descriptor");
    assert.equal(handle.setOriginalsState({ enabled: true, cause: "user" }).generation, 22);
  } finally {
    handle.close();
    assert.equal(fs.existsSync(descriptor), false);
    rmrf(dir);
  }
});

test("descriptor initial state fails closed and generation continues monotonically across restarts", async () => {
  const dir = tempDir("knowu-hostreader-");
  const paths = descriptorPaths(dir);
  const ctx = { get: () => undefined };

  let handle = await startHostReader({ ctx, paths, initialOriginals: { cause: "default" } });
  try {
    assert.equal(handle.record.originals.enabled, false, "missing enabled must not default open");
    assert.equal(handle.record.originals.generation, 0);
    assert.equal(handle.record.originals.cause, "default");
  } finally {
    handle.close();
  }
  assert.equal(fs.existsSync(paths.hostReaderFile), false);

  handle = await startHostReader({
    ctx,
    paths,
    initialOriginals: { enabled: "true", cause: "migration_pending" },
  });
  try {
    assert.equal(handle.record.originals.enabled, false, "non-boolean enabled fails closed");
  } finally {
    handle.close();
  }

  handle = await startHostReader({
    ctx,
    paths,
    initialOriginals: { enabled: false, cause: "migration_pending", generation: 3 },
  });
  assert.equal(handle.record.originals.generation, 3);
  assert.equal(handle.setOriginalsState({ enabled: true, cause: "user" }).generation, 4);
  const crashedDescriptor = JSON.parse(fs.readFileSync(paths.hostReaderFile, "utf8"));
  assert.equal(crashedDescriptor.originals.generation, 4);
  // Simulate a crash: stop the HTTP server but leave the descriptor on disk.
  await new Promise((resolve) => handle.server.close(resolve));
  handle = null;
  assert.equal(fs.existsSync(paths.hostReaderFile), true);

  const second = await startHostReader({ ctx, paths });
  try {
    assert.equal(second.record.originals.enabled, false);
    assert.equal(second.record.originals.cause, "migration_pending");
    assert.equal(second.record.originals.generation, 5, "shared descriptor generation continues monotonically");
    assert.notEqual(second.record.token, crashedDescriptor.token);
    assert.equal(second.setOriginalsState({ enabled: true, cause: "user" }).generation, 6);
    const descriptor = JSON.parse(fs.readFileSync(paths.hostReaderFile, "utf8"));
    assert.equal(descriptor.originals.generation, 6);
  } finally {
    second.close();
    rmrf(dir);
  }
});

test("host reader bridge serves authenticated codepoint slices from the live session without opening persisted data", async () => {
  const dir = tempDir("knowu-hostreader-");
  const paths = descriptorPaths(dir);
  const descriptor = paths.hostReaderFile;
  const events = turnCase("multi_block_multi_message_seq_order").events;
  let opens = 0;
  const fakeCtx = {
    get(name) {
      if (name !== "sessionData") return undefined;
      return {
        async open(sessionId) {
          opens += 1;
          if (sessionId === "unknown") {
            throw Object.assign(new Error("not found"), { code: "SESSION_NOT_FOUND" });
          }
          throw new Error("persisted open should not be used for a live session");
        },
      };
    },
    sessions: {
      get(id) {
        return id === "session-1" ? { snapshotEvents: () => events } : undefined;
      },
    },
  };
  const handle = await startHostReader({ ctx: fakeCtx, paths });
  try {
    const record = JSON.parse(fs.readFileSync(descriptor, "utf8"));
    assert.equal(record.originals.enabled, false, "default closed gate must not block explicit provenance readback");
    const base = handle.record.url;
    const pointer = { host: "dsh", session: "session-1", turn: "0", offset: { start: 4, end: 8 }, sha256: "x" };
    const ok = await postSlice(base, record.token, pointer);
    assert.equal(ok.status, 200);
    assert.deepEqual(ok.payload, { ok: true, text: "第二块🙂" });
    assert.equal(opens, 0, "live snapshot must be preferred");

    const unauthorized = await postSlice(base, "wrong", pointer);
    assert.equal(unauthorized.status, 401);
    assert.equal(unauthorized.payload.ok, false);
    assert.equal(unauthorized.payload.error.code, "reference_host_unavailable");

    const wrongPath = await postSlice(base, record.token, pointer, { url: "/host-original/unknown" });
    assert.equal(wrongPath.status, 404);
    assert.equal(wrongPath.payload.error.code, "reference_pointer_not_found");

    const getSlice = await postSlice(base, record.token, null, { method: "GET" });
    assert.equal(getSlice.status, 404);

    const unknownTurn = await postSlice(base, record.token, { ...pointer, turn: "99" });
    assert.equal(unknownTurn.payload.ok, false);
    assert.equal(unknownTurn.payload.error.code, "reference_pointer_not_found");

    const missingSession = await postSlice(base, record.token, { ...pointer, session: "unknown" });
    assert.equal(missingSession.payload.error.code, "reference_pointer_not_found");

    const outOfRange = await postSlice(base, record.token, { ...pointer, offset: { start: 0, end: 999 } });
    assert.equal(outOfRange.payload.ok, false);
    assert.equal(outOfRange.payload.error.code, "reference_pointer_out_of_range");

    const invalidOffset = await postSlice(base, record.token, { ...pointer, offset: { start: "4", end: 8 } });
    assert.equal(invalidOffset.payload.error.code, "reference_pointer_out_of_range");

    const badHost = await postSlice(base, record.token, { ...pointer, host: "other" });
    assert.equal(badHost.payload.error.code, "reference_pointer_not_found");

    const badJson = await fetch(`${base}/host-original/slice`, {
      method: "POST",
      headers: { "Content-Type": "application/json", Authorization: `Bearer ${record.token}` },
      body: "{not json",
    });
    assert.equal((await badJson.json()).error.code, "reference_pointer_not_found");
    assert.equal(opens, 1, "only the unknown session fell through to persisted open");
  } finally {
    handle.close();
    assert.equal(fs.existsSync(descriptor), false);
    rmrf(dir);
  }
});

test("host reader bridge filters replace/injected/assistant content and falls back to persisted session data", async () => {
  const dir = tempDir("knowu-hostreader-");
  const paths = descriptorPaths(dir);
  const descriptor = paths.hostReaderFile;
  const events = turnCase("replace_object_and_unknown_surface_excluded").events;
  const opens = [];
  const fakeCtx = {
    get(name) {
      if (name !== "sessionData") return undefined;
      return {
        async open(sessionId, options) {
          opens.push([sessionId, options]);
          if (sessionId !== "session-1") {
            throw Object.assign(new Error("not found"), { code: "SESSION_NOT_FOUND" });
          }
          return { snapshotEvents: () => events };
        },
      };
    },
  };
  const handle = await startHostReader({ ctx: fakeCtx, paths });
  try {
    const record = JSON.parse(fs.readFileSync(descriptor, "utf8"));
    const base = handle.record.url;
    const pointer = { host: "dsh", session: "session-1", turn: "6", offset: { start: 0, end: 4 }, sha256: "x" };
    const ok = await postSlice(base, record.token, pointer);
    assert.deepEqual(ok.payload, { ok: true, text: "真实保留" });
    assert.deepEqual(opens[0], ["session-1", { mode: "read" }]);

    // Rejected replace/injected/assistant text is not part of the turn readback.
    const tooLong = await postSlice(base, record.token, { ...pointer, offset: { start: 0, end: 10 } });
    assert.equal(tooLong.payload.error.code, "reference_pointer_out_of_range");

    const missing = await postSlice(base, record.token, { ...pointer, session: "unknown" });
    assert.equal(missing.payload.ok, false);
    assert.equal(missing.payload.error.code, "reference_pointer_not_found");
  } finally {
    handle.close();
    assert.equal(fs.existsSync(descriptor), false);
    rmrf(dir);
  }
});

test("host reader bridge enforces the 8192 code-point slice cap on active-session text", async () => {
  const dir = tempDir("knowu-hostreader-");
  const paths = descriptorPaths(dir);
  const descriptor = paths.hostReaderFile;
  const emojiText = "😀".repeat(8200);
  const events = [
    { type: "turn/start", seq: 0, time: 1798684800000, data: { turn: 0 } },
    {
      type: "user/message", seq: 1, time: 1798684801000, surfaceOp: "append",
      data: { id: "msg-big", role: "user", source: { kind: "user" }, content: [{ type: "text", text: emojiText }] },
    },
    { type: "turn/end", seq: 2, time: 1798684802000, data: { turn: 0, reason: "completed" } },
  ];
  const fakeCtx = {
    sessions: { get: (id) => (id === "big" ? { snapshotEvents: () => events } : undefined) },
  };
  const handle = await startHostReader({ ctx: fakeCtx, paths });
  try {
    const record = JSON.parse(fs.readFileSync(descriptor, "utf8"));
    const base = handle.record.url;
    const pointer = { host: "dsh", session: "big", turn: "0", offset: { start: 0, end: 8192 }, sha256: "x" };
    const ok = await postSlice(base, record.token, pointer);
    assert.equal(ok.payload.ok, true);
    assert.equal(Array.from(ok.payload.text).length, 8192);
    assert.equal(ok.payload.text, "😀".repeat(8192));

    for (const offset of [
      { start: 0, end: 8193 },
      { start: 1, end: 8194 },
      { start: 0, end: 8201 },
      { start: 5, end: 5 },
      { start: "0", end: 2 },
    ]) {
      const result = await postSlice(base, record.token, { ...pointer, offset });
      assert.equal(result.payload.ok, false, JSON.stringify(offset));
      assert.equal(result.payload.error.code, "reference_pointer_out_of_range", JSON.stringify(offset));
    }
    const raw = fs.readFileSync(descriptor, "utf8");
    assert.equal(raw.includes("😀"), false, "descriptor must not contain original text");
  } finally {
    handle.close();
    assert.equal(fs.existsSync(descriptor), false);
    rmrf(dir);
  }
});

test("host reader fails closed with reference_host_unavailable without sessions/sessionData", async () => {
  const dir = tempDir("knowu-hostreader-");
  const paths = descriptorPaths(dir);
  const handle = await startHostReader({ ctx: { get: () => undefined }, paths });
  try {
    const record = JSON.parse(fs.readFileSync(paths.hostReaderFile, "utf8"));
    const result = await postSlice(handle.record.url, record.token,
      { host: "dsh", session: "s", turn: 0, offset: { start: 0, end: 1 }, sha256: "x" });
    assert.equal(result.payload.ok, false);
    assert.equal(result.payload.error.code, "reference_host_unavailable");
  } finally {
    handle.close();
    rmrf(dir);
  }
});
