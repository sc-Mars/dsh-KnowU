import assert from "node:assert/strict";
import { spawnSync } from "node:child_process";
import crypto from "node:crypto";
import fs from "node:fs";
import path from "node:path";
import test from "node:test";

import {
  BLOCK_SHA256,
  STABLE_CORE_BEGIN,
  STABLE_CORE_CHARS,
  STABLE_CORE_END,
  STABLE_CORE_SHA256,
  STABLE_CORE_TEXT,
  STABLE_CORE_VERSION,
  renderManagedBlock,
  renderStableCore,
} from "../../plugin/generated/stable-core.mjs";
import { acquireLock, atomicReplace, sha256Hex } from "../../plugin/lib/fs-atomic.mjs";
import { createParams } from "../../plugin/lib/params.mjs";
import {
  computeApply,
  computeUnapply,
  inspectBytes,
  runManagedOperation,
  scanBlock,
} from "../../plugin/lib/managed-block.mjs";
import { REPO_ROOT, rmrf, tempDir, writeFile } from "./helpers.mjs";

function ct3() {
  return JSON.parse(fs.readFileSync(path.join(REPO_ROOT, "spec", "ct03_prompt_block.json"), "utf8"));
}

test("generated stable core equals CT-3 bytes, digests and length", () => {
  const doc = ct3();
  const expectedText = renderStableCore(null, { silent: true });
  assert.equal(STABLE_CORE_TEXT, expectedText);
  assert.equal(STABLE_CORE_VERSION, doc.markers.version);
  assert.equal(STABLE_CORE_VERSION, "2026-12-30.5");
  assert.equal(SHA(STABLE_CORE_TEXT), doc.block_render.stable_core_sha256);
  assert.equal(STABLE_CORE_SHA256, doc.block_render.instructions_sha256);
  assert.equal([...STABLE_CORE_TEXT].length, 1599);
  assert.equal(STABLE_CORE_CHARS, 1599);
  const block = renderManagedBlock();
  assert.equal(SHA(block), doc.block_render.block_sha256);
  assert.equal(block, `${STABLE_CORE_BEGIN}\n<!-- knowu:version:2026-12-30.5 -->\n${STABLE_CORE_TEXT}${STABLE_CORE_END}\n`);
  assert.equal(BLOCK_SHA256, doc.block_render.block_sha256);
});

function SHA(text) {
  return crypto.createHash("sha256").update(Buffer.from(text, "utf8")).digest("hex");
}

test("apply/unapply algorithm: append at EOF, idempotent, outside bytes preserved", () => {
  const dir = tempDir();
  try {
    const target = path.join(dir, "AGENTS.md");
    const original = Buffer.concat([
      Buffer.from([0xef, 0xbb, 0xbf]),
      Buffer.from("用户文本\r\nline2  \r\n\tindented\nno trailing newline", "utf8"),
    ]);
    fs.writeFileSync(target, original);
    const first = runManagedOperation({ targetPath: target, operation: "apply", lockTimeoutMs: 1000 });
    assert.equal(first.status, "applied");
    assert.equal(first.bytes_written, true);
    assert.equal(first.block_count, 1);
  assert.equal(first.block_version, "2026-12-30.5");
    assert.equal(first.block_sha256, BLOCK_SHA256);
    assert.equal(first.outside_sha256, sha256Hex(original));
    assert.equal(first.backups.length, 1);
    assert.equal(fs.readFileSync(first.backups[0]).toString("base64"), original.toString("base64"));
    const after = fs.readFileSync(target);
    assert.ok(after.toString("utf8").endsWith(renderManagedBlock()));
    const scan = scanBlock(after);
    assert.equal(scan.regionEnd, after.length);
    assert.equal(sha256Hex(scan.outside), sha256Hex(original));

    const second = runManagedOperation({ targetPath: target, operation: "apply", lockTimeoutMs: 1000 });
    assert.equal(second.status, "unchanged");
    assert.equal(second.bytes_written, false);
    assert.deepEqual(second.backups, []);
    assert.equal(inspectBytes(fs.readFileSync(target)).blockCount, 1);
    const third = runManagedOperation({ targetPath: target, operation: "apply", lockTimeoutMs: 1000 });
    assert.equal(third.status, "unchanged");
    assert.equal(scanBlock(fs.readFileSync(target)).count, 1);

    const removed = runManagedOperation({ targetPath: target, operation: "unapply", lockTimeoutMs: 1000 });
    assert.equal(removed.status, "removed");
    assert.equal(removed.block_count, 0);
    assert.equal(removed.outside_sha256, sha256Hex(original));
    assert.deepEqual(fs.readFileSync(target), original);
    const absent = runManagedOperation({ targetPath: target, operation: "unapply", lockTimeoutMs: 1000 });
    assert.equal(absent.status, "absent");
    assert.deepEqual(absent.backups, []);
  } finally {
    rmrf(dir);
  }
});

test("apply on missing file writes only the block; different-version block replaced at EOF", () => {
  const dir = tempDir();
  try {
    const target = path.join(dir, "AGENTS.md");
    const fresh = runManagedOperation({ targetPath: target, operation: "apply", lockTimeoutMs: 1000 });
    assert.equal(fresh.status, "applied");
    assert.deepEqual(fresh.backups, []);
    assert.equal(fs.readFileSync(target, "utf8"), renderManagedBlock());

    const oldBlock = `${STABLE_CORE_BEGIN}\n<!-- knowu:version:2026-01-01.1 -->\nold text\n${STABLE_CORE_END}\n`;
    const userAfter = "用户块后文本\n";
    fs.writeFileSync(target, Buffer.from(`head\n${oldBlock}${userAfter}`, "utf8"));
    const replaced = runManagedOperation({ targetPath: target, operation: "apply", lockTimeoutMs: 1000 });
    assert.equal(replaced.status, "applied");
    assert.equal(replaced.block_count, 1);
    assert.equal(replaced.block_version, "2026-12-30.5");
    assert.equal(replaced.block_sha256, BLOCK_SHA256);
    // The LF directly before begin belongs to the managed region (PB-06), so "head" and the text that
    // followed the old block become adjacent in outside.
    const expectedOutside = Buffer.from(`head${userAfter}`, "utf8");
    assert.equal(replaced.outside_sha256, sha256Hex(expectedOutside));
    const text = fs.readFileSync(target, "utf8");
    assert.ok(text.endsWith(renderManagedBlock()));
    assert.ok(!text.includes("2026-01-01.1"));
    assert.equal(text.split(STABLE_CORE_BEGIN).length - 1, 1);
    assert.equal(scanBlock(fs.readFileSync(target)).outside.toString("utf8"), `head${userAfter}`);
  } finally {
    rmrf(dir);
  }
});

test("duplicate/malformed markers and non-UTF-8 are refused with zero writes", () => {
  const dir = tempDir();
  try {
    const target = path.join(dir, "AGENTS.md");
    const cases = [
      [`${STABLE_CORE_BEGIN}\na\n${STABLE_CORE_END}\n${STABLE_CORE_BEGIN}\nb\n${STABLE_CORE_END}\n`, "managed_block_duplicate"],
      [`${STABLE_CORE_BEGIN}\nno end\n`, "managed_block_malformed"],
      [`${STABLE_CORE_END}\n${STABLE_CORE_BEGIN}\n`, "managed_block_malformed"],
      [`prefix ${STABLE_CORE_BEGIN}\n${STABLE_CORE_END}\n`, "managed_block_malformed"],
      [Buffer.from([0xff, 0xfe, 0x00, 0x01]), "prompt_file_unreadable"],
    ];
    for (const [content, code] of cases) {
      fs.writeFileSync(target, content);
      const before = fs.readFileSync(target);
      assert.throws(
        () => runManagedOperation({ targetPath: target, operation: "apply", lockTimeoutMs: 1000 }),
        (error) => error.code === code,
      );
      assert.deepEqual(fs.readFileSync(target), before);
      assert.equal(fs.readdirSync(dir).filter((name) => name.includes(".knowu.tmp.")).length, 0);
    }
    assert.ok(!computeApply(Buffer.from(`${STABLE_CORE_BEGIN}\n${STABLE_CORE_BEGIN}\n`)).ok);
    assert.equal(computeUnapply(Buffer.from("plain\n")).status, "absent");
    assert.equal(fs.readdirSync(dir).filter((name) => name.endsWith(".bak_knowu_x")).length, 0);
  } finally {
    rmrf(dir);
  }
});

test("malformed version lines are refused with zero writes for apply and unapply", () => {
  const dir = tempDir();
  try {
    const target = path.join(dir, "AGENTS.md");
    const version = "<!-- knowu:version:2026-12-30.5 -->";
    const cases = [
      ["missing version line", `${STABLE_CORE_BEGIN}\nbody text\n${STABLE_CORE_END}\n`],
      ["no line between markers", `${STABLE_CORE_BEGIN}\n${STABLE_CORE_END}\n`],
      ["misplaced version line", `${STABLE_CORE_BEGIN}\nbody first\n${version}\n${STABLE_CORE_END}\n`],
      ["garbage version syntax", `${STABLE_CORE_BEGIN}\n<!-- knowu:version:garbage-line -->\ntext\n${STABLE_CORE_END}\n`],
      ["date wrong shape", `${STABLE_CORE_BEGIN}\n<!-- knowu:version:2026-1-1.1 -->\ntext\n${STABLE_CORE_END}\n`],
      ["indented version line", `${STABLE_CORE_BEGIN}\n  ${version}\ntext\n${STABLE_CORE_END}\n`],
      ["trailing spaces", `${STABLE_CORE_BEGIN}\n${version}  \ntext\n${STABLE_CORE_END}\n`],
      ["trailing tab", `${STABLE_CORE_BEGIN}\n${version}\t\ntext\n${STABLE_CORE_END}\n`],
      ["duplicate version line", `${STABLE_CORE_BEGIN}\n${version}\ntext\n${version}\n${STABLE_CORE_END}\n`],
      ["duplicate different version", `${STABLE_CORE_BEGIN}\n${version}\ntext\n<!-- knowu:version:2026-01-01.1 -->\n${STABLE_CORE_END}\n`],
      ["indented duplicate version", `${STABLE_CORE_BEGIN}\n${version}\ntext\n  ${version}\n${STABLE_CORE_END}\n`],
    ];
    for (const [label, block] of cases) {
      const original = Buffer.from(`用户前缀\r\n${block}`, "utf8");
      fs.writeFileSync(target, original);
      const apply = computeApply(original);
      assert.equal(apply.ok, false, `${label}: computeApply must refuse`);
      assert.equal(apply.reason, "managed_block_malformed", label);
      assert.deepEqual(apply.newFile, original, `${label}: computeApply must keep bytes`);
      const unapply = computeUnapply(original);
      assert.equal(unapply.ok, false, `${label}: computeUnapply must refuse`);
      assert.equal(unapply.reason, "managed_block_malformed", label);
      assert.deepEqual(unapply.newFile, original, `${label}: computeUnapply must keep bytes`);
      assert.equal(scanBlock(original).kind, "malformed", label);
      assert.equal(inspectBytes(original).malformed, "managed_block_malformed", label);
      for (const operation of ["apply", "unapply"]) {
        assert.throws(
          () => runManagedOperation({ targetPath: target, operation, lockTimeoutMs: 1000 }),
          (error) => error.code === "managed_block_malformed",
          `${label}: ${operation} must refuse`,
        );
        assert.deepEqual(fs.readFileSync(target), original, `${label}: ${operation} must leave target bytes unchanged`);
      }
      assert.equal(fs.readdirSync(dir).filter((name) => name.includes(".knowu.tmp.")).length, 0, `${label}: no temp leftover`);
      assert.equal(fs.readdirSync(dir).filter((name) => name.includes(".bak_knowu_")).length, 0, `${label}: no backup`);
    }
  } finally {
    rmrf(dir);
  }
});

test("CRLF managed blocks are recognized, normalized on next write, and keep outside bytes exact", () => {
  const dir = tempDir();
  try {
    const target = path.join(dir, "AGENTS.md");
    const head = Buffer.from("用户前缀\r\n", "utf8");
    const tail = Buffer.from("尾后文字\r\n", "utf8");
    const crlfBlock = renderManagedBlock().replaceAll("\n", "\r\n");
    fs.writeFileSync(target, Buffer.concat([head, Buffer.from(crlfBlock, "utf8"), tail]));
    const scan = scanBlock(fs.readFileSync(target));
    assert.equal(scan.kind, "ok");
    assert.equal(scan.present, true);
    assert.equal(inspectBytes(fs.readFileSync(target)).blockVersion, STABLE_CORE_VERSION);
    assert.deepEqual(scan.outside, Buffer.concat([Buffer.from("用户前缀", "utf8"), tail]));
    const applied = runManagedOperation({ targetPath: target, operation: "apply", lockTimeoutMs: 1000 });
    assert.equal(applied.status, "applied");
    const after = fs.readFileSync(target);
    assert.deepEqual(scanBlock(after).outside, Buffer.concat([Buffer.from("用户前缀", "utf8"), tail]));
    assert.ok(after.toString("utf8").endsWith(renderManagedBlock()));
    const removed = runManagedOperation({ targetPath: target, operation: "unapply", lockTimeoutMs: 1000 });
    assert.equal(removed.status, "removed");
    assert.deepEqual(fs.readFileSync(target), Buffer.concat([Buffer.from("用户前缀", "utf8"), tail]));
    // A CRLF version line inside an otherwise LF block is accepted as valid too.
    const mixed = Buffer.from(`${STABLE_CORE_BEGIN}\n<!-- knowu:version:2026-12-30.5 -->\r\nbody\n${STABLE_CORE_END}\n`, "utf8");
    assert.equal(scanBlock(mixed).kind, "ok");
  } finally {
    rmrf(dir);
  }
});

test("valid version line with old version or modified body is still replaced (PB-04)", () => {
  const root = tempDir();
  try {
    const variants = [
      ["old version", `<!-- knowu:version:2025-12-31.9 -->\nstale body\r\n  with odd whitespace\n`, "2025-12-31.9"],
      ["current version modified body", `<!-- knowu:version:2026-12-30.5 -->\nrewritten body\n`, "rewritten body"],
    ];
    for (const [label, inner, staleMarker] of variants) {
      const dir = path.join(root, label.replaceAll(/[^a-z0-9]+/gi, "-"));
      fs.mkdirSync(dir, { recursive: true });
      const target = path.join(dir, "AGENTS.md");
      const head = Buffer.concat([
        Buffer.from([0xef, 0xbb, 0xbf]),
        Buffer.from("用户头\r\n保留  \t", "utf8"),
      ]);
      const tail = Buffer.from("尾后文字\n", "utf8");
      const original = Buffer.concat([head, Buffer.from(`\n${STABLE_CORE_BEGIN}\n${inner}${STABLE_CORE_END}\n${tail.toString("utf8")}`, "utf8")]);
      const expectedOutside = Buffer.concat([head, tail]);
      fs.writeFileSync(target, original);
      assert.equal(scanBlock(original).kind, "ok", label);
      assert.equal(inspectBytes(original).malformed, null, label);

      const replaced = runManagedOperation({ targetPath: target, operation: "apply", lockTimeoutMs: 1000 });
      assert.equal(replaced.status, "applied", label);
      assert.equal(replaced.bytes_written, true, label);
      assert.equal(replaced.block_version, "2026-12-30.5", label);
      assert.equal(replaced.block_sha256, BLOCK_SHA256, label);
      assert.equal(replaced.outside_sha256, sha256Hex(expectedOutside), label);
      assert.equal(replaced.backups.length, 1, label);
      const afterReplace = fs.readFileSync(target);
      assert.deepEqual(scanBlock(afterReplace).outside, expectedOutside, label);
      assert.ok(afterReplace.toString("utf8").endsWith(renderManagedBlock()), label);
      assert.ok(!afterReplace.toString("utf8").includes(staleMarker), label);
      assert.equal(afterReplace.toString("utf8").split(STABLE_CORE_BEGIN).length - 1, 1, label);

      const backupsBefore = fs.readdirSync(dir).filter((name) => name.includes(".bak_knowu_")).length;
      const again = runManagedOperation({ targetPath: target, operation: "apply", lockTimeoutMs: 1000 });
      assert.equal(again.status, "unchanged", label);
      assert.equal(again.bytes_written, false, label);
      assert.deepEqual(again.backups, [], label);
      assert.deepEqual(fs.readFileSync(target), afterReplace, label);
      assert.equal(fs.readdirSync(dir).filter((name) => name.includes(".bak_knowu_")).length, backupsBefore, label);

      const removed = runManagedOperation({ targetPath: target, operation: "unapply", lockTimeoutMs: 1000 });
      assert.equal(removed.status, "removed", label);
      assert.equal(removed.block_count, 0, label);
      assert.deepEqual(fs.readFileSync(target), expectedOutside, label);
    }
  } finally {
    rmrf(root);
  }
});

test("access CLI refuses malformed version lines with non-zero exit and zero writes", () => {
  const dir = tempDir();
  try {
    const dshHome = path.join(dir, "dsh");
    const target = path.join(dshHome, "AGENTS.md");
    const malformed = Buffer.from(
      `user\r\n${STABLE_CORE_BEGIN}\n<!-- knowu:version:garbage-line -->\ntext\n${STABLE_CORE_END}\n`,
      "utf8",
    );
    writeFile(target, malformed);
    const cli = path.join(REPO_ROOT, "bin", "dsh-knowu-access.mjs");
    const commonArgs = [
      "--json",
      "--dsh-home", dshHome,
      "--profile-dir", path.join(dir, "profile"),
      "--data-root", path.join(dir, "data"),
      "--plugin-dir", path.join(dir, "plugin"),
    ];
    for (const command of ["apply", "unapply"]) {
      const result = spawnSync(process.execPath, [cli, command, ...commonArgs], { encoding: "utf8", timeout: 30000 });
      assert.notEqual(result.status, 0, `${command} must exit non-zero`);
      const payload = JSON.parse(result.stdout);
      assert.equal(payload.ok, false, command);
      assert.equal(payload.status, "refused", command);
      assert.equal(payload.error.code, "managed_block_malformed", command);
      assert.deepEqual(fs.readFileSync(target), malformed, `${command} must leave target bytes unchanged`);
      assert.equal(fs.readdirSync(dshHome).filter((name) => name.includes(".knowu.tmp.")).length, 0, command);
      assert.equal(fs.readdirSync(dshHome).filter((name) => name.includes(".bak_knowu_")).length, 0, command);
    }
  } finally {
    rmrf(dir);
  }
});

test("access CLI path flags isolate parameters from an unrelated default-home file", () => {
  const dir = tempDir("knowu-cli-param-isolation-");
  try {
    const fakeHome = path.join(dir, "home");
    const defaultPluginDir = path.join(fakeHome, ".dsh", "knowu");
    const defaultParams = path.join(defaultPluginDir, "config", "parameters.json");
    writeFile(defaultParams, JSON.stringify({
      schema_version: 1,
      overrides: { "note_taking.rule_version": 9, "note_taking.enabled": false },
    }));
    const dshHome = path.join(dir, "target-dsh");
    const profileDir = path.join(dshHome, "profiles", "desktop");
    writeFile(
      path.join(profileDir, "package.json"),
      JSON.stringify({
        name: "isolation-profile",
        private: true,
        dependencies: { "dsh-knowu": "link:." },
        dsh: { profile: { bundles: ["dsh-knowu"] } },
      }),
    );
    writeFile(path.join(profileDir, "cordis.patch.yml"), "# empty\n");
    writeFile(path.join(dshHome, "AGENTS.md"), "用户文本\n");
    const env = {
      ...process.env,
      USERPROFILE: fakeHome,
      HOME: fakeHome,
      DSH_HOME: path.join(fakeHome, ".dsh"),
      KNOWU_PLUGIN_DIR: defaultPluginDir,
    };
    delete env.KNOWU_PARAMETERS_FILE;
    delete env.DSH_PROFILE_DIR;
    const result = spawnSync(
      process.execPath,
      [
        path.join(REPO_ROOT, "bin", "dsh-knowu-access.mjs"),
        "apply", "--dry-run", "--json",
        "--dsh-home", dshHome,
        "--profile-dir", profileDir,
        "--data-root", path.join(dir, "data"),
        "--plugin-dir", path.join(dir, "target-plugin"),
      ],
      { encoding: "utf8", timeout: 30000, env },
    );
    assert.equal(result.status, 0, result.stdout + result.stderr);
    const payload = JSON.parse(result.stdout);
    assert.equal(payload.ok, true);
    assert.equal(payload.status, "applied");
    assert.equal(payload.dry_run, true);
    assert.equal(payload.note_rules.rule_version, 1, "target plugin dir has no override file -> registry default");
    assert.equal(payload.note_rules.enabled, true);
    assert.deepEqual(
      JSON.parse(fs.readFileSync(defaultParams, "utf8")).overrides,
      { "note_taking.rule_version": 9, "note_taking.enabled": false },
      "unrelated default-home parameters file must remain untouched",
    );
  } finally {
    rmrf(dir);
  }
});

test("lock timeout refuses with managed_block_locked and zero writes", () => {
  const dir = tempDir();
  try {
    const target = path.join(dir, "AGENTS.md");
    writeFile(target, "user\n");
    const before = fs.readFileSync(target);
    const lock = acquireLock(`${target}.knowu.lock`, 1000);
    try {
      assert.throws(
        () => runManagedOperation({ targetPath: target, operation: "apply", lockTimeoutMs: 80 }),
        (error) => error.code === "managed_block_locked",
      );
      assert.deepEqual(fs.readFileSync(target), before);
    } finally {
      lock.release();
    }
  } finally {
    rmrf(dir);
  }
});

test("atomicReplace failure leaves original intact and removes its own temp file", () => {
  const dir = tempDir();
  try {
    const target = path.join(dir, "AGENTS.md");
    writeFile(target, "original\n");
    const directoryTarget = path.join(dir, "adir");
    fs.mkdirSync(directoryTarget);
    assert.throws(
      () => atomicReplace(directoryTarget, Buffer.from("x", "utf8")),
      (error) => error.code === "atomic_write_failed",
    );
    assert.equal(fs.existsSync(directoryTarget), true);
    assert.equal(fs.readdirSync(dir).filter((name) => name.startsWith(".knowu.tmp.")).length, 0);
    const ok = atomicReplace(target, Buffer.from("new bytes\n", "utf8"));
    assert.equal(fs.readFileSync(target, "utf8"), "new bytes\n");
    assert.equal(fs.readdirSync(dir).filter((name) => name.startsWith(".knowu.tmp.")).length, 0);
    void ok;
  } finally {
    rmrf(dir);
  }
});

test("atomicReplace/runManagedOperation refuse symlink targets without replacing the link or creating backups", (t) => {
  const dir = tempDir();
  try {
    const target = path.join(dir, "real-agents.md");
    writeFile(target, "real content\n");
    const link = path.join(dir, "AGENTS.md");
    try {
      fs.symlinkSync(target, link, "file");
    } catch (error) {
      if (["EPERM", "EACCES", "ENOSYS", "UNKNOWN"].includes(error?.code)) {
        t.skip(`symlink creation unavailable on this host: ${error.code}`);
        return;
      }
      throw error;
    }
    const before = fs.lstatSync(link);
    assert.equal(before.isSymbolicLink(), true);
    assert.throws(
      () => atomicReplace(link, Buffer.from("new bytes\n", "utf8")),
      (error) => error.code === "atomic_write_symlink",
    );
    assert.equal(fs.lstatSync(link).isSymbolicLink(), true);
    assert.equal(fs.readFileSync(target, "utf8"), "real content\n");
    assert.throws(
      () => runManagedOperation({ targetPath: link, operation: "apply", lockTimeoutMs: 1000 }),
      (error) => error.code === "atomic_write_symlink",
    );
    assert.equal(fs.lstatSync(link).isSymbolicLink(), true);
    assert.equal(fs.readFileSync(target, "utf8"), "real content\n");
    assert.equal(fs.readdirSync(dir).filter((name) => name.includes(".bak_knowu_")).length, 0);
    assert.equal(fs.readdirSync(dir).filter((name) => name.includes(".knowu.tmp.")).length, 0);
  } finally {
    rmrf(dir);
  }
});

test("atomicReplace refuses a junction/directory symlink target and keeps the link intact", () => {
  const dir = tempDir();
  try {
    const realDir = path.join(dir, "real-dir");
    fs.mkdirSync(realDir);
    const link = path.join(dir, "linked-dir");
    fs.symlinkSync(realDir, link, process.platform === "win32" ? "junction" : "dir");
    assert.equal(fs.lstatSync(link).isSymbolicLink(), true);
    assert.throws(
      () => atomicReplace(link, Buffer.from("must not replace link\n", "utf8")),
      (error) => error.code === "atomic_write_symlink",
    );
    assert.equal(fs.lstatSync(link).isSymbolicLink(), true);
    assert.equal(fs.existsSync(realDir), true);
    assert.equal(fs.readdirSync(dir).filter((name) => name.includes(".knowu.tmp.")).length, 0);
  } finally {
    rmrf(dir);
  }
});

test("prompt.stable_core.max_chars caps rendered core with a warning and a huge template version cannot exceed it", () => {
  const dir = tempDir();
  try {
    const capped = path.join(dir, "capped.json");
    writeFile(capped, JSON.stringify({ schema_version: 1, overrides: { "prompt.stable_core.max_chars": 100 } }));
    const params = createParams({ overridesFile: capped });
    const warnings = [];
    const text = renderStableCore(params, { onWarning: (warning) => warnings.push(warning) });
    assert.equal([...text].length, 100);
    assert.ok(warnings.some((warning) => warning.code === "stable_core_max_chars_exceeded"));
    assert.ok(renderManagedBlock(params, { onWarning: () => {} }).includes("<!-- knowu:version:"));
    const huge = path.join(dir, "huge.json");
    writeFile(huge, JSON.stringify({ schema_version: 1, overrides: { "note_taking.prompt_template_version": "x".repeat(5000) } }));
    const hugeText = renderStableCore(createParams({ overridesFile: huge }), { silent: true });
    assert.equal([...hugeText].length, 1600);
  } finally {
    rmrf(dir);
  }
});
