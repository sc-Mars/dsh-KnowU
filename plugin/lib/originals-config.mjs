// Layered explicit-value detection, legacy migration and legacy parameter-file
// confirmation for the DSH original-log gate (v5.1.2, design-log-layer §3.3).
//
// The new switch `dshSourceLogEnabled` is declared in index.mjs' Config and is
// the only writable runtime authority. Its explicit value is read from every
// configuration layer through the official configEditor.configuration() rows
// ({entry, inherited, override, inserted}): `override` is the written layer
// (the profile patch, or the home patch when it overrides the row) and
// `inherited` is the composed lower layers. A schema default never appears in
// the raw config, so absence there means "unset". Values this module cannot
// attribute to a layer fail closed as settings_layers_unreadable.
//
// The legacy KnowU parameter `capture.log_layer` is migration input only: its
// override presence/value is read (never written), only after the engine
// confirms the parameters file is the one it actually loaded. The single
// migration write is `configEditor.edit(entry, ...)` -> false on the current
// profile field, and only when every layer leaves the new field unset and the
// old override is explicitly false.
import crypto from "node:crypto";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";

import { callInternalLogLayer } from "./engine-client.mjs";
import { loadOverrides } from "./params.mjs";

export const DSH_SOURCE_LOG_FIELD = "dshSourceLogEnabled";
export const LEGACY_SOURCE_LOG_KEY = "capture.log_layer";
export const LOG_LAYER_STATUS_PATH = "/internal/log-layer/status";

const DEFINITIVE_CAUSES = new Set(["default", "user", "legacy_migrated"]);

function isPlainRecord(value) {
  return value !== null && typeof value === "object" && !Array.isArray(value);
}

/** True only for gate results that are a real decision (not a fail-closed cause). */
export function isDefinitiveGateCause(cause) {
  return DEFINITIVE_CAUSES.has(cause);
}

function unreadableLayers() {
  return { explicit: null, value: null, cause: "settings_layers_unreadable", entry: null };
}

/**
 * Read the explicit value of the field across all configuration layers.
 *
 * @param {object} options
 * @param {object} options.configEditor DSH configEditor service
 * @param {string} options.ownEntryId profile row id of this plugin
 * @param {string} [options.field]
 * @returns {{explicit: boolean|null, value: boolean|null, cause: string|null, entry: object|null}}
 *   `explicit:null` means the layers could not be read (fail closed).
 */
export function readLayeredExplicit({ configEditor, ownEntryId, field = DSH_SOURCE_LOG_FIELD } = {}) {
  if (!configEditor || typeof configEditor.configuration !== "function") {
    return { explicit: null, value: null, cause: "settings_unavailable", entry: null };
  }
  let rows;
  try {
    rows = configEditor.configuration();
  } catch {
    return unreadableLayers();
  }
  if (!Array.isArray(rows)) return unreadableLayers();
  const matches = rows.filter((row) => row && row.entry && row.entry.options && row.entry.options.id === ownEntryId);
  if (matches.length !== 1) return unreadableLayers();
  const row = matches[0];
  const entry = row.entry;

  const inspectLayer = (layer) => {
    if (layer === undefined || layer === null) return { found: false };
    if (!isPlainRecord(layer)) return { error: true };
    if (!Object.hasOwn(layer, field)) return { found: false };
    const value = layer[field];
    if (typeof value !== "boolean") return { error: true };
    return { found: true, value };
  };

  // Higher layer first: the written/target layer (override) wins over the
  // composed lower layers (inherited). Within inherited the DSH composition
  // already applied its own layer precedence.
  const override = inspectLayer(row.override);
  if (override.error) return unreadableLayers();
  let explicit = override.found ? override : null;
  if (!explicit) {
    const inherited = inspectLayer(row.inherited);
    if (inherited.error) return unreadableLayers();
    if (inherited.found) explicit = inherited;
  }

  // Cross-check the effective raw config on the Loader entry. A value present
  // there but not attributable to the layers above (for example a command-line
  // overlay, or a higher layer the metadata did not report) cannot be confirmed.
  const effective = entry && entry.options ? entry.options.config : undefined;
  const effectiveHasField = isPlainRecord(effective) && Object.hasOwn(effective, field);
  if (effectiveHasField && typeof effective[field] !== "boolean") return unreadableLayers();
  if (explicit) {
    if (effectiveHasField && effective[field] !== explicit.value) return unreadableLayers();
    return { explicit: true, value: explicit.value, cause: null, entry };
  }
  if (effectiveHasField) return unreadableLayers();
  return { explicit: false, value: null, cause: null, entry };
}

/**
 * Read the legacy `capture.log_layer` override from the KnowU parameters file.
 * Only the presence/value inside `overrides` is inspected; the registry default
 * is never treated as an override. The file is never written here.
 *
 * @param {string} paramsFile parameters file the plugin resolved (params.file)
 * @returns {{status: string, explicit: boolean|null, value: boolean|null, cause: string|null}}
 */
export function readLegacyOverride(paramsFile) {
  if (typeof paramsFile !== "string" || !paramsFile.trim()) {
    return { status: "unconfirmed", explicit: false, value: null, cause: "legacy_params_unconfirmed" };
  }
  let overrides;
  try {
    overrides = loadOverrides(paramsFile);
  } catch {
    return { status: "unreadable", explicit: null, value: null, cause: "legacy_settings_unreadable" };
  }
  if (!isPlainRecord(overrides)) {
    return { status: "unreadable", explicit: null, value: null, cause: "legacy_settings_unreadable" };
  }
  if (!Object.hasOwn(overrides, LEGACY_SOURCE_LOG_KEY)) {
    return { status: "absent", explicit: false, value: null, cause: null };
  }
  const value = overrides[LEGACY_SOURCE_LOG_KEY];
  if (typeof value !== "boolean") {
    return { status: "unreadable", explicit: null, value: null, cause: "legacy_settings_unreadable" };
  }
  return { status: "explicit", explicit: true, value, cause: null };
}

function expandUser(raw) {
  if (typeof raw !== "string") return "";
  if (raw === "~") return os.homedir();
  if (raw.startsWith("~/") || raw.startsWith("~\\")) return path.join(os.homedir(), raw.slice(2));
  return raw;
}

// Python's os.path.realpath is non-strict by default: it resolves the existing
// prefix and keeps a missing tail. The engine's ParameterStore can point at a
// parameters file that does not exist yet, so fs.realpathSync (which throws on
// a missing component) must not be used directly.
function realpathNonStrict(input) {
  const absolute = path.resolve(expandUser(input));
  let current = absolute;
  const tail = [];
  for (;;) {
    try {
      const real = fs.realpathSync(current);
      return tail.length ? path.join(real, ...tail.reverse()) : real;
    } catch {
      const parent = path.dirname(current);
      if (parent === current) return absolute;
      tail.push(path.basename(current));
      current = parent;
    }
  }
}

/**
 * Canonical path fingerprint for the parameters file. Mirrors the engine's
 * fingerprint_parameters_path (L-A): realpath(abspath(expanduser)) -> normcase
 * -> NFC -> backslashes to "/" -> sha256(utf8). Only the hash crosses the wire.
 */
export function fingerprintParametersPath(paramsFile) {
  let canonical = realpathNonStrict(String(paramsFile));
  if (process.platform === "win32") {
    // os.path.normcase on Windows: forward slashes to backslashes, then lower().
    canonical = canonical.replaceAll("/", "\\").toLowerCase();
  }
  canonical = canonical.normalize("NFC");
  canonical = canonical.replaceAll("\\", "/");
  return crypto.createHash("sha256").update(canonical, "utf8").digest("hex");
}

/**
 * Ask the engine whether `paramsFile` is the parameters file it actually
 * loaded. The status request carries the candidate fingerprint; the engine
 * answers only `legacy_source.parameters_file_confirmed`. Anything else
 * (engine not ready, missing field, error, mismatch) fails closed.
 */
export async function confirmLegacyParametersFile({
  paths,
  params,
  paramsFile,
  callLogLayer = callInternalLogLayer,
} = {}) {
  if (typeof paramsFile !== "string" || !paramsFile.trim()) {
    return { confirmed: false, cause: "legacy_params_unconfirmed" };
  }
  let fingerprint;
  try {
    fingerprint = fingerprintParametersPath(paramsFile);
  } catch {
    return { confirmed: false, cause: "legacy_params_unconfirmed" };
  }
  if (typeof callLogLayer !== "function") {
    return { confirmed: false, cause: "legacy_params_unconfirmed" };
  }
  try {
    const data = await callLogLayer({
      paths,
      params,
      requestPath: LOG_LAYER_STATUS_PATH,
      payload: { candidate_parameters_fingerprint: fingerprint },
    });
    const confirmed = data && data.legacy_source && data.legacy_source.parameters_file_confirmed === true;
    return confirmed
      ? { confirmed: true, cause: null }
      : { confirmed: false, cause: "legacy_params_unconfirmed" };
  } catch {
    return { confirmed: false, cause: "legacy_params_unconfirmed" };
  }
}

/** Accept the shapes a confirmation probe may return. */
export function legacyConfirmed(info) {
  if (info === true) return true;
  if (info && typeof info === "object") {
    if (info.confirmed === true) return true;
    if (info.parameters_file_confirmed === true) return true;
    if (info.legacy_source && info.legacy_source.parameters_file_confirmed === true) return true;
  }
  return false;
}

/**
 * Persist the one allowed migration write: the current profile field set to
 * false through the official configEditor. Never writes the old KnowU file,
 * the profile patch directly, or the default true value.
 *
 * @returns {Promise<{written: boolean, cause: string|null}>}
 */
export async function migrateExplicitFalse({
  configEditor,
  ownEntryId,
  entry = null,
  field = DSH_SOURCE_LOG_FIELD,
} = {}) {
  if (!configEditor || typeof configEditor.edit !== "function") {
    return { written: false, cause: "migration_write_failed" };
  }
  let target = entry;
  if (!target) {
    try {
      const rows = typeof configEditor.configuration === "function" ? configEditor.configuration() : null;
      if (!Array.isArray(rows)) return { written: false, cause: "migration_write_failed" };
      const matches = rows.filter((row) => row && row.entry && row.entry.options && row.entry.options.id === ownEntryId);
      if (matches.length !== 1) return { written: false, cause: "migration_write_failed" };
      target = matches[0].entry;
    } catch {
      return { written: false, cause: "migration_write_failed" };
    }
  }
  if (!target) return { written: false, cause: "migration_write_failed" };
  try {
    await configEditor.edit(target, (current) => ({
      ...(isPlainRecord(current) ? current : {}),
      [field]: false,
    }));
    return { written: true, cause: null };
  } catch {
    return { written: false, cause: "migration_write_failed" };
  }
}

/**
 * Initial gate decision (T1 matrix).
 *
 * Order:
 *   1. services/layers unreadable -> fail closed, no migration.
 *   2. explicit N at any layer -> N wins (no legacy read, no migration).
 *   3. N unset -> read legacy overrides; then require engine confirmation of
 *      the parameters file; corrupt JSON -> legacy_settings_unreadable,
 *      unconfirmed -> legacy_params_unconfirmed.
 *   4. N unset + L explicit false -> one configEditor write of N=false; a
 *      rejected write is migration_write_failed (never falls back to old key).
 *   5. N unset + L absent/true -> open with new default, no writes.
 *
 * @returns {Promise<{enabled: boolean, cause: string}>}
 */
export async function resolveInitialGate({
  settings,
  configEditor,
  ownEntryId,
  paramsFile,
  legacyConfirm,
  field = DSH_SOURCE_LOG_FIELD,
} = {}) {
  try {
    if (!settings || !configEditor || typeof configEditor.configuration !== "function") {
      return { enabled: false, cause: "settings_unavailable" };
    }
    const layered = readLayeredExplicit({ configEditor, ownEntryId, field });
    if (layered.explicit === null) {
      return { enabled: false, cause: layered.cause || "settings_layers_unreadable" };
    }
    if (layered.explicit) {
      return { enabled: layered.value === true, cause: "user" };
    }

    if (typeof paramsFile !== "string" || !paramsFile.trim()) {
      return { enabled: false, cause: "legacy_params_unconfirmed" };
    }
    const legacy = readLegacyOverride(paramsFile);
    if (legacy.status === "unconfirmed") return { enabled: false, cause: "legacy_params_unconfirmed" };
    if (legacy.status === "unreadable") return { enabled: false, cause: "legacy_settings_unreadable" };

    let confirmed = false;
    try {
      const info = typeof legacyConfirm === "function"
        ? await legacyConfirm({ paramsFile, legacy })
        : legacyConfirm;
      confirmed = legacyConfirmed(info);
    } catch {
      confirmed = false;
    }
    if (!confirmed) return { enabled: false, cause: "legacy_params_unconfirmed" };

    if (legacy.status === "explicit" && legacy.value === false) {
      const migrated = await migrateExplicitFalse({ configEditor, ownEntryId, entry: layered.entry, field });
      if (!migrated.written) return { enabled: false, cause: "migration_write_failed" };
      return { enabled: false, cause: "legacy_migrated" };
    }
    return { enabled: true, cause: "default" };
  } catch {
    return { enabled: false, cause: "settings_layers_unreadable" };
  }
}
