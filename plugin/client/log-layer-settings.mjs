// DSH KnowU client half (lazy-CJS module-table entry, module id = package name).
//
// It registers the plugin-row configuration page for the DSH session-text log
// switch. The page is the browser half of the Host Config field
// `dshSourceLogEnabled`; the Host Config remains the only runtime authority.
//
// Verified against DSH 0.4.0-rc.1 (running Desktop install, read from
// app.asar) and 0.4.0-rc.2 (@deepseek-ai/dsh-client-ui-settings and
// @deepseek-ai/dsh-client-ui-plugin-manager sources are line-for-line equal
// for the seams used here):
//   - slot `plugins.row.config` is keyed by `<package name>#<row id>` and its
//     owner props are `{ view: "summary" | "page", form?: ConfigPageForm }`.
//   - `ctx.configForms.get(entryId)` returns the shared ConfigForm with
//     `getSnapshot()`, `subscribe(listener) => disposer`, and
//     `set(field: string, value: unknown): Promise<boolean>`.
//   - a failed `set` resolves `false` after the controller reloads Host state;
//     a transport failure rejects. Successful answers are folded into the
//     shared mirror before the promise resolves. `mutate(ops)` is the
//     array-path form; `set` takes a single field name (not an array).
//   - `ctx.locale.register(namespace, { zh, en })` returns a disposer, and a
//     slot registration with `locale: namespace` receives `t` in its props.
//   - `ctx.slots.inject(owner, () => ctx.slots.register(options, component))`
//     is owned by the plugin context and re-registers for each declaration.
//
// React comes from the host module table (`require("react")`); no React copy,
// no Harness Client package is imported as a module, and all colors are host
// theme tokens. The package locale JSON files are read by DSH only for
// `meta.title` / `meta.description`; the page dictionary is registered through
// `ctx.locale.register` and kept identical to the JSON dictionary by tests.

window.__ModuleLoader__.load({
  id: "dsh-knowu",
  factory(require) {
    const React = require("react");
    const h = React.createElement;

    const ENTRY_ID = "dsh-knowu";
    const FIELD = "dshSourceLogEnabled";
    const SLOT = "plugins.row.config";
    const SLOT_KEY = "dsh-knowu#dsh-knowu";
    const LOCALE_NAMESPACE = "dshKnowuLogLayer";

    const ZH = Object.freeze({
      title: "DSH 会话原文检索",
      summary: "DSH 会话原文检索：默认开启，可在此关闭。",
      switchLabel: "在本机索引我本人发送的 DSH 会话文本",
      stateOn: "已开启",
      stateOff: "已关闭",
      descOn: "默认开启。仅索引你本人在 DSH 会话中发送的文本；不包含助手回答、工具输出或插件注入。KnowU 不另存原文，只保存本机派生索引并用指针回读 DSH。被检索返回的内容会作为工具结果进入当前对话，可能随 DSH 对话发给模型提供方。",
      descOff: "已关闭。不会再读取新的会话原文或写入索引；原文层检索会明确显示已关闭，记忆层仍可用。已开始的一次只读查询可完成；已沉淀记忆节点的显式出处回读仍可用。重新开启后会补齐 DSH 中已落盘的会话。",
      effectNote: "关闭不会删除 DSH 自身会话或 KnowU 记忆；已有派生索引不会在关闭时使用。",
      privacyNote: "隐私说明：KnowU 不会自动对内容脱敏；请避免发送敏感信息。",
      saveFailed: "保存失败，设置未改变。",
      saving: "正在保存…",
      loading: "正在读取设置…",
      unavailable: "设置暂不可用。请确认 KnowU 插件已启用并刷新页面。",
      readOnly: "当前配置为只读，无法在此修改。",
    });

    const EN = Object.freeze({
      title: "DSH session text search",
      summary: "DSH session text search: on by default; turn it off here.",
      switchLabel: "Index DSH session text I personally send on this computer",
      stateOn: "On",
      stateOff: "Off",
      descOn: "On by default. Indexes only text you personally send in DSH sessions on this computer; it excludes assistant replies, tool output and plugin-injected content. KnowU does not store another copy of the original text. It keeps a local derived index and reads the source back from DSH by pointer. Search results are returned as tool results in the current conversation and may be sent to model providers with that DSH conversation.",
      descOff: "Off. New session text is no longer read or written to the index; log-layer search states clearly that it is off, while the memory layer stays available. A read-only query that already started may finish, and explicit source readback for saved memory nodes still works. Turning the switch back on fills in DSH sessions already saved to disk.",
      effectNote: "Turning the switch off does not delete DSH conversations or KnowU memories; the existing derived index is not used while the switch is off.",
      privacyNote: "Privacy: KnowU does not automatically redact content; avoid sending sensitive information.",
      saveFailed: "Save failed. The setting was not changed.",
      saving: "Saving…",
      loading: "Loading settings…",
      unavailable: "Settings are unavailable. Make sure the KnowU plugin is enabled and reload the page.",
      readOnly: "This configuration is read-only and cannot be changed here.",
    });

    const FOCUS_CSS = ".dsh-knowu-log-switch:focus-visible{outline:2px solid var(--dsw-alias-brand-primary);outline-offset:2px}";

    const STYLES = Object.freeze({
      root: {
        display: "flex",
        flexDirection: "column",
        gap: "12px",
        boxSizing: "border-box",
        width: "100%",
        maxWidth: "720px",
        padding: "16px",
        border: "1px solid var(--dsw-alias-border-l1)",
        borderRadius: "8px",
        backgroundColor: "var(--dsw-alias-bg-layer-1)",
        color: "var(--dsw-alias-label-primary)",
        overflowWrap: "anywhere",
      },
      title: {
        margin: "0",
        color: "var(--dsw-alias-label-primary)",
        fontSize: "16px",
        fontWeight: 600,
        lineHeight: 1.4,
      },
      row: {
        display: "flex",
        alignItems: "center",
        justifyContent: "space-between",
        flexWrap: "wrap",
        gap: "12px",
      },
      label: {
        flex: "1 1 220px",
        minWidth: "0",
        color: "var(--dsw-alias-label-primary)",
        fontSize: "14px",
        lineHeight: 1.5,
      },
      control: {
        display: "inline-flex",
        alignItems: "center",
        flex: "0 0 auto",
        gap: "8px",
      },
      state: {
        color: "var(--dsw-alias-label-secondary)",
        fontSize: "13px",
        lineHeight: 1.4,
      },
      desc: {
        margin: "0",
        color: "var(--dsw-alias-label-primary)",
        fontSize: "13px",
        lineHeight: 1.6,
      },
      note: {
        margin: "0",
        color: "var(--dsw-alias-label-secondary)",
        fontSize: "13px",
        lineHeight: 1.6,
      },
      secondary: {
        margin: "0",
        color: "var(--dsw-alias-label-secondary)",
        fontSize: "13px",
        lineHeight: 1.5,
      },
      error: {
        margin: "0",
        color: "var(--dsw-alias-state-error-primary)",
        fontSize: "13px",
        lineHeight: 1.5,
      },
    });

    function buttonStyle(on, disabled) {
      return {
        position: "relative",
        display: "inline-flex",
        alignItems: "center",
        justifyContent: on ? "flex-end" : "flex-start",
        flex: "0 0 auto",
        boxSizing: "border-box",
        width: "40px",
        height: "22px",
        margin: "0",
        padding: "0",
        border: "1px solid " + (on ? "var(--dsw-alias-brand-primary)" : "var(--dsw-alias-border-l2)"),
        borderRadius: "999px",
        backgroundColor: on ? "var(--dsw-alias-brand-primary)" : "var(--dsw-alias-bg-layer-1)",
        cursor: disabled ? "not-allowed" : "pointer",
        opacity: disabled ? 0.6 : 1,
      };
    }

    function knobStyle(on) {
      return {
        display: "block",
        width: "16px",
        height: "16px",
        margin: "2px",
        borderRadius: "50%",
        backgroundColor: on ? "var(--dsw-alias-bg-base)" : "var(--dsw-alias-label-secondary)",
      };
    }

    /**
     * Default / unselected displays on. Only an accepted explicit `false`
     * turns the control off; a missing value, a loading snapshot or a
     * non-boolean value keeps the stated default.
     * @param {unknown} snapshot - shared ConfigForm snapshot.
     * @returns {boolean} displayed switch state.
     */
    function readEnabled(snapshot) {
      const value = snapshot && typeof snapshot === "object" ? snapshot.value : undefined;
      if (value && typeof value === "object" && value[FIELD] === false) return false;
      return true;
    }

    /**
     * One upstream subscription to the shared form, fanned out to mounted
     * components. The upstream subscription is installed and released by
     * `apply` through `ctx.effect`.
     * @param {{ getSnapshot: () => unknown, subscribe: (listener: () => void) => () => void }} form
     * @returns {{ getSnapshot: () => unknown, subscribe: (listener: () => void) => () => void, sync: () => void }}
     */
    function createMirrorView(form) {
      let snapshot = form.getSnapshot();
      const listeners = new Set();

      function sync() {
        const next = form.getSnapshot();
        if (Object.is(next, snapshot)) return;
        snapshot = next;
        for (const listener of [...listeners]) listener();
      }

      return {
        getSnapshot() {
          return snapshot;
        },
        subscribe(listener) {
          listeners.add(listener);
          return () => {
            listeners.delete(listener);
          };
        },
        sync,
      };
    }

    /**
     * The configuration page (or its one-line summary). No local optimistic
     * value is kept: `aria-checked` renders the shared mirror, so a pending,
     * refused, conflicting or disconnected write never shows a state the Host
     * did not accept.
     * @param {object} props - slot props plus the bound form API from `apply`.
     * @returns {unknown} React element or summary string.
     */
    function LogLayerSettings(props) {
      const view = props.view;
      const api = props.api;
      const t = typeof props.t === "function" ? props.t : (key) => ZH[key] || key;

      // Hooks stay unconditional so switching between summary and page views
      // never changes the hook order.
      const snapshot = React.useSyncExternalStore(api.subscribe, api.getSnapshot);
      const pendingState = React.useState(false);
      const pending = pendingState[0];
      const setPending = pendingState[1];
      const errorState = React.useState(null);
      const errorKey = errorState[0];
      const setErrorKey = errorState[1];
      const inFlight = React.useRef(false);
      const baseId = React.useId();

      if (view === "summary") return t("summary");

      const status = snapshot && typeof snapshot.status === "string" ? snapshot.status : "loading";
      const ready = status === "ready";
      const writable = Boolean(snapshot && snapshot.writable === true);
      const on = readEnabled(snapshot);
      const disabled = pending || !ready || !writable;

      const titleId = baseId + "-title";
      const labelId = baseId + "-label";
      const descId = baseId + "-desc";
      const effectId = baseId + "-effect";
      const privacyId = baseId + "-privacy";
      const switchId = baseId + "-switch";

      function toggle() {
        if (disabled || inFlight.current) return;
        inFlight.current = true;
        setPending(true);
        setErrorKey(null);
        const next = !on;
        let request;
        try {
          // DSH 0.4.0-rc.1/rc.2 ConfigForm.set(field: string, value): a single
          // field name, not an array path. mutate() owns the array-path form.
          request = api.set(FIELD, next);
        } catch (error) {
          request = Promise.reject(error);
        }
        Promise.resolve(request).then(
          (accepted) => {
            inFlight.current = false;
            setPending(false);
            if (accepted !== true) setErrorKey("saveFailed");
          },
          () => {
            inFlight.current = false;
            setPending(false);
            setErrorKey("saveFailed");
            // A transport failure does not run the controller's own recovery
            // read; revalidate the shared mirror so the control shows the
            // latest accepted Host value. The visible error stays if it fails.
            try {
              const refresh = api.refresh();
              if (refresh && typeof refresh.catch === "function") refresh.catch(() => {});
            } catch (error) {
              // Keep the save error; refresh is best effort.
            }
          },
        );
      }

      function onKeyDown(event) {
        if (!event || (event.key !== " " && event.key !== "Enter")) return;
        if (event.repeat || event.isComposing) return;
        event.preventDefault();
        toggle();
      }

      let noticeKey = null;
      if (status === "loading") noticeKey = "loading";
      else if (status === "unavailable") noticeKey = "unavailable";
      else if (ready && !writable) noticeKey = "readOnly";

      return h(
        "div",
        { "data-dsh-knowu-log-settings": "page", style: STYLES.root },
        h("style", null, FOCUS_CSS),
        h("h2", { id: titleId, style: STYLES.title }, t("title")),
        h(
          "div",
          { style: STYLES.row },
          h("span", { id: labelId, style: STYLES.label }, t("switchLabel")),
          h(
            "span",
            { style: STYLES.control },
            h("span", { style: STYLES.state, "aria-hidden": "true" }, on ? t("stateOn") : t("stateOff")),
            h(
              "button",
              {
                id: switchId,
                type: "button",
                className: "dsh-knowu-log-switch",
                role: "switch",
                "aria-checked": on,
                "aria-labelledby": titleId + " " + labelId,
                "aria-describedby": descId + " " + effectId + " " + privacyId,
                "aria-busy": pending,
                disabled,
                onClick: toggle,
                onKeyDown,
                style: buttonStyle(on, disabled),
              },
              h("span", { "aria-hidden": "true", style: knobStyle(on) }),
            ),
          ),
        ),
        h("p", { id: descId, style: STYLES.desc, "aria-live": "polite" }, on ? t("descOn") : t("descOff")),
        h("p", { id: effectId, style: STYLES.note }, t("effectNote")),
        h("p", { id: privacyId, style: STYLES.note }, t("privacyNote")),
        pending
          ? h("p", { role: "status", style: STYLES.secondary }, t("saving"))
          : noticeKey
            ? h("p", { role: "status", style: STYLES.secondary }, t(noticeKey))
            : null,
        errorKey ? h("p", { role: "alert", style: STYLES.error }, t(errorKey)) : null,
      );
    }

    /**
     * @param {object} ctx - client plugin context with slots, configForms and locale.
     */
    function apply(ctx) {
      const form = ctx.configForms.get(ENTRY_ID);
      const view = createMirrorView(form);

      // One upstream listener for the shared mirror. The effect owns its
      // disposer, so plugin unload/reload releases the subscription; mounted
      // components only subscribe to this local fan-out and React releases
      // those subscriptions on unmount.
      ctx.effect(() => {
        view.sync();
        const off = form.subscribe(() => {
          view.sync();
        });
        view.sync();
        return () => {
          off();
        };
      }, "dsh-knowu: log-layer settings mirror");

      ctx.effect(
        () => ctx.locale.register(LOCALE_NAMESPACE, { zh: ZH, en: EN }),
        "dsh-knowu: log-layer settings dictionaries",
      );

      const api = {
        subscribe: view.subscribe,
        getSnapshot: view.getSnapshot,
        set(field, value) {
          return form.set(field, value);
        },
        async refresh() {
          const describe = typeof ctx.configForms.describe === "function" ? ctx.configForms.describe() : null;
          if (describe && typeof describe.ensure === "function") await describe.ensure({ refresh: true });
        },
      };

      ctx.slots.inject(SLOT, () =>
        ctx.slots.register(
          { name: SLOT, key: SLOT_KEY, locale: LOCALE_NAMESPACE },
          (props) => h(LogLayerSettings, Object.assign({}, props, { api })),
        ),
      );
    }

    return { name: "dsh-knowu", inject: ["slots", "configForms", "locale"], apply };
  },
});
