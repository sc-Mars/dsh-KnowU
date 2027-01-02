// Generate the plugin-side generated modules from the single authoritative sources:
//   - spec/ct03_prompt_block.json (CT-3 static stable core + dynamic note-rule template)
//   - m2_memory_policy/parameters/registry.json (M2 parameter defaults/specs for keys the JS side reads)
// Node standard library only. Usage: node scripts/generate_plugin_generated.mjs [--check]
import crypto from "node:crypto";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import { fileURLToPath, pathToFileURL } from "node:url";

const here = path.dirname(fileURLToPath(import.meta.url));
const root = path.join(here, "..");
const check = process.argv.includes("--check");

const sha256 = (input) => crypto.createHash("sha256").update(input).digest("hex");

function fail(message) {
  console.error(`generate_plugin_generated: ${message}`);
  process.exit(1);
}

// ---------------------------------------------------------------- CT-3 stable core
const ct3Path = path.join(root, "spec", "ct03_prompt_block.json");
const ct3Bytes = fs.readFileSync(ct3Path);
const ct3 = JSON.parse(ct3Bytes.toString("utf8"));
const dynamicIds = new Set((ct3.stable_core.dynamic_sections || []).map((item) => item.id));
const sectionById = new Map(ct3.stable_core.sections.map((section) => [section.id, section.text]));
const staticSections = {};
for (const id of ct3.stable_core.render.order) {
  if (dynamicIds.has(id)) continue;
  if (!sectionById.has(id)) fail(`CT-3 missing section ${id}`);
  staticSections[id] = sectionById.get(id);
}
if (ct3.stable_core.render.line_ending !== "LF") fail("CT-3 line ending must be LF");
if (!ct3.note_taking_rules || typeof ct3.note_taking_rules.template !== "string") {
  fail("CT-3 missing note_taking_rules template");
}

// ---------------------------------------------------------------- M2 parameter defaults
const registryPath = path.join(root, "m2_memory_policy", "parameters", "registry.json");
const registryBytes = fs.readFileSync(registryPath);
// Hash the LF-normalized text so the generated hash is identical on Windows
// (core.autocrlf=true checks out CRLF) and on Linux/macOS checkouts (LF).
const registryText = registryBytes.toString("utf8").replace(/\r\n/g, "\n");
const registry = JSON.parse(registryText);
const specByKey = new Map(registry.keys.map((spec) => [spec.key, spec]));
const JS_KEYS = [
  "paths.port_file",
  "paths.internal_token_file",
  "paths.selfcheck_file",
  "engine.port.start",
  "engine.port.end",
  "engine.cache_ttl_ms",
  "engine.connect_timeout_ms",
  "engine.retry_interval_ms",
  "engine.discovery_timeout_ms",
  "engine.wake_timeout_ms",
  "engine.request_timeout_ms",
  "prompt.stable_core.max_chars",
  "prompt.feedback.retry_max",
  "access.lock.timeout_ms",
  "selfcheck.rw_scene_id",
  "selfcheck.step_timeout_ms",
  "chat.list.preview_items",
  "inject.max_titles",
  "inject.source_allow",
  "inject.visible_enabled",
  "inject.anchor_exclusion_enabled",
  "inject.dedupe.window_scope",
  "inject.dedupe.window_turns",
  "inject.dedupe.max_seen_ids",
  "inject.session_summary.enabled",
  "dedupe.title_normalize.nfkc",
  "dedupe.title_normalize.trim",
  "dedupe.title_normalize.collapse_whitespace",
  "dedupe.title_normalize.strip_trailing_punctuation",
  "dedupe.title_normalize.case_fold_latin",
  "search.result.top_k",
  "feedback.exposure.window_seconds",
  "model.embedding.max_retries",
  "model.embedding.retry_backoff_base_ms",
  "model.embedding.connect_timeout_ms",
  "model.embedding.read_timeout_ms",
  "model.embedding.disk_reserve_bytes",
  "model.embedding.resume_enabled",
  "model.embedding.sources",
  "note_taking.enabled",
  "note_taking.proactivity",
  "note_taking.trigger_mode",
  "note_taking.scope",
  "note_taking.min_confidence",
  "note_taking.require_source",
  "note_taking.max_writes_per_turn",
  "note_taking.max_writes_per_session",
  "note_taking.default_retention",
  "note_taking.sensitive_capture",
  "note_taking.rule_version",
  "note_taking.prompt_template_version",
];
const NOTE_KEYS = JS_KEYS.filter((key) => key.startsWith("note_taking."));
const defaults = {};
const specs = {};
for (const key of JS_KEYS) {
  const spec = specByKey.get(key);
  if (!spec) fail(`registry missing ${key}`);
  if (!spec.v1_active) fail(`registry key not active: ${key}`);
  defaults[key] = spec.default;
  specs[key] = {
    type: spec.type,
    default: spec.default,
    constraints: spec.constraints ?? {},
    overridable: spec.overridable !== false,
  };
}
const noteDefaults = {};
for (const key of NOTE_KEYS) noteDefaults[key] = specByKey.get(key).default;

// Registry-wide override allowlist for the plugin-side reader. Engine-only
// keys are accepted here (the engine ParameterStore validates their values);
// the plugin only consumes the JS_KEYS subset above.
const registered = {};
for (const spec of registry.keys) {
  if (typeof spec.key !== "string" || !spec.key) fail("registry key missing");
  registered[spec.key] = spec.overridable !== false;
}

const stableModule = [
  "// AUTO-GENERATED from spec/ct03_prompt_block.json + m2_memory_policy/parameters/registry.json — DO NOT EDIT.",
  "// Regenerate with: node scripts/generate_plugin_generated.mjs",
  'import crypto from "node:crypto";',
  "",
  "const sha256 = (input) => crypto.createHash(\"sha256\").update(Buffer.from(input, \"utf8\")).digest(\"hex\");",
  `export const STABLE_CORE_VERSION = ${JSON.stringify(ct3.stable_core.version)};`,
  `export const STABLE_CORE_BEGIN = ${JSON.stringify(ct3.markers.begin)};`,
  `export const STABLE_CORE_END = ${JSON.stringify(ct3.markers.end)};`,
  `export const STABLE_CORE_RENDER_ORDER = Object.freeze(${JSON.stringify(ct3.stable_core.render.order)});`,
  `export const STABLE_CORE_SECTIONS = Object.freeze(${JSON.stringify(staticSections)});`,
  `export const NOTE_TAKING_RULES = Object.freeze(${JSON.stringify(ct3.note_taking_rules)});`,
  `export const NOTE_TAKING_DEFAULTS = Object.freeze(${JSON.stringify(noteDefaults)});`,
  "const NOTE_KEYS = Object.keys(NOTE_TAKING_DEFAULTS);",
  "",
  "function readParam(params, key, fallback) {",
  "  if (params === null || params === undefined) return fallback[key];",
  "  if (typeof params.get === \"function\") {",
  "    const value = params.get(key);",
  "    if (value === undefined || value === null) throw new Error(`parameter source returned no value for ${key}`);",
  "    return value;",
  "  }",
  "  if (typeof params === \"object\" && key in params) return params[key];",
  "  throw new Error(`parameter source missing ${key}`);",
  "}",
  "",
  "function formatNumber(value) {",
  "  const text = Number(value).toFixed(6).replace(/0+$/, \"\").replace(/\\.$/, \"\");",
  "  return text || \"0\";",
  "}",
  "",
  "function warnNoteRule(options, warning) {",
  "  if (options && typeof options.onWarning === \"function\") {",
  "    try { options.onWarning(warning); } catch { /* warning sink never blocks rendering */ }",
  "    return;",
  "  }",
  "  if (!options || options.silent !== true) {",
  "    try { process.stderr.write(`${JSON.stringify({ warning })}\\n`); } catch { /* ignore */ }",
  "  }",
  "}",
  "",
  "export function renderNoteTakingRules(params = null, options = {}) {",
  "  const rules = NOTE_TAKING_RULES;",
  "  const textValues = rules.value_text;",
  "  const warnings = [];",
  "  try {",
  "    const raw = {};",
  "    for (const key of NOTE_KEYS) raw[key] = readParam(params, key, NOTE_TAKING_DEFAULTS);",
  "    const enabled = raw[\"note_taking.enabled\"];",
  "    if (typeof enabled !== \"boolean\") throw new Error(\"note_taking.enabled must be a boolean\");",
  "    const proactivity = raw[\"note_taking.proactivity\"];",
  "    if (!(proactivity in textValues.proactivity)) throw new Error(\"note_taking.proactivity is not a registered enum value\");",
  "    const triggerMode = raw[\"note_taking.trigger_mode\"];",
  "    if (!(triggerMode in textValues.trigger_mode)) throw new Error(\"note_taking.trigger_mode is not a registered enum value\");",
  "    const scope = raw[\"note_taking.scope\"];",
  "    if (!Array.isArray(scope) || scope.length === 0 || !scope.every((item) => typeof item === \"string\" && item in textValues.scope)) {",
  "      throw new Error(\"note_taking.scope must be a non-empty list of known scope keys\");",
  "    }",
  "    const minConfidence = raw[\"note_taking.min_confidence\"];",
  "    if (typeof minConfidence !== \"number\" || !Number.isFinite(minConfidence) || minConfidence < 0 || minConfidence > 1) {",
  "      throw new Error(\"note_taking.min_confidence must be within 0..1\");",
  "    }",
  "    const requireSource = raw[\"note_taking.require_source\"];",
  "    if (typeof requireSource !== \"boolean\") throw new Error(\"note_taking.require_source must be a boolean\");",
  "    const perTurn = raw[\"note_taking.max_writes_per_turn\"];",
  "    const perSession = raw[\"note_taking.max_writes_per_session\"];",
  "    for (const [key, value] of [[\"note_taking.max_writes_per_turn\", perTurn], [\"note_taking.max_writes_per_session\", perSession]]) {",
  "      if (!Number.isInteger(value) || value < 1) throw new Error(`${key} must be a positive integer`);",
  "    }",
  "    const retention = raw[\"note_taking.default_retention\"];",
  "    if (!(retention in textValues.default_retention)) throw new Error(\"note_taking.default_retention is not a registered enum value\");",
  "    const sensitive = raw[\"note_taking.sensitive_capture\"];",
  "    if (!(sensitive in textValues.sensitive_capture)) throw new Error(\"note_taking.sensitive_capture is not a registered enum value\");",
  "    const ruleVersion = raw[\"note_taking.rule_version\"];",
  "    if (!Number.isInteger(ruleVersion) || ruleVersion < 1) throw new Error(\"note_taking.rule_version must be a positive integer\");",
  "    const templateVersion = raw[\"note_taking.prompt_template_version\"];",
  "    if (typeof templateVersion !== \"string\" || !templateVersion.trim()) throw new Error(\"note_taking.prompt_template_version must be a non-empty string\");",
  "    if (!enabled) {",
  "      return { text: \"\", enabled: false, fallback: false, rule_version: ruleVersion, prompt_template_version: templateVersion.trim(), warnings };",
  "    }",
  "    const replacements = {",
  "      rule_version: String(ruleVersion),",
  "      prompt_template_version: templateVersion.trim(),",
  "      trigger_clause: textValues.trigger_mode[triggerMode],",
  "      scope_clause: scope.map((item) => textValues.scope[item]).join(\"、\"),",
  "      proactivity,",
  "      proactivity_clause: textValues.proactivity[proactivity],",
  "      min_confidence: formatNumber(minConfidence),",
  "      trigger_mode: triggerMode,",
  "      require_source: requireSource ? \"true\" : \"false\",",
  "      require_source_clause: textValues.require_source[requireSource ? \"true\" : \"false\"],",
  "      max_writes_per_turn: String(perTurn),",
  "      max_writes_per_session: String(perSession),",
  "      default_retention: retention,",
  "      retention_clause: textValues.default_retention[retention],",
  "      sensitive_capture: sensitive,",
  "      sensitive_clause: textValues.sensitive_capture[sensitive],",
  "    };",
  "    let text = rules.template;",
  "    for (const [token, value] of Object.entries(replacements)) text = text.split(`{${token}}`).join(value);",
  "    if (text.includes(\"{\") || text.includes(\"}\")) throw new Error(\"rule template contains unresolved placeholders\");",
  "    return { text, enabled: true, fallback: false, rule_version: ruleVersion, prompt_template_version: templateVersion.trim(), warnings };",
  "  } catch (error) {",
  "    const warning = { code: \"note_rules_render_fallback\", key: \"note_taking.*\", message: `${error?.name || \"Error\"}: ${String(error?.message || error).slice(0, 180)}` };",
  "    warnings.push(warning);",
  "    warnNoteRule(options, warning);",
  "    return { text: rules.fallback_text, enabled: true, fallback: true, rule_version: \"fallback\", prompt_template_version: \"safe-default-v1\", warnings };",
  "  }",
  "}",
  "",
  "export function renderStableCore(params = null, options = {}) {",
  "  const note = renderNoteTakingRules(params, options);",
  "  const parts = [];",
  "  for (const id of STABLE_CORE_RENDER_ORDER) {",
  "    if (id === \"proactive-notes\") { if (note.text) parts.push(note.text); continue; }",
  "    const text = STABLE_CORE_SECTIONS[id];",
  "    if (typeof text === \"string\") parts.push(text);",
  "  }",
  "  let text = `${parts.join(\"\\n\\n\")}\\n`;",
  "  let maxChars = 1600;",
  "  try {",
  "    if (params && typeof params.get === \"function\") { const v = params.get(\"prompt.stable_core.max_chars\"); if (v !== undefined && v !== null) maxChars = v; }",
  "    else if (params && typeof params === \"object\" && \"prompt.stable_core.max_chars\" in params) maxChars = params[\"prompt.stable_core.max_chars\"];",
  "  } catch { maxChars = 1600; }",
  "  if (!Number.isInteger(maxChars) || maxChars < 1) maxChars = 1600;",
  "  const chars = [...text].length;",
  "  if (chars > maxChars) {",
  "    warnNoteRule(options, { code: \"stable_core_max_chars_exceeded\", key: \"prompt.stable_core.max_chars\", max_chars: maxChars, rendered_chars: chars, message: `stable core rendered ${chars} chars > max_chars=${maxChars}; truncated to the configured limit` });",
  "    text = [...text].slice(0, maxChars).join(\"\");",
  "  }",
  "  return text;",
  "}",
  "",
  "export function versionLine(version = STABLE_CORE_VERSION) {",
  "  return `<!-- knowu:version:${version} -->`;",
  "}",
  "",
  "export function renderManagedBlock(params = null, options = {}) {",
  "  return (",
  "    `${STABLE_CORE_BEGIN}\\n` +",
  "    `${versionLine()}\\n` +",
  "    renderStableCore(params, options) +",
  "    `${STABLE_CORE_END}\\n`",
  "  );",
  "}",
  "",
  "export const STABLE_CORE_TEXT = renderStableCore(null, { silent: true });",
  "export const STABLE_CORE_SHA256 = sha256(STABLE_CORE_TEXT);",
  "export const STABLE_CORE_CHARS = [...STABLE_CORE_TEXT].length;",
  "export const BLOCK_SHA256 = sha256(renderManagedBlock(null, { silent: true }));",
  "export const STABLE_CORE_MAX_CHARS_DEFAULT = 1600;",
  "",
].join("\n");

// Validate the generated module against CT-3's frozen default-render hashes by loading it from a temp file.
const tempPath = path.join(os.tmpdir(), `knowu-generated-stable-core-${process.pid}-${Date.now()}.mjs`);
try {
  fs.writeFileSync(tempPath, stableModule, "utf8");
  const mod = await import(pathToFileURL(tempPath).href);
  const expected = ct3.block_render;
  if (mod.STABLE_CORE_VERSION !== ct3.markers.version) fail("CT-3 marker/stable-core version mismatch");
  if (mod.STABLE_CORE_SHA256 !== expected.stable_core_sha256 || mod.STABLE_CORE_SHA256 !== expected.instructions_sha256) {
    fail(`stable core sha mismatch: got ${mod.STABLE_CORE_SHA256} expected ${expected.stable_core_sha256}`);
  }
  if (mod.BLOCK_SHA256 !== expected.block_sha256) fail(`block sha mismatch: ${mod.BLOCK_SHA256}`);
  if (mod.STABLE_CORE_CHARS !== expected.chars) fail(`char count mismatch: ${mod.STABLE_CORE_CHARS}`);
} finally {
  try { fs.unlinkSync(tempPath); } catch { /* ignore */ }
}

const parametersModule = [
  "// AUTO-GENERATED from m2_memory_policy/parameters/registry.json — DO NOT EDIT.",
  "// Regenerate with: node scripts/generate_plugin_generated.mjs",
  `export const PARAMETER_REGISTRY_SHA256 = ${JSON.stringify(sha256(registryText))};`,
  `export const PARAMETER_DEFAULTS = Object.freeze(${JSON.stringify(defaults, null, 2)});`,
  `export const PARAMETER_SPECS = Object.freeze(${JSON.stringify(specs, null, 2)});`,
  "// Registry-wide override allowlist: key -> overridable (engine-only keys are passed through unvalidated).",
  `export const PARAMETER_REGISTERED = Object.freeze(${JSON.stringify(registered, null, 2)});`,
  "",
].join("\n");

const outDir = path.join(root, "plugin", "generated");
fs.mkdirSync(outDir, { recursive: true });
const outputs = [
  [path.join(outDir, "stable-core.mjs"), stableModule],
  [path.join(outDir, "parameters.mjs"), parametersModule],
];
if (check) {
  let stale = false;
  for (const [file, content] of outputs) {
    // Compare with LF-normalized text so a Windows checkout (CRLF) does not
    // report a fresh generated module as stale.
    const current = fs.existsSync(file) ? fs.readFileSync(file, "utf8").replace(/\r\n/g, "\n") : "";
    if (current !== content) {
      stale = true;
      console.error(`stale: ${path.relative(root, file)}`);
    }
  }
  if (stale) process.exit(1);
  console.log("plugin generated modules are up to date");
  process.exit(0);
}
for (const [file, content] of outputs) {
  fs.writeFileSync(file, content, "utf8");
  console.log(`wrote ${path.relative(root, file)} (${content.length} chars)`);
}
