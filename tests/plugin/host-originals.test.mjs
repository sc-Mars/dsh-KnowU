import assert from "node:assert/strict";
import crypto from "node:crypto";
import fs from "node:fs";
import test from "node:test";

import {
  isGenuineUserAppendEvent,
  extractUserOriginalTurns,
  buildTurnFragments,
  digestTurnPointers,
  buildOriginalRefId,
  corePointLength,
} from "../../plugin/lib/host-originals.mjs";

const FIXTURE = JSON.parse(
  fs.readFileSync(new URL("./fixtures/originals-vectors.json", import.meta.url), "utf8"),
);

function sha256(text) {
  return crypto.createHash("sha256").update(text, "utf8").digest("hex");
}

test("isGenuineUserAppendEvent matches the shared source-predicate matrix", () => {
  assert.equal(FIXTURE.event_cases.length, 16);
  for (const item of FIXTURE.event_cases) {
    assert.equal(isGenuineUserAppendEvent(item.event), item.expected, item.name);
  }
  for (const bad of [null, undefined, 42, "user/message", [], {}, { type: "user/message" },
    { type: "user/message", data: null },
    { type: "user/message", surfaceOp: "append", data: { role: "user", source: null } },
    { type: "user/message", surfaceOp: "append", data: { role: "user", source: { kind: "user" }, content: [] } },
  ]) {
    const expected = Boolean(bad && bad.type === "user/message" && bad.surfaceOp === "append"
      && bad.data?.role === "user" && bad.data?.source?.kind === "user");
    assert.equal(isGenuineUserAppendEvent(bad), expected);
  }
  // Old wrapped envelope still needs role/source/append provenance.
  assert.equal(isGenuineUserAppendEvent({
    type: "user/message",
    surfaceOp: "append",
    data: { message: { role: "user", source: { kind: "user" }, content: [{ type: "text", text: "旧包装" }] } },
  }), true);
  assert.equal(isGenuineUserAppendEvent({
    type: "user/message",
    surfaceOp: "append",
    data: { message: { role: "user", source: { kind: "plugin:dsh-knowu" }, content: [{ type: "text", text: "注入" }] } },
  }), false);
});

test("extractUserOriginalTurns matches shared turn fixtures (LF/seq/ts and exclusions)", () => {
  for (const item of FIXTURE.turn_cases) {
    const before = structuredClone(item.events);
    assert.deepEqual(extractUserOriginalTurns(item.events), item.expected_turns, item.name);
    assert.deepEqual(item.events, before, `${item.name} must not mutate input events`);
  }

  const seqCase = FIXTURE.turn_cases.find((item) => item.name === "multi_block_multi_message_seq_order");
  const [turn] = seqCase.expected_turns;
  assert.equal(turn.turn, "0");
  assert.equal(turn.text, "第一行\n第二块🙂\n最后一条");
  assert.equal(turn.ts, 1798684803); // first message in seq order, epoch ms -> seconds
  assert.deepEqual(turn.messages.map((m) => [m.seq, m.message_id, m.start, m.end]), [
    [3, "msg-a", 0, 8],
    [5, "msg-b", 9, 13],
  ]);

  const emptyCase = FIXTURE.turn_cases.find((item) => item.name === "empty_text_and_non_text_blocks_no_pointer");
  assert.deepEqual(emptyCase.expected_turns, []);

  const replaceCase = FIXTURE.turn_cases.find((item) => item.name === "replace_object_and_unknown_surface_excluded");
  assert.deepEqual(replaceCase.expected_turns.map((t) => t.text), ["真实保留"]);

  const legacyCase = FIXTURE.turn_cases.find((item) => item.name === "legacy_no_surface_op_and_legacy_envelope_included");
  assert.deepEqual(legacyCase.expected_turns.map((t) => t.turn), ["4", "5"]);
  assert.equal(legacyCase.expected_turns[0].text, "旧事件直接形状\n旧事件包装形状");
  assert.equal(legacyCase.expected_turns[1].ts, 1798684804); // no message time -> turn/start time

  const twoTurns = FIXTURE.turn_cases.find((item) => item.name === "two_turns_in_order");
  assert.deepEqual(twoTurns.expected_turns.map((t) => t.turn), ["8", "9"]);
  assert.deepEqual(twoTurns.expected_turns.map((t) => t.text), [
    "第8轮",
    "第9轮-甲\n第9轮-乙\n第9轮-丙",
  ]);
});

test("extractUserOriginalTurns ignores events outside turn windows and empty text", () => {
  const user = (seq, content, extra = {}) => ({
    type: "user/message",
    seq,
    time: 1798684800000 + seq * 1000,
    surfaceOp: "append",
    data: { id: `m-${seq}`, role: "user", source: { kind: "user" }, content },
    ...extra,
  });
  const events = [
    user(0, [{ type: "text", text: "turn 之前" }]),
    { type: "turn/start", seq: 1, time: 1798684801000, data: { turn: 1 } },
    user(2, [{ type: "text", text: "纳入" }]),
    user(3, [{ type: "text", text: "" }, { type: "text", text: "" }]),
    user(4, [{ type: "reasoning", text: "推理" }, { type: "image", data: "x" }]),
    { type: "turn/end", seq: 5, time: 1798684805000, data: { turn: 1, reason: "completed" } },
    user(6, [{ type: "text", text: "turn 结束之后" }]),
    { type: "turn/start", seq: 7, time: 1798684807000, data: { turn: 2 } },
    user(8, [{ type: "text", text: "新 turn" }]),
    { type: "turn/end", seq: 9, time: 1798684809000, data: { turn: 2, reason: "completed" } },
  ];
  const turns = extractUserOriginalTurns(events);
  assert.deepEqual(turns.map((item) => [item.turn, item.text, item.ts]), [
    ["1", "纳入", 1798684802],
    ["2", "新 turn", 1798684808],
  ]);
  assert.deepEqual(extractUserOriginalTurns([]), []);
  assert.throws(() => extractUserOriginalTurns(null), TypeError);
  assert.throws(() => extractUserOriginalTurns("events"), TypeError);
});

test("fragments, pointers and ref_ids match the shared codepoint/sha/UTF-8 vectors", () => {
  let total = 0;
  for (const item of FIXTURE.fragment_cases) {
    const fragments = buildTurnFragments(item.turnText, item.options);
    assert.equal(fragments.length, item.expected.length, item.name);
    const pointers = digestTurnPointers(item.host, item.session, item.turn, fragments);
    assert.equal(pointers.length, item.expected.length, item.name);
    for (let i = 0; i < fragments.length; i += 1) {
      const got = fragments[i];
      const want = item.expected[i];
      const label = `${item.name}[${i}]`;
      assert.deepEqual({
        offset: got.offset, sha256: got.sha256, message_id: got.message_id,
        seq: got.seq, part: got.part, text: got.text,
      }, {
        offset: want.offset, sha256: want.sha256, message_id: want.message_id,
        seq: want.seq, part: want.part, text: want.text,
      }, label);
      const expectedSha = sha256(want.text);
      assert.equal(want.sha256, expectedSha, `${label} fixture sha`);
      assert.equal(got.sha256, expectedSha, `${label} computed sha`);
      assert.equal(Array.from(want.text).length, want.offset.end - want.offset.start, `${label} codepoint span`);
      assert.equal(Array.from(item.turnText).slice(want.offset.start, want.offset.end).join(""), want.text, `${label} exact slice`);
      assert.deepEqual(pointers[i], want.pointer, `${label} pointer`);
      assert.equal(Object.hasOwn(pointers[i], "text"), false, `${label} pointer must not carry text`);
      assert.equal(buildOriginalRefId(pointers[i]), want.ref_id, `${label} ref_id`);
      assert.equal(buildOriginalRefId(want.pointer), want.ref_id, `${label} fixture ref_id`);
      total += 1;
    }
  }
  assert.equal(total, 25);

  const zh = FIXTURE.fragment_cases.find((item) => item.name === "zh_emoji_combining_crlf_single_block");
  assert.equal(zh.turnText.length > Array.from(zh.turnText).length, true, "UTF-16 and code point lengths differ");
  assert.deepEqual(zh.expected[0].offset, { start: 0, end: 11 });
  assert.equal(Array.from(zh.turnText).length, 11);
  assert.equal(zh.expected[0].message_id, null);
  assert.equal(zh.expected[0].seq, null);
  assert.equal(Object.hasOwn(zh.expected[0].pointer, "message_id"), false);
  assert.equal(Object.hasOwn(zh.expected[0].pointer, "seq"), false);

  const multi = FIXTURE.fragment_cases.find((item) => item.name === "multi_messages_no_cross_boundary");
  assert.deepEqual(multi.expected.map((f) => f.offset), [{ start: 0, end: 5 }, { start: 6, end: 9 }]);
  assert.equal(multi.expected[0].message_id, "m1");
  assert.equal(multi.expected[1].seq, 6);
});

test("ref_id depends only on the canonical five pointer fields", () => {
  const { base_pointer: base, base_ref_id: baseRef, independence_variants: independent, sensitive_variants: sensitive } = FIXTURE.ref_id;
  assert.match(baseRef, /^orig:v1:[0-9a-f]{32}$/);
  assert.equal(buildOriginalRefId(base), baseRef);
  assert.equal(buildOriginalRefId({
    ...base, message_id: "m-1", seq: 5, part: 0, ts: 1798684800.25, scene_id: "scene-x",
  }), baseRef);
  assert.equal(independent.length, 3);
  for (const variant of independent) {
    assert.equal(variant.expected_ref_id, baseRef);
    assert.equal(buildOriginalRefId(variant.pointer), variant.expected_ref_id);
  }
  assert.equal(sensitive.length, 5);
  for (const variant of sensitive) {
    assert.notEqual(variant.expected_ref_id, baseRef, variant.reason);
    assert.equal(buildOriginalRefId(variant.pointer), variant.expected_ref_id, variant.reason);
  }
});

test("fragments preserve exact text and never cross message boundaries", () => {
  const natural = FIXTURE.fragment_cases.find((item) => item.name === "natural_boundary_true_vs_false");
  const raw = FIXTURE.fragment_cases.find((item) => item.name === "prefer_natural_boundary_false");
  assert.deepEqual(buildTurnFragments(natural.turnText, natural.options).map((f) => f.text), ["AA\n", "BBBBB", "B"]);
  assert.deepEqual(buildTurnFragments(raw.turnText, raw.options).map((f) => f.text), ["AA\nBB", "BBBB"]);

  const crlf = buildTurnFragments("a\r\nb", { maxChars: 2000, preferNaturalBoundary: true });
  assert.equal(crlf.length, 1);
  assert.equal(crlf[0].text, "a\r\nb");
  assert.equal(crlf[0].sha256, sha256("a\r\nb"));
  assert.notEqual(crlf[0].sha256, sha256("a\nb"));

  const combined = buildTurnFragments("e\u0301", { maxChars: 2000 });
  assert.equal(combined[0].offset.end - combined[0].offset.start, 2);
  assert.equal(combined[0].sha256, sha256("e\u0301"));
  assert.notEqual(combined[0].sha256, sha256("\u00e9"));

  const multi = FIXTURE.fragment_cases.find((item) => item.name === "multiple_messages_each_split");
  for (const fragment of buildTurnFragments(multi.turnText, multi.options)) {
    const span = multi.options.messages.find((m) => fragment.offset.start >= m.start && fragment.offset.end <= m.end);
    assert.ok(span, "every fragment must stay inside one message span");
  }
});

test("buildTurnFragments rejects lone surrogates and invalid options", () => {
  assert.throws(() => buildTurnFragments("x\ud800"), (error) => error.code === "originals_text_not_well_formed");
  assert.throws(() => buildTurnFragments("x\udc00y"), (error) => error.code === "originals_text_not_well_formed");
  assert.throws(() => buildTurnFragments(123), TypeError);
  assert.throws(() => buildTurnFragments("abc", { maxChars: 0 }), RangeError);
  assert.throws(() => buildTurnFragments("abc", { maxChars: 1.5 }), RangeError);
  assert.throws(() => buildTurnFragments("abc", { maxChars: "2" }), RangeError);
  assert.throws(() => buildTurnFragments("abcdef", { messages: [{ start: 0, end: 4 }, { start: 3, end: 6 }] }), RangeError);
  assert.throws(() => buildTurnFragments("abc", { messages: [{ start: 0, end: 4 }] }), RangeError);
  assert.throws(() => buildTurnFragments("abc", { messages: [{ start: 2, end: 2 }] }), RangeError);
  assert.throws(() => buildTurnFragments("abc", { messages: [{ start: -1, end: 2 }] }), RangeError);
  assert.equal(buildTurnFragments("abc", { messages: [] }).length, 1);
  assert.equal(buildTurnFragments("abc", { messages: [] })[0].text, "abc");
  assert.deepEqual(buildTurnFragments("", {}), []);
});

test("digestTurnPointers validates turn/offset/sha and strips text", () => {
  const fragment = { offset: { start: 0, end: 2 }, sha256: sha256("ab"), message_id: "m", seq: 3, part: 0, text: "ab" };
  const pointers = digestTurnPointers("dsh", "sess", "1", [fragment]);
  assert.deepEqual(pointers, [{
    host: "dsh", session: "sess", turn: "1", offset: { start: 0, end: 2 },
    sha256: sha256("ab"), message_id: "m", seq: 3, part: 0,
  }]);
  assert.equal(Object.hasOwn(pointers[0], "text"), false);
  assert.equal(digestTurnPointers("dsh", "sess", 1, [fragment])[0].turn, "1");
  for (const badTurn of ["01", "1.0", "-1", "abc", "", null, 1.5, -2]) {
    assert.throws(() => digestTurnPointers("dsh", "sess", badTurn, [fragment]));
  }
  assert.throws(() => digestTurnPointers("", "sess", "1", [fragment]), TypeError);
  assert.throws(() => digestTurnPointers("dsh", "   ", "1", [fragment]), TypeError);
  assert.throws(() => digestTurnPointers("dsh", "sess", "1", null), TypeError);
  assert.throws(() => digestTurnPointers("dsh", "sess", "1", [{ offset: { start: 1, end: 1 }, sha256: sha256("ab") }]), RangeError);
  assert.throws(() => digestTurnPointers("dsh", "sess", "1", [{ offset: { start: 0, end: 2 }, sha256: "XYZ" }]), TypeError);
  assert.throws(() => digestTurnPointers("dsh", "sess", "1", [{ offset: { start: 0, end: 2 }, sha256: sha256("zz"), text: "ab" }]),
    (error) => error.code === "originals_fragment_hash_mismatch");
  assert.throws(() => digestTurnPointers("dsh", "sess", "1", [{ offset: { start: 0, end: 3 }, text: "ab" }]),
    (error) => error.code === "originals_fragment_range_mismatch");
  assert.equal(digestTurnPointers("dsh", "sess", "1", [{ offset: { start: 0, end: 2 }, sha256: sha256("ab"), part: 1 }])[0].part, 1);
  assert.equal(digestTurnPointers("dsh", "sess", "1", [{ offset: { start: 0, end: 2 }, text: "ab" }])[0].sha256, sha256("ab"));
});

test("corePointLength counts Unicode code points, not UTF-16 units", () => {
  assert.equal(corePointLength("中文🙂"), 3);
  assert.equal("中文🙂".length, 4);
  assert.equal(corePointLength("e\u0301"), 2);
  assert.equal(corePointLength("\r\n"), 2);
  assert.equal(corePointLength(""), 0);
  assert.equal(corePointLength("😀😀"), 2);
  assert.throws(() => corePointLength(null), TypeError);
  assert.throws(() => corePointLength(123), TypeError);
});

test("buildOriginalRefId validates the canonical pointer and ignores extra metadata", () => {
  const base = FIXTURE.ref_id.base_pointer;
  assert.equal(buildOriginalRefId({ ...base, seq: 1, message_id: "x", part: 2, ts: 3 }), FIXTURE.ref_id.base_ref_id);
  assert.match(buildOriginalRefId(base), /^orig:v1:[0-9a-f]{32}$/);
  const mutations = [
    (p) => ({ ...p, sha256: p.sha256.toUpperCase() }),
    (p) => ({ ...p, sha256: p.sha256.slice(0, 63) }),
    (p) => ({ ...p, offset: { start: 2, end: 2 } }),
    (p) => ({ ...p, offset: { start: -1, end: 2 } }),
    (p) => ({ ...p, offset: { start: 0.5, end: 2 } }),
    (p) => ({ ...p, offset: null }),
    (p) => ({ ...p, host: "" }),
    (p) => ({ ...p, session: "  " }),
    (p) => ({ ...p, turn: "" }),
    (p) => ({ ...p, turn: 1 }),
  ];
  for (const mutate of mutations) {
    assert.throws(() => buildOriginalRefId(mutate(base)));
  }
  assert.throws(() => buildOriginalRefId(null), TypeError);
  assert.throws(() => buildOriginalRefId("pointer"), TypeError);
});
