// DSH user-original extraction shared by the originals indexer (L-E) and the
// host readback bridge (host-reader.mjs).
//
// The sole source predicate is isGenuineUserAppendEvent():
//   user/message + message.role === "user" + message.source.kind === "user"
//   + append origin.
// Append origin: surfaceOp === "append" (current DSH) or surfaceOp === undefined
// (legacy committed events without the marker). Every other annotated value —
// including the replacement object {op:"replace",startSeq,endSeq} and unknown
// values — is excluded fail-closed. Assistant/tool/system/developer messages,
// plugin/runtime injections (source.kind !== "user") and non-text blocks never
// contribute text.
//
// Text is never normalized: text blocks in one message join with LF in content
// order, genuine user messages in one turn join with LF in seq order. Offsets
// are Unicode code points (not UTF-16 units), sha256 is over the exact slice's
// UTF-8 bytes. This module never stores originals; callers keep only pointers
// and derived data.
import crypto from "node:crypto";

export const DEFAULT_MAX_CHARS = 2000;

function fail(code, message) {
  const error = new Error(message);
  error.code = code;
  throw error;
}

function isWellFormed(text) {
  if (typeof text.isWellFormed === "function") return text.isWellFormed();
  // Fallback for runtimes without String.prototype.isWellFormed.
  return !/[\uD800-\uDBFF](?![\uDC00-\uDFFF])|(?<![\uD800-\uDBFF])[\uDC00-\uDFFF]/.test(text);
}

function assertWellFormedText(text) {
  if (!isWellFormed(text)) fail("originals_text_not_well_formed", "text 含孤立代理项，无法计算稳定的 UTF-8 sha256");
}

function sha256Utf8(text) {
  return crypto.createHash("sha256").update(text, "utf8").digest("hex");
}

// DSH 0.4.0-rc.1 `user/message` event data is the UserMessage itself
// ({role, source, content, id}). Older fixtures/records wrapped it as
// {message: UserMessage}; accept that legacy envelope without loosening any
// source/surface check below.
function messageOfEvent(event) {
  const data = event?.data;
  if (!data || typeof data !== "object") return null;
  if (typeof data.role === "string") return data;
  if (data.message && typeof data.message === "object") return data.message;
  return data;
}

export function isGenuineUserAppendEvent(event) {
  if (!event || typeof event !== "object") return false;
  if (event.type !== "user/message") return false;
  // Missing surfaceOp is the legacy compatible path; null/unknown/replace are not.
  if (event.surfaceOp !== undefined && event.surfaceOp !== "append") return false;
  const message = messageOfEvent(event);
  if (!message || typeof message !== "object") return false;
  if (message.role !== "user") return false;
  const source = message.source;
  if (!source || typeof source !== "object" || source.kind !== "user") return false;
  return true;
}

export function corePointLength(text) {
  if (typeof text !== "string") throw new TypeError("corePointLength: text 必须是字符串");
  return Array.from(text).length;
}

function textOfContent(content) {
  if (!Array.isArray(content)) return "";
  const texts = [];
  for (const block of content) {
    // Empty text blocks contribute nothing (no pointer for empty text, and no
    // spurious LF when an empty block sits beside a non-empty one).
    if (block && block.type === "text" && typeof block.text === "string" && block.text !== "") texts.push(block.text);
  }
  return texts.join("\n");
}

function canonicalTurnId(value) {
  let number;
  if (typeof value === "number") number = value;
  else if (typeof value === "string" && value.trim() !== "") number = Number(value);
  else return null;
  if (!Number.isFinite(number) || !Number.isInteger(number) || number < 0) return null;
  return String(number);
}

// Extract genuine user-original turns from a session event array.
//
// Returns an array of:
//   {
//     turn: string,            // canonical decimal string
//     ts: number | null,       // epoch seconds of the first included user message
//                              // (fallback: that turn's turn/start time); null if absent
//     text: string,            // canonical turn text (LF joins, no normalization)
//     messages: [{
//       seq: number | null,
//       message_id: string | null,
//       start: number,         // code-point offset in `text`, inclusive
//       end: number,           // code-point offset in `text`, exclusive
//       text: string,          // exact message text (text blocks joined by LF)
//     }],
//   }
//
// Turns are returned in first-appearance order; messages in seq order. Only
// turns that contain at least one genuine non-empty user text message appear.
// A turn is bounded by its turn/start..turn/end window (or the next turn/start);
// messages outside any turn window are ignored.
export function extractUserOriginalTurns(events) {
  if (!Array.isArray(events)) throw new TypeError("extractUserOriginalTurns: events 必须是数组");
  const buckets = new Map();
  let active = null;
  let activeStartTime = null;

  for (let index = 0; index < events.length; index += 1) {
    const event = events[index];
    if (!event || typeof event !== "object") continue;

    if (event.type === "turn/start") {
      active = canonicalTurnId(event.data?.turn);
      activeStartTime = active !== null && typeof event.time === "number" && Number.isFinite(event.time)
        ? event.time
        : null;
      if (active !== null && !buckets.has(active)) {
        buckets.set(active, { turn: active, startTime: activeStartTime, messages: [] });
      }
      continue;
    }
    if (event.type === "turn/end") {
      if (active !== null && canonicalTurnId(event.data?.turn) === active) {
        active = null;
        activeStartTime = null;
      }
      continue;
    }
    if (active === null || event.type !== "user/message") continue;
    if (!isGenuineUserAppendEvent(event)) continue;

    const message = messageOfEvent(event);
    const text = textOfContent(message?.content);
    if (text === "") continue; // empty text never produces a turn/fragment/pointer
    const bucket = buckets.get(active);
    if (!bucket) continue;
    bucket.messages.push({
      seq: typeof event.seq === "number" && Number.isFinite(event.seq) ? event.seq : null,
      index,
      message_id: typeof message?.id === "string" && message.id !== "" ? message.id : null,
      text,
      time: typeof event.time === "number" && Number.isFinite(event.time) ? event.time : null,
    });
  }

  const turns = [];
  for (const bucket of buckets.values()) {
    if (bucket.messages.length === 0) continue;
    const ordered = bucket.messages.slice().sort((left, right) => {
      const leftKey = left.seq !== null ? left.seq : left.index;
      const rightKey = right.seq !== null ? right.seq : right.index;
      if (leftKey !== rightKey) return leftKey - rightKey;
      return left.index - right.index;
    });

    let text = "";
    let position = 0;
    let ts = null;
    const messages = [];
    for (let i = 0; i < ordered.length; i += 1) {
      const item = ordered[i];
      if (ts === null && item.time !== null) ts = item.time / 1000;
      if (i > 0) {
        text += "\n";
        position += 1;
      }
      const start = position;
      text += item.text;
      position += corePointLength(item.text);
      messages.push({
        seq: item.seq,
        message_id: item.message_id,
        start,
        end: position,
        text: item.text,
      });
    }
    if (ts === null && bucket.startTime !== null) ts = bucket.startTime / 1000;
    turns.push({ turn: bucket.turn, ts, text, messages });
  }
  return turns;
}

// Split one turn's canonical text into pointer fragments without crossing a
// message boundary. Options:
//   messages?: Array<{start,end,message_id?,seq?}>  // Turn["messages"] spans
//   maxChars?: number (default 2000, >= 1)
//   preferNaturalBoundary?: boolean (default true)
//
// Without `messages` the whole turnText is treated as one block. With `messages`
// only those code-point spans are fragmented (the LF that joins two messages is
// not itself part of a fragment); offsets stay relative to the whole turnText.
// Natural-boundary splitting mirrors Python plan_reference_slice: when a window
// would be cut, the last LF inside the window is used only if its index > 0,
// and the cut keeps that LF.
export function buildTurnFragments(turnText, options = {}) {
  if (typeof turnText !== "string") throw new TypeError("buildTurnFragments: turnText 必须是字符串");
  assertWellFormedText(turnText);
  const opts = options && typeof options === "object" ? options : {};
  const maxChars = opts.maxChars === undefined ? DEFAULT_MAX_CHARS : opts.maxChars;
  if (!Number.isInteger(maxChars) || maxChars < 1) throw new RangeError("buildTurnFragments: maxChars 必须是 >=1 的整数");
  const preferNaturalBoundary = opts.preferNaturalBoundary !== false;
  const points = Array.from(turnText);
  const total = points.length;
  if (total === 0) return [];

  let spans;
  if (Array.isArray(opts.messages) && opts.messages.length > 0) {
    spans = opts.messages.map((message) => {
      if (!message || typeof message !== "object") throw new TypeError("buildTurnFragments: message span 必须是对象");
      const start = message.start;
      const end = message.end;
      if (!Number.isInteger(start) || start < 0 || !Number.isInteger(end) || end <= start || end > total) {
        throw new RangeError("buildTurnFragments: message span 必须是 turnText 内有效的码点半开区间");
      }
      return {
        start,
        end,
        message_id: typeof message.message_id === "string" && message.message_id !== "" ? message.message_id : null,
        seq: typeof message.seq === "number" && Number.isFinite(message.seq) ? message.seq : null,
      };
    });
    spans.sort((left, right) => left.start - right.start);
    for (let i = 1; i < spans.length; i += 1) {
      if (spans[i].start < spans[i - 1].end) {
        throw new RangeError("buildTurnFragments: message span 不能重叠");
      }
    }
  } else {
    spans = [{ start: 0, end: total, message_id: null, seq: null }];
  }

  const fragments = [];
  for (const span of spans) {
    let cursor = span.start;
    let part = 0;
    while (cursor < span.end) {
      const remaining = span.end - cursor;
      let take = Math.min(remaining, maxChars);
      if (remaining > maxChars && preferNaturalBoundary) {
        let boundary = -1;
        for (let k = maxChars - 1; k >= 0; k -= 1) {
          if (points[cursor + k] === "\n") { boundary = k; break; }
        }
        if (boundary > 0) take = boundary + 1;
      }
      const chunk = points.slice(cursor, cursor + take).join("");
      assertWellFormedText(chunk);
      fragments.push({
        offset: { start: cursor, end: cursor + take },
        sha256: sha256Utf8(chunk),
        message_id: span.message_id,
        seq: span.seq,
        part,
        text: chunk,
      });
      cursor += take;
      part += 1;
    }
  }
  return fragments;
}

function canonicalPointerTurn(turn) {
  if (typeof turn === "number") {
    if (!Number.isInteger(turn) || turn < 0) throw new TypeError("turn 必须是非负整数或规范十进制字符串");
    return String(turn);
  }
  if (typeof turn !== "string" || !/^(0|[1-9][0-9]*)$/.test(turn)) {
    throw new TypeError("turn 必须是规范十进制字符串（如 \"2\"），不接受前导零/小数/负数");
  }
  return turn;
}

// Map pointer fragments to OriginalPointer objects. The optional message_id /
// seq / part metadata is additive and never participates in ref_id.
export function digestTurnPointers(host, session, turn, fragments) {
  if (typeof host !== "string" || host.trim() === "") throw new TypeError("host 必须是非空字符串");
  if (typeof session !== "string" || session.trim() === "") throw new TypeError("session 必须是非空字符串");
  const turnId = canonicalPointerTurn(turn);
  if (!Array.isArray(fragments)) throw new TypeError("digestTurnPointers: fragments 必须是数组");
  return fragments.map((fragment) => {
    if (!fragment || typeof fragment !== "object") throw new TypeError("digestTurnPointers: fragment 必须是对象");
    const start = fragment.offset?.start;
    const end = fragment.offset?.end;
    if (!Number.isInteger(start) || start < 0 || !Number.isInteger(end) || end <= start) {
      throw new RangeError("digestTurnPointers: fragment.offset 必须是有效的码点半开区间");
    }
    let digest = fragment.sha256;
    if (typeof fragment.text === "string") {
      assertWellFormedText(fragment.text);
      const computed = sha256Utf8(fragment.text);
      if (typeof digest === "string" && digest !== computed) {
        fail("originals_fragment_hash_mismatch", "digestTurnPointers: fragment.sha256 与 text 不一致");
      }
      if (end - start !== corePointLength(fragment.text)) {
        fail("originals_fragment_range_mismatch", "digestTurnPointers: fragment.offset 跨度与 text 码点长度不一致");
      }
      digest = computed;
    }
    if (typeof digest !== "string" || !/^[0-9a-f]{64}$/.test(digest)) {
      throw new TypeError("digestTurnPointers: fragment.sha256 必须是 64 位小写 hex");
    }
    const pointer = {
      host,
      session,
      turn: turnId,
      offset: { start, end },
      sha256: digest,
    };
    if (typeof fragment.message_id === "string" && fragment.message_id !== "") pointer.message_id = fragment.message_id;
    if (typeof fragment.seq === "number" && Number.isFinite(fragment.seq)) pointer.seq = fragment.seq;
    pointer.part = Number.isInteger(fragment.part) && fragment.part >= 0 ? fragment.part : 0;
    return pointer;
  });
}

function canonicalJson(value) {
  if (value === null) return "null";
  const kind = typeof value;
  if (kind === "string" || kind === "boolean") return JSON.stringify(value);
  if (kind === "number") {
    if (!Number.isFinite(value)) throw new TypeError("canonicalJson: 不允许 NaN/Infinity");
    return JSON.stringify(value);
  }
  if (Array.isArray(value)) return `[${value.map((item) => canonicalJson(item)).join(",")}]`;
  if (kind === "object") {
    const keys = Object.keys(value).sort();
    return `{${keys.map((key) => `${JSON.stringify(key)}:${canonicalJson(value[key])}`).join(",")}}`;
  }
  throw new TypeError("canonicalJson: 不支持的值类型");
}

// Same algorithm as Python build_original_index_ref:
// "orig:v1:" + sha256(canonical_json(canonical five-field pointer))[:32].
// Canonical JSON = sorted keys, no insignificant whitespace, UTF-8, ensure_ascii=false.
export function buildOriginalRefId(pointer) {
  if (!pointer || typeof pointer !== "object") throw new TypeError("pointer 必须是对象");
  for (const key of ["host", "session", "turn"]) {
    const value = pointer[key];
    if (typeof value !== "string" || value.trim() === "") {
      throw new TypeError(`pointer.${key} 必须是非空字符串`);
    }
  }
  const offset = pointer.offset;
  if (!offset || typeof offset !== "object") throw new TypeError("pointer.offset 必须是对象");
  const start = offset.start;
  const end = offset.end;
  if (!Number.isInteger(start) || start < 0) throw new TypeError("pointer.offset.start 必须是 >=0 的整数");
  if (!Number.isInteger(end) || end <= start) throw new TypeError("pointer.offset.end 必须是 > start 的整数");
  if (typeof pointer.sha256 !== "string" || !/^[0-9a-f]{64}$/.test(pointer.sha256)) {
    throw new TypeError("pointer.sha256 必须是 64 位小写 hex");
  }
  const canonical = {
    host: pointer.host,
    session: pointer.session,
    turn: pointer.turn,
    offset: { start, end },
    sha256: pointer.sha256,
  };
  // Explicit key order is irrelevant because canonicalJson sorts keys; nested
  // offset keys sort to end,start exactly like Python sort_keys=True.
  const digest = sha256Utf8(canonicalJson(canonical));
  return `orig:v1:${digest.slice(0, 32)}`;
}
