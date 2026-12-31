"""AUTO-GENERATED from spec/ct03_prompt_block.json — DO NOT EDIT.

Dynamic note-taking rules are rendered at injection boundaries from the
M2 parameter source; static sections and the rule template live in CT-3.
"""

from __future__ import annotations

from . import note_rules as _note_rules

STABLE_CORE_ID = 'KU-STABLE-CORE-v5.0.0'
STABLE_CORE_VERSION = '2026-12-30.5'
SOURCE_CT03_SHA256 = 'efed029d6781904e44bd881dab80791661022321a00570e869dd93b746dd8407'
STABLE_CORE_RENDER_SHA256 = '4c13901f0aa31be29e7cc876c56964036a4f9a704c1f5cf87c4d88d352486958'
STABLE_CORE_SECTION_ORDER = ('positioning', 'triggers', 'tools', 'source-privacy', 'feedback')
STABLE_CORE_RENDER_ORDER = ('positioning', 'triggers', 'tools', 'proactive-notes', 'source-privacy', 'feedback')
STABLE_CORE_SECTIONS = (
    ('positioning', '## KnowU 本地记忆（稳定规则）\n\nKnowU 是本地记忆库，保存可复用偏好、规则、事实、决策、经验、任务上下文与反馈。KnowU 自身仅本机存储；被宿主选入上下文时随对话发往所配置模型（属宿主通道）。按需调用，不要把下面规则当手册宣读。'),
    ('triggers', '**何时查、何时不查**：遇到偏好/习惯、历史选择、项目约定、验收判据，或用户说「上次」「按老规矩」时先查记忆；动手改代码、配置或数据前先查既定规范与踩坑。公开常识、一次性语法、闲聊、用户本轮已明确给出的信息不必查。'),
    ('tools', '**基本读写**：场景由系统按调用者工作区自动识别，无需传 `scene_id` 或先调 `list_scenes`；多工作区读写按调用上下文处理。检索用 `query_memory`（默认只回标题/摘要；看正文传 `include_content=true` 或按 id 调 `read_memory`）；详情与参考原文按 id 钻取，不臆造。写入用 `save_memory`（`content` 必填，`title` 建议≤16字、硬上限32字，`type` 为可选内容标签，不参与检索排序）；修订用 `update_memory`；状态用 `memory_status`；入参以实际 schema 为准。'),
    ('source-privacy', '**本机与隐私边界**：记忆进入模型上下文后随宿主通道传输。凭据/密钥/隐私仅模式尽力拦截（非完整 DLP），不要入库。来源/查重/限流见动态规则段；关闭后不注入，用户明示保存可用（来源模型声明）。'),
    ('feedback', '**用完回写**：本轮确实采用或否决了检索/注入返回的节点时，用 `memory_feedback` 回写（场景由系统自动识别，无需传 `scene_id`；带 `rcpt` 或 `query_id`，只报本轮真实用到的节点 id）；无命中或未使用不回写；回写失败最多重试 1 次且不阻塞主回答。'),
)
NOTE_TAKING_RULES = {'renderer': 'note_taking_rules', 'section_id': 'proactive-notes', 'params_prefix': 'note_taking.', 'template': '**主动记笔记（动态规则 · rule_version={rule_version} · template={prompt_template_version}）**\n{trigger_clause} 不等用户说「记住」，也不只靠自身上下文；值得记就按边界主动写入，不把整段对话当笔记。\n该记：偏好、规则、约束、纠正与决策承诺；稳定事实（称呼、路径、技术栈、依赖、验收口径）；可复用结论、踩坑根因+修复；跨步骤/会话任务上下文（目标、进展锚点、未决问题、下一步约束、来源指针）；接受/拒绝/改正反馈；值得日后回忆的事件与偏好表达。scope：{scope_clause}。\n不该记：寒暄闲聊、公开常识或可现场重算结果；临时调试态、草稿待办、未确认猜测（标注推断除外）；用户说不要记/已撤销内容；密码、令牌、私钥、密钥、完整凭据与不必要高敏个人信息；整段原文/全量日志；重复内容（写前查重，命中走既有三选一与门禁）；可直接获取且无长期价值内容。\n门槛：proactivity={proactivity}（{proactivity_clause}）；trigger_mode={trigger_mode}；min_confidence={min_confidence}；require_source={require_source}（{require_source_clause}）；每轮≤{max_writes_per_turn}条、每会话≤{max_writes_per_session}条；default_retention={default_retention}（{retention_clause}）；sensitive_capture={sensitive_capture}（{sensitive_clause}）。U/A/P 通道归属既有规则；不自动批量抽象/合并；用户明示保存（user_direct/user_confirmed）不受主动开关与限流限制。\n自动提醒：DSH 插件以最新用户消息为检索种子，将命中标题注入当前步（不增加轮次）。', 'value_text': {'proactivity': {'low': '低：只记明确高置信可复用内容', 'balanced': '均衡：拿不准时不记', 'high': '高：积极识别但守边界去重'}, 'trigger_mode': {'explicit_only': '仅用户明确要求记住/采纳时写入。', 'implicit_and_explicit': '未明说「记住」也主动识别；明示或采纳时按 U 通道写入。'}, 'scope': {'preferences': '偏好', 'rules': '规则/纠正', 'facts': '事实', 'decisions': '决策/承诺', 'pitfalls': '踩坑/修复', 'task_context': '任务上下文', 'feedback': '反馈'}, 'default_retention': {'long_term': '长期保留；task_context 可标 session', 'session': '仅本会话；长期偏好/规则按需升格'}, 'sensitive_capture': {'deny': '凭据/高敏一律不落库，参数不得放宽为存凭据'}, 'require_source': {'true': '必须带可解析 source_ref/证据，给不出来源不入库或留候选确认', 'false': '可留空，能给出时仍记来源；明示保存按写入闸门'}}, 'fallback_text': '**主动记笔记（安全默认 · rule_version=fallback · template=safe-default-v1）**\n用户未明说「记住」时也主动识别值得长期复用或跨步骤/会话需要的内容（偏好、规则、纠正、稳定事实、可复用经验、任务上下文、反馈），不要只依赖自身上下文。\n不该记：寒暄闲聊、临时草稿、未确认猜测、凭据/密钥/密码/令牌与高敏隐私、整段原文、重复内容、无长期价值且可直接获取的信息。\n每次主动写入必须带可解析来源/证据，写前查重；每轮最多 3 条、每会话最多 20 条；拿不准就不写。用户明示保存（source=user_direct/user_confirmed）不受主动开关与限流限制，但凭据仍不得落库。\n自动提醒：DSH 插件以最新一条用户消息为检索种子，注入相关记忆标题（不增加模型轮次）；看到标题按 id 钻取正文再执行。'}
NOTE_TAKING_DEFAULTS = {'note_taking.enabled': True, 'note_taking.proactivity': 'balanced', 'note_taking.trigger_mode': 'implicit_and_explicit', 'note_taking.scope': ['preferences', 'rules', 'facts', 'decisions', 'pitfalls', 'task_context', 'feedback'], 'note_taking.min_confidence': 0.6, 'note_taking.require_source': True, 'note_taking.max_writes_per_turn': 3, 'note_taking.max_writes_per_session': 20, 'note_taking.default_retention': 'long_term', 'note_taking.sensitive_capture': 'deny', 'note_taking.rule_version': 1, 'note_taking.prompt_template_version': 'note-rules-v1'}


def section_text(section_id: str) -> str:
    for current_id, text in STABLE_CORE_SECTIONS:
        if current_id == section_id:
            return text
    raise KeyError(f"unknown stable core section: {section_id}")


def render_note_taking_rules(params=None, on_warning=None):
    return _note_rules.render_note_taking_rules(
        NOTE_TAKING_RULES, NOTE_TAKING_DEFAULTS, params, on_warning
    )


def render_stable_core(params=None, on_warning=None) -> str:
    return _note_rules.render_stable_core(
        STABLE_CORE_RENDER_ORDER,
        dict(STABLE_CORE_SECTIONS),
        NOTE_TAKING_RULES,
        NOTE_TAKING_DEFAULTS,
        params,
        on_warning,
    )
