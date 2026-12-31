import assert from "node:assert/strict";
import fs from "node:fs";
import path from "node:path";
import test from "node:test";

import { AccessError, runApply, runRollback, runUnapply } from "../../plugin/lib/access.mjs";
import { acquireLock } from "../../plugin/lib/fs-atomic.mjs";
import { scanPatchYaml } from "../../plugin/lib/host-config.mjs";
import { inspectBytes, scanBlock } from "../../plugin/lib/managed-block.mjs";
import { createParams } from "../../plugin/lib/params.mjs";
import { resolvePaths } from "../../plugin/lib/paths.mjs";
import { BLOCK_SHA256, STABLE_CORE_END } from "../../plugin/generated/stable-core.mjs";
import { rmrf, sha256, tempDir, writeFile } from "./helpers.mjs";

const PARAMS = createParams({ overridesFile: null });

function fixture({ hooksOnlyInBundles = false, duplicateBlock = false, competingBundle = false } = {}) {
  const dir = tempDir("knowu-access-");
  const dshHome = path.join(dir, "dsh");
  const profileDir = path.join(dshHome, "profiles", "desktop");
  const dataRoot = path.join(dir, "data");
  const userText = Buffer.concat([Buffer.from([0xef, 0xbb, 0xbf]), Buffer.from("用户 AGENTS 文本\r\n保留空白  \r\n", "utf8")]);
  const agents = duplicateBlock
    ? `${renderBlockFragment()}${renderBlockFragment()}`
    : userText.toString("utf8");
  writeFile(path.join(dshHome, "AGENTS.md"), agents);
  const hooksCode = writeFile(path.join(dir, "old-hooks", "index.js"), "export const oldHooksCode = true;\n");
  const bundles = ["dsh-knowu"];
  if (!hooksOnlyInBundles || true) bundles.push("@local/knowu-dsh-hooks");
  if (competingBundle) {
    writeFile(
      path.join(profileDir, "node_modules", "@local", "knowu-dsh-hooks", "package.json"),
      JSON.stringify({
        name: "@local/knowu-dsh-hooks",
        version: "0.3.2",
        private: true,
        type: "module",
        dsh: { bundle: { patch: "./cordis.patch.yml" } },
      }),
    );
    writeFile(
      path.join(profileDir, "node_modules", "@local", "knowu-dsh-hooks", "cordis.patch.yml"),
      "- insert:\n    - id: knowu-mcp\n      name: '@deepseek-ai/dsh-mcp-client'\n      config:\n        serverName: knowu\n        transport: streamable-http\n        url: http://127.0.0.1:9/mcp\n",
    );
  }
  writeFile(
    path.join(profileDir, "package.json"),
    JSON.stringify({
      name: "profile-desktop",
      private: true,
      dependencies: { "dsh-knowu": "link:..", "@local/knowu-dsh-hooks": "link:old-hooks" },
      dsh: { profile: { bundles } },
    }, null, 2),
  );
  const patch = [
    "- id: knowu-dsh-hooks",
    '  name: "@local/knowu-dsh-hooks"',
    "  config:",
    "    preStepWaitMs: 10",
    "- insert:",
    "    - id: third-party-bridge",
    "      name: '@deepseek-ai/dsh-mcp-client'",
    "      config:",
    "        serverName: dsh-bridge",
    "        transport: stdio",
    "        command: node",
    "        args: [server.mjs]",
    "    - id: third-party-skill",
    "      name: '@deepseek-ai/dsh-agent-instructions'",
    "      config:",
    "        section: |",
    "          多行文本不应被解析成键值对",
    "          still: not a key line",
    "- id: manual-knowu",
    "  name: '@deepseek-ai/dsh-mcp-client'",
    "  config:",
    "    serverName: knowu",
    "    transport: stdio",
    "    command: node",
    "    args: ['manual.mjs']",
    "",
  ].join("\n");
  writeFile(path.join(profileDir, "cordis.patch.yml"), patch);
  const paths = resolvePaths({ params: PARAMS, dshHome, profileDir, dataRoot });
  return { dir, dshHome, profileDir, dataRoot, paths, userBytes: duplicateBlock ? null : userText, patch, hooksCode };
}

function renderBlockFragment() {
  return "<!-- knowu:begin -->\n<!-- knowu:version:2026-12-01.1 -->\nold\n<!-- knowu:end -->\n";
}

function shortLockParams(dir) {
  const file = path.join(dir, "short-lock-params.json");
  writeFile(file, JSON.stringify({
    schema_version: 1,
    overrides: { "access.lock.timeout_ms": 80 },
  }));
  return createParams({ overridesFile: file });
}

test("apply: managed block at EOF, legacy hooks disabled by override row, third-party prefix bytes untouched, idempotent", () => {
  const env = fixture();
  try {
    const first = runApply(env.paths, PARAMS);
    assert.equal(first.status, "applied");
    assert.equal(first.block_count, 1);
    assert.equal(first.block_version, "2026-12-30.5");
    assert.equal(first.block_sha256, BLOCK_SHA256);
    assert.equal(first.outside_sha256, sha256(env.userBytes));
    assert.equal(first.old_hooks_state, "disabled");
    assert.equal(first.knowu_mcp_entries, 1);
    assert.equal(first.third_party_unchanged, true);
    assert.equal(first.competing_knowu_entries_remaining, 0);
    assert.equal(first.backups.length, 2);
    for (const backup of first.backups) assert.ok(fs.existsSync(backup));
    const afterAgents = fs.readFileSync(path.join(env.dshHome, "AGENTS.md"));
    const scan = scanBlock(afterAgents);
    assert.equal(scan.regionEnd, afterAgents.length);
    assert.equal(sha256(scan.outside), sha256(env.userBytes));
    assert.equal(inspectBytes(afterAgents).blockSha256, BLOCK_SHA256);

    const afterPatch = fs.readFileSync(path.join(env.profileDir, "cordis.patch.yml"), "utf8");
    assert.ok(afterPatch.startsWith(env.patch), "existing profile patch bytes must be preserved verbatim");
    assert.ok(afterPatch.includes("- id: knowu-dsh-hooks\n  disabled: true"));
    assert.ok(afterPatch.includes("- id: manual-knowu\n  disabled: true"));
    const records = scanPatchYaml(afterPatch);
    const thirdParty = records.filter((record) => record.id === "third-party-bridge" || record.id === "third-party-skill");
    assert.equal(thirdParty.length, 2);
    assert.ok(thirdParty.every((record) => record.disabled === null && record.serverName !== "knowu"));
    assert.ok(fs.readFileSync(env.hooksCode, "utf8").includes("oldHooksCode"));
    assert.equal(fs.existsSync(path.join(env.dir, "old-hooks", "index.js")), true);

    const second = runApply(env.paths, PARAMS);
    assert.equal(second.status, "unchanged");
    assert.deepEqual(second.backups, []);
    assert.equal(inspectBytes(fs.readFileSync(path.join(env.dshHome, "AGENTS.md"))).blockCount, 1);
    assert.equal(fs.readdirSync(env.dshHome).filter((name) => name.startsWith("AGENTS.md.bak_knowu_")).length, 1);
    assert.equal(fs.readFileSync(path.join(env.profileDir, "cordis.patch.yml"), "utf8"), afterPatch);
  } finally {
    rmrf(env.dir);
  }
});

test("unapply removes only the managed block and keeps profile changes", () => {
  const env = fixture();
  try {
    runApply(env.paths, PARAMS);
    const patchAfterApply = fs.readFileSync(path.join(env.profileDir, "cordis.patch.yml"), "utf8");
    const removed = runUnapply(env.paths, PARAMS);
    assert.equal(removed.status, "removed");
    assert.equal(removed.block_count, 0);
    assert.equal(removed.profile_kept, true);
    assert.match(removed.rollback_hint, /rollback/);
    assert.deepEqual(fs.readFileSync(path.join(env.dshHome, "AGENTS.md")), env.userBytes);
    assert.equal(fs.readFileSync(path.join(env.profileDir, "cordis.patch.yml"), "utf8"), patchAfterApply);
    const absent = runUnapply(env.paths, PARAMS);
    assert.equal(absent.status, "absent");
    assert.deepEqual(absent.backups, []);
  } finally {
    rmrf(env.dir);
  }
});

test("apply writes a minimal undo receipt and rollback restores pre-apply AGENTS.md, patch and package bytes", () => {
  const env = fixture({ competingBundle: true });
  try {
    const agentsPath = path.join(env.dshHome, "AGENTS.md");
    const patchPath = path.join(env.profileDir, "cordis.patch.yml");
    const packagePath = path.join(env.profileDir, "package.json");
    const originalAgents = fs.readFileSync(agentsPath);
    const originalPatch = fs.readFileSync(patchPath);
    const originalPackage = fs.readFileSync(packagePath);
    const applied = runApply(env.paths, PARAMS);
    assert.equal(applied.status, "applied");
    assert.equal(applied.apply_receipt.written, true);
    const receiptPath = path.join(env.paths.connectDir, "apply-receipt.json");
    assert.equal(fs.existsSync(receiptPath), true);
    const receipt = JSON.parse(fs.readFileSync(receiptPath, "utf8"));
    assert.deepEqual(receipt.profile.package.removed_bundles, ["@local/knowu-dsh-hooks"]);
    assert.deepEqual(receipt.profile.patch.disable_ids, ["knowu-dsh-hooks", "manual-knowu"]);

    const rolled = runRollback(env.paths, PARAMS);
    assert.equal(rolled.status, "rolled_back");
    assert.equal(rolled.block.status, "removed");
    assert.equal(rolled.profile.patch.action, "restored");
    assert.equal(rolled.profile.package.action, "restored");
    assert.deepEqual(fs.readFileSync(agentsPath), originalAgents);
    assert.deepEqual(fs.readFileSync(patchPath), originalPatch);
    assert.deepEqual(fs.readFileSync(packagePath), originalPackage);
    assert.ok(rolled.backups.length >= 2);
    assert.equal(fs.existsSync(receiptPath), false);
    const again = runRollback(env.paths, PARAMS);
    assert.equal(again.status, "unchanged");
    const reapplied = runApply(env.paths, PARAMS);
    assert.equal(reapplied.status, "applied");
  } finally {
    rmrf(env.dir);
  }
});

test("rollback refuses to guess profile rows changed after apply and keeps the receipt for manual recovery", () => {
  const env = fixture({ competingBundle: true });
  try {
    runApply(env.paths, PARAMS);
    const patchPath = path.join(env.profileDir, "cordis.patch.yml");
    const packagePath = path.join(env.profileDir, "package.json");
    const agentsPath = path.join(env.dshHome, "AGENTS.md");
    const laterRow = "- id: later-plugin\n  name: later-plugin\n";
    fs.writeFileSync(patchPath, `${fs.readFileSync(patchPath, "utf8")}${laterRow}`);
    const patchAfter = fs.readFileSync(patchPath);
    const rolled = runRollback(env.paths, PARAMS);
    assert.equal(rolled.status, "manual_required");
    assert.equal(rolled.profile.patch.action, "manual_required");
    assert.deepEqual(fs.readFileSync(patchPath), patchAfter, "later profile edits must never be overwritten");
    assert.deepEqual(fs.readFileSync(agentsPath), env.userBytes, "managed block is still removed");
    assert.equal(rolled.profile.package.action, "restored");
    assert.deepEqual(JSON.parse(fs.readFileSync(packagePath, "utf8")).dsh.profile.bundles, ["dsh-knowu", "@local/knowu-dsh-hooks"]);
    assert.equal(fs.existsSync(path.join(env.paths.connectDir, "apply-receipt.json")), true);
    assert.ok(rolled.manual_actions.some((message) => message.includes("cordis.patch.yml")));
  } finally {
    rmrf(env.dir);
  }
});

test("rollback skips restoring a removed bundle when its dependency is gone", () => {
  const env = fixture({ competingBundle: true });
  try {
    runApply(env.paths, PARAMS);
    const packagePath = path.join(env.profileDir, "package.json");
    const doc = JSON.parse(fs.readFileSync(packagePath, "utf8"));
    delete doc.dependencies["@local/knowu-dsh-hooks"];
    fs.writeFileSync(packagePath, JSON.stringify(doc, null, 2));
    const rolled = runRollback(env.paths, PARAMS);
    assert.equal(rolled.profile.package.action, "skipped");
    assert.deepEqual(rolled.profile.package.skipped_bundles, [{ bundle: "@local/knowu-dsh-hooks", reason: "dependency_missing" }]);
    assert.deepEqual(JSON.parse(fs.readFileSync(packagePath, "utf8")).dsh.profile.bundles, ["dsh-knowu"]);
  } finally {
    rmrf(env.dir);
  }
});

test("rollback keeps the receipt and reports partial when block removal fails, and retry completes idempotently", () => {
  const env = fixture({ competingBundle: true });
  try {
    const agentsPath = path.join(env.dshHome, "AGENTS.md");
    const patchPath = path.join(env.profileDir, "cordis.patch.yml");
    const packagePath = path.join(env.profileDir, "package.json");
    const receiptPath = path.join(env.paths.connectDir, "apply-receipt.json");
    const originalAgents = fs.readFileSync(agentsPath);
    const originalPatch = fs.readFileSync(patchPath);
    const originalPackage = fs.readFileSync(packagePath);
    runApply(env.paths, PARAMS);
    const params = shortLockParams(env.dir);
    const held = acquireLock(`${agentsPath}.knowu.lock`, 1000);
    let firstError = null;
    try {
      try { runRollback(env.paths, params); } catch (error) { firstError = error; }
    } finally {
      held.release();
    }
    assert.ok(firstError instanceof AccessError, `rollback should fail while AGENTS.md is locked: ${firstError}`);
    assert.equal(firstError.code, "rollback_partial_failed");
    assert.equal(firstError.partial, true);
    assert.ok(firstError.details.backups.length >= 2, "profile backups must be reported on partial failure");
    assert.deepEqual(fs.readFileSync(patchPath), originalPatch, "patch was already restored before the block failure");
    assert.deepEqual(fs.readFileSync(packagePath), originalPackage, "package was already restored before the block failure");
    assert.notDeepEqual(fs.readFileSync(agentsPath), originalAgents, "managed block must still be present");
    assert.equal(fs.existsSync(receiptPath), true, "receipt must be retained for retry");
    const retried = runRollback(env.paths, params);
    assert.equal(retried.status, "rolled_back");
    assert.equal(retried.profile.patch.action, "already_restored");
    assert.equal(retried.profile.package.action, "already_restored");
    assert.equal(retried.block.status, "removed");
    assert.deepEqual(fs.readFileSync(agentsPath), originalAgents);
    assert.deepEqual(fs.readFileSync(patchPath), originalPatch);
    assert.deepEqual(fs.readFileSync(packagePath), originalPackage);
    assert.equal(fs.existsSync(receiptPath), false);
    assert.equal(runRollback(env.paths, params).status, "unchanged");
  } finally {
    rmrf(env.dir);
  }
});

test("rollback reports partial accurately when a later profile write fails, and retry finishes the remaining work", () => {
  const env = fixture({ competingBundle: true });
  try {
    const agentsPath = path.join(env.dshHome, "AGENTS.md");
    const patchPath = path.join(env.profileDir, "cordis.patch.yml");
    const packagePath = path.join(env.profileDir, "package.json");
    const receiptPath = path.join(env.paths.connectDir, "apply-receipt.json");
    const originalAgents = fs.readFileSync(agentsPath);
    const originalPatch = fs.readFileSync(patchPath);
    const originalPackage = fs.readFileSync(packagePath);
    runApply(env.paths, PARAMS);
    const params = shortLockParams(env.dir);
    const held = acquireLock(`${packagePath}.knowu.lock`, 1000);
    let firstError = null;
    try {
      try { runRollback(env.paths, params); } catch (error) { firstError = error; }
    } finally {
      held.release();
    }
    assert.ok(firstError instanceof AccessError, `rollback should fail while package.json is locked: ${firstError}`);
    assert.equal(firstError.code, "host_config_locked");
    assert.equal(firstError.partial, true);
    assert.deepEqual(fs.readFileSync(patchPath), originalPatch, "earlier patch write already happened");
    assert.notDeepEqual(fs.readFileSync(packagePath), originalPackage, "package write did not happen yet");
    assert.notDeepEqual(fs.readFileSync(agentsPath), originalAgents);
    assert.equal(fs.existsSync(receiptPath), true);
    const retried = runRollback(env.paths, params);
    assert.equal(retried.status, "rolled_back");
    assert.equal(retried.profile.patch.action, "already_restored");
    assert.equal(retried.profile.package.action, "restored");
    assert.deepEqual(fs.readFileSync(agentsPath), originalAgents);
    assert.deepEqual(fs.readFileSync(patchPath), originalPatch);
    assert.deepEqual(fs.readFileSync(packagePath), originalPackage);
    assert.equal(fs.existsSync(receiptPath), false);
  } finally {
    rmrf(env.dir);
  }
});

test("apply refuses malformed prompt file or missing plugin with zero writes", () => {
  const env = fixture({ duplicateBlock: true });
  try {
    const before = fs.readFileSync(path.join(env.dshHome, "AGENTS.md"));
    assert.throws(() => runApply(env.paths, PARAMS), (error) => error instanceof AccessError && error.code === "managed_block_duplicate");
    assert.deepEqual(fs.readFileSync(path.join(env.dshHome, "AGENTS.md")), before);
    assert.equal(fs.readFileSync(path.join(env.profileDir, "cordis.patch.yml"), "utf8"), env.patch);
  } finally {
    rmrf(env.dir);
  }
});

test("apply/unapply refuse malformed version line with zero writes", () => {
  const env = fixture();
  try {
    const agentsPath = path.join(env.dshHome, "AGENTS.md");
    const malformed = "user\r\n<!-- knowu:begin -->\n<!-- knowu:version:garbage-line -->\nbody\n<!-- knowu:end -->\n";
    fs.writeFileSync(agentsPath, malformed);
    const before = fs.readFileSync(agentsPath);
    for (const operation of [runApply, runUnapply]) {
      assert.throws(
        () => operation(env.paths, PARAMS),
        (error) => error instanceof AccessError && error.code === "managed_block_malformed",
      );
      assert.deepEqual(fs.readFileSync(agentsPath), before);
      assert.equal(fs.readFileSync(path.join(env.profileDir, "cordis.patch.yml"), "utf8"), env.patch);
    }
    assert.equal(fs.readdirSync(env.dshHome).filter((name) => name.includes(".knowu.tmp.")).length, 0);
    assert.equal(fs.readdirSync(env.dshHome).filter((name) => name.includes(".bak_knowu_")).length, 0);
  } finally {
    rmrf(env.dir);
  }
});

test("legacy hooks installed only via bundles (no disable-able row) fails closed without deleting code", () => {
  const env = fixture();
  try {
    const patchWithoutHooksRow = env.patch
      .replace("- id: knowu-dsh-hooks\n", "- id: unrelated-row\n")
      .replace('  name: "@local/knowu-dsh-hooks"', '  name: "unrelated-plugin"');
    fs.writeFileSync(path.join(env.profileDir, "cordis.patch.yml"), patchWithoutHooksRow);
    const beforeAgents = fs.readFileSync(path.join(env.dshHome, "AGENTS.md"));
    assert.throws(
      () => runApply(env.paths, PARAMS),
      (error) => error instanceof AccessError && error.code === "legacy_hooks_disable_failed",
    );
    assert.deepEqual(fs.readFileSync(path.join(env.dshHome, "AGENTS.md")), beforeAgents);
    assert.equal(fs.readFileSync(path.join(env.profileDir, "cordis.patch.yml"), "utf8"), patchWithoutHooksRow);
    assert.equal(fs.existsSync(env.hooksCode), true);
  } finally {
    rmrf(env.dir);
  }
});

test("plugin not installed in profile fails before any write", () => {
  const env = fixture();
  try {
    const pkgPath = path.join(env.profileDir, "package.json");
    const doc = JSON.parse(fs.readFileSync(pkgPath, "utf8"));
    doc.dependencies = { "@local/knowu-dsh-hooks": doc.dependencies["@local/knowu-dsh-hooks"] };
    doc.dsh.profile.bundles = ["@local/knowu-dsh-hooks"];
    fs.writeFileSync(pkgPath, JSON.stringify(doc));
    const beforeAgents = fs.readFileSync(path.join(env.dshHome, "AGENTS.md"));
    assert.throws(
      () => runApply(env.paths, PARAMS),
      (error) => error instanceof AccessError && error.code === "host_config_invalid" && error.details.reason === "knowu_mcp_entry_missing",
    );
    assert.deepEqual(fs.readFileSync(path.join(env.dshHome, "AGENTS.md")), beforeAgents);
  } finally {
    rmrf(env.dir);
  }
});

test("YAML scanner rejects tabs/invalid top level and keeps block scalar text opaque", () => {
  assert.throws(() => scanPatchYaml("- id: x\n\tname: y\n"), (error) => error.code === "host_config_invalid");
  assert.throws(() => scanPatchYaml("id: x\nname: y\n"), (error) => error.code === "host_config_invalid");
  const records = scanPatchYaml("- id: a\n  name: b\n  config:\n    section: |\n      id: not-a-row\n      name: not-a-row\n- id: c\n  name: d\n");
  assert.deepEqual(records.filter((record) => record.id).map((record) => record.id), ["a", "c"]);
  assert.deepEqual(scanPatchYaml("# fresh DSH profile template\n# comments\n[]\n"), []);
  void STABLE_CORE_END;
});
