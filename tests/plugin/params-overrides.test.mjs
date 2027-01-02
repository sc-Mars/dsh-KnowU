// P0-2: plugin-side parameter overrides accept every registered overridable
// engine-only key while keeping JS-consumed key validation and failure
// semantics. See delivery/v5.1.2/phase2/evidence/p0-params/report.md.
import assert from "node:assert/strict";
import crypto from "node:crypto";
import fs from "node:fs";
import path from "node:path";
import test from "node:test";

import { createParams } from "../../plugin/lib/params.mjs";
import {
  PARAMETER_DEFAULTS,
  PARAMETER_REGISTERED,
  PARAMETER_REGISTRY_SHA256,
  PARAMETER_SPECS,
} from "../../plugin/generated/parameters.mjs";
import { REPO_ROOT, rmrf, tempDir, writeFile } from "./helpers.mjs";

const REGISTRY_PATH = path.join(REPO_ROOT, "m2_memory_policy", "parameters", "registry.json");

// Six engine-only keys from P0-1 (anchor/concept/search/feedback groups) that
// the plugin does not consume but must not reject.
const ENGINE_ONLY_KEYS = [
  "anchor.max_per_session",
  "anchor.host_auto_create_enabled",
  "anchor.overflow_policy",
  "concept.promote_min_refs",
  "search.related.max_iters",
  "feedback.max_ids_per_request",
];

let sequence = 0;

function writeOverrides(dir, name, overrides) {
  return writeFile(
    path.join(dir, `${name}.json`),
    `${JSON.stringify({ schema_version: 1, overrides }, null, 2)}\n`,
  );
}

function paramsWith(dir, overrides) {
  sequence += 1;
  return createParams({ overridesFile: writeOverrides(dir, `case-${sequence}`, overrides) });
}

function expectInvalid(fn, pattern = null) {
  assert.throws(fn, (error) => {
    assert.equal(error?.code, "parameters_invalid");
    if (pattern) assert.match(String(error.message), pattern);
    return true;
  });
}

test("generated parameters module mirrors the registry overridable allowlist", () => {
  const registryText = fs.readFileSync(REGISTRY_PATH, "utf8").replace(/\r\n/g, "\n");
  const registry = JSON.parse(registryText);
  const expectedSha = crypto.createHash("sha256").update(Buffer.from(registryText, "utf8")).digest("hex");

  assert.equal(PARAMETER_REGISTERED !== null && typeof PARAMETER_REGISTERED === "object", true);
  assert.equal(PARAMETER_REGISTRY_SHA256, expectedSha);
  assert.equal(Object.keys(PARAMETER_REGISTERED).length, registry.keys.length);
  assert.ok(registry.keys.length >= 238, "registry should contain the v5.1.2 key set");

  for (const spec of registry.keys) {
    assert.equal(Object.hasOwn(PARAMETER_REGISTERED, spec.key), true, spec.key);
    assert.equal(PARAMETER_REGISTERED[spec.key], spec.overridable !== false, spec.key);
  }
  const nonOverridable = registry.keys.filter((spec) => spec.overridable === false).map((spec) => spec.key);
  assert.ok(nonOverridable.length > 0, "registry must keep non-overridable keys for the negative path");
  for (const key of nonOverridable) assert.equal(PARAMETER_REGISTERED[key], false, key);

  // Engine-only keys are registered and overridable, but absent from the JS
  // consumed specs/defaults.
  for (const key of ENGINE_ONLY_KEYS) {
    assert.equal(PARAMETER_REGISTERED[key], true, key);
    assert.equal(Object.hasOwn(PARAMETER_SPECS, key), false, key);
    assert.equal(Object.hasOwn(PARAMETER_DEFAULTS, key), false, key);
  }

  // The JS-consumed subset keeps its existing specs/defaults and every JS key
  // is a registered, overridable key.
  assert.deepEqual(Object.keys(PARAMETER_DEFAULTS), Object.keys(PARAMETER_SPECS));
  assert.ok(Object.keys(PARAMETER_SPECS).length > 0);
  for (const [key, spec] of Object.entries(PARAMETER_SPECS)) {
    assert.equal(Object.hasOwn(PARAMETER_REGISTERED, key), true, key);
    assert.equal(PARAMETER_REGISTERED[key], true, key);
    assert.equal(spec.overridable, true, key);
    assert.deepEqual(spec.default, PARAMETER_DEFAULTS[key], key);
    assert.equal(typeof spec.type, "string", key);
  }
});

test("P0-1: six engine-only overrides plus a JS override load; JS override takes effect", () => {
  const dir = tempDir("knowu-p0-params-");
  try {
    const params = paramsWith(dir, {
      "anchor.max_per_session": 300,
      "anchor.host_auto_create_enabled": false,
      "anchor.overflow_policy": "archive_lru",
      "concept.promote_min_refs": 4,
      "search.related.max_iters": 90,
      "feedback.max_ids_per_request": 12,
      "search.result.top_k": 77,
    });

    assert.equal(params.get("search.result.top_k"), 77);
    const all = params.all();
    assert.equal(all["search.result.top_k"], 77);
    // Other JS defaults are untouched.
    assert.equal(all["engine.port.start"], PARAMETER_DEFAULTS["engine.port.start"]);
    assert.equal(all["note_taking.enabled"], PARAMETER_DEFAULTS["note_taking.enabled"]);
    // effective only holds JS-consumed keys; engine-only overrides are passed
    // through without being copied into the plugin's effective snapshot.
    assert.deepEqual(Object.keys(all).sort(), Object.keys(PARAMETER_DEFAULTS).sort());
    for (const key of ENGINE_ONLY_KEYS) assert.equal(key in all, false, key);
  } finally {
    rmrf(dir);
  }
});

test("P0-2: unknown keys remain parameters_invalid, including prototype-named keys", () => {
  const dir = tempDir("knowu-p0-params-");
  try {
    const unknown = [
      "anchor.does_not_exist",
      "anchor.max_per_session.extra",
      "search.result",
      "toString",
      "constructor",
      "hasOwnProperty",
      "__proto__",
    ];
    for (const key of unknown) {
      // Computed property keeps "__proto__" as an own JSON key.
      expectInvalid(() => paramsWith(dir, { [key]: 1 }), /未知或未开放给插件侧的参数键/);
    }
  } finally {
    rmrf(dir);
  }
});

test("P0-2: registered overridable=false keys remain parameters_invalid", () => {
  const dir = tempDir("knowu-p0-params-");
  try {
    const registry = JSON.parse(fs.readFileSync(REGISTRY_PATH, "utf8"));
    const nonOverridable = registry.keys.filter((spec) => spec.overridable === false);
    assert.ok(nonOverridable.length > 0);
    for (const spec of nonOverridable) {
      expectInvalid(() => paramsWith(dir, { [spec.key]: spec.default }), /参数不可覆盖/);
    }
    // Explicit anchor: an overridable key with its default is fine, so the
    // rejection above is caused by overridable=false, not the value.
    const params = paramsWith(dir, { "anchor.overflow_policy": "archive_lru" });
    assert.equal(params.get("search.result.top_k"), PARAMETER_DEFAULTS["search.result.top_k"]);
  } finally {
    rmrf(dir);
  }
});

test("P0-2: JS-consumed integer keys accept boundaries and reject illegal types/ranges", () => {
  const dir = tempDir("knowu-p0-params-");
  try {
    for (const [key, spec] of Object.entries(PARAMETER_SPECS)) {
      if (spec.type !== "integer") continue;
      const { min, max } = spec.constraints || {};
      if (typeof min === "number") {
        assert.equal(paramsWith(dir, { [key]: min }).get(key), min, `${key} min`);
        if (min > 0) expectInvalid(() => paramsWith(dir, { [key]: min - 1 }), new RegExp(key.replaceAll(".", "\\.")));
      }
      if (typeof max === "number") {
        assert.equal(paramsWith(dir, { [key]: max }).get(key), max, `${key} max`);
        expectInvalid(() => paramsWith(dir, { [key]: max + 1 }), new RegExp(key.replaceAll(".", "\\.")));
      }
      const fractional = (typeof min === "number" ? min : 0) + 0.5;
      expectInvalid(() => paramsWith(dir, { [key]: fractional }), new RegExp(key.replaceAll(".", "\\.")));
      expectInvalid(() => paramsWith(dir, { [key]: String(min ?? 0) }), new RegExp(key.replaceAll(".", "\\.")));
      expectInvalid(() => paramsWith(dir, { [key]: true }), new RegExp(key.replaceAll(".", "\\.")));
    }
  } finally {
    rmrf(dir);
  }
});

test("P0-2: JS-consumed number/boolean/enum/array-enum/string keys keep type checks", () => {
  const dir = tempDir("knowu-p0-params-");
  try {
    for (const [key, spec] of Object.entries(PARAMETER_SPECS)) {
      if (spec.type === "number") {
        const { min, max } = spec.constraints || {};
        assert.equal(paramsWith(dir, { [key]: min }).get(key), min, `${key} min`);
        assert.equal(paramsWith(dir, { [key]: max }).get(key), max, `${key} max`);
        expectInvalid(() => paramsWith(dir, { [key]: min - 0.1 }), new RegExp(key.replaceAll(".", "\\.")));
        expectInvalid(() => paramsWith(dir, { [key]: max + 0.1 }), new RegExp(key.replaceAll(".", "\\.")));
        expectInvalid(() => paramsWith(dir, { [key]: String(min) }), new RegExp(key.replaceAll(".", "\\.")));
      } else if (spec.type === "boolean") {
        assert.equal(paramsWith(dir, { [key]: true }).get(key), true, key);
        assert.equal(paramsWith(dir, { [key]: false }).get(key), false, key);
        for (const bad of ["true", 0, null]) {
          expectInvalid(() => paramsWith(dir, { [key]: bad }), new RegExp(key.replaceAll(".", "\\.")));
        }
      } else if (spec.type === "enum") {
        const allowed = (spec.constraints || {}).enum || [];
        assert.ok(allowed.length > 0, key);
        for (const value of allowed) assert.equal(paramsWith(dir, { [key]: value }).get(key), value, key);
        expectInvalid(() => paramsWith(dir, { [key]: "__not_registered__" }), new RegExp(key.replaceAll(".", "\\.")));
        expectInvalid(() => paramsWith(dir, { [key]: null }), new RegExp(key.replaceAll(".", "\\.")));
      } else if (spec.type === "array<enum>") {
        const constraints = spec.constraints || {};
        const allowed = (constraints.items || {}).enum || constraints.enum || [];
        assert.ok(allowed.length > 0, key);
        assert.deepEqual(paramsWith(dir, { [key]: [allowed[0]] }).get(key), [allowed[0]], key);
        expectInvalid(() => paramsWith(dir, { [key]: [] }), new RegExp(key.replaceAll(".", "\\.")));
        expectInvalid(() => paramsWith(dir, { [key]: ["__not_registered__"] }), new RegExp(key.replaceAll(".", "\\.")));
        expectInvalid(() => paramsWith(dir, { [key]: allowed[0] }), new RegExp(key.replaceAll(".", "\\.")));
        if (constraints.unique) {
          expectInvalid(() => paramsWith(dir, { [key]: [allowed[0], allowed[0]] }), new RegExp(key.replaceAll(".", "\\.")));
        }
      } else if (spec.type === "string") {
        assert.equal(paramsWith(dir, { [key]: "value" }).get(key), "value", key);
        for (const bad of ["", "   ", 5, null]) {
          expectInvalid(() => paramsWith(dir, { [key]: bad }), new RegExp(key.replaceAll(".", "\\.")));
        }
      }
      // array<string> keeps the pre-existing pass-through behavior of checkType.
    }
  } finally {
    rmrf(dir);
  }
});

test("engine-only override values are not validated by the plugin (engine ParameterStore owns them)", () => {
  const dir = tempDir("knowu-p0-params-");
  try {
    // The plugin must accept registered engine-only keys regardless of value;
    // the engine rejects these on load with PARAM_INVALID_VALUE.
    const params = paramsWith(dir, {
      "anchor.max_per_session": "not-an-integer",
      "anchor.host_auto_create_enabled": { unexpected: true },
      "anchor.overflow_policy": "reject_new",
      "concept.promote_min_refs": null,
      "search.related.max_iters": -5,
      "feedback.max_ids_per_request": 1.5,
    });
    assert.equal(params.get("search.result.top_k"), PARAMETER_DEFAULTS["search.result.top_k"]);
  } finally {
    rmrf(dir);
  }
});

test("P0-2: JSON/schema corruption and missing files keep existing failure semantics", () => {
  const dir = tempDir("knowu-p0-params-");
  try {
    const badJson = writeFile(path.join(dir, "bad.json"), "{not json");
    expectInvalid(() => createParams({ overridesFile: badJson }), /不是合法 JSON/);

    const wrongSchema = writeFile(path.join(dir, "schema.json"), JSON.stringify({ schema_version: 2, overrides: {} }));
    expectInvalid(() => createParams({ overridesFile: wrongSchema }), /schema_version/);

    const badOverrides = writeFile(path.join(dir, "overrides.json"), JSON.stringify({ schema_version: 1, overrides: null }));
    expectInvalid(() => createParams({ overridesFile: badOverrides }), /overrides/);

    const topLevel = writeFile(path.join(dir, "toplevel.json"), JSON.stringify([]));
    expectInvalid(() => createParams({ overridesFile: topLevel }), /schema_version/);

    const missing = createParams({ overridesFile: path.join(dir, "absent.json") });
    assert.equal(missing.get("search.result.top_k"), PARAMETER_DEFAULTS["search.result.top_k"]);
    assert.equal(missing.file.endsWith("absent.json"), true);
  } finally {
    rmrf(dir);
  }
});

test("hot refresh applies valid engine-only/JS edits and preserves the last valid snapshot on failure", () => {
  const dir = tempDir("knowu-p0-params-");
  try {
    const file = writeOverrides(dir, "hot", {
      "anchor.max_per_session": 256,
      "search.result.top_k": 80,
    });
    const params = createParams({ overridesFile: file });
    assert.equal(params.get("search.result.top_k"), 80);

    // Larger file: both the engine-only anchor override and the JS key change.
    writeOverrides(dir, "hot", {
      "anchor.max_per_session": 512,
      "concept.promote_min_refs": 4,
      "search.result.top_k": 90,
    });
    assert.equal(params.refresh(), true);
    assert.equal(params.get("search.result.top_k"), 90);

    // Invalid JS value: refresh fails and keeps the previous snapshot.
    writeOverrides(dir, "hot", {
      "anchor.max_per_session": 512,
      "concept.promote_min_refs": 4,
      "search.related.max_iters": 64,
      "search.result.top_k": 0,
    });
    assert.equal(params.refresh(), false);
    assert.equal(params.get("search.result.top_k"), 90);

    // Unknown key: refresh fails and keeps the previous snapshot.
    writeOverrides(dir, "hot", { "anchor.does_not_exist": 1 });
    assert.equal(params.refresh(), false);
    assert.equal(params.get("search.result.top_k"), 90);

    // An engine-only-only edit (no JS value change) is still a valid refresh;
    // the effective map is rebuilt from defaults + the current overrides.
    writeOverrides(dir, "hot", { "anchor.max_per_session": 512, "concept.promote_min_refs": 4 });
    assert.equal(params.refresh(), true);
    assert.equal(params.get("search.result.top_k"), PARAMETER_DEFAULTS["search.result.top_k"]);
  } finally {
    rmrf(dir);
  }
});
