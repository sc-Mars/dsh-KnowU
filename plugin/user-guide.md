# KnowU 用户手册（v5.1.3）

> 逻辑标识：`plugin:user-guide`。本手册随包交付，按需读取；不会作为稳定核心常驻文本注入每轮提示词。

## 主动记笔记与 M2 可调规则（KU-PRD-C-6000）

- 助手不等用户说「记住」也会主动识别值得记的内容（偏好、规则/约束、纠正与决策承诺、稳定事实、可复用经验、任务上下文、接受/拒绝/反馈等），并遵守不记边界：寒暄闲聊、临时草稿、未确认猜测、凭据/密钥/高敏隐私、整段原文、重复内容、可直接获取且无长期价值的内容不记。写入前查重、带来源/证据指针；常见凭据/密钥按模式尽力检测并拒绝（非完整 DLP，请勿写入高敏信息）。
- 「主动记笔记」规则段不是硬编码提示词：由 M2 注册表 `note_taking.*`（`enabled/proactivity/trigger_mode/scope/min_confidence/require_source/max_writes_per_turn/max_writes_per_session/default_retention/sensitive_capture/rule_version/prompt_template_version`）单一参数源动态渲染，注入 MCP `instructions` 与托管块。DSH 下修改 `note_taking.*` 后：引擎 MCP `instructions` 在下一次 `initialize` 时热重载更新；`AGENTS.md` 托管块由插件自动幂等刷新——插件启动/重载后异步刷新一次；下一次新 DSH 会话创建时（`agent/created`，会话就绪前）刷新；已开会话在下一轮用户输入开始（step 1）时微任务检查刷新（不阻塞当轮，step≥2 不触发；当轮是否已读旧块取决于宿主提示拼装时机，至少下一轮/下一会话可见）。仅当渲染内容相对现有托管块有变化时才写：写前备份、锁内原子替换；参数/内容未变时不写（字节稳定、无备份）；读取/渲染/锁失败时保留旧块并告警，不阻塞会话。自动刷新不会创建或修复缺失/结构异常的托管块——初始接入（缺失）仍需显式执行 `dsh-knowu-access apply`；结构异常（标记非法/多个托管块）时自动刷新与 apply 都会拒绝写入并保留原字节，须按安装文档先备份再人工修复。提示词尚未接入时，下一轮真实用户输入的 step 1（`agent/pre-step`）会向本轮决策追加一次性 KnowU 插件通知（`role:"user"`、`source.kind:"plugin:dsh-knowu"` 的会话内注入，不是用户发言；在真实 DSH 头宿主（无界面）+ 本地脚本模型端点验证中，一次性通知进入请求对话存储；不保证真实模型必定转达，也不保证人类 GUI 直接可见；设置页/斜杠命令不在本版）：缺块要求模型用白话告诉用户「还差一步提示词接入」、说明影响并先征得明确同意，才按安装文档用 DSH 自带 Node 执行已安装包内 `bin/dsh-knowu-access.mjs` 的 `apply`（`dsh-knowu-access` 不在 PATH；写前自动备份、块外文本逐字保留）；结构异常（标记非法/重复块）只告知自动刷新与 apply 都会拒绝写入并保留原字节、需按文档备份后人工修复，不会建议直接运行 apply；`stale` 与 `prompt_file_unreadable` 不发提示（分别由自动刷新/selfcheck 报告）。同一 `data_root`×缺失周期×`notice_id`（`prompt_block_missing_v1`/`prompt_block_abnormal_v1`）只提示一次，状态原子写入 `{data_root}/connect/prompt-block-notice.json`（`schema_version=1`，`notices` 以 `notice_id` 为键记录 `state: delivered|declined`、`reason_code`、`updated_at`，投递记录可带 `session_id`）；仅在消息确实追加进本轮决策后写 `delivered`，标记写失败本进程仍至多提示一次；真实成功 `apply`（含 `unchanged`）或刷新看到合法块清除/复位，真实成功 `unapply`（含无块时显式执行）与完整成功 `rollback` 写 `declined`，`--dry-run`/失败/部分失败不写，`runApply --dry-run` 不清标记。引擎侧规则渲染失败时降级为内置安全默认并告警。
- `note_taking.enabled=false`：不注入主动记规则段、模型声明的主动写入返回 `E_NOTE_TAKING_DISABLED`，用户明示保存（模型声明 `user_direct`/`user_confirmed`）仍正常；用户明示保存也不计入主动写入限流。注意 `source` 是模型声明的语义字段，不是宿主认证，模型仍可能声明 `user_direct` 绕过主动开关/限流（凭据拒绝与来源格式闸门仍在）。主动写入超每轮/每会话上限返回 `E_NOTE_TAKING_RATE_LIMITED`（含 scope/limit/hint）。
- 修改参数用 MCP `settings_list/settings_get/settings_set/settings_reset`（说明影响并显式确认；`note_taking.enabled` 与 `sensitive_capture` 等需一次性确认）；修改其他 `note_taking.*` 自动递增 `note_taking.rule_version`。无需改代码即可关闭或回滚规则。
- 自动提醒由 DSH 插件接口驱动，**以最新一条用户消息为检索种子**（不是时间线任务计划/任务名/下一步描述）；命中后把相关记忆标题与 id 注入当前步上下文（不增加模型轮次），按 id 钻取正文即可。
- 自动注入块只含 `短id｜标题｜来源类别` 与 `rcpt`，**不含正文**；默认只注入来源类别为 `user_direct`/`user_confirmed` 的节点，`agent_inferred`/`external_import` 只标注来源、不自动注入但可被 `query_memory` 主动查询。场景由会话工作区路径自动识别/首次创建，不需要先 `list_scenes`，也不传 `scene_id`。

## v5.1.3 当前版本：工具面、参数、当前能力与已知限制

- 当前版本 `5.1.3`；安装请使用 `dsh-knowu@5.1.3`（2027-01-02 已正式发布，npm latest 为 `dsh-knowu@5.1.3`，发布时间 `2027-01-02T11:31:34Z`；先前正式发布版本 v5.1.2 于 2027-01-02 正式发布）。工具契约 45 个名字：29 个已接线规范工具 + 4 个已接线兼容别名 + 12 个仍未接线占位；默认 `mcp.tools.unwired.enabled=false` 时 `tools/list` 暴露 33 个可调用工具，占位默认隐藏。沿自 v5.1.2 的受控写工具 `promote_concept`（概念升格唯一显式入口）。
- **DSH 会话原文日志默认开启**：设置页提供「DSH 会话原文检索」开关（字段 `dshSourceLogEnabled`，默认显示开启、持久化到当前 DSH profile、可键盘操作/读屏）；旧 `capture.log_layer` 已退役（列表隐藏、只读回显标 `deprecated`、写入/确认/重置返回 `SETTINGS_KEY_DEPRECATED`、仅迁移输入、不双写）；旧显式关闭保持关闭，旧无覆盖/旧开按新默认开，迁移不改旧参数文件，无法判定/失败闭闸。只索引 DSH 会话中本人以 append 方式发送的原文，不含助手/工具/系统/注入或 surface 替换副本；KnowU 只存指针与可重建派生索引，不另存原文全文；指针回读校验 offset/sha256，篡改/越界/缺失/损坏明确失败；`log_search` 区分记忆层/原文层、只读不签 `query_id`；不自动脱敏，返回的原文会进入模型上下文；关闭提交后立即停新采集/索引并显式降级（`log_layer_disabled`+原因），不删会话/记忆，重开补齐；索引异步有界幂等、非阻塞、只用本机回环与随机凭据、不记录原文/查询到日志。完整说明见仓库 `docs/user-guide.md` §5.8。
- **概念升格（F1）**：`concept.promote_edge_type` 默认 `related`、`none` 为关闭；`concept.promote_min_refs` 默认 2（2..20，热可调）；只复用普通上位节点与普通 related 边、不新增节点/边类型、不写 `promote_bias`、不伪造 U/A；仅 distinct、有效、非空壳源卡计数；唯一显式入口 `promote_concept`（不接受伪造场景）；保存/写后钩子/后台/定期反思不自动触发；升格快照式不追新引用；旧 `none` 记录仅显式 re-promote 且当前 `related` 时按记录源卡补齐一次，启动/后台不回填，切回 `none` 不再补；规则型 P 经既有受控 P 入口、每对每操作至多一次、单边累计 ≤0.3、跨重启幂等。
- **F2/M-160 六条长期口径**：①首轮/简单档原文路线不连 P（A—B），仅完整档/钻取可连；②节点抽词回写总开关与首轮开关默认开且首轮运行（热可关，无影子）；③同轮重复节点对只加一次且持久成立（持久边账本权威；同一 `(edge, query_id, 轮次)` 在一次原子存储事务内去重，不依赖内存锁；跨重启/清缓存/并发/重试/正反序重放不双记）；④两路共用受控 P、单点累计始终 ≤0.3（默认步长 0.05），U/A 不变；⑤原文片段不拆词，B 端只来自查询侧，无查询侧词返回 `no_query_terms` 且零写入；⑥不自动建沉淀节点。T10 复用实质卡作为词条时不改写该实质卡任何内容/来源/状态/revision（`source_refs_added=0`）。参数描述中旧的“暂定”措辞已删除，本版写入长期口径。
- **锚点治理（F3）**：分层容量默认 **256/16/8**（热可调），场景锚点不占三层容量、不被容量归档但计入日告警；降低默认/升级不清理存量；超限只走 `archive_lru`（零删除、可恢复）；`reject_new` 已停用、旧显式值兼容加载并归一 `archive_lru`、新写被拒；`anchor.create_rate_per_day` 默认 50，是**全库全种类 UTC 自然日告警阈值**，只追加 warning、不拒绝不拦新建，复用/恢复/补绑定不计；IDE/全局锚点由可信宿主身份在正常 `query_memory` 链自动创建且唯一（IDE 父=全局、session 父=场景），临时/非法身份跳过不报错；单热开关 `anchor.host_auto_create_enabled` 默认开，关闭只停新建不删已有。
- **体验**：默认 `search.related.max_iters` 固定 64（不派生、范围 1..200、热可调），带环/慢混合图默认应完成 L0 收敛；`residual` 仅最终 `degraded_level=L0` 且 `method=B` 时为数值，其余 `null`；超大/稠密慢混合图仍可能 `b_timeout` 降级到 L1–L3。空词壳不参与同名三选一、不排在实质卡前（在 `top_k` 截断前分层）；同标题仅有词壳时首次同名实质保存直接成功，并在同一原子提交中把同标题全部活动空词壳以可回溯替代关系退役（不删除）并重绑词条，失败全回滚；历史空壳脏数据规模未扫描、本版不自动清洗。写入错误保留 `E_CARD_GATE_BLOCKED`/`reason_code`/`findings`/`field`，新增 `details.issues[]`（code/path/必要时 index/allowed/expected/message）、`details.sub_reason`、`details.field`，message 指首因；证据缺失/非法与 `duplicate_decision` 各子因分因；入口不静默改写显式非法 evidence、不丢弃非法 decision；真实 `/mcp` 传输层保持严格输入 schema（类型错误先 `invalid_argument`，仅 path）；**兼容变更**：显式非数组 `evidence` 由 `evidence_missing` 改归 `evidence_invalid`（`not_an_array`，`path=evidence`）；仅 `evidence` 完全缺省才由 `source_refs` 生成 citation。helped 反馈账本/U/权重同事务一致，`g_t` 只累计实际生效 U；权重 before/after、饱和与 `not_effective_reasons` 等仅在响应回执内联（不写账本、不改 schema/回放/重算、不改 `g_t`/公式）；helped 后不保证单卡总分严格上升（种子自身/单出边归一化/竞争边再分配/饱和为合法正确行为）。
- 参数唯一源升级为 **1.2.0 / 238 键**全部 V1 生效（`inactive_keys=[]`）；`prompt.feedback.retry_max` 已接线可覆盖（restart 生效）；`edge.channel_step.*` 仅用于创建时信号与检索 P 增量。
- 维护工具 `maintenance_*` 的 op 枚举共 12 个值，但当前仅 5 类真实处理：`duplicates`、`duplicate_review`、`structural`、`rollback`、`history_backfill`；其余 7 类（`anchors`、`types`、`coretrieval`、`zombie_edges`、`evo`、`retitle`、`archive`）返回结构化错误，不伪成功、不半改库。
- 其他已知边界（继承）：真实 DSH E2E 与最终 Release 制品/干净 VM 首启回归以对应版本的隔离验证记录为准，本版文档不预写未验证的通过结论；首次会话提示在真实 DSH 头宿主（无界面）+ 本地脚本模型端点验证中，一次性通知进入请求对话存储（会话内 `role:"user"`、`source.kind:"plugin:dsh-knowu"` 的插件注入，不是用户发言）；不保证真实模型必定转达，也不保证人类 GUI 直接可见；设置页/斜杠命令不在本版。先前的真实 Web 未直接触发时间/结构/相关检索、负反馈静默/恢复、合并/拆分、维护 apply/rollback、`consolidate`、候选 reject（由独立后端/集成测试覆盖）；干净首启用本地 OpenAI 兼容桩验证链路（dev Web 另有真实模型会话）；候选确认两事务（跨进程不保证原子）；多指针出处未校验覆盖全文（当前单指针不受影响）；超过 8 个连续无标点 CJK 字符不抽词；默认模型首启较慢（约 20 分钟）、`.part` 曾 0B 停留、下载中 `model retry` 可能超时、`plugin-engine.json` 可能仍显示 warming、长句种子可能不注入；旧仓 10 张同标题归档候选保持挂起。完整限制见仓库 `README.md` 与 `docs/user-guide.md`。

## 工具命名与兼容（v5.0.0）

- 归档单条记忆的规范名是 `archive_memory`（旧名 `delete_memory` 已弃用，仅作兼容别名保留）。它执行的是可恢复归档（节点置为 `archived`，数据保留、非物理删除），流程要求先 `preview=true` 做只读预览并取得一次性 `confirm_token`，再携带 `confirm=true`、`confirm_token` 与 `confirmed_by=user:<id>` 执行；默认拒绝 Agent 直接执行。**确认边界**：`confirmed_by`/`confirm_token` 是模型可声明的语义字段与一次性流程令牌，不是宿主密码学验证，调用者仍可能是模型；真正确认依赖宿主对话。
- 恢复已归档节点的规范名是 `restore_memory`（旧名 `restore_card` 已弃用，仅作兼容别名保留）。
- 旧名 `delete_memory` / `restore_card` 调用仍可用，但 MCP 工具描述与返回中的 `deprecation` 字段会明确提示弃用并指向新名；新代码请使用新名。

## 模型获取与联网例外

KnowU 默认只在本机运行。记忆写入、检索、详情、反馈与注入的本机处理在 KnowU 自身完成，**KnowU 不把记忆内容、用户原文或查询上传外部服务器、无额外上报**；但记忆标题/正文被宿主选入上下文后会随宿主对话进入你正在使用的模型（若宿主模型是云端，模型提供方会收到该对话内容，属宿主通道，不归 KnowU 控制）。本版（v5.1.3）由 KnowU 发起的出网只有两类白名单例外（版本检查与自动升级已规划于 v5.4.0 的受控出网白名单 KU-PRD-C-6005，本版不包含、不发起相关外联）：

1. **嵌入模型下载（BAAI/bge-m3）**：只从配置的模型分发源白名单获取（`model.embedding.sources`，
   默认 `https://hf-mirror.com` → `https://modelscope.cn`（魔搭）→ `https://huggingface.co`，按顺序自动回退；
   ModelScope 使用清单声明的 `/models/.../resolve/master/...` 直链），并且**只请求
   `model_manifest.json` 清单内的 12 个文件，约 2.3GB（2,295,419,991 字节）**；每个文件按清单校验大小与
   SHA-256。请求不携带记忆内容、用户原文或查询，不带 Cookie/鉴权，也不做版本检查或自动升级（本版不含版本检查/自动升级；该能力已规划于 v5.4.0 的受控出网白名单 KU-PRD-C-6005，本版不启用、不发起相关外联）。
   模型不随 npm 包、wheel、便携运行时归档或数据集分发；上游模型卡与元数据标注 MIT，提供方/版权方 BAAI（北京智源人工智能研究院），详见根目录 `THIRD_PARTY_NOTICES.md`。v5.1.0 工作树候选包公网首启已验证（属 v5.1.0 历史证据，不等同于 v5.1.1 最终包重验）：默认 hf-mirror 下载约 21 分钟、12/12 校验并自动 `ready`（其余源未逐一实测）。
2. **V1 便携运行时首次引导**：只在首次安装时按清单先从 ModelScope（魔搭，国内）公开数据集下载运行时归档（仅第三方运行环境：Python 解释器与第三方依赖，26,824 个文件），失败后回退 GitHub Releases 资产，校验归档 SHA-256 与逐文件清单；KnowU 自己的 Python 引擎源码随插件包分发，首次启动时由插件同步到运行时目录的 `engine_src/`（插件升级后新引擎源码在下次引擎启动 / 重启 DSH 后生效，旧引擎运行中先复用现有进程，无需重下运行时），不碰记忆数据。公开分发与真实外网下载已验证（v5.1.0 工作树候选包/隔离环境，属 v5.1.0 历史证据，不等同于 v5.1.1 最终包重验）：首条真实 headless 会话消息在 runtime 尚未下载时即时回复、不被 bootstrap 阻塞，ModelScope `scMars` 主源 runtime 约 10 秒完成（270,011,845B、SHA-256 一致），模型约 21 分钟自动 `ready`（下载超过 5 分钟仍保持 `warming`）；v5.0.0 已发布清单仍是旧地址、回退 GitHub Release 保底源；网页停止按钮未直接实测（由 headless 真实会话与自动化 abort 覆盖；干净首启 Web 已直接点击停止 3 次，均为用户中止），候选包验证不等同于最终 Release 制品在干净 VM 实测。

复用宿主已有模型或已安装就绪的模型时不再下载。本版（v5.1.3）不包含版本检查与自动升级；版本检查/自动升级已规划于 v5.4.0 的受控出网白名单（KU-PRD-C-6005），不属于本版已启用能力。

### 首次运行联网提示

首次启动引擎时，KnowU 调用 `show_network_exception_notice()` 记录首启标记，并在首次
`memory_status` 调用的 additive 输出里返回一次 `network_notice` 字段（含 `notice_id`、`first_time: true`
与 `text` 说明）；后续调用不再重复下发。也可以随时用 `dsh-knowu-access model status` 查看联网说明与当前
模型状态。

### 查看下载进度

```powershell
$cli = Join-Path $env:DSH_PROFILE_DIR "node_modules\dsh-knowu\bin\dsh-knowu-access.mjs"
$env:ELECTRON_RUN_AS_NODE = "1"
& $env:DSH_NODE_EXECUTABLE $cli model status --json
```

返回模型状态、下载进度与自动下载开关：`state`（`absent` 未下载 / `warming` 下载与预热中 /
`ready` 已就绪 / `failed` 失败）、`warmup`、`model_ready`、`auto_download`、`verified_files`/`total_files`、
`bytes_verified`/`bytes_total`、`downloaded_bytes`、`reason_code`/`reason_message`、`retryable`、`updated_at`。
同样的信息也通过 MCP `memory_status` 的 additive `model` 字段返回（不需要新增工具）。

### 手动重试下载

```powershell
$cli = Join-Path $env:DSH_PROFILE_DIR "node_modules\dsh-knowu\bin\dsh-knowu-access.mjs"
$env:ELECTRON_RUN_AS_NODE = "1"
& $env:DSH_NODE_EXECUTABLE $cli model retry --json
```

手动触发/重试下载（即使自动下载已关闭也允许手动重试）。模型处于 `failed` 时可按 `reason_code` 排查
（如网络不可用、磁盘空间不足、校验失败）后重试；下载进行中会如实显示进度，不阻塞记忆写入与关键词检索。
该命令需要引擎正在运行；未运行时请先启动引擎。

### 关闭与重新开启自动下载

```powershell
$cli = Join-Path $env:DSH_PROFILE_DIR "node_modules\dsh-knowu\bin\dsh-knowu-access.mjs"
$env:ELECTRON_RUN_AS_NODE = "1"
& $env:DSH_NODE_EXECUTABLE $cli model auto-download off --json   # 关闭自动下载（持久化）
& $env:DSH_NODE_EXECUTABLE $cli model auto-download on --json    # 重新开启自动下载（持久化）
```

- 开关保存在模型状态目录（默认 `{plugin_dir}/runtime/.knowu-state/preferences.json`，可用
  `KNOWU_MODEL_INSTALL_ROOT` 覆盖）的 `auto_download` 字段；不是 M2 参数键，不改变默认来源门控。
- **关闭后**，之后的自动触发（`ensure_ready(manual=False)`）会直接返回 `auto_download_disabled`，
  **不发起任何下载请求**；需要时仍可用 `model retry` 手动下载。
- **关闭不影响已经就绪的推理**（`ready` 模型继续提供语义检索）；若模型尚未就绪，语义检索会降级为
  关键词检索，写入、关键词检索、详情、主动查询与反馈仍可用。重新开启后，下一次自动触发/手动重试可恢复下载。
- 引擎未运行时，`model auto-download on|off` 会直接写入上述 `preferences.json`，下次引擎启动即按新开关生效；
  `model status` 回退读取已持久化的状态文件快照。

### 相关安装与接入命令

`dsh-knowu-access` 是包内 CLI 名，**不在 PATH**；DSH 会话没有系统 Node 时 `.cmd` shim 也不可用。用 DSH 自带运行时直接执行已安装包内 `.mjs`：

```powershell
$cli = Join-Path $env:DSH_PROFILE_DIR "node_modules\dsh-knowu\bin\dsh-knowu-access.mjs"
if (-not (Test-Path $cli)) { throw "未找到已安装的 dsh-knowu CLI：$cli（先安装插件，或把 DSH_PROFILE_DIR 指向目标 profile）" }
$env:ELECTRON_RUN_AS_NODE = "1"
& $env:DSH_NODE_EXECUTABLE $cli apply --json      # 最小接入（写托管块；按需停用旧 hooks/竞争性 knowu MCP 条目，写前备份）
& $env:DSH_NODE_EXECUTABLE $cli rollback --json   # 首选：按 apply 收据撤销托管块/停用行/bundle 移除
& $env:DSH_NODE_EXECUTABLE $cli unapply --json    # 只移除托管块（不撤销 profile 改动）
& $env:DSH_NODE_EXECUTABLE $cli engine status --json  # 引擎 pid/port/health
& $env:DSH_NODE_EXECUTABLE $cli stop --json       # 校验 pid+port 后安全停止引擎
& $env:DSH_NODE_EXECUTABLE $cli selfcheck --hard-fail --json  # 四项自检（plugin_loaded / mcp_endpoint / memory_roundtrip / managed_block）
```

安装、首次启动、接入与回滚的完整说明见随包 `docs/install.md`（仓库内为 `docs/install.md`）；本手册重点说明
模型获取与联网例外，以及用户可发现的进度查看、手动重试与自动下载开关入口。

`selfcheck` 四项全 `ok` 才整体 `ok`；插件已安装并启用（profile + 运行态 `plugin_loaded`）不等于提示词已接入——`managed_block`
只读检查 `{DSH_HOME}/AGENTS.md` 中托管块存在、合法且与当前有效参数渲染结果一致（不要求 apply 收据，不创建/刷新/修复/写备份；
缺失/结构异常/过期/不可读分别报 `managed_block_missing`/`managed_block_malformed`/`managed_block_duplicate`/`managed_block_stale`/`prompt_file_unreadable` 并附 hint）。
