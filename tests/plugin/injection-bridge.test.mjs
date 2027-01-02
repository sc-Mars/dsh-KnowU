import assert from "node:assert/strict";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import test from "node:test";

import { callMcpTool } from "../../plugin/lib/engine-client.mjs";
import { hostIdentityFromProfileDir } from "../../plugin/lib/host-identity.mjs";
import { createInjectionController, normalizeTitle, renderInjectionBlock, selectInjectable } from "../../plugin/lib/injection.mjs";
import { createParams } from "../../plugin/lib/params.mjs";
import { normalizeWorkspacePath, resolvePaths } from "../../plugin/lib/paths.mjs";
import { readInternalToken } from "../../plugin/lib/engine-client.mjs";
import { callerHeaders } from "../../plugin/lib/caller-context.mjs";
import { REPO_ROOT, rmrf, tempDir, writeFile } from "./helpers.mjs";
import { startEngine } from "./engine-helper.mjs";

const SESSION = `dsh-${process.pid}`;

test("injection selection: title normalization, source gate, dedupe window and render format", () => {
  assert.equal(normalizeTitle("  PRD  写作规范。 "), "prd 写作规范");
  assert.equal(normalizeTitle("ＡＢＣ"), "abc");
  const policy = {
    maxTitles: 2,
    sourceAllow: ["user_direct", "user_confirmed"],
    anchorExclusion: true,
    dedupeWindowScope: "session",
    dedupeWindowTurns: 20,
    dedupeMaxSeenIds: 100,
  };
  const state = { ids: new Map(), titles: new Map() };
  const matches = [
    { node_id: "anchor:v1:scene:abc", title: "锚点", source_category: "user_direct" },
    { node_id: "node:1", title: "规则一", source_category: "agent_inferred" },
    { node_id: "node:2", title: "规则二", source_category: "user_direct" },
    { node_id: "node:3", title: "Rule Three", source_category: "user_confirmed" },
    { node_id: "node:4", title: "Rule  Four", source_category: "user_confirmed" },
  ];
  const first = selectInjectable(matches, policy, state, 1);
  assert.deepEqual(first.selected.map((entry) => entry.id), ["2", "3"]);
  assert.equal(first.sourceFiltered, 1);
  for (const entry of first.selected) {
    state.ids.set(entry.node_id, 1);
    state.titles.set(normalizeTitle(entry.title), 1);
  }
  const second = selectInjectable(matches, policy, state, 2);
  // top n is chosen before dedupe: the same two top candidates are considered again and both
  // are deduped; node 4 is NOT backfilled from rank n+1 (INJ-02/INJ-04).
  assert.equal(second.selected.length, 0);
  assert.equal(second.deduped, 2);
  assert.equal(second.truncated, 1);
  const third = selectInjectable(matches, policy, state, 3);
  assert.equal(third.selected.length, 0);
  assert.equal(third.deduped, 2);
  const text = renderInjectionBlock({ entries: first.selected, rcpt: "qid_abc" });
  assert.equal(text, "2｜规则二｜user_direct\n3｜Rule Three｜user_confirmed\n按 id 显式取详情（钻取）｜rcpt: qid_abc");
  assert.ok(text.split("\n").every((line) => !line.includes("规则二的内容")));
});

test("injection selection D-02: within-batch duplicate node id / normalized title deduped, no backfill", () => {
  const policy = {
    maxTitles: 3,
    sourceAllow: ["user_direct", "user_confirmed"],
    anchorExclusion: true,
    dedupeWindowScope: "session",
    dedupeWindowTurns: 20,
  };
  const state = { ids: new Map(), titles: new Map() };
  const matches = [
    { node_id: "node:a", title: "注入验证重复标题", source_category: "user_direct", score: 10 },
    { node_id: "node:b", title: "注入验证重复标题。", source_category: "user_direct", score: 9 },
    { node_id: "node:c", title: "注入验证直接条目", source_category: "user_direct", score: 8 },
    { node_id: "node:d", title: "不应补位条目", source_category: "user_direct", score: 7 },
  ];
  const result = selectInjectable(matches, policy, state, 1);
  // top 3 = a, b, c -> a and c kept, b deduped; d (rank 4) is not backfilled even though only 2 remain.
  assert.deepEqual(result.selected.map((entry) => entry.node_id), ["node:a", "node:c"]);
  assert.equal(result.deduped, 1);
  assert.equal(result.truncated, 1);
  assert.equal(result.selected.length, 2);
  // same node id duplicated in one batch is also deduped
  const duplicateIds = selectInjectable([
    { node_id: "node:x", title: "同一个节点", source_category: "user_direct", score: 5 },
    { node_id: "node:x", title: "同一个节点", source_category: "user_direct", score: 4 },
  ], policy, { ids: new Map(), titles: new Map() }, 1);
  assert.deepEqual(duplicateIds.selected.map((entry) => entry.node_id), ["node:x"]);
  assert.equal(duplicateIds.deduped, 1);
});

test("term_shell layered order: injection preserves upstream substantive-first order and never re-sorts by score", async () => {
  // v5.1.2 KU-PRD-C-6030 (T-1866): upstream retrieval already returns the
  // stable content-tier order (substantive cards first, term_shell last).
  // Injection may filter but must consume that same result set in that order:
  // re-sorting by (-score, node_id) here would promote the higher-scoring
  // shell ahead of the substantive card at max_titles=1.
  const policy = {
    maxTitles: 1,
    sourceAllow: ["user_direct", "user_confirmed"],
    anchorExclusion: true,
    dedupeWindowScope: "session",
    dedupeWindowTurns: 20,
  };
  const upstreamOrdered = [
    { node_id: "node:card1", title: "实质知识卡", source_category: "user_confirmed", score: 0.226514 },
    { node_id: "node:shell1", title: "V512KW01", source_category: "user_confirmed", score: 0.5 },
  ];
  const one = selectInjectable(upstreamOrdered, policy, { ids: new Map(), titles: new Map() }, 1);
  assert.deepEqual(one.selected.map((entry) => entry.node_id), ["node:card1"]);
  assert.equal(one.truncated, 1);

  // max_titles >= 2 keeps the same result set: shell retained after the card.
  const two = selectInjectable(
    upstreamOrdered,
    { ...policy, maxTitles: 2 },
    { ids: new Map(), titles: new Map() },
    1,
  );
  assert.deepEqual(two.selected.map((entry) => entry.node_id), ["node:card1", "node:shell1"]);
  assert.deepEqual(two.selected.map((entry) => entry.score), [0.226514, 0.5]);

  // Shell-only result set remains selectable.
  const shellOnly = selectInjectable(
    [upstreamOrdered[1]],
    policy,
    { ids: new Map(), titles: new Map() },
    1,
  );
  assert.deepEqual(shellOnly.selected.map((entry) => entry.node_id), ["node:shell1"]);

  // injectForStep consumes the same query result set (search.result.top_k=30)
  // and surfaces the tiered order without reworking it.
  const dir = fs.mkdtempSync(path.join(process.env.TEMP || process.env.TMP || ".", `knowu-inj-termshell-${process.pid}-`));
  try {
    const paramsPath = path.join(dir, "params.json");
    fs.writeFileSync(paramsPath, JSON.stringify({ schema_version: 1, overrides: { "inject.max_titles": 1 } }));
    const params = createParams({ overridesFile: paramsPath });
    const queries = [];
    const controller = createInjectionController({
      paths: { workspaceScenesFile: path.join(dir, "workspace-scenes.json") },
      params,
      dependencies: {
        callInternalRetrievalQuery: async ({ body }) => {
          queries.push(body);
          return {
            scene_id: "scene:probe",
            query_id: "qid_probe",
            matches: body.query === "V512KW01" ? upstreamOrdered.map((m) => ({ ...m })) : [{ ...upstreamOrdered[1] }],
          };
        },
      },
    });
    const mixed = await controller.injectForStep({ sessionId: "s-mixed", workspacePath: "c:/work/e2a", seed: "V512KW01", turn: 1 });
    assert.equal(queries[0].query, "V512KW01");
    assert.equal(queries[0].top_k, 30);
    assert.deepEqual(mixed.entries.map((entry) => entry.node_id), ["node:card1"]);
    assert.equal(mixed.count, 1);

    const shellResult = await controller.injectForStep({ sessionId: "s-shell", workspacePath: "c:/work/e2a", seed: "孤词V512", turn: 1 });
    assert.equal(queries[1].top_k, 30);
    assert.deepEqual(shellResult.entries.map((entry) => entry.node_id), ["node:shell1"]);
    assert.equal(shellResult.count, 1);
  } finally {
    rmrf(dir);
  }
});

test("injection selection: source gate runs before the n budget (disallowed high ranks never occupy slots)", () => {
  const policy = {
    maxTitles: 2,
    sourceAllow: ["user_direct", "user_confirmed"],
    anchorExclusion: true,
    dedupeWindowScope: "session",
    dedupeWindowTurns: 20,
  };
  const state = { ids: new Map(), titles: new Map() };
  const matches = [
    { node_id: "node:bad1", title: "推断内容一", source_category: "agent_inferred", score: 100 },
    { node_id: "node:bad2", title: "导入内容二", source_category: "external_import", score: 90 },
    { node_id: "node:bad3", title: "未知来源", source_category: undefined, score: 85 },
    { node_id: "node:ok1", title: "允许来源一", source_category: "user_direct", score: 30 },
    { node_id: "node:ok2", title: "允许来源二", source_category: "user_confirmed", score: 20 },
    { node_id: "node:ok3", title: "允许来源三", source_category: "user_direct", score: 10 },
  ];
  for (const maxTitles of [1, 2, 3]) {
    const result = selectInjectable(matches, { ...policy, maxTitles }, state, 1);
    assert.equal(result.selected.length, maxTitles);
    assert.ok(result.selected.every((entry) => entry.source_category !== "agent_inferred" && entry.source_category !== "external_import"));
    assert.deepEqual(result.selected.map((entry) => entry.node_id), ["node:ok1", "node:ok2", "node:ok3"].slice(0, maxTitles));
    assert.equal(result.sourceFiltered, 3);
  }
});

test("injection controller requests search.result.top_k (not max_titles) so gating precedes truncation", async () => {
  const dir = path.join(process.env.TEMP || process.env.TMP || ".", `knowu-inj-mock-${process.pid}-${Date.now()}`);
  fs.mkdirSync(dir, { recursive: true });
  const paramsPath = path.join(dir, "params.json");
  fs.writeFileSync(paramsPath, JSON.stringify({ schema_version: 1, overrides: { "inject.max_titles": 2 } }));
  const params = createParams({ overridesFile: paramsPath });
  const calls = [];
  const controller = createInjectionController({
    paths: { portFile: "unused", tokenFile: "unused", serverSessionId: "dsh-test" },
    params,
    dependencies: {
      callMcpTool: async () => ({ projects: [{ project_id: "scene:1", workspace_path: "c:/work/demo" }] }),
      callInternalRetrievalQuery: async ({ body }) => {
        calls.push(body);
        return {
          query_id: "qid_topk",
          matches: [
            { node_id: "node:bad", title: "不允许来源", source_category: "agent_inferred", score: 99 },
            { node_id: "node:ok1", title: "允许一", source_category: "user_direct", score: 5 },
            { node_id: "node:ok2", title: "允许二", source_category: "user_direct", score: 4 },
            { node_id: "node:ok3", title: "允许三", source_category: "user_direct", score: 3 },
          ],
          retrieval: { modes_used: ["keyword"] },
        };
      },
    },
  });
  const injected = await controller.injectForStep({ sessionId: "s1", workspacePath: "C:\\Work\\Demo", seed: "查询", turn: 1 });
  assert.equal(calls.length, 1);
  assert.equal(calls[0].top_k, params.get("search.result.top_k"), "retrieval result top_k must be the M2 search.result.top_k parameter");
  assert.ok(calls[0].top_k !== 2, "must not cap retrieval at max_titles before source gating");
  assert.equal(injected.count, 2);
  assert.deepEqual(injected.entries.map((entry) => entry.node_id), ["node:ok1", "node:ok2"]);
  assert.equal(injected.source_filtered, 1);
  assert.equal(injected.identity_line, "当前定位：C:/work/demo");
  assert.equal(injected.text.split("\n")[0], "当前定位：C:/work/demo");
  assert.equal(injected.text.split("\n").length, 4); // identity + 2 entries + rcpt line
  fs.rmSync(dir, { recursive: true, force: true });
});

test("injection controller deferCommit leaves dedupe/counters untouched until commit()", async () => {
  const dir = path.join(process.env.TEMP || process.env.TMP || ".", `knowu-inj-defer-${process.pid}-${Date.now()}`);
  fs.mkdirSync(dir, { recursive: true });
  const paramsPath = path.join(dir, "params.json");
  fs.writeFileSync(paramsPath, JSON.stringify({ schema_version: 1, overrides: {} }));
  const params = createParams({ overridesFile: paramsPath });
  const controller = createInjectionController({
    paths: { portFile: "unused", tokenFile: "unused", serverSessionId: "dsh-test" },
    params,
    dependencies: {
      callInternalRetrievalQuery: async () => ({
        query_id: "qid_defer",
        matches: [{ node_id: "node:1", title: "部署规范", source_category: "user_direct", score: 9 }],
      }),
    },
  });
  const first = await controller.injectForStep({ sessionId: "s-defer", workspacePath: "C:\\Work\\Demo", seed: "查询", turn: 1, deferCommit: true });
  assert.ok(first && typeof first.commit === "function", "deferred result carries a commit callback");
  assert.deepEqual(controller.sessionCounts("s-defer"), { injected: 0, sourceSkipped: 0, dedupeSkipped: 0 });
  // Not committed yet: the same title is still selectable (a skipped/aborted
  // step must not suppress it on the next turn).
  const retry = await controller.injectForStep({ sessionId: "s-defer", workspacePath: "C:\\Work\\Demo", seed: "查询", turn: 1, deferCommit: true });
  assert.ok(retry && retry.entries.length === 1);
  first.commit();
  assert.deepEqual(controller.sessionCounts("s-defer"), { injected: 1, sourceSkipped: 0, dedupeSkipped: 0 });
  const deduped = await controller.injectForStep({ sessionId: "s-defer", workspacePath: "C:\\Work\\Demo", seed: "查询", turn: 2, deferCommit: true });
  assert.equal(deduped, null, "committed titles are deduped for later turns");
  fs.rmSync(dir, { recursive: true, force: true });
});

test("injection caller carries host identity from a non-temp profileDir; temp profile sends no host fields", async () => {
  const root = path.join(REPO_ROOT, ".knowu-test-workspaces", `a2-inject-host-${process.pid}-${Date.now()}`);
  const profileDir = path.join(root, "profiles", "desktop");
  fs.mkdirSync(profileDir, { recursive: true });
  const tempProfile = fs.mkdtempSync(path.join(os.tmpdir(), "knowu-a2-inject-"));
  try {
    const params = createParams({ overridesFile: null });
    const calls = [];
    const controller = createInjectionController({
      paths: { profileDir, portFile: "unused", tokenFile: "unused", serverSessionId: "dsh-test" },
      params,
      dependencies: {
        callInternalRetrievalQuery: async ({ caller }) => {
          calls.push(caller);
          return { query_id: "qid_host", matches: [] };
        },
      },
    });
    assert.equal(await controller.injectForStep({ sessionId: "s-host", workspacePath: "C:\\Work\\Demo", seed: "查询", turn: 1 }), null);
    assert.equal(calls.length, 1);
    const expected = hostIdentityFromProfileDir(profileDir);
    assert.ok(expected, "non-temp profileDir must produce a host identity");
    assert.equal(calls[0].hostKind, "dsh");
    assert.equal(calls[0].hostInstance, expected.hostInstance);
    const decoded = JSON.parse(Buffer.from(callerHeaders(calls[0], "tok")["x-knowu-caller-context"], "base64url").toString("utf8"));
    assert.equal(decoded.v, 1);
    assert.equal(decoded.agent_id, "s-host");
    assert.equal(decoded.host_kind, "dsh");
    assert.equal(decoded.host_instance, expected.hostInstance);

    const tempCalls = [];
    const tempController = createInjectionController({
      paths: { profileDir: tempProfile, portFile: "unused", tokenFile: "unused", serverSessionId: "dsh-test" },
      params,
      dependencies: {
        callInternalRetrievalQuery: async ({ caller }) => {
          tempCalls.push(caller);
          return { query_id: "qid_temp", matches: [] };
        },
      },
    });
    assert.equal(await tempController.injectForStep({ sessionId: "s-temp", workspacePath: "C:\\Work\\Demo", seed: "查询", turn: 1 }), null);
    assert.equal(tempCalls.length, 1);
    assert.equal("hostKind" in tempCalls[0], false);
    assert.equal("hostInstance" in tempCalls[0], false);
    const decodedTemp = JSON.parse(Buffer.from(callerHeaders(tempCalls[0], "tok")["x-knowu-caller-context"], "base64url").toString("utf8"));
    assert.equal(decodedTemp.v, 1);
    assert.equal("host_kind" in decodedTemp, false);
    assert.equal("host_instance" in decodedTemp, false);
  } finally {
    rmrf(tempProfile);
    rmrf(root);
  }
});

test("injection controller → engine query exposure → memory_feedback attribution bridge (MCP session shared)", async () => {
  const overrides = {
    "inject.source_allow": ["user_direct", "user_confirmed", "agent_inferred"],
    "engine.discovery_timeout_ms": 2000,
    "engine.retry_interval_ms": 50,
  };
  const engine = await startEngine(undefined, overrides);
  const temp = engine.temp;
  const dshHome = path.join(temp, "dsh");
  const profileDir = path.join(dshHome, "profiles", "desktop");
  fs.mkdirSync(profileDir, { recursive: true });
  const previousSession = process.env.KNOWU_DSH_SERVER_SESSION;
  process.env.KNOWU_DSH_SERVER_SESSION = SESSION;
  const workspaceRoot = path.join(process.cwd(), ".knowu-test-workspaces");
  fs.mkdirSync(workspaceRoot, { recursive: true });
  const workspace = path.join(workspaceRoot, `inject-bridge-${process.pid}-${Date.now()}`);
  fs.mkdirSync(workspace, { recursive: true });
  try {
    const params = createParams({ overridesFile: engine.paramsPath });
    const paths = resolvePaths({ params, dshHome, profileDir, dataRoot: engine.dataRoot, env: { ...process.env, KNOWU_DSH_SERVER_SESSION: SESSION } });
    assert.equal(paths.serverSessionId, SESSION);
    const token = readInternalToken(paths.tokenFile);
    const headersFor = (sessionId) => callerHeaders({
      agentId: sessionId,
      sessionId,
      workspaceRoots: [workspace],
      currentWorkspace: workspace,
    }, token);
    const saved = await callMcpTool({
      portFile: paths.portFile, sessionId: SESSION, name: "save_memory",
      args: { title: "PRD 写作规范", content: "写 PRD 先列范围再列验收（注入桥接测试正文不应出现在注入块）", source_ref: "test:inject:1" },
      headers: headersFor(SESSION),
    });
    const nodeId = saved.node_id || saved.card_id;
    assert.ok(nodeId);
    const second = await callMcpTool({
      portFile: paths.portFile, sessionId: SESSION, name: "save_memory",
      args: { title: "验收条目规则", content: "验收条目必须逐条可核验", source_ref: "test:inject:2" },
      headers: headersFor(SESSION),
    });

    const controller = createInjectionController({ paths, params });
    const injectedSession = "dsh-session-1";
    const injected = await controller.injectForStep({ sessionId: injectedSession, workspacePath: workspace, seed: "PRD 写作规范", turn: 1 });
    assert.ok(injected, "injection expected when query hits allowed sources");
    assert.equal(injected.rcpt, injected.query_id);
    assert.ok(injected.text.includes(injected.entries[0].id));
    assert.ok(injected.text.includes("PRD 写作规范"));
    assert.ok(injected.text.endsWith(`按 id 显式取详情（钻取）｜rcpt: ${injected.rcpt}`));
    const normalizedWorkspace = normalizeWorkspacePath(workspace);
    assert.equal(injected.identity_line, `当前定位：${normalizedWorkspace}`);
    assert.equal(injected.text.split("\n")[0], `当前定位：${normalizedWorkspace}`);
    assert.equal(injected.text.split("\n").length, 1 + injected.entries.length + 1);
    assert.ok(!injected.text.includes("注入桥接测试正文"));
    assert.equal(injected.entries[0].source_category, "agent_inferred");

    // same step dedupe: same node is not injected twice in session scope
    const duplicate = await controller.injectForStep({ sessionId: injectedSession, workspacePath: workspace, seed: "PRD 写作规范", turn: 2 });
    assert.ok(duplicate === null || duplicate.entries.every((entry) => entry.node_id !== nodeId));

    // the rcpt (= engine query_id) resolves against the same server session used by the MCP proxy
    const explicit = await callMcpTool({
      portFile: paths.portFile, sessionId: injectedSession, name: "memory_feedback",
      args: { rcpt: injected.rcpt, used: [nodeId], effect: "helped", evidence: "e2e injection feedback" },
      headers: headersFor(injectedSession),
    });
    assert.equal(explicit.ok, true);
    assert.equal(explicit.recorded.used, 1);
    assert.deepEqual(explicit.skipped, []);
    // wrong scene is rejected with the frozen attribution error
    await assert.rejects(
      () => callMcpTool({ portFile: paths.portFile, sessionId: injectedSession, name: "memory_feedback", args: { scene_id: "scene:other", rcpt: injected.rcpt, used: [nodeId] }, headers: headersFor(injectedSession) }),
      (error) => error.code === "E_SCENE_MISMATCH",
    );
    // a different server session (e.g. without the shared DSH session id) cannot attribute the receipt
    await assert.rejects(
      () => callMcpTool({ portFile: paths.portFile, sessionId: "other-session", name: "memory_feedback", args: { rcpt: injected.rcpt, used: [nodeId], effect: "helped" }, headers: headersFor("other-session") }),
      (error) => error.code === "feedback_unattributed",
    );
    void second;
  } finally {
    if (previousSession === undefined) delete process.env.KNOWU_DSH_SERVER_SESSION;
    else process.env.KNOWU_DSH_SERVER_SESSION = previousSession;
    await engine.stop();
    rmrf(temp);
    rmrf(workspace);
  }
});

test("visible_enabled=false disables injection without exposing a block", async () => {
  const engine = await startEngine(undefined, {
    "inject.source_allow": ["user_direct", "user_confirmed", "agent_inferred"],
    "inject.visible_enabled": false,
  });
  const workspaceRoot = path.join(process.cwd(), ".knowu-test-workspaces");
  fs.mkdirSync(workspaceRoot, { recursive: true });
  const workspace = path.join(workspaceRoot, `inject-hidden-${process.pid}-${Date.now()}`);
  fs.mkdirSync(workspace, { recursive: true });
  try {
    const previous = process.env.KNOWU_DSH_SERVER_SESSION;
    process.env.KNOWU_DSH_SERVER_SESSION = SESSION;
    const params = createParams({ overridesFile: engine.paramsPath });
    const paths = resolvePaths({ params, dshHome: path.join(engine.temp, "dsh"), profileDir: path.join(engine.temp, "dsh", "profiles", "desktop"), dataRoot: engine.dataRoot, env: { ...process.env, KNOWU_DSH_SERVER_SESSION: SESSION } });
    const token = readInternalToken(paths.tokenFile);
    const headers = callerHeaders({
      agentId: SESSION,
      sessionId: SESSION,
      workspaceRoots: [workspace],
      currentWorkspace: workspace,
    }, token);
    await callMcpTool({ portFile: paths.portFile, sessionId: SESSION, name: "save_memory", args: { title: "隐藏规则", content: "正文", source_ref: "test:hidden:1" }, headers });
    const controller = createInjectionController({ paths, params });
    const result = await controller.injectForStep({ sessionId: "s", workspacePath: workspace, seed: "隐藏规则", turn: 1 });
    assert.equal(result, null);
    if (previous === undefined) delete process.env.KNOWU_DSH_SERVER_SESSION;
    else process.env.KNOWU_DSH_SERVER_SESSION = previous;
  } finally {
    await engine.stop();
    rmrf(engine.temp);
    rmrf(workspace);
  }
});

test("D-07 visible=false: per-session cumulative counts + single-line finishSession summary (INJ-10)", async () => {
  const dir = path.join(process.env.TEMP || process.env.TMP || ".", `knowu-inj-summary-${process.pid}-${Date.now()}`);
  fs.mkdirSync(dir, { recursive: true });
  const make = (overrides) => {
    const file = path.join(dir, `params-${Math.random().toString(16).slice(2)}.json`);
    fs.writeFileSync(file, JSON.stringify({ schema_version: 1, overrides }));
    const params = createParams({ overridesFile: file });
    const calls = [];
    const controller = createInjectionController({
      paths: { portFile: "unused", tokenFile: "unused", serverSessionId: "dsh-test" },
      params,
      dependencies: {
        callMcpTool: async () => ({ projects: [{ project_id: "scene:1", workspace_path: "c:/work/demo" }] }),
        callInternalRetrievalQuery: async ({ body }) => {
          calls.push(body);
          return {
            query_id: "qid_hidden",
            matches: [
              { node_id: "anchor:v1:scene:x", title: "锚点", source_category: "user_direct", score: 100 },
              { node_id: "node:bad", title: "推断条目", source_category: "agent_inferred", score: 9 },
              { node_id: "node:dup1", title: "重复标题", source_category: "user_direct", score: 5 },
              { node_id: "node:dup2", title: "重复标题。", source_category: "user_direct", score: 4 },
              { node_id: "node:ok", title: "独立标题", source_category: "user_direct", score: 3 },
            ],
          };
        },
      },
    });
    return { controller, calls };
  };

  // summary enabled (default): hidden injection returns null every time, counts accumulate, finish = 1 line
  {
    const { controller, calls } = make({ "inject.visible_enabled": false });
    assert.equal(await controller.injectForStep({ sessionId: "vis-off", workspacePath: "c:/work/demo", seed: "查询", turn: 1 }), null);
    assert.equal(await controller.injectForStep({ sessionId: "vis-off", workspacePath: "c:/work/demo", seed: "查询", turn: 2 }), null);
    assert.equal(calls.length, 2, "hidden mode still runs the candidate pipeline for truthful counters");
    assert.deepEqual(controller.sessionCounts("vis-off"), { injected: 0, sourceSkipped: 2, dedupeSkipped: 2 });
    const line = controller.finishSession("vis-off");
    assert.equal(line, "记忆注入统计：注入标题 0 条｜来源门控跳过 2 条｜去重跳过 2 条");
    assert.equal(line.split("\n").length, 1);
    assert.equal(controller.finishSession("vis-off"), line, "finishSession mirrors M2 finish_session idempotence");
    assert.deepEqual(controller.sessionCounts("vis-off").injected, 0, "hidden mode never counts injected titles");
    assert.equal(controller.finishSession("vis-off", { consume: true }), line);
    assert.equal(controller.finishSession("vis-off", { consume: true }), "记忆注入统计：注入标题 0 条｜来源门控跳过 0 条｜去重跳过 0 条");
  }
  // summary disabled: zero lines
  {
    const { controller } = make({ "inject.visible_enabled": false, "inject.session_summary.enabled": false });
    assert.equal(await controller.injectForStep({ sessionId: "s", workspacePath: "c:/work/demo", seed: "查询", turn: 1 }), null);
    assert.equal(controller.finishSession("s"), null);
  }
  // visible=true: per-turn summary is never emitted (no duplicate summary line)
  {
    const { controller } = make({ "inject.visible_enabled": true, "inject.session_summary.enabled": true });
    assert.equal(controller.finishSession("s"), null);
  }
  fs.rmSync(dir, { recursive: true, force: true });
});

test("D-07 hidden mode keeps the session summary path silent on retrieval failures", async () => {
  const dir = path.join(process.env.TEMP || process.env.TMP || ".", `knowu-inj-hiddenfail-${process.pid}-${Date.now()}`);
  fs.mkdirSync(dir, { recursive: true });
  const paramsPath = path.join(dir, "params.json");
  fs.writeFileSync(paramsPath, JSON.stringify({ schema_version: 1, overrides: { "inject.visible_enabled": false } }));
  const controller = createInjectionController({
    paths: { portFile: "unused", tokenFile: "unused", serverSessionId: "dsh-test" },
    params: createParams({ overridesFile: paramsPath }),
    dependencies: {
      callMcpTool: async () => ({ projects: [{ project_id: "scene:1", workspace_path: "c:/work/demo" }] }),
      callInternalRetrievalQuery: async () => { throw Object.assign(new Error("engine down"), { code: "connection_unavailable" }); },
    },
  });
  assert.equal(await controller.injectForStep({ sessionId: "hidden-fail", workspacePath: "c:/work/demo", seed: "查询", turn: 1 }), null);
  assert.equal(controller.finishSession("hidden-fail"), "记忆注入统计：注入标题 0 条｜来源门控跳过 0 条｜去重跳过 0 条");
  fs.rmSync(dir, { recursive: true, force: true });
});

test("plugin parameter copy includes session summary and title-normalize keys from the M2 registry", () => {
  const params = createParams({ overridesFile: null });
  assert.equal(params.get("inject.session_summary.enabled"), true);
  assert.equal(params.get("dedupe.title_normalize.nfkc"), true);
  assert.equal(params.get("dedupe.title_normalize.trim"), true);
  assert.equal(params.get("dedupe.title_normalize.collapse_whitespace"), true);
  assert.equal(params.get("dedupe.title_normalize.strip_trailing_punctuation"), true);
  assert.equal(params.get("dedupe.title_normalize.case_fold_latin"), true);
  assert.equal(params.get("search.result.top_k"), 30);
  assert.equal(normalizeTitle("ABC　  def…"), "abc def");
});

test("plugin reads {pluginDir}/config/parameters.json by default and hot-reloads inject.*", async () => {
  const dir = tempDir("knowu-inj-hot-");
  const pluginDir = path.join(dir, "plugin");
  const parametersFile = path.join(pluginDir, "config", "parameters.json");
  const savedPluginDir = process.env.KNOWU_PLUGIN_DIR;
  const savedParamsFile = process.env.KNOWU_PARAMETERS_FILE;
  try {
    writeFile(parametersFile, JSON.stringify({
      schema_version: 1,
      overrides: { "inject.max_titles": 2, "inject.source_allow": ["user_direct", "user_confirmed"] },
    }));
    process.env.KNOWU_PLUGIN_DIR = pluginDir;
    delete process.env.KNOWU_PARAMETERS_FILE;
    const params = createParams();
    assert.equal(params.file, parametersFile);
    const controller = createInjectionController({
      paths: { portFile: "unused", tokenFile: "unused", serverSessionId: "dsh-test" },
      params,
      dependencies: {
        callMcpTool: async () => ({ projects: [{ project_id: "scene:1", workspace_path: "c:/work/demo" }] }),
        callInternalRetrievalQuery: async () => ({
          query_id: "qid_hot",
          matches: [
            { node_id: "node:agent", title: "推断条目", source_category: "agent_inferred", score: 99 },
            { node_id: "node:u1", title: "用户一", source_category: "user_direct", score: 5 },
            { node_id: "node:u2", title: "用户二", source_category: "user_direct", score: 4 },
          ],
        }),
      },
    });
    const first = await controller.injectForStep({ sessionId: "hot-1", workspacePath: "c:/work/demo", seed: "查询", turn: 1 });
    assert.equal(first.count, 2);
    assert.deepEqual(first.entries.map((entry) => entry.node_id), ["node:u1", "node:u2"]);
    assert.equal(first.source_filtered, 1);

    await new Promise((resolve) => setTimeout(resolve, 20));
    writeFile(parametersFile, JSON.stringify({
      schema_version: 1,
      overrides: {
        "inject.max_titles": 1,
        "inject.source_allow": ["agent_inferred"],
        "engine.request_timeout_ms": 1234,
      },
    }));
    const second = await controller.injectForStep({ sessionId: "hot-2", workspacePath: "c:/work/demo", seed: "查询", turn: 1 });
    assert.equal(params.get("inject.max_titles"), 1);
    assert.deepEqual(params.get("inject.source_allow"), ["agent_inferred"]);
    assert.equal(params.get("engine.request_timeout_ms"), 1234);
    assert.equal(second.count, 1);
    assert.deepEqual(second.entries.map((entry) => entry.node_id), ["node:agent"]);
    assert.equal(second.source_filtered, 2);
  } finally {
    if (savedPluginDir === undefined) delete process.env.KNOWU_PLUGIN_DIR;
    else process.env.KNOWU_PLUGIN_DIR = savedPluginDir;
    if (savedParamsFile === undefined) delete process.env.KNOWU_PARAMETERS_FILE;
    else process.env.KNOWU_PARAMETERS_FILE = savedParamsFile;
    rmrf(dir);
  }
});
