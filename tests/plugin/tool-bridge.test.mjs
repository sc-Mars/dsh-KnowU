import assert from "node:assert/strict";
import fs from "node:fs";
import http from "node:http";
import os from "node:os";
import path from "node:path";
import test from "node:test";

import { envCaller } from "../../bin/knowu-mcp.mjs";
import { callerFromExec, callerHeaders, encodeCallerContext } from "../../plugin/lib/caller-context.mjs";
import { hostIdentityFromProfileDir } from "../../plugin/lib/host-identity.mjs";
import { createToolBridge, publicToolName } from "../../plugin/lib/tool-bridge.mjs";
import { REPO_ROOT, rmrf, writeFile } from "./helpers.mjs";

function decodeCallerHeader(value) {
  return JSON.parse(Buffer.from(String(value), "base64url").toString("utf8"));
}

async function startFakeMcp({ requireCaller = true } = {}) {
  const requests = [];
  const server = http.createServer((req, res) => {
    const chunks = [];
    req.on("data", (chunk) => chunks.push(chunk));
    req.on("end", () => {
      const message = JSON.parse(Buffer.concat(chunks).toString("utf8"));
      requests.push({ headers: req.headers, message });
      let response;
      if (message.method === "tools/list") {
        response = {
          jsonrpc: "2.0",
          id: message.id,
          result: {
            tools: [
              {
                name: "query_memory",
                description: "查询记忆",
                inputSchema: {
                  type: "object",
                  properties: { query: { type: "string" } },
                  required: ["query"],
                },
              },
            ],
          },
        };
      } else if (message.method === "tools/call") {
        const hasCaller = Boolean(req.headers["x-knowu-caller-context"]);
        if (requireCaller && !hasCaller) {
          response = {
            jsonrpc: "2.0",
            id: message.id,
            result: {
              isError: true,
              content: [
                {
                  type: "text",
                  text: JSON.stringify({
                    error: {
                      code: "E_SCENE_UNRESOLVED",
                      message: "无法从可信调用上下文识别场景",
                      details: { reason: "caller_context_missing" },
                    },
                  }),
                },
              ],
            },
          };
        } else {
          response = {
            jsonrpc: "2.0",
            id: message.id,
            result: {
              isError: false,
              content: [
                {
                  type: "text",
                  text: JSON.stringify({
                    matches: [],
                    scene_id: "scene-1",
                    query_id: "qid_" + "a".repeat(32),
                  }),
                },
              ],
            },
          };
        }
      } else {
        response = { jsonrpc: "2.0", id: message.id, result: {} };
      }
      const body = Buffer.from(JSON.stringify(response), "utf8");
      res.writeHead(200, { "Content-Type": "application/json", "Content-Length": body.length });
      res.end(body);
    });
  });
  await new Promise((resolve) => server.listen(0, "127.0.0.1", resolve));
  const address = server.address();
  return {
    port: address.port,
    requests,
    close: () => new Promise((resolve) => server.close(resolve)),
  };
}

function makePaths(root, port) {
  const portFile = path.join(root, "engine_port");
  const tokenFile = path.join(root, "internal_token");
  writeFile(portFile, `${port}\n`);
  writeFile(tokenFile, "test-adapter-token\n");
  return { portFile, tokenFile };
}

function makeToolsStub() {
  const registered = new Map();
  const tools = {
    register(definition) {
      registered.set(definition.name, definition);
      return () => {
        if (registered.get(definition.name) === definition) registered.delete(definition.name);
      };
    },
  };
  const ctx = {
    get(name) {
      return name === "tools" ? tools : undefined;
    },
  };
  return { ctx, registered };
}

test("caller context encodes trusted identity and requires agent/session/workspace", () => {
  assert.equal(encodeCallerContext({ agentId: "a" }), null);
  assert.equal(encodeCallerContext({ agentId: "a", sessionId: "s", workspaceRoots: [] }), null);
  const encoded = encodeCallerContext({
    agentId: "agent-1",
    sessionId: "session-1",
    workspaceRoots: ["D:\\Work\\项目"],
    currentWorkspace: "D:\\Work\\项目",
  });
  const decoded = decodeCallerHeader(encoded);
  assert.equal(decoded.v, 1);
  assert.equal(decoded.agent_id, "agent-1");
  assert.equal(decoded.session_id, "session-1");
  assert.deepEqual(decoded.workspace_roots, ["D:\\Work\\项目"]);
  assert.equal(decoded.current_workspace, "D:\\Work\\项目");

  const caller = callerFromExec({
    agent: { id: "agent-1", session: { id: "session-1", header: { cwd: "D:\\Work\\项目" } } },
  });
  assert.deepEqual(caller, {
    agentId: "agent-1",
    sessionId: "session-1",
    workspaceRoots: ["D:\\Work\\项目"],
    currentWorkspace: "D:\\Work\\项目",
  });
  assert.equal(callerFromExec({}), null);
  const headers = callerHeaders(caller, "secret");
  assert.equal(headers["x-knowu-internal"], "secret");
  assert.equal(decodeCallerHeader(headers["x-knowu-caller-context"]).session_id, "session-1");
});

test("caller context additive host identity: v=1 with valid host, omitted for missing/half/invalid", () => {
  const base = { agentId: "agent-1", sessionId: "session-1", workspaceRoots: ["D:\\Work\\项目"] };
  const withHost = decodeCallerHeader(encodeCallerContext({
    ...base,
    hostKind: " DSH ",
    hostInstance: " 00A37488931E1C48 ",
  }));
  assert.equal(withHost.v, 1);
  assert.equal(withHost.agent_id, "agent-1");
  assert.equal(withHost.host_kind, "dsh");
  assert.equal(withHost.host_instance, "00a37488931e1c48");
  for (const variant of [
    {},
    { hostKind: "dsh" },
    { hostInstance: "00a37488931e1c48" },
    { hostKind: "D!", hostInstance: "00a37488931e1c48" },
    { hostKind: "dsh", hostInstance: "not-hex" },
    { hostKind: 123, hostInstance: "00a37488931e1c48" },
  ]) {
    const decoded = decodeCallerHeader(encodeCallerContext({ ...base, ...variant }));
    assert.equal(decoded.v, 1);
    assert.equal("host_kind" in decoded, false);
    assert.equal("host_instance" in decoded, false);
  }
});

test("stdio proxy envCaller reads optional host env only when both variables are valid", () => {
  const baseEnv = {
    KNOWU_CALLER_WORKSPACE: "D:\\Work\\Demo",
    KNOWU_CALLER_SESSION: "env-session",
  };
  const withHost = envCaller({
    ...baseEnv,
    KNOWU_CALLER_HOST_KIND: " DSH ",
    KNOWU_CALLER_HOST_INSTANCE: "00A37488931E1C48",
  });
  assert.ok(withHost);
  assert.equal(withHost.hostKind, "dsh");
  assert.equal(withHost.hostInstance, "00a37488931e1c48");
  const decoded = decodeCallerHeader(encodeCallerContext(withHost));
  assert.equal(decoded.v, 1);
  assert.equal(decoded.host_kind, "dsh");
  assert.equal(decoded.host_instance, "00a37488931e1c48");
  for (const variant of [
    { KNOWU_CALLER_HOST_KIND: "dsh" },
    { KNOWU_CALLER_HOST_INSTANCE: "00a37488931e1c48" },
    { KNOWU_CALLER_HOST_KIND: "D!", KNOWU_CALLER_HOST_INSTANCE: "00a37488931e1c48" },
    { KNOWU_CALLER_HOST_KIND: "dsh", KNOWU_CALLER_HOST_INSTANCE: "xyz" },
  ]) {
    const caller = envCaller({ ...baseEnv, ...variant });
    assert.ok(caller);
    assert.equal("hostKind" in caller, false);
    assert.equal("hostInstance" in caller, false);
    const header = decodeCallerHeader(encodeCallerContext(caller));
    assert.equal("host_kind" in header, false);
    assert.equal("host_instance" in header, false);
  }
});

test("tool bridge registers MCP catalog as host tools and forwards per-call caller context", async () => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), "knowu-tool-bridge-"));
  const server = await startFakeMcp();
  try {
    const paths = makePaths(root, server.port);
    const { ctx, registered } = makeToolsStub();
    const bridge = createToolBridge({ ctx, paths, serverName: "knowu", sessionId: "fallback-session" });
    assert.equal(await bridge.ensureRegistered(), true);
    assert.deepEqual(bridge.registeredTools(), [publicToolName("query_memory", "knowu")]);
    const definition = registered.get("mcp__knowu__query_memory");
    assert.ok(definition);
    assert.equal(definition.parameters.properties.query.type, "string");
    assert.equal(typeof definition.output.render, "function");
    const rendered = definition.output.render({}, { matches: [], scene_id: "scene-1" });
    assert.deepEqual(JSON.parse(rendered[0].text), { matches: [], scene_id: "scene-1" });

    const result = await definition.execute(
      { query: "自动场景" },
      {
        agent: {
          id: "agent-1",
          session: { id: "session-1", header: { cwd: "D:\\Work\\Demo" } },
        },
      },
    );
    assert.equal(result.scene_id, "scene-1");
    const call = server.requests.find((item) => item.message.method === "tools/call");
    assert.equal(call.message.params.name, "query_memory");
    assert.deepEqual(call.message.params.arguments, { query: "自动场景" });
    assert.equal("scene_id" in call.message.params.arguments, false);
    assert.equal(call.headers["x-knowu-mcp-session"], "session-1");
    assert.equal(call.headers["x-knowu-internal"], "test-adapter-token");
    const context = decodeCallerHeader(call.headers["x-knowu-caller-context"]);
    assert.equal(context.agent_id, "agent-1");
    assert.equal(context.session_id, "session-1");
    assert.deepEqual(context.workspace_roots, ["D:\\Work\\Demo"]);
    assert.equal(context.current_workspace, "D:\\Work\\Demo");

    // a call without host agent context never invents identity; the engine fails closed
    await assert.rejects(
      () => definition.execute({ query: "无上下文" }, { agent: undefined }),
      (error) => error.code === "E_SCENE_UNRESOLVED",
    );
    const secondCall = server.requests.filter((item) => item.message.method === "tools/call")[1];
    assert.equal(secondCall.headers["x-knowu-caller-context"], undefined);

    bridge.dispose();
    assert.equal(registered.size, 0);
    assert.deepEqual(bridge.registeredTools(), []);
  } finally {
    await server.close();
    rmrf(root);
  }
});

test("tool bridge attaches host identity only from a non-temp paths.profileDir; model caller/host args cannot override it", async () => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), "knowu-tool-bridge-host-"));
  const profileRoot = path.join(REPO_ROOT, ".knowu-test-workspaces", `a2-tool-bridge-${process.pid}-${Date.now()}`);
  const profileDir = path.join(profileRoot, "profiles", "desktop");
  fs.mkdirSync(profileDir, { recursive: true });
  const tempProfile = fs.mkdtempSync(path.join(os.tmpdir(), "knowu-a2-tool-temp-"));
  const server = await startFakeMcp();
  let secondServer = null;
  try {
    const paths = { ...makePaths(root, server.port), profileDir };
    const { ctx, registered } = makeToolsStub();
    const bridge = createToolBridge({ ctx, paths, serverName: "knowu", sessionId: "fallback-session" });
    assert.equal(await bridge.ensureRegistered(), true);
    const definition = registered.get("mcp__knowu__query_memory");
    const expected = hostIdentityFromProfileDir(profileDir);
    assert.ok(expected, "non-temp profileDir must produce a host identity");
    const forged = { host_kind: "evil", host_instance: "f".repeat(16) };
    const result = await definition.execute(
      { query: "自动场景", caller: forged, ...forged },
      { agent: { id: "agent-1", session: { id: "session-1", header: { cwd: "D:\\Work\\Demo" } } } },
    );
    assert.equal(result.scene_id, "scene-1");
    const call = server.requests.find((item) => item.message.method === "tools/call");
    // Model-controlled arguments are forwarded untouched and never become caller facts.
    assert.deepEqual(call.message.params.arguments, { query: "自动场景", caller: forged, ...forged });
    const context = decodeCallerHeader(call.headers["x-knowu-caller-context"]);
    assert.equal(context.v, 1);
    assert.equal(context.host_kind, "dsh");
    assert.equal(context.host_instance, expected.hostInstance);
    assert.notEqual(context.host_instance, forged.host_instance);
    bridge.dispose();

    // temp profileDir -> no host identity in the header, even when the model lies.
    secondServer = await startFakeMcp();
    const tempPaths = { ...makePaths(root, secondServer.port), profileDir: tempProfile };
    const stub = makeToolsStub();
    const tempBridge = createToolBridge({ ctx: stub.ctx, paths: tempPaths, serverName: "knowu", sessionId: "fallback-session" });
    assert.equal(await tempBridge.ensureRegistered(), true);
    const tempDefinition = stub.registered.get("mcp__knowu__query_memory");
    await tempDefinition.execute(
      { query: "x", host_kind: "dsh", host_instance: "00a37488931e1c48" },
      { agent: { id: "agent-1", session: { id: "session-1", header: { cwd: "D:\\Work\\Demo" } } } },
    );
    const tempCall = secondServer.requests.find((item) => item.message.method === "tools/call");
    const tempContext = decodeCallerHeader(tempCall.headers["x-knowu-caller-context"]);
    assert.equal(tempContext.v, 1);
    assert.equal("host_kind" in tempContext, false);
    assert.equal("host_instance" in tempContext, false);
    tempBridge.dispose();
  } finally {
    if (secondServer) await secondServer.close();
    await server.close();
    rmrf(root);
    rmrf(profileRoot);
    rmrf(tempProfile);
  }
});
