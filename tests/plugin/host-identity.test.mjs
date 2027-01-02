// v5.1.2 A2: DSH host identity (IDE/profile scope) — pure hash vectors,
// realpath/normalization equivalence, symlink/junction, Unicode NFC/NFD and
// temp/test suppression. Filesystem vectors live under the repo's dedicated
// non-temp test workspace root (.knowu-test-workspaces/), never in os.tmpdir().
import assert from "node:assert/strict";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import test from "node:test";

import {
  hostIdentityFromProfileDir,
  hostInstanceForNormalizedPath,
  isTemporaryOrTestPath,
  normalizeHostIdentity,
} from "../../plugin/lib/host-identity.mjs";
import { normalizeWorkspacePath } from "../../plugin/lib/paths.mjs";
import { REPO_ROOT, rmrf } from "./helpers.mjs";

function syntheticRoot(label) {
  const root = path.join(
    REPO_ROOT,
    ".knowu-test-workspaces",
    `a2-host-${label}-${process.pid}-${Date.now()}-${Math.random().toString(16).slice(2)}`,
  );
  fs.mkdirSync(root, { recursive: true });
  return root;
}

function removeLink(linkPath) {
  try {
    fs.rmSync(linkPath, { recursive: true, force: true });
  } catch { /* best effort cleanup of the link itself */ }
}

test("host identity pure SHA-256 vectors (design §3.5.1 table)", () => {
  assert.equal(hostInstanceForNormalizedPath("C:/users/alice/.dsh/profiles/desktop"), "00a37488931e1c48");
  assert.equal(hostInstanceForNormalizedPath("C:/users/alice/.dsh/profiles/work"), "f68056d50d5c9342");
  assert.equal(hostInstanceForNormalizedPath(""), null);
  assert.equal(hostInstanceForNormalizedPath(null), null);
  assert.equal(hostInstanceForNormalizedPath(undefined), null);
});

test("profile identity realpaths then normalizes equivalent spellings to one fingerprint", () => {
  const root = syntheticRoot("equiv");
  try {
    const profiles = path.join(root, "profiles");
    const desktop = path.join(profiles, "desktop");
    const work = path.join(profiles, "work");
    fs.mkdirSync(desktop, { recursive: true });
    fs.mkdirSync(work, { recursive: true });

    const base = hostIdentityFromProfileDir(desktop);
    assert.ok(base, "non-temp existing profile must produce a host identity");
    assert.equal(base.hostKind, "dsh");
    assert.match(base.hostInstance, /^[0-9a-f]{16}$/);
    assert.equal(base.scopeKey, `dsh:${base.hostInstance}`);
    const normalized = normalizeWorkspacePath(fs.realpathSync.native(desktop));
    assert.equal(base.hostInstance, hostInstanceForNormalizedPath(normalized));

    const variants = [
      `${desktop}${path.sep}`, // trailing slash
      `${desktop}${path.sep}.`, // literal "./" segment
      desktop.replaceAll("\\", "/"), // backslash -> slash
      `${path.join(profiles, "work")}${path.sep}..${path.sep}desktop`, // literal "../"
    ];
    if (process.platform === "win32") {
      // Windows is case-insensitive: casing and drive-letter case are equivalent.
      variants.push(desktop.toUpperCase(), desktop.replace(/^[A-Za-z]:/, (drive) => drive.toLowerCase()));
    }
    for (const variant of variants) {
      const identity = hostIdentityFromProfileDir(variant);
      assert.ok(identity, `expected identity for variant: ${variant}`);
      assert.equal(identity.hostInstance, base.hostInstance, `variant must hash the same: ${variant}`);
      assert.equal(identity.scopeKey, base.scopeKey);
    }

    const workIdentity = hostIdentityFromProfileDir(work);
    assert.ok(workIdentity);
    assert.notEqual(workIdentity.hostInstance, base.hostInstance, "another profile is another IDE");
  } finally {
    rmrf(root);
  }
});

test("symlink/junction pointing at the same real profile yields the same fingerprint", () => {
  const root = syntheticRoot("link");
  const linkPath = path.join(root, "profiles-link");
  try {
    const desktop = path.join(root, "profiles", "desktop");
    fs.mkdirSync(desktop, { recursive: true });
    fs.symlinkSync(desktop, linkPath, process.platform === "win32" ? "junction" : "dir");
    const target = hostIdentityFromProfileDir(desktop);
    const linked = hostIdentityFromProfileDir(linkPath);
    assert.ok(target);
    assert.ok(linked);
    assert.deepEqual(linked, target);
  } finally {
    removeLink(linkPath);
    rmrf(root);
  }
});

test("Unicode NFC/NFD spellings of the same profile resolve to one fingerprint", () => {
  const root = syntheticRoot("unicode");
  const nfdLink = path.join(root, "profiles", "cafe\u0301-profile");
  try {
    const nfcDir = path.join(root, "profiles", "caf\u00e9-profile");
    fs.mkdirSync(nfcDir, { recursive: true });
    // On Windows/Linux the two code-point spellings are distinct directory
    // entries, so link the NFD spelling to the NFC real directory; on macOS the
    // filesystem already treats them as the same directory.
    let hasLink = false;
    try {
      fs.symlinkSync(nfcDir, nfdLink, process.platform === "win32" ? "junction" : "dir");
      hasLink = true;
    } catch { /* e.g. macOS: the NFD spelling already resolves to the NFC dir */ }
    const nfc = hostIdentityFromProfileDir(nfcDir);
    assert.ok(nfc);
    const nfd = hostIdentityFromProfileDir(hasLink ? nfdLink : nfcDir.replace("caf\u00e9-profile", "cafe\u0301-profile"));
    assert.ok(nfd);
    assert.equal(nfd.hostInstance, nfc.hostInstance);

    // Pure lexical equivalence: normalizeWorkspacePath applies NFC before hashing.
    const lexical = "C:/users/alice/.dsh/profiles/caf\u00e9";
    assert.equal(
      normalizeWorkspacePath(lexical.normalize("NFC")),
      normalizeWorkspacePath(lexical.normalize("NFD")),
    );
    assert.equal(
      hostInstanceForNormalizedPath(normalizeWorkspacePath(lexical.normalize("NFC"))),
      hostInstanceForNormalizedPath(normalizeWorkspacePath(lexical.normalize("NFD"))),
    );
  } finally {
    removeLink(nfdLink);
    rmrf(root);
  }
});

test("renaming/moving the profile directory yields a new fingerprint (old path is not guessed)", () => {
  const root = syntheticRoot("rename");
  try {
    const before = path.join(root, "profiles", "desktop");
    fs.mkdirSync(before, { recursive: true });
    const first = hostIdentityFromProfileDir(before);
    assert.ok(first);
    const after = path.join(root, "profiles", "renamed");
    fs.renameSync(before, after);
    const second = hostIdentityFromProfileDir(after);
    assert.ok(second);
    assert.notEqual(second.hostInstance, first.hostInstance);
    assert.equal(hostIdentityFromProfileDir(before), null, "missing old path must not keep/guess the old identity");
  } finally {
    rmrf(root);
  }
});

test("empty/relative/missing/non-directory/temp/test profiles emit no host identity", () => {
  const root = syntheticRoot("suppress");
  const tmp = fs.mkdtempSync(path.join(os.tmpdir(), "knowu-a2-tmp-"));
  try {
    assert.equal(hostIdentityFromProfileDir(""), null);
    assert.equal(hostIdentityFromProfileDir("   "), null);
    assert.equal(hostIdentityFromProfileDir(null), null);
    assert.equal(hostIdentityFromProfileDir(undefined), null);
    assert.equal(hostIdentityFromProfileDir(42), null);
    assert.equal(hostIdentityFromProfileDir("profiles/desktop"), null);
    assert.equal(hostIdentityFromProfileDir("./profiles/desktop"), null);
    assert.equal(hostIdentityFromProfileDir(path.join(root, "does-not-exist")), null);
    const file = path.join(root, "not-a-directory.txt");
    fs.writeFileSync(file, "x");
    assert.equal(hostIdentityFromProfileDir(file), null);

    // system temp root (real path) and a directory created under it
    assert.equal(hostIdentityFromProfileDir(os.tmpdir()), null);
    assert.equal(hostIdentityFromProfileDir(tmp), null);

    // temp/test segments in any position suppress the identity
    for (const segment of [
      "tmp", "temp", ".tmp", ".temp", "x.tmp", "y.temp",
      "pytest-of-user", "pytest-1", "__pycache__", ".pytest_cache",
    ]) {
      const dir = path.join(root, "profiles", segment);
      fs.mkdirSync(dir, { recursive: true });
      assert.equal(hostIdentityFromProfileDir(dir), null, `segment ${segment} must be suppressed`);
    }

    const good = path.join(root, "profiles", "desktop");
    fs.mkdirSync(good, { recursive: true });
    assert.ok(hostIdentityFromProfileDir(good), "plain non-temp profile stays valid");
    assert.equal(isTemporaryOrTestPath(normalizeWorkspacePath(fs.realpathSync.native(good))), false);
    assert.equal(isTemporaryOrTestPath("d:/work/tmp/profile"), true);
    assert.equal(isTemporaryOrTestPath("d:/work/profiles/desktop"), false);
    assert.equal(isTemporaryOrTestPath(""), true);
  } finally {
    rmrf(tmp);
    rmrf(root);
  }
});

test("optional host fields normalize (NFC/trim/lowercase) and reject half/invalid identities", () => {
  assert.deepEqual(normalizeHostIdentity(" DSH ", " 00A37488931E1C48 "), {
    hostKind: "dsh",
    hostInstance: "00a37488931e1c48",
  });
  assert.equal(normalizeHostIdentity("dsh", null), null);
  assert.equal(normalizeHostIdentity("dsh", "abc"), null);
  assert.equal(normalizeHostIdentity("D!", "00a37488931e1c48"), null);
  assert.equal(normalizeHostIdentity(undefined, undefined), null);
  assert.equal(normalizeHostIdentity("dsh", "00a37488931e1c48a1").hostInstance, "00a37488931e1c48a1");
});
