// L-D (T-1857) pure/unit tests for the layered original-log gate decisions.
// Everything runs in isolated temp dirs against injected fakes; no profile
// patch, ~/.dsh, .dsh-dev, production data root or user session is touched.
import assert from "node:assert/strict";
import crypto from "node:crypto";
import fs from "node:fs";
import path from "node:path";
import test from "node:test";

import {
  DSH_SOURCE_LOG_FIELD,
  LOG_LAYER_STATUS_PATH,
  confirmLegacyParametersFile,
  fingerprintParametersPath,
  isDefinitiveGateCause,
  legacyConfirmed,
  migrateExplicitFalse,
  readLayeredExplicit,
  readLegacyOverride,
  resolveInitialGate,
} from "../../plugin/lib/originals-config.mjs";
import { rmrf, tempDir } from "./helpers.mjs";

const FIELD = DSH_SOURCE_LOG_FIELD;

function writeParams(file, overrides) {
  fs.mkdirSync(path.dirname(file), { recursive: true });
  fs.writeFileSync(file, JSON.stringify({ schema_version: 1, overrides }, null, 2));
  return file;
}

// Fake configEditor modelled on DSH 0.4.0-rc.1:
//   configuration() -> [{ entry, inherited, override, inserted }]
//   edit(entry, change) -> persists change(current, inherited) as the written layer.
function fakeEditor({ override = {}, inherited = {}, effective, rows, id = "dsh-knowu" } = {}) {
  const state = { configurationCalls: 0, edits: 0, failEdit: false, failConfiguration: false };
  const entry = { options: { id, name: "dsh-knowu", config: effective !== undefined ? effective : { ...inherited, ...override } } };
  const row = { entry, inherited, override, inserted: false };
  state.rows = rows ?? [row];
  const editor = {
    configuration() {
      state.configurationCalls += 1;
      if (state.failConfiguration) throw new Error("configuration unavailable");
      return state.rows;
    },
    async edit(target, change) {
      state.edits += 1;
      if (state.failEdit) throw new Error("write rejected");
      const targetRow = state.rows.find((item) => item && item.entry === target);
      if (!targetRow) throw new Error("entry gone");
      const current = targetRow.entry.options.config ?? {};
      const next = change(current, targetRow.inherited ?? {});
      state.lastEdit = { current, next };
      targetRow.override = next;
      targetRow.entry.options.config = next;
      return undefined;
    },
  };
  return { editor, state, entry, row };
}

function gate({ editor, settings = {}, paramsFile, legacyConfirm = true } = {}) {
  return resolveInitialGate({
    settings,
    configEditor: editor,
    ownEntryId: "dsh-knowu",
    paramsFile,
    legacyConfirm,
  });
}

// ---------------------------------------------------------------- readLayeredExplicit

test("readLayeredExplicit: override wins over inherited, inherited alone is explicit, schema default is not", () => {
  const a = fakeEditor({ override: { [FIELD]: true }, inherited: { [FIELD]: false } });
  assert.deepEqual(pick(readLayeredExplicit({ configEditor: a.editor, ownEntryId: "dsh-knowu" })), { explicit: true, value: true, cause: null });

  const b = fakeEditor({ override: {}, inherited: { [FIELD]: false } });
  assert.deepEqual(pick(readLayeredExplicit({ configEditor: b.editor, ownEntryId: "dsh-knowu" })), { explicit: true, value: false, cause: null });

  // No raw layer writes the field; a parsed schema default (true) is absent here.
  const c = fakeEditor({ override: {}, inherited: {}, effective: {} });
  assert.deepEqual(pick(readLayeredExplicit({ configEditor: c.editor, ownEntryId: "dsh-knowu" })), { explicit: false, value: null, cause: null });
});

test("readLayeredExplicit: higher-layer conflict is resolved by layer order (home override vs lower layer)", () => {
  // The written/target layer may be the home patch; inherited is everything below it.
  const homeOff = fakeEditor({ override: { [FIELD]: false }, inherited: { [FIELD]: true } });
  assert.equal(readLayeredExplicit({ configEditor: homeOff.editor, ownEntryId: "dsh-knowu" }).value, false);
  const homeOn = fakeEditor({ override: { [FIELD]: true }, inherited: { [FIELD]: false } });
  assert.equal(readLayeredExplicit({ configEditor: homeOn.editor, ownEntryId: "dsh-knowu" }).value, true);
});

test("readLayeredExplicit: non-unique row, non-object layer, non-boolean value and effective-config mismatch fail closed", () => {
  const missing = fakeEditor({ override: {}, inherited: {} });
  missing.state.rows = [];
  assert.equal(readLayeredExplicit({ configEditor: missing.editor, ownEntryId: "dsh-knowu" }).cause, "settings_layers_unreadable");

  const duplicate = fakeEditor({ override: {}, inherited: {} });
  duplicate.state.rows.push({ ...duplicate.row, entry: { options: { id: "dsh-knowu", name: "other", config: {} } } });
  assert.equal(readLayeredExplicit({ configEditor: duplicate.editor, ownEntryId: "dsh-knowu" }).explicit, null);

  const nonBoolean = fakeEditor({ override: { [FIELD]: "false" }, inherited: {} });
  assert.equal(readLayeredExplicit({ configEditor: nonBoolean.editor, ownEntryId: "dsh-knowu" }).cause, "settings_layers_unreadable");

  const badLayer = fakeEditor({ override: "nope", inherited: {} });
  assert.equal(readLayeredExplicit({ configEditor: badLayer.editor, ownEntryId: "dsh-knowu" }).cause, "settings_layers_unreadable");

  // Layer metadata says false, but the Loader entry's effective raw config says
  // true (e.g. an overlay the metadata did not report): cannot confirm.
  const mismatch = fakeEditor({ override: { [FIELD]: false }, inherited: {}, effective: { [FIELD]: true } });
  assert.equal(readLayeredExplicit({ configEditor: mismatch.editor, ownEntryId: "dsh-knowu" }).cause, "settings_layers_unreadable");

  // Effective raw config carries the field while no layer attributed it.
  const unattributed = fakeEditor({ override: {}, inherited: {}, effective: { [FIELD]: true } });
  assert.equal(readLayeredExplicit({ configEditor: unattributed.editor, ownEntryId: "dsh-knowu" }).cause, "settings_layers_unreadable");
});

test("readLayeredExplicit: missing service is settings_unavailable, throwing configuration is unreadable", () => {
  assert.equal(readLayeredExplicit({ configEditor: null, ownEntryId: "dsh-knowu" }).cause, "settings_unavailable");
  const broken = fakeEditor();
  broken.state.failConfiguration = true;
  assert.equal(readLayeredExplicit({ configEditor: broken.editor, ownEntryId: "dsh-knowu" }).cause, "settings_layers_unreadable");
});

function pick(result) {
  return { explicit: result.explicit, value: result.value, cause: result.cause };
}

// ---------------------------------------------------------------- readLegacyOverride

test("readLegacyOverride: absent file/override is not an override; explicit true/false is read from overrides only", () => {
  const dir = tempDir("knowu-ld-legacy-");
  try {
    const missing = path.join(dir, "config", "parameters.json");
    assert.deepEqual(pickLegacy(readLegacyOverride(missing)), { status: "absent", explicit: false, value: null, cause: null });

    const empty = writeParams(path.join(dir, "empty.json"), {});
    assert.equal(readLegacyOverride(empty).status, "absent");

    const off = writeParams(path.join(dir, "off.json"), { "capture.log_layer": false });
    assert.deepEqual(pickLegacy(readLegacyOverride(off)), { status: "explicit", explicit: true, value: false, cause: null });

    const on = writeParams(path.join(dir, "on.json"), { "capture.log_layer": true, "inject.enabled": false });
    assert.deepEqual(pickLegacy(readLegacyOverride(on)), { status: "explicit", explicit: true, value: true, cause: null });
  } finally {
    rmrf(dir);
  }
});

test("readLegacyOverride: corrupt JSON, bad envelope, non-boolean value are legacy_settings_unreadable; no path is unconfirmed", () => {
  const dir = tempDir("knowu-ld-legacy-bad-");
  try {
    const corrupt = path.join(dir, "corrupt.json");
    fs.writeFileSync(corrupt, "{ not json");
    assert.equal(readLegacyOverride(corrupt).cause, "legacy_settings_unreadable");

    const badEnvelope = path.join(dir, "bad-envelope.json");
    fs.writeFileSync(badEnvelope, JSON.stringify({ overrides: {} }));
    assert.equal(readLegacyOverride(badEnvelope).cause, "legacy_settings_unreadable");

    const badType = writeParams(path.join(dir, "bad-type.json"), { "capture.log_layer": "false" });
    assert.equal(readLegacyOverride(badType).cause, "legacy_settings_unreadable");

    assert.equal(readLegacyOverride("").cause, "legacy_params_unconfirmed");
    assert.equal(readLegacyOverride(null).cause, "legacy_params_unconfirmed");
  } finally {
    rmrf(dir);
  }
});

function pickLegacy(result) {
  return { status: result.status, explicit: result.explicit, value: result.value, cause: result.cause };
}

// ---------------------------------------------------------------- fingerprint / confirmation

function expectedFingerprint(file) {
  let canonical = fs.realpathSync(file);
  if (process.platform === "win32") canonical = canonical.replaceAll("/", "\\").toLowerCase();
  canonical = canonical.normalize("NFC").replaceAll("\\", "/");
  return crypto.createHash("sha256").update(canonical, "utf8").digest("hex");
}

test("fingerprintParametersPath: sha256 of canonical real path, stable for missing tail, slash and (Windows) case variants", () => {
  const dir = tempDir("knowu-ld-fp-");
  try {
    const file = writeParams(path.join(dir, "config", "parameters.json"), {});
    const fp = fingerprintParametersPath(file);
    assert.match(fp, /^[0-9a-f]{64}$/);
    assert.equal(fp, expectedFingerprint(file));

    const missingTail = path.join(dir, "not-yet", "parameters.json");
    const missingFp = fingerprintParametersPath(missingTail);
    assert.match(missingFp, /^[0-9a-f]{64}$/);
    assert.equal(missingFp, fingerprintParametersPath(missingTail));

    assert.equal(fingerprintParametersPath(file.replaceAll("\\", "/")), fp);
    if (process.platform === "win32") {
      assert.equal(fingerprintParametersPath(file.toUpperCase()), fp);
    }
  } finally {
    rmrf(dir);
  }
});

test("confirmLegacyParametersFile: status carries the candidate fingerprint and only a true confirmation counts", async () => {
  const dir = tempDir("knowu-ld-confirm-");
  try {
    const file = writeParams(path.join(dir, "parameters.json"), {});
    const calls = [];
    const confirmed = await confirmLegacyParametersFile({
      paths: { portFile: "p", tokenFile: "t" },
      params: { get: () => 1000 },
      paramsFile: file,
      callLogLayer: async (request) => {
        calls.push(request);
        return { legacy_source: { parameters_file_confirmed: true } };
      },
    });
    assert.deepEqual(confirmed, { confirmed: true, cause: null });
    assert.equal(calls.length, 1);
    assert.equal(calls[0].requestPath, LOG_LAYER_STATUS_PATH);
    assert.deepEqual(calls[0].payload, { candidate_parameters_fingerprint: fingerprintParametersPath(file) });

    const rejected = await confirmLegacyParametersFile({
      paths: {}, params: {}, paramsFile: file,
      callLogLayer: async () => ({ legacy_source: { parameters_file_confirmed: false } }),
    });
    assert.deepEqual(rejected, { confirmed: false, cause: "legacy_params_unconfirmed" });

    const missingField = await confirmLegacyParametersFile({
      paths: {}, params: {}, paramsFile: file,
      callLogLayer: async () => ({ enabled: true }),
    });
    assert.equal(missingField.confirmed, false);

    const thrown = await confirmLegacyParametersFile({
      paths: {}, params: {}, paramsFile: file,
      callLogLayer: async () => { throw Object.assign(new Error("down"), { code: "connection_failed" }); },
    });
    assert.deepEqual(thrown, { confirmed: false, cause: "legacy_params_unconfirmed" });

    const noPath = await confirmLegacyParametersFile({ paths: {}, params: {}, paramsFile: "", callLogLayer: async () => { throw new Error("must not be called"); } });
    assert.deepEqual(noPath, { confirmed: false, cause: "legacy_params_unconfirmed" });
  } finally {
    rmrf(dir);
  }
});

test("legacyConfirmed accepts boolean/status shapes and rejects everything else", () => {
  assert.equal(legacyConfirmed(true), true);
  assert.equal(legacyConfirmed({ confirmed: true }), true);
  assert.equal(legacyConfirmed({ legacy_source: { parameters_file_confirmed: true } }), true);
  assert.equal(legacyConfirmed(false), false);
  assert.equal(legacyConfirmed({ confirmed: "true" }), false);
  assert.equal(legacyConfirmed({ legacy_source: { parameters_file_confirmed: 1 } }), false);
  assert.equal(legacyConfirmed(undefined), false);
});

// ---------------------------------------------------------------- migrateExplicitFalse

test("migrateExplicitFalse: writes only the new field false through configEditor.edit and preserves other raw fields", async () => {
  const { editor, state, entry } = fakeEditor({ override: { dshHome: "C:/dsh", [FIELD]: undefined }, inherited: {} });
  // Remove the undefined-valued explicit marker for a clean unset starting row.
  state.rows[0].override = { dshHome: "C:/dsh" };
  entry.options.config = { dshHome: "C:/dsh" };
  const result = await migrateExplicitFalse({ configEditor: editor, ownEntryId: "dsh-knowu", entry });
  assert.deepEqual(result, { written: true, cause: null });
  assert.equal(state.edits, 1);
  assert.deepEqual(state.lastEdit.next, { dshHome: "C:/dsh", [FIELD]: false });
  assert.equal(entry.options.config[FIELD], false);
});

test("migrateExplicitFalse: rejected edit / missing editor is migration_write_failed", async () => {
  const failing = fakeEditor({ override: {}, inherited: {} });
  failing.state.failEdit = true;
  assert.deepEqual(
    await migrateExplicitFalse({ configEditor: failing.editor, ownEntryId: "dsh-knowu", entry: failing.entry }),
    { written: false, cause: "migration_write_failed" },
  );
  assert.equal(failing.state.edits, 1);
  assert.equal(Object.hasOwn(failing.row.override, FIELD), false);

  assert.deepEqual(await migrateExplicitFalse({ configEditor: null, ownEntryId: "dsh-knowu" }), { written: false, cause: "migration_write_failed" });
  const noEntry = fakeEditor({ override: {}, inherited: {} });
  noEntry.state.rows = [];
  assert.deepEqual(await migrateExplicitFalse({ configEditor: noEntry.editor, ownEntryId: "dsh-knowu" }), { written: false, cause: "migration_write_failed" });
});

// ---------------------------------------------------------------- resolveInitialGate (T1 matrix)

test("T1: unset + no legacy override opens by default and writes nothing", async () => {
  const dir = tempDir("knowu-ld-t1-default-");
  try {
    const params = writeParams(path.join(dir, "parameters.json"), {});
    const before = fs.readFileSync(params, "utf8");
    const { editor, state } = fakeEditor({ override: {}, inherited: {} });
    const result = await gate({ editor, paramsFile: params });
    assert.deepEqual(result, { enabled: true, cause: "default" });
    assert.equal(state.edits, 0);
    assert.equal(fs.readFileSync(params, "utf8"), before, "legacy parameter file bytes unchanged");
  } finally {
    rmrf(dir);
  }
});

test("T1: unset + missing legacy file opens by default and creates nothing", async () => {
  const dir = tempDir("knowu-ld-t1-nofile-");
  try {
    const params = path.join(dir, "never", "parameters.json");
    const { editor, state } = fakeEditor({ override: {}, inherited: {} });
    const result = await gate({ editor, paramsFile: params });
    assert.deepEqual(result, { enabled: true, cause: "default" });
    assert.equal(state.edits, 0);
    assert.equal(fs.existsSync(params), false);
  } finally {
    rmrf(dir);
  }
});

test("T1: unset + legacy explicit false migrates N=false once; restart stays off through the explicit value (idempotent)", async () => {
  const dir = tempDir("knowu-ld-t1-migrate-");
  try {
    const params = writeParams(path.join(dir, "parameters.json"), { "capture.log_layer": false });
    const before = fs.readFileSync(params, "utf8");
    const { editor, state } = fakeEditor({ override: {}, inherited: {} });

    const first = await gate({ editor, paramsFile: params });
    assert.deepEqual(first, { enabled: false, cause: "legacy_migrated" });
    assert.equal(state.edits, 1, "one configEditor write");
    assert.deepEqual(state.lastEdit.next, { [FIELD]: false }, "only the current-profile new field is written, false");
    assert.equal(state.rows[0].override[FIELD], false);
    assert.equal(fs.readFileSync(params, "utf8"), before, "old parameters file never rewritten");

    // Simulated restart: the migrated profile field is now an explicit layer.
    const second = await gate({ editor, paramsFile: params });
    assert.deepEqual(second, { enabled: false, cause: "user" });
    assert.equal(state.edits, 1, "no second migration write");
    assert.equal(fs.readFileSync(params, "utf8"), before);

    // User later opens the switch explicitly: explicit true wins, still no write.
    state.rows[0].override = { ...state.rows[0].override, [FIELD]: true };
    state.rows[0].entry.options.config = { ...state.rows[0].entry.options.config, [FIELD]: true };
    const opened = await gate({ editor, paramsFile: params });
    assert.deepEqual(opened, { enabled: true, cause: "user" });
    assert.equal(state.edits, 1);
    assert.equal(fs.readFileSync(params, "utf8"), before);
  } finally {
    rmrf(dir);
  }
});

test("T1: unset + legacy true opens by default without writing N or touching the old file", async () => {
  const dir = tempDir("knowu-ld-t1-oldtrue-");
  try {
    const params = writeParams(path.join(dir, "parameters.json"), { "capture.log_layer": true });
    const before = fs.readFileSync(params, "utf8");
    const { editor, state } = fakeEditor({ override: {}, inherited: {} });
    const result = await gate({ editor, paramsFile: params });
    assert.deepEqual(result, { enabled: true, cause: "default" });
    assert.equal(state.edits, 0);
    assert.equal(fs.readFileSync(params, "utf8"), before);
  } finally {
    rmrf(dir);
  }
});

test("T1: explicit true/false at any layer wins over legacy and never migrates or requires legacy confirmation", async () => {
  const dir = tempDir("knowu-ld-t1-explicit-");
  try {
    const params = writeParams(path.join(dir, "parameters.json"), { "capture.log_layer": false });
    const before = fs.readFileSync(params, "utf8");

    const newTrueOldFalse = fakeEditor({ override: { [FIELD]: true }, inherited: {} });
    assert.deepEqual(await gate({ editor: newTrueOldFalse.editor, paramsFile: params, legacyConfirm: false }), { enabled: true, cause: "user" });
    assert.equal(newTrueOldFalse.state.edits, 0);
    assert.equal(fs.readFileSync(params, "utf8"), before);

    const onTrue = writeParams(path.join(dir, "old-true.json"), { "capture.log_layer": true });
    const newFalseOldTrue = fakeEditor({ override: { [FIELD]: false }, inherited: {} });
    assert.deepEqual(await gate({ editor: newFalseOldTrue.editor, paramsFile: onTrue, legacyConfirm: false }), { enabled: false, cause: "user" });
    assert.equal(newFalseOldTrue.state.edits, 0);
  } finally {
    rmrf(dir);
  }
});

test("T1: higher-layer home patch explicit true/false wins by layer priority and is not flipped back by legacy false", async () => {
  const dir = tempDir("knowu-ld-t1-home-");
  try {
    const params = writeParams(path.join(dir, "parameters.json"), { "capture.log_layer": false });
    const before = fs.readFileSync(params, "utf8");

    const homeTrue = fakeEditor({ override: { [FIELD]: true }, inherited: { [FIELD]: false } });
    assert.deepEqual(await gate({ editor: homeTrue.editor, paramsFile: params }), { enabled: true, cause: "user" });
    assert.equal(homeTrue.state.edits, 0);

    const homeFalse = fakeEditor({ override: { [FIELD]: false }, inherited: { [FIELD]: true } });
    assert.deepEqual(await gate({ editor: homeFalse.editor, paramsFile: writeParams(path.join(dir, "old-true.json"), { "capture.log_layer": true }) }), { enabled: false, cause: "user" });
    assert.equal(homeFalse.state.edits, 0);

    // Profile false + higher home patch true: the target/home layer wins.
    const conflict = fakeEditor({ override: { [FIELD]: true }, inherited: { [FIELD]: false } });
    assert.equal((await gate({ editor: conflict.editor, paramsFile: params })).enabled, true);
    assert.equal(fs.readFileSync(params, "utf8"), before);
  } finally {
    rmrf(dir);
  }
});

test("T1: schema default is not explicit — describe() reporting true does not prevent legacy-false migration", async () => {
  const dir = tempDir("knowu-ld-t1-schema-default-");
  try {
    const params = writeParams(path.join(dir, "parameters.json"), { "capture.log_layer": false });
    const { editor, state } = fakeEditor({ override: {}, inherited: {}, effective: {} });
    // A settings service whose projected default is true must not be mistaken
    // for a written override (configuration()'s raw layers are the only input).
    const settings = {
      describe: () => [{ ns: "dsh-knowu", revision: 0, value: { [FIELD]: true }, base: {}, user: {} }],
    };
    const result = await gate({ editor, settings, paramsFile: params });
    assert.deepEqual(result, { enabled: false, cause: "legacy_migrated" });
    assert.equal(state.edits, 1);
    assert.deepEqual(state.lastEdit.next, { [FIELD]: false });
  } finally {
    rmrf(dir);
  }
});

test("T1: unset + legacy false without engine confirmation fails closed: no write, no old-file change", async () => {
  const dir = tempDir("knowu-ld-t1-unconfirmed-");
  try {
    const params = writeParams(path.join(dir, "parameters.json"), { "capture.log_layer": false });
    const before = fs.readFileSync(params, "utf8");
    const { editor, state } = fakeEditor({ override: {}, inherited: {} });
    for (const legacyConfirm of [false, async () => ({ confirmed: false }), async () => { throw new Error("down"); }]) {
      const result = await gate({ editor, paramsFile: params, legacyConfirm });
      assert.deepEqual(result, { enabled: false, cause: "legacy_params_unconfirmed" });
    }
    const omitted = await resolveInitialGate({ settings: {}, configEditor: editor, ownEntryId: "dsh-knowu", paramsFile: params });
    assert.deepEqual(omitted, { enabled: false, cause: "legacy_params_unconfirmed" });
    assert.equal(state.edits, 0);
    assert.equal(fs.readFileSync(params, "utf8"), before);
  } finally {
    rmrf(dir);
  }
});

test("T1: engine-ready retry — second resolution after confirmation migrates exactly once", async () => {
  const dir = tempDir("knowu-ld-t1-retry-");
  try {
    const params = writeParams(path.join(dir, "parameters.json"), { "capture.log_layer": false });
    const { editor, state } = fakeEditor({ override: {}, inherited: {} });
    const first = await gate({ editor, paramsFile: params, legacyConfirm: false });
    assert.deepEqual(first, { enabled: false, cause: "legacy_params_unconfirmed" });
    assert.equal(state.edits, 0);
    const second = await gate({ editor, paramsFile: params, legacyConfirm: true });
    assert.deepEqual(second, { enabled: false, cause: "legacy_migrated" });
    assert.equal(state.edits, 1);
  } finally {
    rmrf(dir);
  }
});

test("T1: migration write rejected is migration_write_failed, never writes the old key or guesses", async () => {
  const dir = tempDir("knowu-ld-t1-writefail-");
  try {
    const params = writeParams(path.join(dir, "parameters.json"), { "capture.log_layer": false });
    const before = fs.readFileSync(params, "utf8");
    const { editor, state } = fakeEditor({ override: {}, inherited: {} });
    state.failEdit = true;
    const result = await gate({ editor, paramsFile: params });
    assert.deepEqual(result, { enabled: false, cause: "migration_write_failed" });
    assert.equal(state.edits, 1);
    assert.equal(fs.readFileSync(params, "utf8"), before);
    assert.equal(Object.hasOwn(state.rows[0].override, FIELD), false);
    // Next startup/retry still follows the rule and retries the official write.
    state.failEdit = false;
    const retried = await gate({ editor, paramsFile: params });
    assert.deepEqual(retried, { enabled: false, cause: "legacy_migrated" });
    assert.equal(state.edits, 2);
  } finally {
    rmrf(dir);
  }
});

test("T1: corrupt legacy JSON is legacy_settings_unreadable even when the engine cannot confirm a file it would reject", async () => {
  const dir = tempDir("knowu-ld-t1-corrupt-");
  try {
    const params = path.join(dir, "parameters.json");
    fs.writeFileSync(params, "{ broken");
    const before = fs.readFileSync(params, "utf8");
    const { editor, state } = fakeEditor({ override: {}, inherited: {} });
    let confirmCalls = 0;
    const result = await gate({
      editor,
      paramsFile: params,
      legacyConfirm: () => { confirmCalls += 1; return false; },
    });
    assert.deepEqual(result, { enabled: false, cause: "legacy_settings_unreadable" });
    assert.equal(confirmCalls, 0, "legacy JSON is judged before engine confirmation");
    assert.equal(state.edits, 0);
    assert.equal(fs.readFileSync(params, "utf8"), before);
  } finally {
    rmrf(dir);
  }
});

test("T1: missing service or unreadable layers fail closed with the right cause and never migrate", async () => {
  const dir = tempDir("knowu-ld-t1-unreadable-");
  try {
    const params = writeParams(path.join(dir, "parameters.json"), { "capture.log_layer": false });
    const before = fs.readFileSync(params, "utf8");

    const okEditor = fakeEditor({ override: {}, inherited: {} });
    assert.deepEqual(await resolveInitialGate({ settings: {}, configEditor: null, ownEntryId: "dsh-knowu", paramsFile: params }), { enabled: false, cause: "settings_unavailable" });
    assert.deepEqual(await resolveInitialGate({ settings: null, configEditor: okEditor.editor, ownEntryId: "dsh-knowu", paramsFile: params }), { enabled: false, cause: "settings_unavailable" });
    assert.equal(okEditor.state.edits, 0);

    const throws = fakeEditor({ override: {}, inherited: {} });
    throws.state.failConfiguration = true;
    assert.deepEqual(await gate({ editor: throws.editor, paramsFile: params }), { enabled: false, cause: "settings_layers_unreadable" });

    const empty = fakeEditor({ override: {}, inherited: {} });
    empty.state.rows = [];
    assert.deepEqual(await gate({ editor: empty.editor, paramsFile: params }), { enabled: false, cause: "settings_layers_unreadable" });

    const nonBoolean = fakeEditor({ override: { [FIELD]: "true" }, inherited: {} });
    assert.deepEqual(await gate({ editor: nonBoolean.editor, paramsFile: params }), { enabled: false, cause: "settings_layers_unreadable" });

    assert.equal(fs.readFileSync(params, "utf8"), before);
  } finally {
    rmrf(dir);
  }
});

test("T1: missing paramsFile path is legacy_params_unconfirmed even when layers are unset", async () => {
  const { editor, state } = fakeEditor({ override: {}, inherited: {} });
  assert.deepEqual(await gate({ editor, paramsFile: "", legacyConfirm: true }), { enabled: false, cause: "legacy_params_unconfirmed" });
  assert.equal(state.edits, 0);
});

test("definitive causes classify successful decisions only", () => {
  assert.equal(isDefinitiveGateCause("default"), true);
  assert.equal(isDefinitiveGateCause("user"), true);
  assert.equal(isDefinitiveGateCause("legacy_migrated"), true);
  for (const cause of ["settings_unavailable", "settings_layers_unreadable", "legacy_settings_unreadable", "legacy_params_unconfirmed", "migration_write_failed", "migration_pending"]) {
    assert.equal(isDefinitiveGateCause(cause), false, cause);
  }
});
