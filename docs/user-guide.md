# KnowU v5.1.1 用户指南

适用于 DSH 插件 `dsh-knowu`（显示名 `dsh-KnowU`）。安装、首次启动与回滚见[安装与回滚](install.md)。

## 1. 先认识 KnowU

- KnowU 是本机单机运行的长期记忆库，用来保存你的**偏好、规范、决策、踩坑与项目约定**。KnowU 自身只在本地存储与回环通信，不把记忆上传外部服务器、无额外上报；但记忆标题/正文被宿主 Agent 选入上下文时，会随宿主对话进入你正在使用的模型（若为云端模型，模型提供方会收到该对话内容，属宿主通道，KnowU 无法控制）。
- 使用入口是 **DSH 对话**：你直接用自然语言提出需求，助手在需要时调用记忆工具完成查询、保存、修订与回写。V1 没有 KnowU 自己的设置页或面板。
- 记忆内容以**节点**为单位保存；检索时先返回节点 id 与短标题，需要时再按 id **钻取**正文或查看**参考原文**。
- 每轮对话会带上几条简短的「稳定规则」（当前默认参数下 1599 字符，上限 1600 字符），告诉助手何时该查记忆、怎么写、怎么回写；其中「主动记笔记」规则段由 `note_taking.*` 参数动态渲染，完整手册不常驻提示词，需要时按需查看。
- KnowU 默认只在本机运行；只有两类白名单出网（模型下载、首次运行时下载），详见 §3；版本检查与自动升级已规划于 v5.4.0（KU-PRD-C-6005），本版（v5.1.1）不包含、不发起相关外联。

## 2. 安装与首次使用

- 前置：DeepSeek Harness `^0.4.0-rc.1`（已在 `0.4.0-rc.1` 验证），Windows x64（V1 便携运行时仅 `win-x64`）。
- 无需系统 Node、系统 Python、KnowU 桌面版，也不需要额外安装旧 MCP 配置包：插件加载后自带宿主工具桥（把记忆工具目录注册为 DSH 宿主工具，调用时携带可信会话/工作区上下文），运行时由插件首次引导下载。
- 安装方式（Agent 代装 / GUI 添加插件 / 自定义插件索引 / 本地 tgz）见 [README](../README.md) 与[安装与回滚](install.md)。
- 安装后在 DSH 会话中用自带 Node 执行已安装包内 CLI 的 `apply` 与 `selfcheck`（`dsh-knowu-access` 不在 PATH；命令见 §5.7）；`apply` 在 `{DSH_HOME}/AGENTS.md` 写入 KnowU 托管块（`<!-- knowu:begin -->` … `<!-- knowu:end -->`，块外文本逐字保留），写前生成 `<目标>.bak_knowu_<UTC 时间戳>` 备份；并按需停用旧 hooks/竞争性 `knowu` MCP 条目（只停不删、写前备份，详见 §6）。正常运行时 `note_taking.*` 参数变化由插件自动刷新既有托管块（见 §4.1）；托管块缺失或结构异常时仍须显式 `apply`。
- `selfcheck` 恰三项：`plugin_loaded`、`mcp_endpoint`、`memory_roundtrip`；三项全 `ok` 才整体 `ok`，否则如实报 `degraded`/`absent`。结果在 `{data_root}/connect/access-selfcheck.json`，探针账本在 `{data_root}/connect/selfcheck-probes.jsonl`。默认退出码 0；加 `--hard-fail` 仅整体 `ok` 返回 0。

首次启动后可以这样最小试用：

1. 说「查一下 KnowU 记忆状态」→ 助手调用 `memory_status`（只读）；
2. 说「记住：……（附可解析的来源）」→ 助手保存一条记忆；
3. 说「查一下 ……」→ 助手先返回标题与简短预览（短正文预览即全文），需要时按 id 调 `read_memory` 取完整正文。

## 3. 模型获取与联网例外

### 3.1 本版只有两类出网

1. **嵌入模型下载（BAAI/bge-m3）**：只从配置的模型来源白名单获取（参数 `model.embedding.sources`，默认 `https://hf-mirror.com` → `https://modelscope.cn`（魔搭）→ `https://huggingface.co`，按顺序自动回退；ModelScope 使用清单声明的 `/models/.../resolve/master/...` 直链），且**只请求 `model_manifest.json` 清单内的 12 个文件，合计约 2.3GB（2,295,419,991 字节）**。每个文件按清单校验大小与 SHA-256。模型不随 npm 包、wheel、便携运行时归档或数据集分发；上游模型卡与元数据标注 MIT，提供方/版权方 BAAI（北京智源人工智能研究院），详见[第三方声明](../THIRD_PARTY_NOTICES.md)。请求不携带记忆内容、用户原文或查询，不带 Cookie / 鉴权，也不做版本检查或自动升级（本版（v5.1.1）不含版本检查/自动升级；该能力已规划于 v5.4.0 的受控出网白名单 KU-PRD-C-6005，本版不启用、不发起相关外联）。**v5.1.0 工作树候选包无缓存公网首启已验证（v5.1.0 历史证据，不等同于 v5.1.1 最终包重验）：默认 hf-mirror 下载约 21 分钟（12/12 校验）并自动 `ready`；其余模型源/CDN 未逐一实测。**
2. **便携运行时首次引导**：只在首次安装时按清单先从 ModelScope（魔搭，国内）公开数据集下载运行时归档（仅第三方运行环境：Python 解释器与依赖），失败后回退 GitHub Releases 资产，并校验归档 SHA-256 与逐文件清单。KnowU 自己的 Python 引擎源码随插件包分发，首次启动时由插件同步到运行时目录的 `engine_src/`，插件升级后新引擎源码在下次引擎启动 / 重启 DSH 后生效（旧引擎仍在运行时先复用现有进程），无需重下运行时；公开分发源与真实外网首次运行时下载已验证（v5.1.0 工作树候选包/隔离环境，属 v5.1.0 历史证据，不等同于 v5.1.1 最终包重验）：首条真实 headless 会话消息在 runtime 尚未下载时即时回复、不被 bootstrap 阻塞，ModelScope `scMars` 主源 runtime 约 10 秒完成（270,011,845B、SHA-256 一致），模型约 21 分钟自动 `ready`（下载超过 5 分钟仍保持 `warming`）；v5.0.0 已发布清单仍是旧地址、回退 GitHub Release 保底源；网页界面“下载中发送+停止按钮”未直接实测（下载中首条消息由 headless 真实会话覆盖；干净首启 Web 已直接点击停止 3 次，均由用户中止，另有自动化 abort 覆盖），候选包/隔离环境验证不等同于最终 Release 制品在干净 VM 实测。

复用已就绪模型时不再下载；其余本机回环通信不产生外部网络请求。本版（v5.1.1）不包含版本检查与自动升级，版本检查/自动升级已规划于 v5.4.0 的受控出网白名单（KU-PRD-C-6005），不属于本版已启用能力。

### 3.2 首次联网提示与查看下载进度

首次启动引擎时会持久化首启标记，并在首次 `memory_status` 调用返回的附加字段 `network_notice` 中给出一次性的联网例外说明（含 `notice_id`、`first_time: true` 与 `text`）；之后不再重复下发。也可以随时查看：

```powershell
$cli = Join-Path $env:DSH_PROFILE_DIR "node_modules\dsh-knowu\bin\dsh-knowu-access.mjs"
$env:ELECTRON_RUN_AS_NODE = "1"
& $env:DSH_NODE_EXECUTABLE $cli model status --json
```

返回模型状态、下载进度、自动下载开关与联网说明：`state`（`absent` 未下载 / `warming` 下载与预热中 / `ready` 已就绪 / `failed` 失败）、`warmup`、`model_ready`、`auto_download`、`verified_files` / `total_files`、`bytes_verified` / `bytes_total`、`downloaded_bytes`、`reason_code` / `reason_message`、`retryable`、`updated_at`。同样的模型信息也通过 MCP `memory_status` 的附加字段 `model` 返回。

### 3.3 手动重试下载

```powershell
$cli = Join-Path $env:DSH_PROFILE_DIR "node_modules\dsh-knowu\bin\dsh-knowu-access.mjs"
$env:ELECTRON_RUN_AS_NODE = "1"
& $env:DSH_NODE_EXECUTABLE $cli model retry --json
```

手动触发/重试下载（即使自动下载已关闭也允许）。模型处于 `failed` 时可按 `reason_code` 排查（如网络不可用、磁盘空间不足、校验失败）后重试；下载中会如实显示进度，不阻塞记忆写入与关键词检索。该命令需要引擎正在运行。

### 3.4 关闭与重新开启自动下载

```powershell
$cli = Join-Path $env:DSH_PROFILE_DIR "node_modules\dsh-knowu\bin\dsh-knowu-access.mjs"
$env:ELECTRON_RUN_AS_NODE = "1"
& $env:DSH_NODE_EXECUTABLE $cli model auto-download off --json   # 关闭自动下载（持久化）
& $env:DSH_NODE_EXECUTABLE $cli model auto-download on --json    # 重新开启自动下载（持久化）
```

- 开关保存在模型状态目录（默认 `{plugin_dir}/runtime/.knowu-state/preferences.json`，可用 `KNOWU_MODEL_INSTALL_ROOT` 覆盖）的 `auto_download` 字段，不改变默认来源门控。
- **关闭后**，之后的自动触发会直接返回 `auto_download_disabled`，不发起任何下载请求；需要时仍可用 `model retry` 手动下载。
- **关闭不影响已经就绪的推理**；若模型尚未就绪，语义检索会降级为关键词检索，写入、关键词检索、详情、主动查询与反馈仍可用。重新开启后，下一次自动触发/手动重试可恢复下载。
- 引擎未运行时：`model status` 回退读取已持久化的状态文件快照；`model auto-download on|off` 直接写入上述 `preferences.json`，下次引擎启动生效。

### 3.5 模型未就绪时会怎样

模型未就绪不阻塞引擎启动、记忆写入与关键词检索；语义检索按状态降级，并在 `memory_status` / `/health` 中如实反馈 `warming → ready | failed`。不会在模型尚未就绪时谎报「已就绪」。

`/health` 的 `engine_state` 只表示引擎服务生命周期：回环 HTTP 服务开始监听即为 `running`，服务停止为 `stopped`，不再被模型 warmup 拖成 `starting`；模型是否可用只看 `model_ready` / `warmup`。首启/冷启动对运行时（约 906MB、26,824 个文件）的完整 SHA-256 校验与解压已移到 Node worker 线程，不阻塞 DSH 主进程事件循环，但校验完成前不会拉起引擎；模型预热也在引擎后台线程完整校验约 2.3GB 的 12 个文件，因此语义检索就绪可能晚于引擎 `running`。完整校验不会因冷启动而跳过。若引擎迟迟未起，请查看 `{data_root}/connect/engine.log` 与 `plugin-engine.json`。

## 4. 稳定规则与行为指引（KnowU 会怎么配合你）

### 4.1 稳定规则放在哪

- 每轮随对话生效的是稳定核心文本（当前版本 `2026-12-30.5`，当前默认参数下 1599 个字符，上限 `prompt.stable_core.max_chars` 默认 1600）。该上限已实际执行：渲染文本（含标题与段落、不含托管标记与版本行）超过上限时，Python MCP instructions 与 JS 托管块按 Unicode 码点一致截断到上限并告警；例如把上限调小或把 `note_taking.prompt_template_version` 设为超长字符串都不会突破上限。默认 1599 字符不触发截断。
- 同一份文本既作为 MCP `instructions`，也作为写入 `{DSH_HOME}/AGENTS.md` 的 KnowU 托管块正文（托管块 = 开始标记 + 版本行 + 静态稳定核心 + 动态「主动记笔记」规则段 + 结束标记）。静态核心与动态规则模板源码位于 `spec/ct03_prompt_block.json`，参数唯一源在 M2 注册表，插件与引擎侧模块由生成器同源生成。
- 动态规则段的生效时机（DSH 下）：
  - 引擎 MCP `instructions`：下一次 `initialize` 时热重载更新。
  - `AGENTS.md` 托管块：由插件自动幂等刷新——插件启动/重载后异步刷新一次；下一次新 DSH 会话创建时（`agent/created`，会话就绪前）刷新；已开会话在下一轮用户输入开始（step 1）时微任务检查刷新（不阻塞当轮，step≥2 不触发；当轮是否已读旧块取决于宿主提示拼装时机，至少下一轮/下一会话可见）。
  - 仅当渲染内容相对现有托管块有变化时才写：写前备份、锁内原子替换；参数/内容未变时不写（字节稳定、无备份）；读取/渲染/锁失败时保留旧块并告警，不阻塞会话。
  - 自动刷新不会创建或修复缺失/结构异常的托管块——初始接入或结构异常仍需显式执行 `dsh-knowu-access apply`。
- 参数不变时两次渲染字节相同（KV 缓存保护）；参数变化后文本与 `rule_version` 行变化。引擎侧规则渲染失败时降级为内置安全默认文案并告警，不阻塞回答。
- 稳定核心只保留必要规则与入口指引；详细手册与长清单不会进入每轮前缀，需要时按需读取随包手册 `plugin/user-guide.md`。

### 4.2 何时查记忆、何时不查

- **该查**：遇到你的偏好或习惯、历史选择、项目约定、验收判据，或你说「上次」「按老规矩」时，助手先查记忆；准备改代码、配置或数据前，先查有无既定规范与踩坑。
- **不必查**：公开常识、一次性语法、闲聊、你本轮已经明确给出的信息。

### 4.3 怎么写记忆：主动做防忘笔记

- 助手**不等你说「记住」**也会主动识别值得记的内容：长期偏好、规则/约束、纠正与决策承诺；稳定事实（称呼、路径约定、技术栈、依赖、验收口径）；可复用结论、踩坑根因+修复；跨步骤/会话任务上下文（目标、进展锚点、未决问题、下一步约束、来源指针）；接受/拒绝/改正反馈；值得日后回忆的事件、计划与偏好表达（范围由 `note_taking.scope` 控制，默认全集）。不再使用「仅用户明说/仅长期遵守才记」的旧窄口径。
- **不记边界**：寒暄闲聊、纯公开常识或可现场重算结果；临时调试态、草稿待办、未确认猜测（除非明确标注推断且有用）；你明确说不要记或已撤销的内容；密码、令牌、私钥、密钥、完整凭据与不必要的高敏个人信息；整段对话原文/全量日志（只存原子断言+来源/证据指针）；重复内容（写前查重，命中按既有 keep/supersede/merge 与门禁处理）；宿主/工具可直接获取且无长期价值的内容。
- 主动写入前先查重，带可解析来源/证据，优先一条可复用断言；受 `note_taking.max_writes_per_turn`（默认 3）与 `note_taking.max_writes_per_session`（默认 20）限流，超限返回结构化错误（`E_NOTE_TAKING_RATE_LIMITED`）；用户明示保存不计入限流是设计意图（`source` 为模型声明字段，非宿主认证，不是协议层强制）。
- 主动记笔记规则段由 M2 参数源动态渲染（`note_taking.*`，见 §5.5 与[参数参考](reference/parameters.md)），注入 MCP `instructions` 与托管块；`note_taking.enabled=false` 时不注入规则段，模型声明的主动写入返回 `E_NOTE_TAKING_DISABLED`，用户明示保存（模型声明 `source=user_direct/user_confirmed`）仍正常。注意：`source` 是模型调用时声明的语义字段，不是宿主认证，模型仍可能以 `user_direct` 声明绕过主动开关/限流（凭据拒绝与来源格式闸门仍在），因此不能把 `enabled=false` 当作协议层阻断全部写入。规则/模板版本行含 `rule_version` 与 `prompt_template_version`；经 `settings_*` 修改其他 `note_taking.*` 参数会自动递增 `rule_version`，并按 §4.1 的时机自动刷新/热重载（无需手动重跑 `apply`）。
- DSH 插件以**最新一条用户消息**为检索种子，命中后把相关记忆标题与 id 注入当前步上下文（不增加模型轮次）；看到标题后助手按节点 id 钻取正文再执行。关闭/回滚主动记笔记只需改参数或回退 `rule_version`，无需改代码。

### 4.4 来源必填与本机隐私

- 用户明示保存按写入闸门给出 `source_ref`（指向可解析的本机原文位置，如会话轮次与偏移或文件路径加章节）；主动写入默认 `note_taking.require_source=true`，必须带可解析来源/证据，给不出来源就不入库或留候选给你确认。设为 `false` 时仅对 agent 主动写入放宽（以显式 `knowu:unsourced` 标记落库），用户明示保存仍按写入闸门要求来源。
- KnowU 自身不把记忆正文、用户原文或查询上传外部服务器、无额外上报，模型/运行时下载请求也不携带这些内容；但记忆标题/正文被宿主选入上下文后会随宿主对话进入你正在使用的模型（若宿主模型是云端，模型提供方会收到该对话内容，属宿主通道，不能把 KnowU 说成能控制宿主传输）。**凭据、密钥、密码、令牌、私钥与不必要的高敏个人信息**采用模式识别尽力拦截（`note_taking.sensitive_capture=deny` 仅支持拒绝，做不到完整 DLP），请勿写入；命中常见凭据模式时即使用户明说保存也会被拒绝，但不要让模型成文去“认证”未命中的敏感内容。DSH 插件每轮读取最新一条用户消息作为**本机检索种子**，只用于检索并注入命中标题（检索种子不写入记忆节点）；助手按 `note_taking.*` 规则或用户明示要求，把值得记的可独立复用结论按来源/证据要求写入记忆节点，**不会把整段对话原话自动入库**。用户明示/确认（`source=user_direct/user_confirmed`、`confirmed_by`、`user_confirmed` 事件证据）依赖宿主对话，模型可声明这些字段，运行时只能校验格式与门禁，不能证明真人确认。

### 4.5 用完回写

- 本轮确实采用或否决了检索/注入返回的节点时，助手用 `memory_feedback` 回写（场景由系统按调用者工作区自动识别，无需传 `scene_id`；带 `rcpt` 或 `query_id`，只报本轮真实用到的节点 id）。
- 无命中或未使用不回写；回写失败最多重试 1 次（参数 `prompt.feedback.retry_max` 默认 1），且不阻塞主回答。

## 5. 常见操作（对话即入口）

V1 用户侧只经 DSH 对话与记忆工具操作。助手执行前会按工具说明判断「何时该用 / 不该用」；对话中的状态与结果必须来自实际工具返回，失败时给出可读原因与下一步。

工具契约共有 44 个名字：28 个已接线规范工具（查询/读取/保存/更新/归档/恢复/列表/状态/反馈/设置/维护/合并拆分/候选/巩固/日志检索等）、
4 个已接线兼容别名、12 个未接线占位。默认 `mcp.tools.unwired.enabled=false`，`tools/list`
只向模型暴露 32 个可调用的已接线工具（28 规范 + 4 别名）；12 个占位默认隐藏（调试时把该参数设为 `true` 才重新暴露，
该键 `reloadable=restart`，**需重启引擎/DSH 后生效**，`settings_set` 会返回 `restart_required=true`；
调用仍返回「尚未接入」）。占位工具不是已交付功能，不要在说明里把它们当成可用能力。

v5.1.1 新增并默认注册（继承 v5.1.0 完整 V2 实现，v5.1.0 未发布）：`log_search`（只读双层统一查询；`capture.log_layer=false` 默认时显式返回 `degraded=true`/`log_layer_disabled`，只查记忆层）、`label_pending` / `label_submit` / `label_confirm`（候选队列打标与确认准入）、`consolidate`（会话轮巩固入队/处理）、`maintenance_preview` / `maintenance_apply` / `maintenance_rollback`（op 共 12 个枚举值，preview→一次性 token→apply/rollback；其中当前真实处理 5 类：`duplicates`、`duplicate_review`、`structural`、`rollback`、`history_backfill`，其余 7 类 `anchors`/`types`/`coretrieval`/`zombie_edges`/`evo`/`retitle`/`archive` 返回结构化错误，不伪成功、不半改库）、`memory_merge` / `memory_split`（新契约合并/拆分，旧占位字段不兼容）、`memory_duplicate_check`（只读同标题查重）。`memory_feedback` 支持 `tier=T1..T7` 与 `tier_direction`，`query_memory` 支持 `include_low_weight` 与四类检索/阻尼/替代链元数据。

### 5.1 查看状态与记忆健康

直接问：「查一下 KnowU 记忆状态」。助手会调用 `memory_status`（只读，无需确认；统计范围为调用者当前工作区场景），如实区分 `ok` / `degraded` / `absent` 并给出原因；模型状态与一次性联网说明也在 `memory_status` 返回中。`list_scenes` 仅用于查看调用者可访问的场景清单，不是读写前置。

### 5.2 检索、查看详情与参考原文

- 场景由系统从可信调用上下文（调用者 session 与工作区根路径）自动识别，无需先调用 `list_scenes`，也无需传 `scene_id`：一个场景=一个规范化绝对工作区路径，同一路径即同一场景，子目录不向上归并；新工作区首次调用会自动创建场景绑定。多工作区调用读取覆盖其场景集合，写入落在当前会话工作区；无唯一当前工作区的写入返回 `E_SCENE_AMBIGUOUS`，缺少可信上下文/路径不可解析/临时目录返回 `E_SCENE_UNRESOLVED`，不落到默认场景。兼容期旧客户端传 `scene_id`/`project_id` 时仅在与系统解析结果一致时接受并标记 deprecated，不一致返回 `E_SCENE_MISMATCH`。检索用 `query_memory`（默认最多返回 30 条；`include_content=false` 时 `matches[].content` 为简单档简短预览，按 `search.snippet.head_chars`/`tail_chars` 首尾截取，正文长度不超过两者之和（默认 80+80=160 码点）时预览即全文，不保证不下发全文；不默认强制下发完整正文；显式 `top_k` 正整数覆盖默认值，超过可配置安全上限会明确报错而非静默截断）；要确保取完整正文可传 `include_content=true`，或按返回的节点 id 调用 `read_memory` 钻取。
- **自动注入块**只包含 `短id｜标题｜来源类别` 和 `rcpt`（可选一行当前工作区身份行），**严格不含正文或摘要**；需要正文时按注入里的节点 id 调 `read_memory`。`query_memory` 默认只返回标题与简单档简短预览（正文足够短时预览即全文），`include_content=true` 或按 id 调 `read_memory` 取完整正文。
- 检索范围（v5.1.1）：关键词 + 语义 + 时间 + 结构 + 相关边阻尼扩散（多路种子、L0–L3 降级预算、带重启阻尼）+ 替代边链式检索（`supersede_search.enabled` 开关，默认关闭），按节点 id 钻取正文与参考原文；锚点默认不进入召回内容（仍参与图传播）。
- 长列表默认最多展开 `chat.list.preview_items` 条（默认 8 条），每条给节点 id、短标题与相关性说明，并说明还有多少条；需要时再按 id 逐条钻取。
- 详情与参考原文一律按 id 钻取，不臆造；无命中时会明确说「未找到匹配记忆」（带本次查询标识），不会静默。

### 5.3 保存与修订记忆

- 保存：`save_memory`（`content` 必填、硬上限 500 字；`title` 写入时必填、建议不超过 16 字（软限，不校验）、硬上限 32 字（超过拒绝）；`type` 是可选内容标签、可自定义、不参与检索排序；`source_ref` 按写入闸门与 `note_taking.require_source` 语义；可选 `confidence`/`note_scope` 用于主动写入的置信度/范围门禁；`source` 按真实产生方式选择，参数以实际 schema 为准）。
- 修订：`update_memory`（原地修订同一节点，节点 id 不变、revision 递增；默认旧正文不保留为可检索版本，仅审计记 before/after 哈希与 revision；纠正/否定/过时请新建节点走旧→新替代边，不要用 update_memory 覆盖旧结论）。
- 写入敏感内容前，助手会先向你说明；常见凭据/密钥模式会被检测并拒绝落库（尽力检测，不是完整 DLP），请不要写入高敏信息。
- 你可以直接说「记住：……（来源：……）」或「把某某节点改成……」；不说「记住」时助手也会按上述主动规则识别值得记的内容并按边界写入/说明。
- 归档与恢复：归档单条记忆用 `archive_memory`（实际动作是置为 `archived`、可恢复、非物理删除；默认拒绝普通 Agent，流程要求先 `preview=true` 只读预览并取得一次性 `confirm_token`，再携带 `confirm=true`、`confirm_token` 与 `confirmed_by=user:<id>` 执行，归档后可显式 `status=archived` 查看）；恢复用 `restore_memory`（把已归档节点恢复为 `active`，不改内容）。**确认边界**：`confirmed_by`/`confirm_token` 是模型调用时携带的语义字段与一次性流程令牌，服务端不证明真人确认，调用者仍可能是模型；真正的用户确认依赖宿主对话本身。旧名 `delete_memory` / `restore_card` 已弃用，仅作兼容别名保留，调用仍可用但描述与返回会提示改用新名。

### 5.4 按需查看随包手册

需要完整模型/联网说明时，见随包 `plugin/user-guide.md`；它不常驻提示词，不新增 MCP 工具。

### 5.5 调整设置（settings_* 工具）

调整已外置且已开放的参数时，助手先查（`settings_list` / `settings_get` / `settings_history`），说明「改什么、当前值、影响、范围、是否需重启、如何回退」，取得你的**显式确认**后再调用 `settings_set`；危险/敏感键先返回确认要求，需用一次性确认完成。**确认边界**：危险设置键的一次性 `confirm_token` 由 `settings_set` 发给同一调用者，随后同一调用者即可调用 `settings_confirm`，它是流程令牌而非宿主认证/真人审批；实际是否先征得你同意依赖模型遵守对话确认流程。支持恢复默认/上一值（`settings_reset`）。V1 没有设置界面；未外置或未开放的参数会被拒绝并解释。

主动记笔记参数（`note_taking.*`，全部可在[参数参考](reference/parameters.md)中查看）：

| 键 | 默认 | 说明 |
|---|---|---|
| `note_taking.enabled` | `true` | 主动写入开关（非协议层硬阻断）；false 不注入主动记规则段且模型声明的主动写入返回拒绝，用户明示保存（模型声明来源）仍正常；修改需一次性确认。来源字段不是宿主认证，不能视为协议层完全阻断 |
| `note_taking.proactivity` | `balanced` | `low`/`balanced`/`high` 控制主动程度与有效置信门槛（low 至少 0.8，high 至多 0.4） |
| `note_taking.trigger_mode` | `implicit_and_explicit` | `explicit_only` 时仅用户明示要求/采纳才写，主动写入被拒绝 |
| `note_taking.scope` | 七类全集 | 允许主动记的内容范围；写入时可用 `note_scope` 声明并受校验 |
| `note_taking.min_confidence` | `0.6` | 主动写入置信度门槛（提供 `confidence` 时运行时校验） |
| `note_taking.require_source` | `true` | 主动写入来源/证据必填；false 仅放宽 agent 主动写入 |
| `note_taking.max_writes_per_turn` / `max_writes_per_session` | `3` / `20` | 成功主动写入限流；按可信 caller 的 session/turn 计数，用户明示保存不计入（设计意图；source 为模型声明字段，非宿主认证） |
| `note_taking.default_retention` | `long_term` | 保留口径指引（`task_context` 可标 `session`）；本版（v5.1.1）不做自动过期删除 |
| `note_taking.sensitive_capture` | `deny` | 仅支持 deny；常见凭据/密钥模式尽力检测并拒绝（非完整 DLP），请勿写入高敏信息 |
| `note_taking.rule_version` | `1` | 规则版本整数；经 `settings_*` 修改其他 `note_taking.*` 参数时自动递增，也可显式回退 |
| `note_taking.prompt_template_version` | `note-rules-v1` | 规则段模板版本标识，随模板变更更新 |

### 5.6 敏感或影响面大的操作

归档节点（`archive_memory`）/恢复（`restore_memory`）、归档或删除场景、清空记忆、恢复默认、覆盖式导入、修改场景绑定、开启原话采集、合并/拆分、维护类操作等，助手必须先说明会改什么、影响范围/数量、是否不可逆、如何回退，并取得你的显式确认，再走预览与确认流程；未确认时零状态变更。这些流程的 `source`/`confirmed_by`/confirm token 都是模型可声明的字段与调用步骤，**不是宿主级强用户认证**；真正的确认依赖宿主对话，危险操作仍有 preview、一次性 token 与调用者确认步骤，但调用者可能是模型。归档是逻辑归档（可恢复、非物理删除），不要把它说成永久删除。

### 5.7 命令行入口速查

```powershell
$cli = Join-Path $env:DSH_PROFILE_DIR "node_modules\dsh-knowu\bin\dsh-knowu-access.mjs"
if (-not (Test-Path $cli)) { throw "未找到已安装的 dsh-knowu CLI：$cli（先安装插件，或把 DSH_PROFILE_DIR 指向目标 profile）" }
$env:ELECTRON_RUN_AS_NODE = "1"
& $env:DSH_NODE_EXECUTABLE $cli apply --json                 # 最小接入（幂等）
& $env:DSH_NODE_EXECUTABLE $cli selfcheck --hard-fail --json # 三项接入自检（仅 ok 返回 0）
& $env:DSH_NODE_EXECUTABLE $cli rollback --json              # 撤销 apply 的接入改动（托管块+停用行+bundle 恢复）
& $env:DSH_NODE_EXECUTABLE $cli engine status --json         # 引擎 pid/port/health（来自 engine-runtime.json）
& $env:DSH_NODE_EXECUTABLE $cli stop --json                  # 校验 pid+port 后安全停止引擎
& $env:DSH_NODE_EXECUTABLE $cli unapply --json               # 只移除 AGENTS.md 中的 KnowU 托管块（不撤销 profile 改动）
& $env:DSH_NODE_EXECUTABLE $cli model status --json          # 模型状态 / 下载进度 / 自动下载开关 / 联网说明
& $env:DSH_NODE_EXECUTABLE $cli model retry --json           # 手动重试模型下载
& $env:DSH_NODE_EXECUTABLE $cli model auto-download on|off --json
```

## 6. 停用旧 hooks 与竞争性 MCP 条目（代码保留不删）

插件是唯一自动注入方；接入时通过包内 CLI 执行 `apply`（见 §5.7）会检查目标 profile，停用旧 KnowU 注入插件/包（`@local/knowu-dsh-hooks` / `knowu-dsh-hooks`），**只停用、不删除旧代码或包目录**：

- 若旧 hooks 在 profile 的 `cordis.patch.yml` 中有可安全停用的行：在文件尾追加 `- id: <旧行 id>` + `disabled: true` 覆盖行（写前备份 `cordis.patch.yml.bak_knowu_<ts>`、原子替换、写后校验；第三方条目字节不变）。
- 若不存在旧 hooks：记录 `not_installed`，不写该配置。
- 若旧 hooks 只出现在 `dsh.profile.bundles` 列表而无可停用行：返回 `legacy_hooks_disable_failed`（零写入，需人工处理），不会擅自删除旧 hooks 代码或包。
- 对于竞争性的 `knowu` MCP 声明：profile patch 层的手工 `knowu` MCP / `@local/knowu-mcp` 行用 `- id: <id>` + `disabled: true` 覆盖停用；bundle 层竞争包只从 `dsh.profile.bundles` 设为不加载，`dependencies`、包目录与旧代码保留，其 patch 文件不改。无法安全判定时返回 `duplicate_knowu_mcp_entry` / `host_config_invalid`（零写入）。

核对方式（选择安全窗口、只针对目标 profile）：

```powershell
dsh --profile <目标profile> --dump-config
```

确认：profile 中不再有启用的竞争性 `knowu` MCP 行（`serverName: knowu` / `name: @local/knowu-mcp`）或旧 hooks 行；
`dsh-knowu` 宿主插件已加载并在会话工具列表中提供 `mcp__knowu__*` 工具；第三方条目逐字未变；旧 hooks/旧 bundle 不再加载。

## 7. 回滚口径（卸载或回退到安装前配置备份）

### 7.1 只撤销接入（保留插件安装）

```powershell
$cli = Join-Path $env:DSH_PROFILE_DIR "node_modules\dsh-knowu\bin\dsh-knowu-access.mjs"
$env:ELECTRON_RUN_AS_NODE = "1"
& $env:DSH_NODE_EXECUTABLE $cli rollback --json   # 首选：按 apply 收据只撤销 KnowU 的改动
& $env:DSH_NODE_EXECUTABLE $cli stop --json       # 停止该 data_root 的 KnowU 引擎（pid+port 经 /health 校验）
```

`rollback` 会移除 `AGENTS.md` 中 KnowU 管理的托管块（标记外字节与接入前逐字一致），并依据
`{data_root}/connect/apply-receipt.json` 精确撤销 `apply` 追加到 `cordis.patch.yml` 的停用行、把依赖仍存在的
旧 bundle 加回 `dsh.profile.bundles`；不会用整文件备份覆盖 `apply` 之后其它插件对 profile 的改动。若 profile
已被其它操作修改，返回 `manual_required` 并保留收据与当前文件，请按收据和 `.bak_knowu_<ts>` 备份人工恢复。
`unapply` 只移除托管块，**不撤销**停用行/bundle 移除（结果中 `profile_kept=true` 并给出 `rollback_hint`）；
不卸载插件、不删备份。`stop` 只结束 `/health` 的 pid/port 与 `engine-runtime.json` 一致的 KnowU 引擎；
无运行记录或身份不一致时拒绝，避免误杀其它进程。

### 7.2 回退配置（用 `apply` 写前生成的备份原样恢复）

- `{DSH_HOME}/AGENTS.md.bak_knowu_<ts>` → 恢复 `AGENTS.md`（回到接入前字节）；
- profile 目录 `cordis.patch.yml.bak_knowu_<ts>` → 恢复 profile 补丁（旧 hooks/竞争条目回到接入前）；
- profile 目录 `package.json.bak_knowu_<ts>` → 恢复 `dsh.profile.bundles`（旧 `@local/knowu-mcp` bundle 回到接入前）。

备份文件保留、不自动清理（作为回滚材料）。注意：`unapply` 不会还原 bundle/patch 配置；优先用 `rollback`
精确撤销，无法自动回滚（返回 `manual_required`）时再按本节恢复备份（或卸载插件 + 恢复备份）。手动恢复前先
备份当前 profile，避免回退 apply 之后安装的其它插件。

### 7.3 整体卸载插件（目标 profile）

先按 §5.7 执行 `stop --json` 停止 KnowU 引擎（避免 Windows 文件占用），再用插件管理器卸载并重启 profile：

```powershell
dsh plugin --profile <目标profile> remove dsh-knowu
```

然后重启/重新加载该 profile；确认 `package.json` 的 `dsh.profile.bundles` 与依赖不再含 `dsh-knowu`。不要手动改在役 profile 数据文件。

### 7.4 运行时与模型目录

`{DSH_HOME}/knowu/runtime/<version>/`（含 `runtime-install.json`）与模型目录 `{DSH_HOME}/knowu/runtime/BAAI__bge-m3/` 可整体移出/归档；`runtime/` 下另有 `.knowu-state`、`.knowu-locks`、`.downloads`、`.knowu-quarantine`。移走后下次启动会重新校验/下载运行时与模型。

### 7.5 自检探针与数据

`memory_roundtrip` 写入的 `knowu-selfcheck` 场景探针节点与 `connect/selfcheck-probes.jsonl` 保留（V1 不自动删除/清空）；如需回到安装前数据，使用安装前对 `{DSH_HOME}/knowu/data` 的备份。

### 7.6 回滚后验证

卸载/恢复后启动目标 profile，确认：插件行不再加载（或激活标记不再由本插件更新）、`AGENTS.md` 托管块数量为 0（或恢复为安装前内容）、旧 hooks 状态与安装前一致、第三方 MCP/插件条目逐字未变。

## 8. 白话澄清（四个常见疑问）

### 8.1 「保留旧版可回溯 / 原地覆盖 / 来源过滤」分别在说什么？

- **保留旧版可回溯**指「纠正、否定、过时」时走替代路径：用 `save_memory` 新建节点并提交 `duplicate_decision.action=supersede`，引擎创建「旧节点 → 新节点」的替代边，旧节点不删除、按归档/派生 `superseded` 保留，可回溯旧正文与来源（KU-PRD-C-6002；`m2_memory_policy/write/service.py` 的 `save` 分支 `create_supersede`）。沿替代边链式检索由 v5.1.1 的 `supersede_search.enabled` 开关控制（默认关闭；关闭时列表/显式 `include_superseded=true` 查询仍可看到旧节点，但不做链式遍历）。它不是自动注入的功能，自动注入不会保存任何版本。
- **原地覆盖（原地修订）**指 `update_memory`：同一个节点 id 不变，当前标题/正文被新值替换，`revision` 递增；不新建节点、不建替代边、不归档（KU-PRD-C-6002）。默认旧正文**不**作为可检索版本或独立节点保留，只追加审计日志记操作 id、actor、时间、before/after sha256 与 revision；参数 `update.keep_previous_body=false` 默认关，改为 `true` 时旧正文只进入仅审计可读的追加日志，仍不参与检索/注入/列表。
- **自动注入没有新旧版/覆盖**：自动注入是每步只读地从现有节点里选标题（见 8.2），不生成、不改写、不覆盖任何记忆；它只是「读当前有效的节点」。`update_memory` 之后检索与注入看到的是新正文；走替代边之后旧节点不再被默认检索/注入命中，除非显式查询旧节点（`include_superseded`），或在开启 `supersede_search.enabled` 后沿替代链检索。
- **来源过滤（来源门控）**：自动注入按节点的**产生来源类别**过滤，默认参数 `inject.source_allow=["user_direct","user_confirmed"]`（见 `m2_memory_policy/parameters/registry.json`；`docs/reference/parameters.md`）。四类来源与 PRD KU-PRD-C-5701 一致：①用户直接告知（`user_direct`）、②用户确认过（`user_confirmed`，保存时须带 `user_confirmed:` 事件证据）默认允许自动注入；③agent 推断（`agent_inferred`，旧 `model_save` 也映射到此类）、④外部导入（`external_import`）只标注 `source_category`，**默认不自动注入**，但用户/agent 主动调用 `query_memory` 仍可查到。可通过 `inject.source_allow` 显式调整（需用户确认）。该过滤只作用于自动注入的候选选择（`plugin/lib/injection.mjs` 的 `selectInjectable` / `m2_memory_policy/injection/selection.py`），不改变写入、归档或显式查询。

### 8.2 「不注入正文」是什么意思？

自动注入（每轮 `agent/pre-step` 追加到上下文的块）只放**短 id、标题、来源类别、`rcpt` 取详情指引**（可选一行当前工作区身份行），不放记忆正文或正文摘要，目的是省上下文；模型判断有用时再按短 id 调 `read_memory` 取完整正文（KU-PRD-C-5769；`plugin/lib/injection.mjs` 的 `renderInjectionBlock`）。这和 `query_memory` 接口不同：`query_memory` 默认返回标题与简单档简短预览（按首尾摘要截取；正文长度不超过 `head+tail`、默认 160 码点时预览即全文，不保证不下发全文；不默认强制下发完整正文）；传 `include_content=true` 或按 id 调 `read_memory` 获取完整正文（KU-PRD-C-6003 / KU-PRD-C-5753）。

### 8.3 「全新安装自动注入可能匹配不到场景」是什么风险？现在怎样了？

- 旧风险：旧实现要先把工作区绑定到一个已存在的场景（或先 `list_scenes` 选场景）。全新安装还没有绑定记录时，自动注入查不到候选场景，整轮不会注入任何标题，直到某次工具调用把场景建出来；旧版本还可能落到默认场景或让模型先选场景。
- 现在（KU-PRD-C-6001 / KU-PRD-C-6003）：DSH 插件把调用者的 session 与**工作区根路径**作为可信上下文传给引擎（根目录 `index.mjs` 的 `sessionCwd`；`plugin/lib/caller-context.mjs`；`plugin/lib/injection.mjs` 的 `injectForStep`）。引擎把绝对工作区路径规范化后自动匹配或**首次自动创建**场景（`m4_channels_hosts/mcp/scenes.py` 的 `SceneResolver`，`m4_channels_hosts/engine/facade.py` 的 `ensure_scene`）。同一规范路径=同一场景，子目录不归并；临时/测试/相对/无法解析路径拒绝，返回 `E_SCENE_UNRESOLVED`；多工作区但无唯一当前工作区时写操作返回 `E_SCENE_AMBIGUOUS`，不会回落默认场景。因此「新装永远没有场景」不再是常态问题。
- 仍需知道的边界：自动注入是静默的——如果某一步拿不到可信工作区（宿主上下文缺失、临时目录/无法解析路径）、引擎/运行时/模型尚未就绪，或宿主工具注册仍在进行，`onPreStep` 会跳过该步注入（不报错、不阻塞回答；显式工具调用则返回对应的 `E_SCENE_*`）。插件不会在模型步骤里等待运行时下载/解压/引擎启动；注入阶段最多等待约 2 秒且可随停止信号取消，超时/取消/未就绪只跳过该步注入：可见注入的会话去重与注入计数（`injected`）延后到该步接受结果后才提交，超时/取消的晚到响应不写这些状态（下一轮仍可注入）；`visible_enabled=false` 的隐藏模式本就不注入标题，其会话摘要的来源门控/去重跳过计数仍在查询返回时更新。注意 `onPreStep` 自身的注入等待之外仍需 `await next()`（耗时取决于宿主/其他 pre-step hook）；step 1 托管块刷新为同步执行、锁等待上限 500ms，后台引导的文件锁竞争极端情况下同步等待单次最多 `access.lock.timeout_ms`（默认 5s），单实例首装不触发。这些是冷启动/无上下文的静默降级，不会写入错误场景；等有效工作区与引擎就绪后恢复。

### 8.4 「停用竞争 MCP 条目」是什么？

指旧安装或手工配置留在目标 profile 里、与当前 `dsh-knowu` 自带工具**重复的 KnowU MCP 服务声明**：profile 的 `cordis.patch.yml` 中 `serverName: knowu` 或 `name: @local/knowu-mcp` 的行，以及 patch 只声明这类竞争 `knowu` MCP 的旧 bundle。旧 hooks 包（`@local/knowu-dsh-hooks` / `knowu-dsh-hooks`）也会被一并检查。停用是为了避免同一批工具重复出现、旧注入/旧规则与服务冲突（单 owner 防双注入）。由用户执行包内 CLI 的 `apply`（见 §5.7）时检测并执行：patch 行只在文件尾追加 `disabled: true` 覆盖行，旧 bundle 只从 `dsh.profile.bundles` 移除加载项，`dependencies`、包目录与旧代码保留不删；写前生成 `.bak_knowu_<ts>` 备份，无法安全判定时 fail-closed（`duplicate_knowu_mcp_entry` / `legacy_hooks_disable_failed`）零写入。详见 §6 与[安装与回滚](install.md) §4。

## 9. 常见问题

**Q：模型还在下载/下载失败，不能用了？**
写入、关键词检索、详情、反馈仍可用；语义检索会按状态降级。在 DSH 会话用包内 CLI（写法见 §5.7）执行 `model status --json` 看进度、`model retry` 重试，或 `model auto-download on` 重新开启自动下载。

**Q：自检显示 `degraded`，是插件坏了吗？**
不一定是。`selfcheck` 只要三项未全 `ok` 就如实报 `degraded`（例如引擎未启动、插件未加载、版本不一致、运行时尚未下载完成）。按 `reason_code` 与 `hint` 排查；不会把降级说成成功。

**Q：为什么模型说「没查到」？**
可能是没有匹配记忆，或当前工作区对应的场景下没有相关内容。场景由当前调用者工作区自动识别，不需要助手先选场景；无命中会明确说明。

**Q：V1 有没有界面/面板/设置页？**
没有。V1 只交付 DSH 插件与 DSH 对话 + MCP 记忆工具；不交付自有 GUI、面板、设置页、独立 APP、完整非 DSH 宿主适配（仅保留可配置调用环境的 MCP stdio 代理）。

**Q：引擎启动失败或卸载后文件被占用，怎么排查/彻底停止？**
先看 `{data_root}/connect/plugin-engine.json` 的 `reason_code`、`message`、`engine_log` 与 `engine_log_tail`，
完整输出在 `{data_root}/connect/engine.log`（stdout+stderr 追加写；启动打开时若已达 2 MiB 则轮转保留 `.1`；权限：POSIX 下尝试 0600，Windows 不单独设 ACL、继承用户目录 ACL（chmod 仅尽力而为）；
不写内部 token）。在 DSH 会话用包内 CLI 执行 `engine status --json` 查看 pid/port/健康状态，执行 `stop --json`
停止该 data_root 的 KnowU 引擎；停止前会校验 `/health` 返回的 pid/port/protocol_version 与 `engine-runtime.json`
一致，不一致会拒绝而不会误杀其它进程。卸载插件前先 `stop`，再按 §7 顺序操作。

**Q：AGENTS.md 被编辑器改成 CRLF 或本身是符号链接，会怎样？**
托管块标记/版本行的 CRLF 行尾已兼容：`apply`、`unapply`、自动刷新都能识别，下一次写入会把块规范为 LF，
块外字节（含原有 CRLF）逐字保留。若 `AGENTS.md`、`cordis.patch.yml` 或 `package.json` 是符号链接/junction，
工具会以 `atomic_write_symlink` 拒绝写入并保留链接，不会用普通文件替换链接；请先解除链接或改为直接编辑其
指向的真实文件后重试。备份文件会继承原文件权限位（新文件默认尝试 0600；POSIX 生效，Windows 继承用户目录 ACL、权限位仅尽力而为）。

**Q：现在能直接对在役 profile 执行 apply 吗？**
可以执行（幂等、写前备份、失败零写入），但宿主不会自动重载；如需生效请在安全窗口重启/重载 DSH。建议先在隔离 profile 上验证。

**Q：本版不做什么？**
v4 → v5 旧库数据迁移不在 V1 必跑范围；完整两层动态提示词、快慢路、完整任务树种子、结构边向上三级、自有 GUI/面板、完整非 DSH 宿主适配、自进化/冷热分层等均不在 v5.1.1，不宣称已支持。

## 10. v5.1.1 已知限制与验证边界（继承自 v5.1.0）

- **验证边界**：真实宿主 `capture.log_layer=true` 与 DSH 原文读取器 / 原文回读未做端到端验证。`capture.log_layer` 默认 `false`（开启真实数据须书面确认，不属于默认交付范围）；此时 `log_search` 明确 `degraded=true`、`log_layer_disabled` 且只查记忆层。组件/适配器测试存在，但不得宣称真实日志层已端到端通过。
- **未在 Web 直接触发的功能**：时间/结构/相关检索模式、负反馈静默与恢复、合并/拆分、维护 apply/rollback、`consolidate`、候选 reject、`capture.log_layer=true` 均由后端/集成测试独立覆盖，真实 Web 端到端只直接覆盖了关键词+语义检索、正向反馈、候选确认等默认路径。
- **干净首启验证**：隔离首启使用本地 OpenAI 兼容桩验证 DSH / 运行时 / 注入 / 停止链路，未在隔离首启环境使用真实 LLM（dev Web 端到端用真实模型完成）；真实 Web 已直接点击“停止生成”3 次且均由用户中止；运行时下载中的 Web 首条消息组合未直接点测（由 headless 真实会话覆盖）。
- **概念升格部分落实**：暂定 `concept.promote_edge_type="none"`，仅节点复用、阈值、证据与操作记录，不写连接边（5 项中 4 项）；边型待确定。
- **抽词回写默认 A**：首轮检索即写词节点与普通 related 边（`retrieval.writeback_terms_enabled=true`、首轮开关默认开、无影子），首轮不写原文 P，钻取/完整档才写；同查询去重、P 累计 ≤0.3；最终交叠策略待定。
- **锚点初值待校准**：分层上限 16/64/256、每日 50 次、`archive_lru` 为暂定初值（可热调）；旧仓 10 张同标题归档候选保持挂起，未静默归档/替代，需逐张确认后另案处理。
- **默认阻尼**：`search.related.max_iters=20`、`epsilon=1e-4` 下带环图常不收敛并落 L1（链式 A），不是默认 L0 稳定收敛。
- **候选 confirm 两事务**：先写节点、再置 confirmed；单进程 RLock，跨进程不保证原子；第二步失败可能留下已写节点 + 候选 submitted，需重试/对账。
- **维护 op 仅 5/12 真接**：仅 `duplicates`、`duplicate_review`、`structural`、`rollback`、`history_backfill` 真实处理；其余 7 类返回结构化 `internal_error`（带 capability/op），不伪成功。
- **多指针出处尾校验**：多指针仅按累计 span 切片比对，未校验 span 之和覆盖 `reference_text` 全文；当前单指针引用强制且不受影响，启用多指针前须补充全文覆盖校验与回归。
- **长 CJK 抽词边界**：超过 8 个连续无标点字符的运行不产生词，可能因此没有词节点/原文 P。
- **默认模型首启与网络**：默认 hf-mirror 首启约 20m18s 才 `warming→ready`，ModelScope-only 约 91s；`.part` 曾在多个环境 0B 数分钟；下载中 `model retry` 可能返回 `engine_unavailable timeout`（根因待查）；`plugin-engine.json` 是 ensureEngine 启动快照，实时 ready 后仍可能显示 warming/model_ready=false（实时 `/health` 与模型状态正确）；长句种子可能 0 命中导致该轮不注入。
- **体验观察**：默认抽词可能生成空正文词壳，与用户消息同名时可能拦截首次同标题保存（显式 supersede/keep 可处理）；词壳可能排在真实知识节点前；非法 evidence 的重复决策报错合并多种原因、诊断不精确；helped 后 U 边/账本/g_t 增长但下一轮同卡分数可能不变，是否预期待确认。
- **安全边界**：`source`、`user_confirmed`、`confirmed_by`、确认令牌是模型声明的语义字段/流程令牌，不是宿主级认证；本版没有 UI 人工审批；自动注入只含标题/短标识/来源类别，不含正文。

---

相关文件：[安装与回滚](install.md) · [随包手册](../plugin/user-guide.md) · [Agent 代装指引](agent-install.md) · [仓库 README](../README.md)
