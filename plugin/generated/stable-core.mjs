// AUTO-GENERATED from spec/ct03_prompt_block.json + m2_memory_policy/parameters/registry.json — DO NOT EDIT.
// Regenerate with: node scripts/generate_plugin_generated.mjs
import crypto from "node:crypto";

const sha256 = (input) => crypto.createHash("sha256").update(Buffer.from(input, "utf8")).digest("hex");
export const STABLE_CORE_VERSION = "2026-12-30.5";
export const STABLE_CORE_BEGIN = "<!-- knowu:begin -->";
export const STABLE_CORE_END = "<!-- knowu:end -->";
export const STABLE_CORE_RENDER_ORDER = Object.freeze(["positioning","triggers","tools","proactive-notes","source-privacy","feedback"]);
export const STABLE_CORE_SECTIONS = Object.freeze({"positioning":"## KnowU 本地记忆（稳定规则）\n\nKnowU 是本地记忆库，保存可复用偏好、规则、事实、决策、经验、任务上下文与反馈。KnowU 自身仅本机存储；被宿主选入上下文时随对话发往所配置模型（属宿主通道）。按需调用，不要把下面规则当手册宣读。","triggers":"**何时查、何时不查**：遇到偏好/习惯、历史选择、项目约定、验收判据，或用户说「上次」「按老规矩」时先查记忆；动手改代码、配置或数据前先查既定规范与踩坑。公开常识、一次性语法、闲聊、用户本轮已明确给出的信息不必查。","tools":"**基本读写**：场景由系统按调用者工作区自动识别，无需传 `scene_id` 或先调 `list_scenes`；多工作区读写按调用上下文处理。检索用 `query_memory`（默认只回标题/摘要；看正文传 `include_content=true` 或按 id 调 `read_memory`）；详情与参考原文按 id 钻取，不臆造。写入用 `save_memory`（`content` 必填，`title` 建议≤16字、硬上限32字，`type` 为可选内容标签，不参与检索排序）；修订用 `update_memory`；状态用 `memory_status`；入参以实际 schema 为准。","source-privacy":"**本机与隐私边界**：记忆进入模型上下文后随宿主通道传输。凭据/密钥/隐私仅模式尽力拦截（非完整 DLP），不要入库。来源/查重/限流见动态规则段；关闭后不注入，用户明示保存可用（来源模型声明）。","feedback":"**用完回写**：本轮确实采用或否决了检索/注入返回的节点时，用 `memory_feedback` 回写（场景由系统自动识别，无需传 `scene_id`；带 `rcpt` 或 `query_id`，只报本轮真实用到的节点 id）；无命中或未使用不回写；回写失败最多重试 1 次且不阻塞主回答。"});
export const NOTE_TAKING_RULES = Object.freeze({"renderer":"note_taking_rules","section_id":"proactive-notes","params_prefix":"note_taking.","template":"**主动记笔记（动态规则 · rule_version={rule_version} · template={prompt_template_version}）**\n{trigger_clause} 不等用户说「记住」，也不只靠自身上下文；值得记就按边界主动写入，不把整段对话当笔记。\n该记：偏好、规则、约束、纠正与决策承诺；稳定事实（称呼、路径、技术栈、依赖、验收口径）；可复用结论、踩坑根因+修复；跨步骤/会话任务上下文（目标、进展锚点、未决问题、下一步约束、来源指针）；接受/拒绝/改正反馈；值得日后回忆的事件与偏好表达。scope：{scope_clause}。\n不该记：寒暄闲聊、公开常识或可现场重算结果；临时调试态、草稿待办、未确认猜测（标注推断除外）；用户说不要记/已撤销内容；密码、令牌、私钥、密钥、完整凭据与不必要高敏个人信息；整段原文/全量日志；重复内容（写前查重，命中走既有三选一与门禁）；可直接获取且无长期价值内容。\n门槛：proactivity={proactivity}（{proactivity_clause}）；trigger_mode={trigger_mode}；min_confidence={min_confidence}；require_source={require_source}（{require_source_clause}）；每轮≤{max_writes_per_turn}条、每会话≤{max_writes_per_session}条；default_retention={default_retention}（{retention_clause}）；sensitive_capture={sensitive_capture}（{sensitive_clause}）。U/A/P 通道归属既有规则；不自动批量抽象/合并；用户明示保存（user_direct/user_confirmed）不受主动开关与限流限制。\n自动提醒：DSH 插件以最新用户消息为检索种子，将命中标题注入当前步（不增加轮次）。","value_text":{"proactivity":{"low":"低：只记明确高置信可复用内容","balanced":"均衡：拿不准时不记","high":"高：积极识别但守边界去重"},"trigger_mode":{"explicit_only":"仅用户明确要求记住/采纳时写入。","implicit_and_explicit":"未明说「记住」也主动识别；明示或采纳时按 U 通道写入。"},"scope":{"preferences":"偏好","rules":"规则/纠正","facts":"事实","decisions":"决策/承诺","pitfalls":"踩坑/修复","task_context":"任务上下文","feedback":"反馈"},"default_retention":{"long_term":"长期保留；task_context 可标 session","session":"仅本会话；长期偏好/规则按需升格"},"sensitive_capture":{"deny":"凭据/高敏一律不落库，参数不得放宽为存凭据"},"require_source":{"true":"必须带可解析 source_ref/证据，给不出来源不入库或留候选确认","false":"可留空，能给出时仍记来源；明示保存按写入闸门"}},"fallback_text":"**主动记笔记（安全默认 · rule_version=fallback · template=safe-default-v1）**\n用户未明说「记住」时也主动识别值得长期复用或跨步骤/会话需要的内容（偏好、规则、纠正、稳定事实、可复用经验、任务上下文、反馈），不要只依赖自身上下文。\n不该记：寒暄闲聊、临时草稿、未确认猜测、凭据/密钥/密码/令牌与高敏隐私、整段原文、重复内容、无长期价值且可直接获取的信息。\n每次主动写入必须带可解析来源/证据，写前查重；每轮最多 3 条、每会话最多 20 条；拿不准就不写。用户明示保存（source=user_direct/user_confirmed）不受主动开关与限流限制，但凭据仍不得落库。\n自动提醒：DSH 插件以最新一条用户消息为检索种子，注入相关记忆标题（不增加模型轮次）；看到标题按 id 钻取正文再执行。"});
export const NOTE_TAKING_DEFAULTS = Object.freeze({"note_taking.enabled":true,"note_taking.proactivity":"balanced","note_taking.trigger_mode":"implicit_and_explicit","note_taking.scope":["preferences","rules","facts","decisions","pitfalls","task_context","feedback"],"note_taking.min_confidence":0.6,"note_taking.require_source":true,"note_taking.max_writes_per_turn":3,"note_taking.max_writes_per_session":20,"note_taking.default_retention":"long_term","note_taking.sensitive_capture":"deny","note_taking.rule_version":1,"note_taking.prompt_template_version":"note-rules-v1"});
const NOTE_KEYS = Object.keys(NOTE_TAKING_DEFAULTS);

function readParam(params, key, fallback) {
  if (params === null || params === undefined) return fallback[key];
  if (typeof params.get === "function") {
    const value = params.get(key);
    if (value === undefined || value === null) throw new Error(`parameter source returned no value for ${key}`);
    return value;
  }
  if (typeof params === "object" && key in params) return params[key];
  throw new Error(`parameter source missing ${key}`);
}

function formatNumber(value) {
  const text = Number(value).toFixed(6).replace(/0+$/, "").replace(/\.$/, "");
  return text || "0";
}

function warnNoteRule(options, warning) {
  if (options && typeof options.onWarning === "function") {
    try { options.onWarning(warning); } catch { /* warning sink never blocks rendering */ }
    return;
  }
  if (!options || options.silent !== true) {
    try { process.stderr.write(`${JSON.stringify({ warning })}\n`); } catch { /* ignore */ }
  }
}

export function renderNoteTakingRules(params = null, options = {}) {
  const rules = NOTE_TAKING_RULES;
  const textValues = rules.value_text;
  const warnings = [];
  try {
    const raw = {};
    for (const key of NOTE_KEYS) raw[key] = readParam(params, key, NOTE_TAKING_DEFAULTS);
    const enabled = raw["note_taking.enabled"];
    if (typeof enabled !== "boolean") throw new Error("note_taking.enabled must be a boolean");
    const proactivity = raw["note_taking.proactivity"];
    if (!(proactivity in textValues.proactivity)) throw new Error("note_taking.proactivity is not a registered enum value");
    const triggerMode = raw["note_taking.trigger_mode"];
    if (!(triggerMode in textValues.trigger_mode)) throw new Error("note_taking.trigger_mode is not a registered enum value");
    const scope = raw["note_taking.scope"];
    if (!Array.isArray(scope) || scope.length === 0 || !scope.every((item) => typeof item === "string" && item in textValues.scope)) {
      throw new Error("note_taking.scope must be a non-empty list of known scope keys");
    }
    const minConfidence = raw["note_taking.min_confidence"];
    if (typeof minConfidence !== "number" || !Number.isFinite(minConfidence) || minConfidence < 0 || minConfidence > 1) {
      throw new Error("note_taking.min_confidence must be within 0..1");
    }
    const requireSource = raw["note_taking.require_source"];
    if (typeof requireSource !== "boolean") throw new Error("note_taking.require_source must be a boolean");
    const perTurn = raw["note_taking.max_writes_per_turn"];
    const perSession = raw["note_taking.max_writes_per_session"];
    for (const [key, value] of [["note_taking.max_writes_per_turn", perTurn], ["note_taking.max_writes_per_session", perSession]]) {
      if (!Number.isInteger(value) || value < 1) throw new Error(`${key} must be a positive integer`);
    }
    const retention = raw["note_taking.default_retention"];
    if (!(retention in textValues.default_retention)) throw new Error("note_taking.default_retention is not a registered enum value");
    const sensitive = raw["note_taking.sensitive_capture"];
    if (!(sensitive in textValues.sensitive_capture)) throw new Error("note_taking.sensitive_capture is not a registered enum value");
    const ruleVersion = raw["note_taking.rule_version"];
    if (!Number.isInteger(ruleVersion) || ruleVersion < 1) throw new Error("note_taking.rule_version must be a positive integer");
    const templateVersion = raw["note_taking.prompt_template_version"];
    if (typeof templateVersion !== "string" || !templateVersion.trim()) throw new Error("note_taking.prompt_template_version must be a non-empty string");
    if (!enabled) {
      return { text: "", enabled: false, fallback: false, rule_version: ruleVersion, prompt_template_version: templateVersion.trim(), warnings };
    }
    const replacements = {
      rule_version: String(ruleVersion),
      prompt_template_version: templateVersion.trim(),
      trigger_clause: textValues.trigger_mode[triggerMode],
      scope_clause: scope.map((item) => textValues.scope[item]).join("、"),
      proactivity,
      proactivity_clause: textValues.proactivity[proactivity],
      min_confidence: formatNumber(minConfidence),
      trigger_mode: triggerMode,
      require_source: requireSource ? "true" : "false",
      require_source_clause: textValues.require_source[requireSource ? "true" : "false"],
      max_writes_per_turn: String(perTurn),
      max_writes_per_session: String(perSession),
      default_retention: retention,
      retention_clause: textValues.default_retention[retention],
      sensitive_capture: sensitive,
      sensitive_clause: textValues.sensitive_capture[sensitive],
    };
    let text = rules.template;
    for (const [token, value] of Object.entries(replacements)) text = text.split(`{${token}}`).join(value);
    if (text.includes("{") || text.includes("}")) throw new Error("rule template contains unresolved placeholders");
    return { text, enabled: true, fallback: false, rule_version: ruleVersion, prompt_template_version: templateVersion.trim(), warnings };
  } catch (error) {
    const warning = { code: "note_rules_render_fallback", key: "note_taking.*", message: `${error?.name || "Error"}: ${String(error?.message || error).slice(0, 180)}` };
    warnings.push(warning);
    warnNoteRule(options, warning);
    return { text: rules.fallback_text, enabled: true, fallback: true, rule_version: "fallback", prompt_template_version: "safe-default-v1", warnings };
  }
}

export function renderStableCore(params = null, options = {}) {
  const note = renderNoteTakingRules(params, options);
  const parts = [];
  for (const id of STABLE_CORE_RENDER_ORDER) {
    if (id === "proactive-notes") { if (note.text) parts.push(note.text); continue; }
    const text = STABLE_CORE_SECTIONS[id];
    if (typeof text === "string") parts.push(text);
  }
  let text = `${parts.join("\n\n")}\n`;
  let maxChars = 1600;
  try {
    if (params && typeof params.get === "function") { const v = params.get("prompt.stable_core.max_chars"); if (v !== undefined && v !== null) maxChars = v; }
    else if (params && typeof params === "object" && "prompt.stable_core.max_chars" in params) maxChars = params["prompt.stable_core.max_chars"];
  } catch { maxChars = 1600; }
  if (!Number.isInteger(maxChars) || maxChars < 1) maxChars = 1600;
  const chars = [...text].length;
  if (chars > maxChars) {
    warnNoteRule(options, { code: "stable_core_max_chars_exceeded", key: "prompt.stable_core.max_chars", max_chars: maxChars, rendered_chars: chars, message: `stable core rendered ${chars} chars > max_chars=${maxChars}; truncated to the configured limit` });
    text = [...text].slice(0, maxChars).join("");
  }
  return text;
}

export function versionLine(version = STABLE_CORE_VERSION) {
  return `<!-- knowu:version:${version} -->`;
}

export function renderManagedBlock(params = null, options = {}) {
  return (
    `${STABLE_CORE_BEGIN}\n` +
    `${versionLine()}\n` +
    renderStableCore(params, options) +
    `${STABLE_CORE_END}\n`
  );
}

export const STABLE_CORE_TEXT = renderStableCore(null, { silent: true });
export const STABLE_CORE_SHA256 = sha256(STABLE_CORE_TEXT);
export const STABLE_CORE_CHARS = [...STABLE_CORE_TEXT].length;
export const BLOCK_SHA256 = sha256(renderManagedBlock(null, { silent: true }));
export const STABLE_CORE_MAX_CHARS_DEFAULT = 1600;
