import assert from "node:assert/strict";
import fs from "node:fs";
import path from "node:path";
import test from "node:test";
import { fileURLToPath, pathToFileURL } from "node:url";

const ROOT = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "../..");
const CLIENT_PATH = path.join(ROOT, "plugin/client/log-layer-settings.mjs");
const SLOT = "plugins.row.config";
const SLOT_KEY = "dsh-knowu#dsh-knowu";
const FIELD = "dshSourceLogEnabled";
const LOCALE_NS = "dshKnowuLogLayer";

const zhCN = JSON.parse(fs.readFileSync(path.join(ROOT, "locale/zh-CN.json"), "utf8"));
const en = JSON.parse(fs.readFileSync(path.join(ROOT, "locale/en.json"), "utf8"));
const ZH = zhCN[LOCALE_NS];
const EN = en[LOCALE_NS];

function read(file) {
  return fs.readFileSync(path.join(ROOT, file), "utf8");
}

// ---------------------------------------------------------------------------
// Minimal React hook harness: enough React semantics to mount the registered
// component without a DOM, a React copy or a third-party package. It supports
// function components, createElement, useState, useRef, useId and
// useSyncExternalStore (subscribe/read/re-render and unmount unsubscribe).
// ---------------------------------------------------------------------------
function createHarness() {
  const hooks = [];
  let hookIndex = 0;
  let rootComponent = null;
  let rootProps = null;
  let mounted = false;
  let rendering = false;
  let needsRender = false;
  let lastTree = null;
  let renderCount = 0;

  function hookAt(kind, init) {
    const index = hookIndex++;
    if (!hooks[index]) hooks[index] = init();
    if (hooks[index].kind !== kind) {
      throw new Error(`hook order changed at ${index}: expected ${kind}, got ${hooks[index].kind}`);
    }
    return hooks[index];
  }

  function render() {
    if (!mounted) return;
    if (rendering) {
      needsRender = true;
      return;
    }
    rendering = true;
    try {
      let guard = 0;
      do {
        needsRender = false;
        hookIndex = 0;
        renderCount += 1;
        if ((guard += 1) > 20) throw new Error("render loop did not settle");
        lastTree = expand({ type: rootComponent, props: rootProps, children: [] });
        commitSubscriptions();
      } while (needsRender);
    } finally {
      rendering = false;
    }
  }

  function commitSubscriptions() {
    for (const hook of hooks) {
      if (!hook || hook.kind !== "sync") continue;
      if (hook.unsubscribe && hook.subscribed === hook.subscribe) continue;
      if (hook.unsubscribe) hook.unsubscribe();
      hook.subscribed = hook.subscribe;
      const onStoreChange = () => {
        if (!mounted) return;
        const next = hook.getSnapshot();
        if (Object.is(next, hook.snapshot)) return;
        hook.snapshot = next;
        render();
      };
      hook.unsubscribe = hook.subscribe(onStoreChange);
    }
  }

  function expand(node) {
    if (node === null || node === undefined || typeof node === "boolean") return node;
    if (typeof node === "string" || typeof node === "number") return node;
    if (Array.isArray(node)) return node.map(expand);
    if (typeof node === "object" && typeof node.type === "function") return expand(node.type(node.props));
    if (typeof node === "object" && node.type) {
      return { ...node, children: (node.children || []).map(expand) };
    }
    return node;
  }

  const React = {
    createElement(type, props, ...children) {
      const flat = [];
      for (const child of children.flat(Infinity)) {
        if (child === null || child === undefined || typeof child === "boolean") continue;
        flat.push(child);
      }
      const nextProps = { ...(props || {}) };
      if (flat.length > 0) nextProps.children = flat.length === 1 ? flat[0] : flat;
      return { type, props: nextProps, children: flat };
    },
    useState(initial) {
      const hook = hookAt("state", () => ({
        kind: "state",
        value: typeof initial === "function" ? initial() : initial,
      }));
      const setState = (update) => {
        const next = typeof update === "function" ? update(hook.value) : update;
        if (Object.is(next, hook.value)) return;
        hook.value = next;
        render();
      };
      return [hook.value, setState];
    },
    useRef(initial) {
      return hookAt("ref", () => ({ kind: "ref", current: initial }));
    },
    useId() {
      const hook = hookAt("id", () => ({ kind: "id", value: "" }));
      if (!hook.value) hook.value = `:r${hookIndex}:`;
      return hook.value;
    },
    useSyncExternalStore(subscribe, getSnapshot) {
      const hook = hookAt("sync", () => ({
        kind: "sync",
        subscribe,
        getSnapshot,
        snapshot: getSnapshot(),
        subscribed: null,
        unsubscribe: null,
      }));
      hook.subscribe = subscribe;
      hook.getSnapshot = getSnapshot;
      hook.snapshot = getSnapshot();
      return hook.snapshot;
    },
  };

  function mount(component, props) {
    rootComponent = component;
    rootProps = { ...props };
    mounted = true;
    render();
    return {
      setProps(next) {
        rootProps = { ...rootProps, ...next };
        render();
      },
      unmount() {
        mounted = false;
        for (const hook of hooks) {
          if (hook && hook.kind === "sync" && hook.unsubscribe) {
            hook.unsubscribe();
            hook.unsubscribe = null;
            hook.subscribed = null;
          }
        }
      },
    };
  }

  return {
    React,
    mount,
    get tree() {
      return lastTree;
    },
    get renderCount() {
      return renderCount;
    },
  };
}

function makeT(dict) {
  return (key) => (Object.prototype.hasOwnProperty.call(dict, key) ? dict[key] : key);
}

function deferred() {
  let resolve;
  let reject;
  const promise = new Promise((res, rej) => {
    resolve = res;
    reject = rej;
  });
  return { promise, resolve, reject };
}

async function settle() {
  for (let i = 0; i < 8; i += 1) await Promise.resolve();
}

// ---------------------------------------------------------------------------
// Mock ConfigForm mirror and the three client services the module uses.
// The mock follows the real 0.4.0-rc.1 ConfigForm/ConfigForms contracts:
// getSnapshot, subscribe -> disposer, set(field: string, value) -> Promise<boolean>,
// plus describe().ensure({ refresh: true }).
// ---------------------------------------------------------------------------
function createForm(options = {}) {
  const initialValue = options.hasValue === false
    ? undefined
    : options.value !== undefined
      ? options.value
      : { [FIELD]: true };
  let snapshot = Object.freeze({
    status: options.status ?? "ready",
    value: initialValue,
    base: options.base,
    user: options.user,
    revision: options.revision ?? 1,
    writable: options.writable ?? true,
  });
  const listeners = new Set();
  const calls = [];
  let subscribeCalls = 0;
  let unsubscribeCalls = 0;
  let setHandler = typeof options.onSet === "function" ? options.onSet : null;

  function publish(patch) {
    snapshot = Object.freeze({ ...snapshot, ...patch });
    for (const listener of [...listeners]) listener();
  }

  return {
    getSnapshot() {
      return snapshot;
    },
    subscribe(listener) {
      subscribeCalls += 1;
      listeners.add(listener);
      return () => {
        unsubscribeCalls += 1;
        listeners.delete(listener);
      };
    },
    set(field, value) {
      calls.push({ field, value });
      if (setHandler) return setHandler({ field, value, publish, getSnapshot: () => snapshot });
      publish({ value: { ...(snapshot.value || {}), [field]: value } });
      return Promise.resolve(true);
    },
    publish,
    calls,
    setHandler(fn) {
      setHandler = fn;
    },
    get listenerCount() {
      return listeners.size;
    },
    get subscribeCalls() {
      return subscribeCalls;
    },
    get unsubscribeCalls() {
      return unsubscribeCalls;
    },
  };
}

function createCtx(form) {
  const effects = [];
  const registered = [];
  const injectCalls = [];
  const localeCalls = [];
  const ensureCalls = [];
  let registerDisposed = 0;
  let localeDisposed = 0;

  const ctx = {
    configForms: {
      getCalls: [],
      get(id) {
        this.getCalls.push(id);
        return form;
      },
      describe() {
        return {
          ensure(ensureOptions) {
            ensureCalls.push(ensureOptions || {});
            return typeof ctx.onEnsure === "function" ? ctx.onEnsure() : Promise.resolve();
          },
        };
      },
    },
    slots: {
      injectCalls,
      registered,
      get registerDisposed() {
        return registerDisposed;
      },
      inject(owner, callback) {
        injectCalls.push(owner);
        const result = callback();
        effects.push({
          label: "slots.inject",
          dispose: () => {
            if (typeof result === "function") result();
          },
        });
        return () => {
          if (typeof result === "function") result();
        };
      },
      register(registerOptions, component) {
        registered.push({ options: registerOptions, component });
        return () => {
          registerDisposed += 1;
        };
      },
    },
    locale: {
      calls: localeCalls,
      get disposeCount() {
        return localeDisposed;
      },
      register(ns, dicts) {
        localeCalls.push({ ns, dicts });
        return () => {
          localeDisposed += 1;
        };
      },
    },
    effect(fn, label) {
      const dispose = fn();
      effects.push({ label, dispose });
      return async () => {
        if (typeof dispose === "function") await dispose();
      };
    },
    onEnsure: null,
    ensureCalls,
    async dispose() {
      for (const effect of [...effects].reverse()) {
        if (typeof effect.dispose === "function") await effect.dispose();
      }
    },
  };
  return ctx;
}

let registration;

// Load the browser module once in Node with the page-global module loader.
{
  const previousWindow = globalThis.window;
  globalThis.window = {
    __ModuleLoader__: {
      load(def) {
        registration = def;
      },
    },
  };
  try {
    await import(pathToFileURL(CLIENT_PATH).href);
  } finally {
    if (previousWindow === undefined) delete globalThis.window;
    else globalThis.window = previousWindow;
  }
}

function makePlugin() {
  const harness = createHarness();
  const plugin = registration.factory((id) => {
    if (id === "react") return harness.React;
    throw new Error(`unexpected module require: ${id}`);
  });
  return { harness, plugin };
}

function setup({ formOptions = {}, props = {}, view = "page", locale = "zh" } = {}) {
  const { harness, plugin } = makePlugin();
  const form = createForm(formOptions);
  const ctx = createCtx(form);
  plugin.apply(ctx);
  assert.equal(ctx.slots.registered.length, 1, "apply registers exactly one config component");
  const registered = ctx.slots.registered[0];
  const dict = locale === "en" ? EN : ZH;
  const t = makeT(dict);
  const controller = harness.mount(registered.component, { view, t, ...props });
  return { harness, plugin, form, ctx, registered, t, locale, controller };
}

// ---------------------------------------------------------------------------
// Element-tree helpers.
// ---------------------------------------------------------------------------
function walk(node, visit) {
  if (!node || typeof node !== "object") return;
  if (Array.isArray(node)) {
    for (const item of node) walk(item, visit);
    return;
  }
  visit(node);
  for (const child of node.children || []) walk(child, visit);
}

function nodes(tree, predicate) {
  const out = [];
  walk(tree, (node) => {
    if (node.type && predicate(node)) out.push(node);
  });
  return out;
}

function textOf(node) {
  if (node === null || node === undefined) return "";
  if (typeof node === "string" || typeof node === "number") return String(node);
  if (Array.isArray(node)) return node.map(textOf).join("");
  return (node.children || []).map(textOf).join("");
}

function nodeById(tree, id) {
  return nodes(tree, (node) => node.props && node.props.id === id)[0];
}

function getSwitch(tree) {
  return nodes(tree, (node) => node.type === "button" && node.props.role === "switch")[0];
}

function getAlert(tree) {
  return nodes(tree, (node) => node.props && node.props.role === "alert")[0];
}

function statusTexts(tree) {
  return nodes(tree, (node) => node.props && node.props.role === "status").map(textOf);
}

// ---------------------------------------------------------------------------
// Tests.
// ---------------------------------------------------------------------------
test("模块按 dsh-knowu 懒加载注册；slot key dsh-knowu#dsh-knowu 命中，服务注入齐全", () => {
  assert.ok(registration, "module must call window.__ModuleLoader__.load");
  assert.equal(registration.id, "dsh-knowu");
  assert.equal(typeof registration.factory, "function");

  const { harness, plugin } = makePlugin();
  assert.equal(plugin.name, "dsh-knowu");
  assert.deepEqual(plugin.inject, ["slots", "configForms", "locale"]);
  assert.equal(typeof plugin.apply, "function");
  assert.ok(harness.React, "React comes only from the host module table");

  const setupResult = setup();
  const { ctx, registered } = setupResult;
  assert.deepEqual(ctx.configForms.getCalls, ["dsh-knowu"]);
  assert.deepEqual(ctx.slots.injectCalls, [SLOT]);
  assert.deepEqual(registered.options, {
    name: SLOT,
    key: SLOT_KEY,
    locale: LOCALE_NS,
  });
  assert.equal(typeof registered.component, "function");

  const keyed = new Map([[registered.options.name, new Map([[registered.options.key, registered.component]])]]);
  assert.equal(keyed.get("plugins.row.config").get("dsh-knowu#dsh-knowu"), registered.component);
  assert.equal(keyed.get("plugins.row.config").get("dsh-knowu"), undefined);
  assert.equal(keyed.get("plugins.row.config").get("@deepseek-ai/dsh-knowu#dsh-knowu"), undefined);

  const patch = read("cordis.patch.yml");
  assert.match(patch, /-\s+id:\s*dsh-knowu\b/);
  assert.match(patch, /name:\s*dsh-knowu\b/);
});

test("apply 用 ctx.effect 退订共享 mirror、注销字典与插槽；组件卸载退订本地 fan-out", async () => {
  const { harness, form, ctx, registered, controller } = setup();
  assert.equal(ctx.locale.calls.length, 1);
  assert.equal(ctx.locale.calls[0].ns, LOCALE_NS);
  assert.equal(form.subscribeCalls, 1);
  assert.equal(form.listenerCount, 1);

  // The component is subscribed to the local fan-out; Host updates reach it.
  const before = harness.renderCount;
  form.publish({ value: { [FIELD]: false }, revision: 2 });
  assert.ok(harness.renderCount > before);
  assert.equal(getSwitch(harness.tree).props["aria-checked"], false);

  // Unmount the component: it must leave the local fan-out, so Host updates
  // no longer re-render it. The upstream mirror listener stays until ctx.
  const rendersBefore = harness.renderCount;
  controller.unmount();
  form.publish({ value: { [FIELD]: true }, revision: 3 });
  assert.equal(harness.renderCount, rendersBefore);
  assert.equal(form.listenerCount, 1);

  await ctx.dispose();
  assert.equal(form.listenerCount, 0);
  assert.ok(form.unsubscribeCalls >= 1);
  assert.equal(ctx.locale.disposeCount, 1);
  assert.equal(ctx.slots.registerDisposed, 1);
  assert.equal(typeof registered.component, "function");
});

test("locale：zh-CN/en 字典 key 完全一致且与运行时注册逐字相同；含默认开/停采/不自动脱敏且不营销", () => {
  assert.equal(typeof zhCN.meta.title, "string");
  assert.equal(typeof zhCN.meta.description, "string");
  assert.ok(zhCN.meta.title.length > 0);
  assert.ok(zhCN.meta.description.length > 0);
  assert.equal(typeof en.meta.title, "string");
  assert.equal(typeof en.meta.description, "string");
  assert.ok(en.meta.title.length > 0);
  assert.ok(en.meta.description.length > 0);

  assert.deepEqual(Object.keys(ZH).sort(), Object.keys(EN).sort());
  for (const key of Object.keys(ZH)) {
    assert.equal(typeof ZH[key], "string", `zh ${key}`);
    assert.equal(typeof EN[key], "string", `en ${key}`);
    assert.ok(ZH[key].trim().length > 0, `zh ${key} must not be empty`);
    assert.ok(EN[key].trim().length > 0, `en ${key} must not be empty`);
  }

  // Meaning parity: the exact design copy and required semantics.
  assert.equal(ZH.title, "DSH 会话原文检索");
  assert.equal(ZH.switchLabel, "在本机索引我本人发送的 DSH 会话文本");
  assert.equal(ZH.saveFailed, "保存失败，设置未改变。");
  assert.match(ZH.summary, /默认开启/);
  assert.match(ZH.descOn, /默认开启/);
  assert.match(ZH.descOn, /助手回答/);
  assert.match(ZH.descOn, /工具输出/);
  assert.match(ZH.descOn, /插件注入/);
  assert.match(ZH.descOn, /不另存原文/);
  assert.match(ZH.descOff, /不会再读取新的会话原文或写入索引/);
  assert.match(ZH.descOff, /记忆层仍可用/);
  assert.match(ZH.descOff, /重新开启后会补齐/);
  assert.match(ZH.effectNote, /不会删除/);
  assert.match(ZH.privacyNote, /不会自动对内容脱敏|不会自动脱敏/);
  assert.match(ZH.descOn, /可能随 DSH 对话发给模型提供方/);

  assert.match(EN.summary, /on by default/i);
  assert.match(EN.descOn, /On by default/i);
  assert.match(EN.descOn, /assistant replies/i);
  assert.match(EN.descOn, /tool output/i);
  assert.match(EN.descOn, /plugin-injected/i);
  assert.match(EN.descOn, /does not store another copy/i);
  assert.match(EN.descOff, /no longer read or written to the index/i);
  assert.match(EN.descOff, /memory layer stays available/i);
  assert.match(EN.descOff, /Turning the switch back on fills in/i);
  assert.match(EN.effectNote, /does not delete/i);
  assert.match(EN.privacyNote, /does not automatically redact/i);
  assert.match(EN.saveFailed, /Save failed/i);

  const marketing = ["最强", "领先", "极致", "革新", "颠覆", "革命性", "world-class", "best-in-class", "revolutionary", "game-changing", "cutting-edge"];
  const allCopy = [zhCN.meta.description, en.meta.description, ...Object.values(ZH), ...Object.values(EN)].join("\n");
  for (const word of marketing) assert.ok(!allCopy.includes(word), `marketing copy is not allowed: ${word}`);

  const { ctx } = setup({ view: "summary" });
  assert.equal(ctx.locale.calls.length, 1);
  const registered = ctx.locale.calls[0];
  assert.equal(registered.ns, LOCALE_NS);
  assert.deepEqual(registered.dicts.zh, ZH);
  assert.deepEqual(registered.dicts.en, EN);
  assert.deepEqual(registered.dicts.zh, zhCN[LOCALE_NS]);
  assert.deepEqual(registered.dicts.en, en[LOCALE_NS]);
});

test("默认/未选择/加载中显示开；只有已接受的显式 false 显示关；summary 返回一行文案", () => {
  const loading = setup({ formOptions: { status: "loading", hasValue: false, writable: false } });
  let sw = getSwitch(loading.harness.tree);
  assert.equal(sw.props.role, "switch");
  assert.equal(sw.props["aria-checked"], true);
  assert.equal(sw.props.disabled, true);
  assert.equal(sw.props["aria-busy"], false);
  assert.ok(statusTexts(loading.harness.tree).some((text) => text.includes("正在读取设置")));

  for (const formOptions of [
    { status: "ready", hasValue: false, writable: true },
    { status: "ready", value: undefined, writable: true },
    { status: "ready", value: {}, writable: true },
    { status: "ready", value: { [FIELD]: true }, writable: true },
    { status: "ready", value: { [FIELD]: "yes" }, writable: true },
  ]) {
    const ctx = setup({ formOptions });
    sw = getSwitch(ctx.harness.tree);
    assert.equal(sw.props["aria-checked"], true, `default/unselected must display on: ${JSON.stringify(formOptions)}`);
    assert.equal(sw.props.disabled, false);
    assert.match(textOf(ctx.harness.tree), /默认开启/);
  }

  const off = setup({ formOptions: { value: { [FIELD]: false }, writable: true } });
  sw = getSwitch(off.harness.tree);
  assert.equal(sw.props["aria-checked"], false);
  assert.equal(sw.props.disabled, false);
  assert.match(textOf(off.harness.tree), /已关闭/);
  assert.match(textOf(off.harness.tree), /不会再读取新的会话原文或写入索引/);
  const offText = textOf(off.harness.tree);
  assert.match(offText, /不会删除 DSH 自身会话或 KnowU 记忆/);
  assert.match(offText, /不会自动对内容脱敏/);

  const summary = setup({ view: "summary" });
  assert.equal(summary.harness.tree, "DSH 会话原文检索：默认开启，可在此关闭。");
  const enSummary = setup({ view: "summary", locale: "en" });
  assert.equal(enSummary.harness.tree, EN.summary);
});

test("role=switch 是原生可 Tab 聚焦按钮；Space/Enter 切换；pending 不变状态，mirror 接受后才变", async () => {
  const env = setup();
  const { harness, form } = env;
  const sw = getSwitch(harness.tree);

  assert.equal(sw.type, "button");
  assert.equal(sw.props.type, "button");
  assert.equal(sw.props.role, "switch");
  assert.equal(sw.props["aria-checked"], true);
  assert.equal(sw.props.disabled, false);
  assert.equal(sw.props.tabIndex, undefined, "no negative tab index: the native button is in the Tab order");
  assert.equal(sw.props.tabIndex === -1, false);
  assert.equal(sw.props["aria-busy"], false);
  assert.match(String(sw.props["aria-labelledby"]), /title/);
  assert.match(String(sw.props["aria-labelledby"]), /label/);
  assert.ok(nodeById(harness.tree, sw.props.id), "switch has an id");
  const labelIds = String(sw.props["aria-labelledby"]).split(" ");
  const labelText = labelIds.map((id) => textOf(nodeById(harness.tree, id))).join(" ");
  assert.match(labelText, /DSH 会话原文检索/);
  assert.match(labelText, /在本机索引我本人发送的 DSH 会话文本/);
  for (const id of String(sw.props["aria-describedby"]).split(" ")) {
    assert.ok(nodeById(harness.tree, id), `aria-describedby target exists: ${id}`);
  }

  // Unrelated keys and key repeat do nothing.
  let prevented = false;
  sw.props.onKeyDown({ key: "a", preventDefault() { prevented = true; } });
  sw.props.onKeyDown({ key: " ", repeat: true, preventDefault() { prevented = true; } });
  sw.props.onKeyDown({ key: "Enter", isComposing: true, preventDefault() { prevented = true; } });
  assert.equal(form.calls.length, 0);
  assert.equal(prevented, false);

  // Space: set(FIELD, false) is called once with the real rc.1 signature.
  const pending = deferred();
  form.setHandler(() => pending.promise);
  sw.props.onKeyDown({ key: " ", preventDefault() { prevented = true; } });
  assert.equal(prevented, true);
  assert.deepEqual(form.calls, [{ field: FIELD, value: false }]);
  assert.equal(form.calls[0].field, "dshSourceLogEnabled");
  assert.equal(Array.isArray(form.calls[0].field), false);

  let pendingSwitch = getSwitch(harness.tree);
  assert.equal(pendingSwitch.props.disabled, true, "writing disables the control");
  assert.equal(pendingSwitch.props["aria-busy"], true);
  assert.equal(pendingSwitch.props["aria-checked"], true, "pending must not show the new state");
  assert.ok(statusTexts(harness.tree).some((text) => text.includes("正在保存")));
  assert.equal(getAlert(harness.tree), undefined);

  // Repeated activation while pending is ignored.
  pendingSwitch.props.onKeyDown({ key: " ", preventDefault() {} });
  pendingSwitch.props.onClick();
  assert.equal(form.calls.length, 1);

  // Host acceptance folds the new value into the shared mirror, then the write
  // promise resolves true. Only now may the switch display Off.
  form.publish({ value: { [FIELD]: false }, revision: 2 });
  pending.resolve(true);
  await settle();
  pendingSwitch = getSwitch(harness.tree);
  assert.equal(pendingSwitch.props["aria-checked"], false);
  assert.equal(pendingSwitch.props.disabled, false);
  assert.equal(pendingSwitch.props["aria-busy"], false);
  assert.equal(getAlert(harness.tree), undefined);
  assert.match(textOf(harness.tree), /已关闭/);
  assert.match(textOf(harness.tree), /不会再读取新的会话原文或写入索引/);

  // Enter toggles back on (with the mock publishing the accepted value).
  form.setHandler(({ field, value, publish }) => {
    publish({ value: { ...(form.getSnapshot().value || {}), [field]: value }, revision: 3 });
    return Promise.resolve(true);
  });
  let enterPrevented = false;
  getSwitch(harness.tree).props.onKeyDown({ key: "Enter", preventDefault() { enterPrevented = true; } });
  assert.equal(enterPrevented, true);
  assert.equal(form.calls.length, 2);
  assert.deepEqual(form.calls[1], { field: FIELD, value: true });
  await settle();
  assert.equal(getSwitch(harness.tree).props["aria-checked"], true);
  assert.match(textOf(harness.tree), /已开启/);

  // A true write answer alone does not flip local state: the shared mirror is
  // the display source. Without a mirror update the old accepted value stays.
  form.setHandler(() => Promise.resolve(true));
  getSwitch(harness.tree).props.onClick();
  await settle();
  assert.equal(getSwitch(harness.tree).props["aria-checked"], true, "no local optimistic state");
  form.publish({ value: { [FIELD]: false }, revision: 4 });
  assert.equal(getSwitch(harness.tree).props["aria-checked"], false);
});

test("保存被拒绝：显示 zh 错误并保持 Host 值；切到英文后错误文案跟随 locale；冲突时回滚到 Host 最新值", async () => {
  const env = setup();
  const { harness, form } = env;
  form.setHandler(() => Promise.resolve(false));
  getSwitch(harness.tree).props.onClick();
  assert.deepEqual(form.calls, [{ field: FIELD, value: false }]);
  await settle();
  let sw = getSwitch(harness.tree);
  assert.equal(sw.props["aria-checked"], true, "refusal leaves the Host value");
  assert.equal(sw.props.disabled, false);
  assert.equal(sw.props["aria-busy"], false);
  let alert = getAlert(harness.tree);
  assert.ok(alert, "refusal shows an in-place error");
  assert.equal(textOf(alert), "保存失败，设置未改变。");

  // Locale switch re-renders through t; the error key is stored, not a string.
  env.controller.setProps({ t: makeT(EN) });
  alert = getAlert(harness.tree);
  assert.equal(textOf(alert), "Save failed. The setting was not changed.");

  // Conflict: the controller reloads Host state and returns false. The
  // control must show the latest Host value (false here), not an optimistic one.
  const conflict = setup({ locale: "en" });
  const deferredWrite = deferred();
  conflict.form.setHandler(() => deferredWrite.promise);
  getSwitch(conflict.harness.tree).props.onClick();
  assert.equal(getSwitch(conflict.harness.tree).props["aria-checked"], true);
  assert.equal(getSwitch(conflict.harness.tree).props.disabled, true);
  // Another editor accepted false on the Host; the mirror refresh lands while
  // this write is still in flight.
  conflict.form.publish({ value: { [FIELD]: false }, revision: 9 });
  assert.equal(getSwitch(conflict.harness.tree).props["aria-checked"], false);
  deferredWrite.resolve(false);
  await settle();
  sw = getSwitch(conflict.harness.tree);
  assert.equal(sw.props["aria-checked"], false, "latest Host value, not the stale pre-click value");
  assert.equal(sw.props.disabled, false);
  assert.equal(sw.props["aria-busy"], false);
  alert = getAlert(conflict.harness.tree);
  assert.ok(alert);
  assert.equal(textOf(alert), "Save failed. The setting was not changed.");
});

test("传输错误/断连：拒绝后回滚为 Host 值、显示错误并触发 mirror 刷新；刷新失败不吞错误", async () => {
  const env = setup({ formOptions: { value: { [FIELD]: false }, writable: true } });
  const { harness, form, ctx } = env;
  form.setHandler(() => Promise.reject(new Error("connection lost")));
  getSwitch(harness.tree).props.onClick();
  assert.deepEqual(form.calls, [{ field: FIELD, value: true }]);
  await settle();
  const sw = getSwitch(harness.tree);
  assert.equal(sw.props["aria-checked"], false, "rolls back to the accepted Host value");
  assert.equal(sw.props.disabled, false);
  assert.equal(sw.props["aria-busy"], false);
  const alert = getAlert(harness.tree);
  assert.ok(alert, "transport error is shown in place");
  assert.equal(textOf(alert), "保存失败，设置未改变。");
  assert.equal(ctx.ensureCalls.length, 1);
  assert.deepEqual(ctx.ensureCalls[0], { refresh: true });

  // A failing refresh must not replace the visible save error.
  const env2 = setup({ locale: "en", formOptions: { value: { [FIELD]: false }, writable: true } });
  env2.form.setHandler(() => Promise.reject(new Error("connection lost")));
  env2.ctx.onEnsure = () => Promise.reject(new Error("refresh failed"));
  getSwitch(env2.harness.tree).props.onClick();
  await settle();
  assert.equal(getSwitch(env2.harness.tree).props["aria-checked"], false);
  const alert2 = getAlert(env2.harness.tree);
  assert.ok(alert2);
  assert.equal(textOf(alert2), "Save failed. The setting was not changed.");
  assert.equal(env2.ctx.ensureCalls.length, 1);
});

test("只读与不可用状态禁用开关并说明；不可写时不会调用 set", async () => {
  const readOnly = setup({ formOptions: { status: "ready", writable: false, value: { [FIELD]: true } } });
  let sw = getSwitch(readOnly.harness.tree);
  assert.equal(sw.props["aria-checked"], true);
  assert.equal(sw.props.disabled, true);
  sw.props.onClick();
  sw.props.onKeyDown({ key: "Enter", preventDefault() {} });
  await settle();
  assert.equal(readOnly.form.calls.length, 0);
  assert.ok(statusTexts(readOnly.harness.tree).some((text) => text.includes("只读")));
  assert.equal(getAlert(readOnly.harness.tree), undefined);

  const unavailable = setup({ formOptions: { status: "unavailable", writable: false, hasValue: false } });
  sw = getSwitch(unavailable.harness.tree);
  assert.equal(sw.props["aria-checked"], true, "default on while the namespace is unavailable");
  assert.equal(sw.props.disabled, true);
  sw.props.onClick();
  await settle();
  assert.equal(unavailable.form.calls.length, 0);
  assert.ok(statusTexts(unavailable.harness.tree).some((text) => text.includes("设置暂不可用")));
});

test("源码静态约束：不打包 React、不引入 Harness Client 模块、只 require react、颜色只用主题 token", () => {
  const source = read("plugin/client/log-layer-settings.mjs");
  assert.match(source, /window\.__ModuleLoader__\.load\(\{/);
  assert.match(source, /id:\s*"dsh-knowu"/);
  assert.match(source, new RegExp(SLOT.replace(/\./g, "\\.")));
  assert.match(source, new RegExp(SLOT_KEY.replace(/[.*+?^${}()|[\]\\]/g, "\\$&")));
  assert.match(source, /ctx\.configForms\.get\(ENTRY_ID\)/);
  assert.match(source, /ctx\.configForms\.describe\(\)/);
  assert.match(source, /require\("react"\)/);

  // No static imports, no Harness Client package as a module, no React bundle
  // or DOM side channel; the factory succeeds with only `react` in the module
  // table (makePlugin above throws for any other require).
  assert.doesNotMatch(source, /^\s*import\s/m);
  assert.doesNotMatch(source, /require\(["']@deepseek-ai\//);
  assert.doesNotMatch(source, /from\s+["']@deepseek-ai\//);
  assert.doesNotMatch(source, /ReactDOM|createRoot|document\.body|appendChild|localStorage|sessionStorage/);
  assert.doesNotMatch(source, /\.jsx\b|\.tsx\b/);

  // Colors must come from the host's --dsw-alias-* theme tokens only.
  const colorLiterals = source.match(/#[0-9a-fA-F]{3,8}\b|\brgba?\(|\bhsla?\(/g) || [];
  assert.deepEqual(colorLiterals, [], "no literal hex/rgb/hsl colors");
  const allowedTokens = new Set([
    "--dsw-alias-bg-base",
    "--dsw-alias-bg-layer-1",
    "--dsw-alias-border-l1",
    "--dsw-alias-border-l2",
    "--dsw-alias-brand-primary",
    "--dsw-alias-label-primary",
    "--dsw-alias-label-secondary",
    "--dsw-alias-state-error-primary",
  ]);
  const usedTokens = [...source.matchAll(/var\((--[a-zA-Z0-9-]+)\)/g)].map((match) => match[1]);
  assert.ok(usedTokens.length > 0, "the page uses theme tokens");
  for (const token of usedTokens) {
    assert.ok(allowedTokens.has(token), `unexpected color token: ${token}`);
    assert.match(token, /^--dsw-alias-/);
  }
});
