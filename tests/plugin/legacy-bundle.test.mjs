// Bundle-layer competing knowu MCP discovery + safe unload (legacy @local/knowu-mcp),
// byte-exact package.json edit, backups and rollback material.
import assert from "node:assert/strict";
import fs from "node:fs";
import path from "node:path";
import test from "node:test";

import { AccessError, runApply, runUnapply } from "../../plugin/lib/access.mjs";
import { removeBundleEntriesFromPackageJsonText, scanPatchYaml } from "../../plugin/lib/host-config.mjs";
import { BLOCK_SHA256 } from "../../plugin/generated/stable-core.mjs";
import { inspectBytes, scanBlock } from "../../plugin/lib/managed-block.mjs";
import { createParams } from "../../plugin/lib/params.mjs";
import { resolvePaths } from "../../plugin/lib/paths.mjs";
import { rmrf, sha256, tempDir, writeFile } from "./helpers.mjs";

const PARAMS = createParams({ overridesFile: null });
const OLD_HOOKS_PATCH = [
  "- insert:",
  "    - id: knowu-dsh-hooks",
  "      name: '@local/knowu-dsh-hooks'",
  "      config: {}",
  "",
].join("\n");
const LEGACY_MCP_PATCH = [
  "# legacy KnowU MCP client (configuration-only bundle)",
  "- insert:",
  "    - id: knowu-mcp",
  "      name: '@deepseek-ai/dsh-mcp-client'",
  "      config:",
  "        serverName: knowu",
  "        transport: streamable-http",
  "        url: http://127.0.0.1:9/mcp",
  "        failOnStartupError: false",
  "",
].join("\n");

function makeEnv({
  legacyMcp = true,
  legacyHooks = true,
  extraBundles = [],
  patchText = null,
  omitLegacyMcpFiles = false,
  legacyPatch = LEGACY_MCP_PATCH,
} = {}) {
  const dir = tempDir("knowu-t1691-");
  const dshHome = path.join(dir, "dsh");
  const profileDir = path.join(dshHome, "profiles", "desktop");
  const dataRoot = path.join(dir, "data");
  const userText = Buffer.concat([Buffer.from([0xef, 0xbb, 0xbf]), Buffer.from("用户 AGENTS 文本\r\n保留空白  \r\n", "utf8")]);
  writeFile(path.join(dshHome, "AGENTS.md"), userText);

  const nm = path.join(profileDir, "node_modules", "@local");
  const hooksDir = path.join(nm, "knowu-dsh-hooks");
  writeFile(path.join(hooksDir, "package.json"), JSON.stringify({
    name: "@local/knowu-dsh-hooks", version: "0.3.2", private: true, type: "module",
    dsh: { bundle: { patch: "./cordis.patch.yml" } },
  }));
  writeFile(path.join(hooksDir, "cordis.patch.yml"), OLD_HOOKS_PATCH);
  const hooksCode = writeFile(path.join(hooksDir, "index.js"), "export const legacyHooksCode = true;\n");

  const mcpDir = path.join(nm, "knowu-mcp");
  if (!omitLegacyMcpFiles) {
    writeFile(path.join(mcpDir, "package.json"), JSON.stringify({
      name: "@local/knowu-mcp", version: "1.0.0", private: true, type: "module",
      dsh: { bundle: { patch: "./cordis.patch.yml" } },
    }));
    writeFile(path.join(mcpDir, "cordis.patch.yml"), legacyPatch);
  }

  const thirdDir = path.join(nm, "third-party");
  writeFile(path.join(thirdDir, "package.json"), JSON.stringify({
    name: "@local/third-party", version: "1.0.0", private: true, type: "module",
    dsh: { bundle: { patch: "./cordis.patch.yml" } },
  }));
  writeFile(path.join(thirdDir, "cordis.patch.yml"), [
    "- insert:",
    "    - id: third-party-bundle",
    "      name: '@acme/third-party'",
    "      config:",
    "        mode: strict",
    "",
  ].join("\n"));

  const deps = {
    "dsh-knowu": "file:../../dsh-knowu-5.0.0.tgz",
    "@local/knowu-mcp": "link:../../old-mcp",
    "@local/third-party": "link:../../third",
  };
  if (legacyHooks) deps["@local/knowu-dsh-hooks"] = "link:../../old-hooks";
  const bundles = ["@deepseek-ai/dsh-base", "dsh-knowu"];
  if (legacyHooks) bundles.push("@local/knowu-dsh-hooks");
  bundles.push("@local/third-party");
  if (legacyMcp) bundles.splice(3, 0, "@local/knowu-mcp");
  for (const extra of extraBundles) {
    if (!bundles.includes(extra.name)) bundles.push(extra.name);
    const extraDir = path.join(profileDir, "node_modules", ...extra.name.split("/"));
    if (extra.patch !== undefined) {
      writeFile(path.join(extraDir, "package.json"), JSON.stringify({
        name: extra.name, version: "1.0.0", private: true,
        dsh: { bundle: { patch: extra.patch === null ? "./missing.yml" : "./cordis.patch.yml" } },
      }));
      if (extra.patch !== null) writeFile(path.join(extraDir, "cordis.patch.yml"), extra.patch);
    }
  }
  const packageText = `${JSON.stringify({
    name: "dsh-profile-desktop",
    private: true,
    dependencies: deps,
    dsh: { profile: { bundles } },
  }, null, 2)}\n`;
  writeFile(path.join(profileDir, "package.json"), packageText);

  const patch = patchText ?? [
    "- id: knowu-dsh-hooks",
    '  name: "@local/knowu-dsh-hooks"',
    "  config:",
    "    preStepWaitMs: 10",
    "- id: third-party-row",
    "  name: '@acme/third-party'",
    "  config:",
    "    keep: byte-identical",
    "",
  ].join("\n");
  writeFile(path.join(profileDir, "cordis.patch.yml"), patch);

  const paths = resolvePaths({ params: PARAMS, dshHome, profileDir, dataRoot });
  return {
    dir, dshHome, profileDir, dataRoot, paths, userText, hooksDir, hooksCode, mcpDir, thirdDir,
    packagePath: path.join(profileDir, "package.json"),
    patchPath: path.join(profileDir, "cordis.patch.yml"),
    agentsPath: path.join(dshHome, "AGENTS.md"),
    original: {
      packageText,
      patch,
      packageHash: sha256(Buffer.from(packageText, "utf8")),
      patchHash: sha256(Buffer.from(patch, "utf8")),
    },
  };
}

function backupOf(target) {
  const dir = path.dirname(target);
  const base = path.basename(target);
  return fs.readdirSync(dir).filter((name) => name.startsWith(`${base}.bak_knowu_`)).map((name) => path.join(dir, name)).sort();
}

test("apply unloads the legacy knowu MCP bundle, disables old hooks, keeps code/third-party bytes and is idempotent", () => {
  const env = makeEnv();
  try {
    const mcpPatchBefore = fs.readFileSync(path.join(env.mcpDir, "cordis.patch.yml"), "utf8");
    const hooksCodeBefore = fs.readFileSync(env.hooksCode, "utf8");
    const beforeLines = env.original.packageText.split("\n");

    const first = runApply(env.paths, PARAMS);
    assert.equal(first.status, "applied");
    assert.equal(first.block_count, 1);
    assert.equal(first.block_version, "2026-12-30.5");
    assert.equal(first.block_sha256, BLOCK_SHA256);
    assert.equal(first.old_hooks_state, "disabled");
    assert.equal(first.knowu_mcp_entries, 1);
    assert.equal(first.competing_knowu_entries_remaining, 0);
    assert.equal(first.third_party_unchanged, true);
    assert.deepEqual(first.bundle_removals, ["@local/knowu-mcp"]);
    assert.equal(first.backups.length, 3, "AGENTS.md + cordis.patch.yml + package.json backups");

    const agentsBackups = backupOf(env.agentsPath);
    const patchBackups = backupOf(env.patchPath);
    const packageBackups = backupOf(env.packagePath);
    assert.equal(agentsBackups.length, 1);
    assert.equal(patchBackups.length, 1);
    assert.equal(packageBackups.length, 1);
    for (const backup of agentsBackups) assert.ok(/\.bak_knowu_\d{8}T\d{6}\d{3}Z(?:-\d+)?$/.test(path.basename(backup)));
    assert.deepEqual(fs.readFileSync(agentsBackups[0]), env.userText);
    assert.equal(sha256(fs.readFileSync(patchBackups[0])), env.original.patchHash);
    assert.equal(sha256(fs.readFileSync(packageBackups[0])), env.original.packageHash);
    assert.deepEqual(first.backups.slice().sort(), [...agentsBackups, ...patchBackups, ...packageBackups].sort());

    // prompt block: byte-exact outside, EOF placement, CT-3 block hash
    const agentsAfter = fs.readFileSync(env.agentsPath);
    const scan = scanBlock(agentsAfter);
    assert.equal(scan.regionEnd, agentsAfter.length);
    assert.deepEqual(scan.outside, env.userText);
    assert.equal(inspectBytes(agentsAfter).blockSha256, BLOCK_SHA256);

    // profile patch: append-only override row with disabled: true; prefix byte-identical
    const patchAfter = fs.readFileSync(env.patchPath, "utf8");
    assert.ok(patchAfter.startsWith(env.original.patch));
    assert.ok(patchAfter.includes("- id: knowu-dsh-hooks\n  disabled: true"));
    const records = scanPatchYaml(patchAfter);
    const thirdRows = records.filter((record) => record.id === "third-party-row");
    assert.equal(thirdRows.length, 1);
    assert.equal(thirdRows[0].disabled, null);

    // profile package.json: only the legacy knowu MCP bundle line is removed; deps/code preserved
    const packageAfter = fs.readFileSync(env.packagePath, "utf8");
    const afterDoc = JSON.parse(packageAfter);
    assert.equal(afterDoc.dependencies["@local/knowu-mcp"], "link:../../old-mcp");
    assert.ok(!afterDoc.dsh.profile.bundles.includes("@local/knowu-mcp"));
    assert.ok(afterDoc.dsh.profile.bundles.includes("@local/knowu-dsh-hooks"));
    assert.ok(afterDoc.dsh.profile.bundles.includes("dsh-knowu"));
    assert.ok(afterDoc.dsh.profile.bundles.includes("@local/third-party"));
    const removedLines = beforeLines.filter((line) => !packageAfter.split("\n").includes(line));
    assert.deepEqual(removedLines, ['        "@local/knowu-mcp",']);
    // every remaining byte equals the original minus that one line
    assert.equal(packageAfter, env.original.packageText.replace('        "@local/knowu-mcp",\n', ""));
    // legacy package/code untouched
    assert.equal(fs.readFileSync(path.join(env.mcpDir, "cordis.patch.yml"), "utf8"), mcpPatchBefore);
    assert.equal(fs.readFileSync(env.hooksCode, "utf8"), hooksCodeBefore);
    assert.ok(fs.existsSync(path.join(env.hooksDir, "cordis.patch.yml")));
    assert.ok(fs.existsSync(path.join(env.mcpDir, "package.json")));

    // idempotent second apply: unchanged, zero writes, no new backups
    const backupsBefore = [
      ...backupOf(env.agentsPath), ...backupOf(env.patchPath), ...backupOf(env.packagePath),
    ].sort();
    const second = runApply(env.paths, PARAMS);
    assert.equal(second.status, "unchanged");
    assert.deepEqual(second.backups, []);
    assert.equal(second.block_count, 1);
    assert.equal(second.old_hooks_state, "disabled");
    assert.deepEqual(second.bundle_removals, []);
    assert.equal(second.competing_knowu_entries_remaining, 0);
    const backupsAfter = [
      ...backupOf(env.agentsPath), ...backupOf(env.patchPath), ...backupOf(env.packagePath),
    ].sort();
    assert.deepEqual(backupsAfter, backupsBefore);
    assert.equal(fs.readFileSync(env.packagePath, "utf8"), packageAfter);
    assert.equal(fs.readFileSync(env.patchPath, "utf8"), patchAfter);

    // unapply: managed block only; bundle/patch config kept (MA-07)
    const removed = runUnapply(env.paths, PARAMS);
    assert.equal(removed.status, "removed");
    assert.equal(removed.block_count, 0);
    assert.deepEqual(fs.readFileSync(env.agentsPath), env.userText);
    assert.equal(fs.readFileSync(env.packagePath, "utf8"), packageAfter);
    assert.equal(fs.readFileSync(env.patchPath, "utf8"), patchAfter);
    assert.equal(runUnapply(env.paths, PARAMS).status, "absent");

    // rollback material: restoring the pre-write backups returns the original profile bytes exactly
    fs.writeFileSync(env.packagePath, fs.readFileSync(packageBackups[0]));
    fs.writeFileSync(env.patchPath, fs.readFileSync(patchBackups[0]));
    fs.writeFileSync(env.agentsPath, fs.readFileSync(agentsBackups[0]));
    assert.equal(sha256(fs.readFileSync(env.packagePath)), env.original.packageHash);
    assert.equal(sha256(fs.readFileSync(env.patchPath)), env.original.patchHash);
    assert.deepEqual(fs.readFileSync(env.agentsPath), env.userText);
  } finally {
    rmrf(env.dir);
  }
});

test("generic bundle-layer discovery: any bundle declaring a knowu MCP row is unloaded; mixed bundles fail closed", () => {
  const dir1 = tempDir("knowu-t1691-generic-");
  try {
    const patch = ["- insert:", "    - id: acme-knowu-mcp", "      name: '@deepseek-ai/dsh-mcp-client'", "      config:", "        serverName: knowu", "        transport: stdio", "        command: node", ""].join("\n");
    const env = makeEnv({ legacyMcp: false, extraBundles: [{ name: "@acme/knowu-legacy", patch }] });
    const nm = path.join(env.profileDir, "node_modules", "@acme", "knowu-legacy");
    const first = runApply(env.paths, PARAMS);
    assert.equal(first.status, "applied");
    assert.ok(first.bundle_removals.includes("@acme/knowu-legacy"));
    const doc = JSON.parse(fs.readFileSync(env.packagePath, "utf8"));
    assert.ok(!doc.dsh.profile.bundles.includes("@acme/knowu-legacy"));
    assert.ok(fs.existsSync(path.join(nm, "cordis.patch.yml")), "bundle package files must be retained");
  } finally {
    rmrf(dir1);
  }

  const mixedPatch = ["- insert:", "    - id: acme-knowu-mcp", "      name: '@deepseek-ai/dsh-mcp-client'", "      config:", "        serverName: knowu", "        transport: stdio", "    - id: acme-other", "      name: '@acme/other'", "      config: {}", ""].join("\n");
  const mixed = makeEnv({ legacyMcp: false, extraBundles: [{ name: "@acme/mixed", patch: mixedPatch }] });
  try {
    const beforeAgents = fs.readFileSync(mixed.agentsPath);
    const beforePackage = fs.readFileSync(mixed.packagePath, "utf8");
    const beforePatch = fs.readFileSync(mixed.patchPath, "utf8");
    assert.throws(
      () => runApply(mixed.paths, PARAMS),
      (error) => error instanceof AccessError && error.code === "duplicate_knowu_mcp_entry",
    );
    assert.deepEqual(fs.readFileSync(mixed.agentsPath), beforeAgents);
    assert.equal(fs.readFileSync(mixed.packagePath, "utf8"), beforePackage);
    assert.equal(fs.readFileSync(mixed.patchPath, "utf8"), beforePatch);
  } finally {
    rmrf(mixed.dir);
  }
});

test("profile patch row colliding with the bundle-owned knowu-mcp id fails closed with zero writes", () => {
  const patchText = [
    "- id: knowu-dsh-hooks",
    '  name: "@local/knowu-dsh-hooks"',
    "  config: {}",
    "- id: knowu-mcp",
    "  name: '@deepseek-ai/dsh-mcp-client'",
    "  config:",
    "    serverName: knowu",
    "    transport: streamable-http",
    "",
  ].join("\n");
  const env = makeEnv({ patchText });
  try {
    const beforeAgents = fs.readFileSync(env.agentsPath);
    const beforePackage = fs.readFileSync(env.packagePath, "utf8");
    assert.throws(
      () => runApply(env.paths, PARAMS),
      (error) => error instanceof AccessError && error.code === "duplicate_knowu_mcp_entry",
    );
    assert.deepEqual(fs.readFileSync(env.agentsPath), beforeAgents);
    assert.equal(fs.readFileSync(env.packagePath, "utf8"), beforePackage);
    assert.equal(fs.readFileSync(env.patchPath, "utf8"), env.original.patch);
    assert.equal(backupOf(env.packagePath).length, 0);
  } finally {
    rmrf(env.dir);
  }
});

test("unreadable bundle patch fails closed; fresh profile patch [] is preserved while bundles are fixed", () => {
  const badPkg = (() => {
    return makeEnv({ legacyMcp: false, extraBundles: [{ name: "@acme/badpatch", patch: null }] });
  })();
  try {
    assert.throws(
      () => runApply(badPkg.paths, PARAMS),
      (error) => error instanceof AccessError && error.code === "host_config_invalid",
    );
    assert.deepEqual(fs.readFileSync(badPkg.agentsPath), badPkg.userText);
    assert.equal(fs.readFileSync(badPkg.packagePath, "utf8"), badPkg.original.packageText);
  } finally {
    rmrf(badPkg.dir);
  }

  const fresh = makeEnv({ legacyHooks: false, patchText: "# fresh DSH profile\n[]\n" });
  try {
    const first = runApply(fresh.paths, PARAMS);
    assert.equal(first.status, "applied");
    assert.equal(first.block_count, 1);
    assert.deepEqual(first.bundle_removals, ["@local/knowu-mcp"]);
    assert.equal(fs.readFileSync(fresh.patchPath, "utf8"), "# fresh DSH profile\n[]\n", "empty-list patch is untouched");
    assert.equal(backupOf(fresh.patchPath).length, 0);
    assert.equal(backupOf(fresh.packagePath).length, 1);
    assert.equal(backupOf(fresh.agentsPath).length, 1);
    assert.equal(first.backups.length, 2);
    assert.equal(runApply(fresh.paths, PARAMS).status, "unchanged");
  } finally {
    rmrf(fresh.dir);
  }
});

test("removeBundleEntriesFromPackageJsonText is byte-surgical for first/middle/last/multiple and minified input", () => {
  const cases = [
    ['{"dsh":{"profile":{"bundles":["a","b","c"]}}}', ["a"], ["b", "c"]],
    ['{"dsh":{"profile":{"bundles":["a","b","c"]}}}', ["b"], ["a", "c"]],
    ['{"dsh":{"profile":{"bundles":["a","b","c"]}}}', ["c"], ["a", "b"]],
    ['{"dsh":{"profile":{"bundles":["a","b","c"]}}}', ["a", "c"], ["b"]],
    ['{\n  "dsh": {\n    "profile": {\n      "bundles": [\n        "@local/knowu-mcp",\n        "@local/keep"\n      ]\n    }\n  }\n}\n', ["@local/knowu-mcp"], ["@local/keep"]],
  ];
  for (const [text, remove, expect] of cases) {
    const out = removeBundleEntriesFromPackageJsonText(text, remove);
    assert.deepEqual(JSON.parse(out).dsh.profile.bundles, expect);
  }
  const pretty = '{\n  "dsh": {\n    "profile": {\n      "bundles": [\n        "@local/knowu-mcp",\n        "@local/keep"\n      ]\n    }\n  }\n}\n';
  assert.equal(
    removeBundleEntriesFromPackageJsonText(pretty, ["@local/knowu-mcp"]),
    '{\n  "dsh": {\n    "profile": {\n      "bundles": [\n        "@local/keep"\n      ]\n    }\n  }\n}\n',
  );
  assert.throws(
    () => removeBundleEntriesFromPackageJsonText(pretty, ["@local/missing"]),
    (error) => error.code === "duplicate_knowu_mcp_entry",
  );
});
