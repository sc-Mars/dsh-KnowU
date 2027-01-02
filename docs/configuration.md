# 配置说明

KnowU 的配置分为三层：外置应用配置、唯一参数源（M2 注册表）与外置参数覆盖文件。

## 1. 外置应用配置（app.json）

默认位置：`{DSH_HOME}\knowu\config\app.json`（由插件在启动引擎时生成）；独立运行引擎时可用
`python -m composition --config <app.json>` / `python -m composition.engine_server --config <app.json>` 指定。
样例见 `config/app.example.json`：

| 字段 | 含义 |
|---|---|
| `schema_version` | 固定 `1` |
| `data_root` | 数据根目录（记忆库、端口文件、连接状态等）；相对路径按配置文件所在目录解析 |
| `parameters_file` | 外置参数覆盖文件路径（相对 `data_root` 或独立路径） |
| `bank_file_name` | 记忆库文件名（默认 `main.knowu.db`，纯文件名，不含路径分隔符） |
| `bank_dir_pattern` | 场景库目录模板（默认 `banks/{bank_id}`，必须含 `{bank_id}`） |
| `archive_confirmation_ttl_seconds`（可选） | 归档确认 token 的有效期（秒，正数） |

## 2. 参数源与覆盖

- 唯一权威定义：`m2_memory_policy/parameters/registry.json`（237 个键，V1 生效 237，V1 不启用 0；含类型、默认值、约束、说明、重载性）。
- v5.1 口径：`wired=false` 仅剩 7 个 `engine.*` 预留键（`overridable=false`，`settings_list` 带 `wired:false`，`settings_set` 返回 `SETTINGS_READ_ONLY`）；其余键均已接线可读。`edge.channel_step.*` 仅用于创建时 `edge_signals` 与检索 P 增量的步长（不再作为 feedback tier 步长，T1–T4 用 `feedback.tier.*`）；`prompt.feedback.retry_max` 已接线可覆盖（`restart` 生效）；`mcp.tools.unwired.enabled=false` 控制剩余 12 个未接线占位工具默认不可见。
- 外置覆盖：默认 `{DSH_HOME}\knowu\config\parameters.json`，只写覆盖值，格式：
  ```json
  { "schema_version": 1, "overrides": { "inject.max_titles": 20 } }
  ```
  缺失/损坏/未知键/越界等情况按实现策略处理（拒绝未知键、按约束校验）；不在业务代码内写死默认值。
- 完整参数表见 [参数参考](reference/parameters.md)（由 `python -m scripts.generate_parameter_reference` 从注册表生成，勿手改）。
- 修改已开放的参数优先用 MCP `settings_list` / `settings_get` / `settings_set` / `settings_confirm` / `settings_reset`；写入前说明影响并取得显式确认。`note_taking.*` 全部为 `hot`，修改其他 `note_taking.*` 键时 `settings_*` 会自动递增 `note_taking.rule_version` 并写入覆盖文件；`dsh-knowu-access apply` 未设置 `KNOWU_PARAMETERS_FILE` 时也会读取默认的 `{pluginDir}/config/parameters.json`，使用同一参数源。正常运行时 DSH 插件会在启动/重载、新会话创建与已开会话下一轮开始时按需自动刷新托管块（见 §3.1）；托管块缺失时需显式 `apply`，结构异常（标记非法/多个托管块）时须按安装文档先备份再人工修复（自动刷新与 `apply` 都会拒绝写入并保留原字节）。

## 3. 常用参数与开关

| 键 | 默认 | 说明 |
|---|---|---|
| `model.embedding.sources` | `["https://hf-mirror.com", "https://modelscope.cn", "https://huggingface.co"]` | 模型下载来源白名单（默认按 hf-mirror → 魔搭 → huggingface 顺序自动回退；只请求清单内文件；ModelScope 的路径模板/分支由 `model_manifest.json` 的 `source_url_templates` / `source_revisions` 提供） |
| `model.embedding.disk_reserve_bytes` | `268435456`（256MB） | 运行时/模型下载前的磁盘预留 |
| `model.embedding.manifest_file` | `model_manifest.json` | 模型清单路径（相对包根） |
| `inject.visible_enabled` | `true` | 是否显示注入的标题候选 |
| `inject.max_titles` | `20` | 每轮注入标题上限 |
| `inject.source_allow` | `["user_direct", "user_confirmed"]` | 允许自动注入的来源类别 |
| `chat.list.preview_items` | `8` | 长清单默认展开条数（其余折叠，按 id 钻取） |
| `prompt.stable_core.max_chars` | `1600` | 稳定核心字符上限（按 Unicode 码点；Python MCP instructions 与 JS 托管块一致执行，超限截断并告警；默认渲染 1599 不触发） |
| `prompt.feedback.retry_max` | `1` | `memory_feedback` 失败重试次数（v5.1 已接线，可覆盖；`restart` 生效；0..3，默认 1 次重试且不阻塞主回答） |
| `selfcheck.rw_scene_id` | `knowu-selfcheck` | 自检读写探针专用场景（不得等于用户场景） |
| `access.lock.timeout_ms` | `5000` | 接入/运行时锁等待上限 |
| `engine.port.start` / `engine.port.end` | `8765` / `8790` | 引擎回环监听端口范围（以 M2 注册表为准；端口文件发现实际端口） |
| `engine.bind_host` | `127.0.0.1` | 引擎监听地址（固定回环） |
| `engine.wake_timeout_ms` | `30000` | 引擎启动/唤醒等待上限 |
| `search.result.top_k` | `30` | 检索结果默认返回条数（result top_k；显式正整数 `top_k` 可覆盖默认） |
| `search.result.max_top_k` | `500` | 显式 `top_k` 的可配置安全上限（超过明确报 `invalid_argument`，不静默截断；可外置调整） |
| `node.title.max_chars` | `32` | 标题硬上限（Unicode 码点）；「≤16 字」只是写作建议（软限，不校验） |
| `node.body.max_chars` | `500` | 节点正文硬上限（Unicode 码点）；超长拒绝并提示拆分，不静默截断 |

### 3.1 主动记笔记（`note_taking.*`，KU-PRD-C-6000）

主动记笔记规则段由单一参数源动态渲染，注入 MCP `instructions` 与 `{DSH_HOME}/AGENTS.md` 托管块。DSH 下修改 `note_taking.*` 后：引擎 MCP `instructions` 在下一次 `initialize` 时热重载更新；`AGENTS.md` 托管块由插件自动幂等刷新——插件启动/重载后异步刷新一次；下一次新 DSH 会话创建时（`agent/created`，会话就绪前）刷新；已开会话在下一轮用户输入开始（step 1）时微任务检查刷新（不阻塞当轮，step≥2 不触发；当轮是否已读旧块取决于宿主提示拼装时机，至少下一轮/下一会话可见）。仅当渲染内容相对现有托管块有变化时才写：写前备份、锁内原子替换；参数/内容未变时不写（字节稳定、无备份）；读取/渲染/锁失败时保留旧块并告警，不阻塞会话。自动刷新不会创建或修复缺失/结构异常的托管块——初始接入（缺失）仍需显式执行 `dsh-knowu-access apply`（用 DSH 自带 Node 调用包内 .mjs，见[安装与回滚](install.md) §4）；结构异常（标记非法/多个托管块）时自动刷新与 apply 都会拒绝写入并保留原字节，须按安装文档先备份再人工修复。插件已加载但提示词尚未接入时，下一轮真实用户输入（`agent/pre-step` step 1）会向本轮决策追加一次性 KnowU 插件通知（`role:"user"`、`source.kind:"plugin:dsh-knowu"` 的会话内注入，不是用户发言；在真实 DSH 头宿主（无界面）+ 本地脚本模型端点验证中，一次性通知进入请求对话存储；不保证真实模型必定转达，也不保证人类 GUI 直接可见；设置页/斜杠命令不在本版）：缺块要求模型用白话告诉用户「还差一步提示词接入」、说明影响并先征得明确同意，才按安装文档用 DSH 自带 Node 执行已安装包内 `bin/dsh-knowu-access.mjs` 的 `apply`（`dsh-knowu-access` 不在 PATH；写前自动备份、块外文本逐字保留）；结构异常只告知自动刷新与 apply 都会拒绝写入并保留原字节、需备份后人工修复（不会建议直接运行 apply）；`stale`（selfcheck 报 `managed_block_stale`）与 `prompt_file_unreadable` 不发提示（分别由边界刷新/selfcheck 报告），且提示不依赖记忆注入命中、工作区解析或引擎就绪。同一 `data_root`×缺失周期×`notice_id`（`prompt_block_missing_v1`/`prompt_block_abnormal_v1`）只提示一次，状态原子写入 `{data_root}/connect/prompt-block-notice.json`（`schema_version=1`，`notices` 以 `notice_id` 为键记录 `state: delivered|declined`、`reason_code`、`updated_at`，投递记录可带 `session_id`）；仅在消息确实追加进本轮决策后写 `delivered`，标记写失败本进程仍至多提示一次且不影响会话；真实成功 `apply`（含 `unchanged`）或刷新读到已存在且合法块清除/复位（再次缺失是新周期）；真实成功 `unapply`（含本就无块时显式执行）与完整成功 `rollback` 写 `declined` 并不再提示；`--dry-run`、失败或部分失败不写，`runApply --dry-run` 不清标记。`selfcheck` 的 `managed_block` 只读检查 `{DSH_HOME}/AGENTS.md`（托管块存在、合法且与当前有效参数一致；不创建/刷新/修复/写备份，不要求 apply 收据），四项全 `ok` 才整体 `ok`。引擎侧规则渲染失败降级为内置安全默认并告警。`enabled=false` 时不注入规则段，模型声明的主动写入返回 `E_NOTE_TAKING_DISABLED`，用户明示保存（模型声明 `user_direct`/`user_confirmed`）仍正常；来源是模型声明字段而非宿主认证，不能把 `enabled=false` 当作协议层阻断全部写入。危险设置键的一次性 `confirm_token` 是同一调用者通过 `settings_confirm` 完成的流程令牌，不是宿主审批/真人认证。

| 键 | 默认 | 说明 |
|---|---|---|
| `note_taking.enabled` | `true` | 主动写入开关（非协议层硬阻断）；关闭 = 不注入主动记规则段、模型声明的主动写入返回拒绝；`source` 为模型声明字段，不是宿主认证，模型仍可声明 `user_direct` 绕过主动开关/限流（凭据拒绝与来源格式闸门仍在）；规则/参数无需改代码即可回滚 |
| `note_taking.proactivity` | `balanced` | `low`/`balanced`/`high`：改变规则文案并按 `min_confidence` 收紧（>=0.8）/放宽（<=0.4）有效置信门槛 |
| `note_taking.trigger_mode` | `implicit_and_explicit` | `explicit_only` 时仅用户明确要求/采纳才写入，agent 主动写入被拒（`E_NOTE_TAKING_TRIGGER_MODE`） |
| `note_taking.scope` | 七类全集 | `preferences,rules,facts,decisions,pitfalls,task_context,feedback` 非空唯一子集；渲染到规则段并在提供 `note_scope` 时校验 |
| `note_taking.min_confidence` | `0.6` | 0..1；主动写入提供 `confidence` 时按有效阈值校验 |
| `note_taking.require_source` | `true` | 主动写入必须带可解析 source_ref/证据；false 仅对 agent 主动写入放宽（落库为显式 `knowu:unsourced` 标记），用户明示保存仍按写入闸门（source 为模型声明字段，非宿主认证） |
| `note_taking.max_writes_per_turn` | `3` | 每个会话每轮成功主动写入上限（1..100）；按可信 caller 的 `session_id`+`turn_id` 计数，缺 `turn_id` 时落在会话内未分轮桶；用户明示保存不计入（设计意图；source 为模型声明字段，非宿主认证） |
| `note_taking.max_writes_per_session` | `20` | 每个会话成功主动写入上限（1..500）；引擎重启后内存计数清零 |
| `note_taking.default_retention` | `long_term` | `long_term`/`session` 保留口径指引（`task_context` 可标 `session`）；本版（v5.1.3）不实施自动过期删除 |
| `note_taking.sensitive_capture` | `deny` | 仅支持 `deny`：常见密码/令牌/私钥/密钥/凭据模式尽力检测并拒绝落库（非完整 DLP，用户明示保存命中模式也拒绝）；请勿写入高敏信息 |
| `note_taking.rule_version` | `1` | 规则版本整数；经 `settings_*` 修改其他 `note_taking.*` 时自动递增；`settings_reset` 回退默认/上一值也会递增 |
| `note_taking.prompt_template_version` | `note-rules-v1` | 模板版本字符串，随 CT-03 模板变更更新；渲染进规则版本行 |

运行时门禁错误均以 MCP `invalid_argument` 返回并在 `details.engine_code` 携带 `E_NOTE_TAKING_*`（含 `reason_code` 与限流 scope/used/limit/hint）；用户明示保存（`source=user_direct` 或 `user_confirmed`）不计入限流、不受 `enabled`/`trigger_mode` 拒绝（这是设计意图；`source` 为模型声明字段，不是宿主认证，模型可声明 `user_direct` 绕过主动开关/限流，不是协议层强制），但凭据/高敏检测与既有写入闸门仍生效。自动提醒检索种子为**最新一条用户消息**（DSH 插件 `agent/pre-step` 的 `latestUserText`），不再使用时间线任务计划/任务名/下一步描述。

> 模型源默认顺序为 `hf-mirror.com` → `modelscope.cn`（魔搭）→ `huggingface.co`，按序自动回退；v5.1.0 工作树候选包无缓存公网首启中默认 hf-mirror 实际下载约 21 分钟、12/12 校验并自动 `ready`（属 v5.1.0 历史证据，不等同于 v5.1.1 最终包重验）；其余模型源、CDN 重定向与魔搭直链未逐一实测。
>
> 运行时下载源由 `config/runtime_manifest.json` 的 `targets.win-x64.archive.urls`（主源：ModelScope 公开数据集）与
> `archive.mirrors`（保底：GitHub Releases 资产）声明，下载请求带 `User-Agent: dsh-knowu/5.1.3`，并校验归档 SHA-256 与逐文件清单；
> ModelScope 运行时数据集 `scMars/knowu-runtime` 已上传（匿名 resolve 地址可下载）；v5.0.1 的 runtime manifest 主源已修正为 `scMars`（v5.0.0 已发布清单仍是旧地址，首次运行时会回退 GitHub Release 保底源）。v5.1.0 工作树候选包已在隔离环境完成无缓存公网首启：主源 runtime 约 10 秒完成（270,011,845B、SHA-256 一致），模型约 21 分钟、下载超过 5 分钟预热阈值仍保持 `warming` 并完成后自动 `ready`；网页界面“下载中发送+停止按钮”未直接实测（下载中首条消息由 headless 真实会话覆盖；干净首启 Web 已直接点击停止 3 次，并由自动化覆盖 abort），候选包/隔离环境验证不等同于最终 Release 制品在干净 VM 实测。
>
> 运行时归档（`knowu-runtime-5.0.0-win-x64.zip`）**只包含第三方运行环境**（嵌入式 Python 3.11.9 与第三方依赖，
> 26,824 个文件，版本目录名后缀 `-2`），不含 KnowU 源码。KnowU 的 Python 引擎源码随 `dsh-knowu` 插件包分发，
> 首次启动时由插件同步到 `<runtime>/<runtime-version>/engine_src/`；`engine_src/.knowu-engine-src.json` 记录摘要，
> 一致时跳过，插件升级导致源码变化时会在下次引擎启动 / 重启 DSH 后自动覆盖更新。

其余键（`node.*`、`edge.*`、`gate.*`、`write.*`、`dedupe.*`、`storage.*`、`reference.*`、`feedback.*`、`mcp.tools.*`、
`paths.*`、`selfcheck.*` 等）见[参数参考](reference/parameters.md)。

## 4. 环境变量

| 变量 | 作用 |
|---|---|
| `DSH_HOME` | DSH 主目录（默认 `%USERPROFILE%\.dsh`）；KnowU 运行期目录默认 `{DSH_HOME}\knowu` |
| `KNOWU_HOME` | 参与推导默认 `~/.dsh` 的主目录（未设 `DSH_HOME` 时生效） |
| `KNOWU_PLUGIN_DIR` | 整体覆盖 KnowU 运行期根目录（默认 `{DSH_HOME}\knowu`） |
| `KNOWU_DATA_ROOT` | 覆盖数据根目录（默认 `<pluginDir>\data`） |
| `KNOWU_MODEL_INSTALL_ROOT` | 覆盖模型/状态安装根目录（默认 `<pluginDir>\runtime`） |
| `KNOWU_MODEL_MANIFEST` | 覆盖模型清单路径（默认包内 `model_manifest.json`） |
| `KNOWU_PARAMETERS_FILE` | 统一覆盖外置参数覆盖文件路径：插件 JS、CLI、自检与 Python 引擎/设置通道均优先读取该文件（未设置时引擎用 app.json 的 `parameters_file`，插件/CLI 用 `{pluginDir}/config/parameters.json`） |
| `KNOWU_PORT_FILE` | 覆盖引擎端口文件路径 |
| `KNOWU_DSH_SERVER_SESSION` | 插件/代理共享的服务端会话标识（用于曝光归因） |
| `KNOWU_USER_SCENE_ID` | 声明用户场景名（自检探针冲突保护） |
| `KNOWU_SELFCHECK_WORKSPACE` | 覆盖自检读写探针工作区（必须是已存在的非临时绝对目录；默认数据目录 `connect/scenes/<rw_scene_id>`） |
| `KNOWU_CALLER_AGENT` / `KNOWU_CALLER_SESSION` | 仅用于非 DSH 的 stdio 代理宿主适配器：声明本次代理进程所属的可信调用者身份 |
| `KNOWU_CALLER_WORKSPACES` / `KNOWU_CALLER_WORKSPACE` / `KNOWU_CALLER_CURRENT_WORKSPACE` | 仅用于非 DSH 的 stdio 代理宿主适配器：JSON 数组形式的可信工作区根路径（或单个工作区）、当前会话工作区；未配置时场景类工具返回 `E_SCENE_UNRESOLVED`，不回落默认场景 |

## 5. 模型自动下载开关

`auto_download` 不是 M2 参数键，由 `dsh-knowu-access model auto-download on|off --json` 写入
`<pluginDir>\runtime\.knowu-state\preferences.json`；关闭后自动触发直接返回 `auto_download_disabled`，
不影响已就绪模型推理，`model retry` 仍可手动下载。
