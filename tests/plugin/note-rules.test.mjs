import assert from "node:assert/strict";
import crypto from "node:crypto";
import fs from "node:fs";
import path from "node:path";
import test from "node:test";

import { createParams } from "../../plugin/lib/params.mjs";
import { runManagedOperation } from "../../plugin/lib/managed-block.mjs";
import { callerFromExec, encodeCallerContext } from "../../plugin/lib/caller-context.mjs";
import {
  NOTE_TAKING_DEFAULTS,
  STABLE_CORE_TEXT,
  renderManagedBlock,
  renderNoteTakingRules,
  renderStableCore,
} from "../../plugin/generated/stable-core.mjs";
import { rmrf, tempDir, writeFile } from "./helpers.mjs";

const SHA = (text) => crypto.createHash("sha256").update(Buffer.from(text, "utf8")).digest("hex");

function paramsWith(root, name, overrides) {
  const file = path.join(root, `${name}.json`);
  writeFile(file, JSON.stringify({ schema_version: 1, overrides }));
  return createParams({ overridesFile: file });
}

test("generated note-taking renderer is deterministic and parameter-driven", () => {
  const defaults = createParams({ overridesFile: null });
  assert.equal(renderStableCore(defaults, { silent: true }), STABLE_CORE_TEXT);
  assert.equal(SHA(renderStableCore(defaults, { silent: true })), SHA(STABLE_CORE_TEXT));
  assert.equal(renderStableCore(defaults, { silent: true }), renderStableCore(defaults, { silent: true }));
  assert.match(STABLE_CORE_TEXT, /rule_version=1/);
  assert.match(STABLE_CORE_TEXT, /template=note-rules-v1/);
  assert.match(STABLE_CORE_TEXT, /最新用户消息/);
  assert.doesNotMatch(STABLE_CORE_TEXT, /时间线任务计划|跨步骤、跨压缩后仍需遵守/);
  assert.deepEqual(NOTE_TAKING_DEFAULTS["note_taking.scope"], [
    "preferences", "rules", "facts", "decisions", "pitfalls", "task_context", "feedback",
  ]);

  const dir = tempDir("knowu-note-rules-");
  try {
    const high = paramsWith(dir, "high", {
      "note_taking.proactivity": "high",
      "note_taking.max_writes_per_turn": 7,
      "note_taking.scope": ["preferences", "facts"],
      "note_taking.require_source": false,
      "note_taking.min_confidence": 0.75,
      "note_taking.rule_version": 4,
    });
    const first = renderStableCore(high, { silent: true });
    const second = renderStableCore(high, { silent: true });
    assert.notEqual(first, STABLE_CORE_TEXT);
    assert.equal(first, second);
    for (const token of ["rule_version=4", "proactivity=high", "每轮≤7条", "scope：偏好、事实", "require_source=false", "min_confidence=0.75"]) {
      assert.ok(first.includes(token), token);
    }
    assert.equal(renderManagedBlock(high, { silent: true }).includes(first), true);
  } finally {
    rmrf(dir);
  }
});

test("enabled=false omits note rules and render failure falls back with warning", () => {
  const dir = tempDir("knowu-note-rules-off-");
  try {
    const off = paramsWith(dir, "off", { "note_taking.enabled": false });
    assert.equal(renderStableCore(off, { silent: true }).includes("主动记笔记"), false);
    const offNote = renderNoteTakingRules(off, { silent: true });
    assert.equal(offNote.enabled, false);
    assert.equal(offNote.text, "");
    assert.equal(renderManagedBlock(off, { silent: true }).includes("主动记笔记"), false);

    const warnings = [];
    const broken = { get(key) { throw new Error(`source unavailable for ${key}`); } };
    const fallback = renderNoteTakingRules(broken, { onWarning: (warning) => warnings.push(warning) });
    assert.equal(fallback.fallback, true);
    assert.equal(fallback.rule_version, "fallback");
    assert.match(fallback.text, /安全默认/);
    assert.equal(warnings.length, 1);
    assert.equal(warnings[0].code, "note_rules_render_fallback");
    const fallbackCore = renderStableCore(broken, { onWarning: () => {} });
    assert.match(fallbackCore, /安全默认/);
    assert.match(fallbackCore, /## KnowU 本地记忆/);
  } finally {
    rmrf(dir);
  }
});

test("managed block apply renders current parameters, stays byte-stable, and re-renders on change", () => {
  const dir = tempDir("knowu-note-block-");
  try {
    const target = path.join(dir, "AGENTS.md");
    const userBytes = Buffer.from("用户原文\r\n保持不变\n", "utf8");
    fs.writeFileSync(target, userBytes);

    const v1 = paramsWith(dir, "v1", {});
    const first = runManagedOperation({ targetPath: target, operation: "apply", params: v1, lockTimeoutMs: 1000 });
    assert.equal(first.status, "applied");
    assert.equal(first.note_rules.rule_version, 1);
    assert.equal(first.note_rules.fallback, false);
    const afterFirst = fs.readFileSync(target);
    assert.equal(afterFirst.subarray(0, userBytes.length).equals(userBytes), true);
    assert.ok(afterFirst.toString("utf8").includes("proactivity=balanced"));
    assert.equal(SHA(afterFirst.toString("utf8")), SHA(Buffer.concat([userBytes, Buffer.from("\n"), Buffer.from(renderManagedBlock(v1, { silent: true }), "utf8")])));

    const same = runManagedOperation({ targetPath: target, operation: "apply", params: v1, lockTimeoutMs: 1000 });
    assert.equal(same.status, "unchanged");
    assert.equal(same.bytes_written, false);
    assert.equal(fs.readFileSync(target).equals(afterFirst), true);

    const v2 = paramsWith(dir, "v2", {
      "note_taking.proactivity": "low",
      "note_taking.scope": ["preferences"],
      "note_taking.max_writes_per_turn": 1,
      "note_taking.rule_version": 7,
    });
    const changed = runManagedOperation({ targetPath: target, operation: "apply", params: v2, lockTimeoutMs: 1000 });
    assert.equal(changed.status, "applied");
    assert.equal(changed.note_rules.rule_version, 7);
    assert.equal(changed.note_rules.fallback, false);
    const text = fs.readFileSync(target, "utf8");
    assert.ok(text.includes("rule_version=7"));
    assert.ok(text.includes("proactivity=low"));
    assert.ok(text.includes("每轮≤1条"));
    assert.ok(text.includes("scope：偏好"));
    assert.equal(text.startsWith("用户原文\r\n保持不变\n\n<!-- knowu:begin -->"), true);

    const off = paramsWith(dir, "off2", { "note_taking.enabled": false });
    const disabled = runManagedOperation({ targetPath: target, operation: "apply", params: off, lockTimeoutMs: 1000 });
    assert.equal(disabled.status, "applied");
    assert.equal(disabled.note_rules.enabled, false);
    const offText = fs.readFileSync(target, "utf8");
    assert.equal(offText.includes("主动记笔记"), false);
    assert.equal(offText.includes("<!-- knowu:version:2026-12-30.5 -->"), true);

    const warnings = [];
    const broken = { get() { throw new Error("broken parameter source"); } };
    const fallback = runManagedOperation({
      targetPath: target,
      operation: "apply",
      params: broken,
      lockTimeoutMs: 1000,
      onWarning: (warning) => warnings.push(warning),
    });
    assert.equal(fallback.status, "applied");
    assert.equal(fallback.note_rules.fallback, true);
    assert.equal(warnings.length, 1);
    assert.ok(fs.readFileSync(target, "utf8").includes("安全默认"));

    const removed = runManagedOperation({ targetPath: target, operation: "unapply", params: v2, lockTimeoutMs: 1000 });
    assert.equal(removed.status, "removed");
    assert.equal(fs.readFileSync(target).toString("utf8"), "用户原文\r\n保持不变\n");
  } finally {
    rmrf(dir);
  }
});

test("caller context carries optional trusted turn id for per-turn note limits", () => {
  const withoutTurn = encodeCallerContext({
    agentId: "a",
    sessionId: "s",
    workspaceRoots: ["D:\\Work"],
    currentWorkspace: "D:\\Work",
  });
  assert.equal("turn_id" in JSON.parse(Buffer.from(withoutTurn, "base64url").toString("utf8")), false);
  const withTurn = encodeCallerContext({
    agentId: "a",
    sessionId: "s",
    workspaceRoots: ["D:\\Work"],
    currentWorkspace: "D:\\Work",
    turnId: 12,
  });
  assert.equal(JSON.parse(Buffer.from(withTurn, "base64url").toString("utf8")).turn_id, 12);
  const exec = { agent: { id: "a", session: { id: "s", header: { cwd: "D:\\Work" } } } };
  assert.equal("turnId" in callerFromExec(exec), false);
  assert.equal(callerFromExec(exec, null, 12).turnId, 12);
});
