# 架构概览

KnowU v5.1.3 是本地优先的个人记忆与知识服务：一个 DSH 插件（含随包分发的 Python 引擎源码）+ 一个本机 Python 引擎 + 一个仅含第三方运行环境的便携运行时。
KnowU 自身只在本机存储与回环通信、无额外上报；由 KnowU 发起的出网只有模型下载与首次运行时下载（白名单）。但记忆标题/正文被宿主 Agent 选入上下文后会随宿主对话进入所配置模型（若为云端模型，模型提供方会收到，属宿主通道，KnowU 不能控制宿主传输）。

## 1. 分层与组件

```
DSH Host
  ├─ plugin/ (index.mjs：托管提示块、每轮注入后缀、引擎确保、宿主工具桥)
  │    ├─ 宿主工具 mcp__knowu__* ──> 本机回环 HTTP /mcp（随调用携带可信 session/工作区上下文）
  │    └─ agent/pre-step 标题注入（最新一条用户消息为种子）
  ├─ bin/knowu-mcp.mjs (MCP stdio 代理，供其他 MCP 宿主) ──> 本机回环 HTTP /mcp
  └─ bin/dsh-knowu-access.mjs (apply / rollback / unapply / selfcheck / stop / engine status / model)

Python 引擎 (composition.engine_server)
  ├─ m4_channels_hosts   回环 HTTP、MCP 分发、协议、代理、自检、门面
  ├─ m2_memory_policy    唯一参数源、注入策略、写入策略、检索策略
  ├─ m1_memory_core      节点/边/场景存储、检索、嵌入端口、稳定词汇
  ├─ m3_data_governance  归档/恢复、迁移与对账
  ├─ m5_platform         模型/运行时下载与校验、模型生命周期、运行时监督
  ├─ m6_experience       V1 仅边界占位（无产品代码）
  ├─ common              L0 共享基础值对象与异常
  └─ composition         唯一组合根（配置加载、构造、生命周期、诊断）
```

依赖方向：`common` ← `m1` ← `m2` ← `m3` → `m4`/`m5` ← `composition`；插件 JS 侧只通过 CLI、回环 HTTP 与
`plugin/lib/engine-client.mjs` 和引擎交互。业务模块之间通过公共入口导入（`__init__.py`），不跨模块引用私有符号。

## 2. 主要数据流

1. **注入**：DSH 每轮在 `agent/pre-step`（step 1）取**最新一条用户消息**作为检索种子 → 插件调用引擎 `/internal/retrieval/query`（与 MCP `query_memory` 同一检索/曝光管线；携带会话工作区作为可信上下文，按工作区规范路径自动匹配/创建场景）
   → 引擎登记曝光并返回 `query_id` → 插件按**注入来源门控**（默认 `inject.source_allow=["user_direct","user_confirmed"]`，排除锚点）、分数排序、标题预算与去重选择候选，渲染 `短id｜标题｜来源类别` + `rcpt` 注入上下文；**不注入正文**，模型按 id 用 `read_memory` 钻取正文。自动注入只读，不新增/改写节点。
2. **写入**：`save_memory` / `update_memory` → M2 写入门禁（来源校验、查重、证据、策略、`note_taking.*` 主动记笔记门禁与敏感内容拒绝；用户明示保存绕过主动开关/限流但不绕过凭据拒绝——这是设计意图，`source`/`confirmed_by` 为模型声明字段、非宿主认证，模型可声明 `user_direct` 绕过，不是协议层强制）→ M1 存储事务写入节点/边/事件账本。
   - 单一参数源：`m2_memory_policy/parameters/registry.json`（`note_taking.*` 12 键，全部 hot/overridable）。
   - 规则渲染器：`m4_channels_hosts/mcp/note_rules.py`（Python）与由 CT-03 同源生成的 `plugin/generated/stable-core.mjs`（JS），从参数源渲染「主动记笔记」规则段（确定性、字节稳定、带 `rule_version`/`prompt_template_version` 行；渲染失败降级安全默认并告警；`enabled=false` 省略该段）。
   - 动态注入与生效时机：MCP `instructions`（`ToolCatalog.instructions()` 每次读取当前 `ParameterStore`）在下一次 `initialize` 时热重载更新；`AGENTS.md` 托管块由 DSH 插件自动刷新（`plugin/lib/managed-block-refresh.mjs`，由 `index.mjs` 挂接）——插件启动/重载后异步刷新一次；下一次新 DSH 会话创建时（`agent/created`，会话就绪前）刷新；已开会话在下一轮用户输入开始（step 1）时微任务检查刷新（不阻塞当轮，step≥2 不触发；当轮是否已读旧块取决于宿主提示拼装时机，至少下一轮/下一会话可见）。仅当渲染内容相对现有托管块有变化时才写：写前备份、锁内原子替换；参数/内容未变时不写（字节稳定、无备份）；读取/渲染/锁失败时保留旧块并告警，不阻塞会话。自动刷新不会创建或修复缺失/结构异常的托管块——初始接入（缺失）仍需显式执行 `dsh-knowu-access apply`；结构异常（标记非法/多个托管块）时自动刷新与 apply 都会拒绝写入并保留原字节，须按安装文档先备份再人工修复。首次会话提示：插件已加载但提示词尚未接入时，下一轮真实用户输入（`agent/pre-step` step 1）向本轮决策追加一次性 KnowU 插件通知（`role:"user"`、`source.kind:"plugin:dsh-knowu"` 会话内注入，不是用户发言；在真实 DSH 头宿主（无界面）+ 本地脚本模型端点验证中，一次性通知进入请求对话存储；不保证真实模型必定转达，也不保证人类 GUI 直接可见；设置页/斜杠命令不在本版）：缺块要求模型用白话告知用户「还差一步提示词接入」并先征得明确同意，才按安装文档用 DSH 自带 Node 执行包内 `bin/dsh-knowu-access.mjs` 的 `apply`（`dsh-knowu-access` 不在 PATH；写前自动备份、块外文本逐字保留）；结构异常只告知自动刷新与 apply 都会拒绝写入并保留原字节、需备份后人工修复（不会建议直接运行 apply）；`stale`（selfcheck 报 `managed_block_stale`）与 `prompt_file_unreadable` 不发提示（分别由边界刷新/selfcheck 报告），且提示不依赖记忆注入命中、工作区解析或引擎就绪。提示与 selfcheck 共用 `plugin/lib/managed-block.mjs` 的只读分类；同一 `data_root`×缺失周期×`notice_id`（`prompt_block_missing_v1`/`prompt_block_abnormal_v1`）只提示一次，状态原子写入 `{data_root}/connect/prompt-block-notice.json`（`schema_version=1`，记录 `state: delivered|declined`、`reason_code`、`updated_at`，投递记录可带 `session_id`）；仅在消息追加进本轮决策后写 `delivered`，标记写失败本进程仍至多提示一次；真实成功 `apply`（含 `unchanged`）或刷新看到合法块清除/复位，真实成功 `unapply`（含无块时显式执行）与完整成功 `rollback` 写 `declined`，`--dry-run`/失败/部分失败不写，`runApply --dry-run` 不清标记。`settings_*` 修改其他 `note_taking.*` 自动递增 `rule_version`。
3. **检索**：`query_memory`（v5.1.2 支持关键词/语义/时间/结构四类召回与相关边阻尼扩散、替代边链式检索、多路种子独立超时与场景软路由；默认最多 30 条；`include_content=false` 时 `content` 为简单档简短预览（按 `search.snippet.head_chars/tail_chars` 首尾截取，正文长度不超过两者之和时预览即全文，不保证不下发全文；不默认强制下发完整正文）；两档返回：简单档预览 + 按 id 取完整正文/参考原文；`include_low_weight=true` 返回低权/静默 related 边审计）。默认 `search.related.max_iters=64` 固定不派生（范围 1..200、热可调），带环/慢混合图在默认上限与时间片内完成 L0 带重启阻尼扩散；`retrieval.assoc` 暴露 `iterations`/`converged`/`stop_reason`/`residual`，`residual` 仅在最终 `degraded_level=L0` 且 `method=B` 时为该次实际 `max_delta`，A/seed 与 L1–L3（含 B 后转 A）为 `null`；超大/稠密慢混合图仍可能 `b_timeout` 降级并如实报告。空词壳（正文归一化为空且来源为检索事件的 active 非锚点普通节点）不参与同名三选一，排序时所有实质卡排在所有词壳之前、在 `top_k` 截断前完成分层，仅词壳命中时仍可返回。
4. **反馈**：`memory_feedback` 按 `rcpt`/`query_id` 归因到本轮曝光，更新边/通道权重。
5. **治理**：归档/恢复（`archive_memory`，旧名 `delete_memory` 仅作 deprecated 兼容别名；`restore_memory`，旧名 `restore_card`；preview → 一次性 confirm token → 调用者按确认流程执行 → 审计；`confirmed_by` 是模型声明的语义字段，不是宿主认证）、迁移（单事务、校验和、备份/回滚）、导入导出。
6. **修订与替代**：`update_memory` 原地修订同一节点（id 不变、revision 递增；默认旧正文不留可检索版本，审计仅记操作 id/actor/时间/before-after sha256/revision，`update.keep_previous_body=true` 时旧正文只写审计日志仍不参与检索/注入）；纠正/否定/过时用 `save_memory` 新建节点 + `duplicate_decision.action=supersede` 创建旧→新替代边，旧节点不删除、可回溯（KU-PRD-C-6002）。

## 3. 运行期布局与安全边界

- 单实例：同一 `data_root` 用启动锁与端口文件保证只拉起一个引擎；插件先探测复用健康引擎。
- 回环隔离：内部 HTTP 只绑定 `127.0.0.1`（可选 `::1`）；`/internal/*` 路由需外置随机 token（`data_root/internal_token`）；`/mcp` 的 `initialize`/`tools/list`/`ping` 可匿名发现，但每个 `tools/call` 必须携带有效的 `x-knowu-internal`（401 否则拒绝），`settings_*` 等非场景工具还要求可信宿主 caller 上下文（否则 `E_SCENE_UNRESOLVED`）。
- 凭据与密钥不入日志、响应或 URL query；KnowU 自身只在本机存储与回环通信、无额外上报，但记忆进入宿主模型上下文后随宿主对话传输（属宿主通道）。
- 数据目录：`{DSH_HOME}\knowu\data`；配置：`{DSH_HOME}\knowu\config`；运行时/模型：`{DSH_HOME}\knowu\runtime`。
  运行时归档只含第三方运行环境（嵌入式 Python 与第三方依赖）；`<runtime>/<version>/engine_src/` 由插件在启动前
  从包内引擎源码同步（`plugin/lib/engine-sync.mjs`，marker 命中跳过，源码变化时整体覆盖）。

## 4. 插件侧

- `cordis.patch.yml`：只声明 Host 插件行 `dsh-knowu`。插件加载后由 `plugin/lib/tool-bridge.mjs` 把引擎 MCP 工具目录
  注册为 DSH 宿主工具（`mcp__knowu__*`），每次调用经 `plugin/lib/caller-context.mjs` 携带宿主可信的
  session/工作区上下文；不再通过 profile 挂 `knowu-mcp` stdio 客户端。`bin/knowu-mcp.mjs` 保留给其他 MCP 宿主
  （通过 `KNOWU_CALLER_*` 环境变量配置可信上下文）。
- `plugin/lib/managed-block.mjs`：字节级托管块算法（块外字节保留、备份、原子替换、锁）与只读分类 `classifyManagedBlock(buf, params)` / `inspectManagedBlockFile(targetPath, params)`（返回 `status`/`reason_code`/`hint`/期望与实际哈希等；`status` 为 `ok`/`missing`/`malformed`/`duplicate`/`stale`/`unreadable`，不写文件）；托管块正文由 `renderManagedBlock(params)` 按当前 `note_taking.*` 参数动态渲染，参数不变时 `apply` 幂等不重写。插件在启动/重载、新会话创建与已开会话下一轮开始时经 `plugin/lib/managed-block-refresh.mjs` 幂等自动刷新既有合法托管块（写前备份、锁内原子替换、内容未变不写、失败保留旧块并告警；不创建/修复缺失或结构异常块）；刷新/自检/提示共用同一只读分类。`plugin/lib/prompt-block-notice.mjs` 负责首次会话提示的 `notice_id`/状态文件（`{data_root}/connect/prompt-block-notice.json`，`schema_version=1`，`state: delivered|declined`）与 `access.mjs` 的成功 apply/unapply/rollback 状态联动。`plugin/lib/selfcheck.mjs` 追加第 4 项只读 `managed_block`（不要求 apply 收据、不创建/刷新/修复/写备份），四项全 `ok` 才整体 `ok`；已安装但未接入时整体 `degraded`，`--hard-fail` 由 0→1，退出码其余不变。
- `plugin/lib/host-config.mjs` / `access.mjs`：最小接入编排（备份 → 托管块 → profile 最小覆盖 → 写后校验）。
- `plugin/lib/host-identity.mjs` / `caller-context.mjs`：DSH 插件把受信任的调用者上下文（session、工作区根路径、宿主身份等）随工具调用/内部检索传给引擎；IDE 锚点作用域键来自当前 profile 的稳定宿主标识（不使用 PID/端口/session/agent/workspace/窗口名/客户端自报版本），全局锚点键固定 `global`。
- `plugin/lib/originals-config.mjs` / `host-originals.mjs` / `originals-indexer.mjs`：DSH 会话原文日志的插件侧配置与索引器。宿主插件配置字段 `dshSourceLogEnabled`（volatile、默认 true）持久化到当前 DSH profile；旧 `capture.log_layer` 仅作旧显式关闭迁移输入（只读、不写旧参数文件），迁移/读取失败或无法判定时闭闸；关闭提交后立即停新采集/索引、清待办并丢弃在途迟到结果。索引器只读 DSH 会话中用户本人、以 append 方式提交的原文块（排除助手/工具/系统/注入与 surface replace 的 model-only 副本），异步、有界、幂等，维护可重建派生索引与 checkpoint。
- `plugin/client/log-layer-settings.mjs`：DSH 插件设置页的原文日志开关客户端（原生 `role=switch` button，可键盘操作/读屏；共享 configForms mirror，不乐观显示成功，失败/冲突/断连回退宿主最新值并就地报错）；文案在 `locale/zh-CN.json` / `locale/en.json` 与客户端内逐字一致。
- `plugin/lib/runtime-bootstrap.mjs`：便携运行时首次引导（磁盘预检、下载、SHA-256/成员清单/逐文件校验、暂存、原子改名、损坏隔离）。
- `plugin/lib/engine-client.mjs`：健康探测 + 单实例启动/复用；运行时就绪后、启动引擎前调用 `plugin/lib/engine-sync.mjs`
  把随包引擎源码（`common`、`composition`、`m1_memory_core`–`m6_experience`）同步到 `<runtime>/<version>/engine_src/`。
- `plugin/generated/`：由 `spec/ct03_prompt_block.json` 与 M2 注册表生成的同源模块（`node scripts/generate_plugin_generated.mjs`）。

## 4.1 v5.1.2 增量能力（数据流与边界）

- **原文日志层**：DSH 设置页开关（`dshSourceLogEnabled`）→ 插件 `originals-config` 解析分层显式值/旧键迁移与 fail-closed 闸门 → `originals-indexer` 异步读取 DSH 会话存储（仅用户 append 原文，排除 assistant/tool/system/injected 与 surface replace 的 model-only 副本）→ 经 3 条日志层内部路由（status/sync/purge-session）写入引擎侧可重建派生索引（`m1_memory_core/retrieval/log_reference_index.py`、`log_search.py`）；原文全文不落 KnowU 库，指针含 host/session/turn/offset（Unicode 码点）/sha256（精确切片 UTF-8 字节），`log_search` 回读时校验完整性，失败不给伪造正文。`source_layer=memory|log|all` 分层检索、memory-first 去重、查询只读（不签 `query_id`/不写曝光/不连 P/不抽词/不自动建节点）；只使用本机回环与随机凭据，不记录原文/查询文本到日志。
- **概念升格**：唯一显式受控入口 `promote_concept`（`m4_channels_hosts/engine/concept_tools.py` → `m2_memory_policy/concepts/service.py`），不改写普通节点属性；默认 `concept.promote_edge_type=related`、`concept.promote_min_refs` 2..20；快照式源卡集（`node → op(source_node_ids) → P`）可自愈，规则型 P 走统一受控 P 入口、每对每操作至多一次、单边累计 ≤0.3、不伪造 U/A；保存/写后钩子/后台/定期反思不触发。
- **抽词回写与原文片段 P（F2/M-160）**：T10 词回写默认开且首轮运行；原文片段路线首轮/简单档不连 P，仅完整档/钻取可连 A—B；两路共用受控 P 上限与饱和步长（单点累计 ≤0.3），以持久边账本做同轮去重（`query_id` + 轮次标识，跨重启/清缓存/并发成立）；原文片段不拆词、不自动建沉淀节点、无查询侧词时 `no_query_terms`。T10 复用实质卡作为词条时只更新词条绑定与既有 P 边，不改写实质卡内容/来源/状态/revision（`source_refs_added=0`）。
- **锚点治理与自动创建**：`m2_memory_policy/anchor_policy.py` 默认容量会话 256 / IDE 16 / 全局 8（热可调）；场景锚点不占三层容量但计入全库 UTC 日告警（`anchor.create_rate_per_day` 默认 50，只追加 warning、不拒绝新建）；唯一超限策略 `archive_lru`（零删除、可恢复），旧 `reject_new` 仅迁移输入（内存归一 + 门禁通过后的持久迁移）；结构边自动维护含 session→scene 与 ide→global（程序证据、不写 U/A/P 或快照通道权重）；`anchor.host_auto_create_enabled` 默认开，只在正常 `query_memory` 链且宿主身份可信时自动 ensure IDE/全局锚点。
- **写入诊断与 helped 可观测**：写门禁错误信封在保留 `E_CARD_GATE_BLOCKED`/`reason_code`/`findings`/`field` 基础上新增 `details.issues[]`/`details.sub_reason`/`details.field`，`message` 指首因；真实 `/mcp` 传输层保持严格输入 schema（类型错误先 `invalid_argument`，仅 `path`），gate 级分因走 handler/gate；显式非数组 `evidence` 由 `evidence_missing` 改归 `evidence_invalid`（已披露兼容变更）。helped 反馈在账本、U 通道与按既有公式重算权重同事务一致更新，`g_t` 只累计实际生效 U；权重 before/after、`weight_saturated`/`not_effective_reasons`/`channel_deltas[]` 仅在响应回执内联，不写入账本、不改权重公式/cap。
- **工具与参数面**：v5.1.3 当前 MCP 工具 45 个契约名（默认 33 可见：29 规范 + 4 别名；12 个未接线占位默认隐藏）、唯一参数源 1.2.0 / 238 键；随包引擎源文件 236 个。CT-1/CT-2/stable-core/参数参考/插件生成物/运行时接口附录由同一集成重生成并校验同源。

## 5. 白话澄清（对应实现）

- **保留旧版可回溯**：仅指替代路径（`save_memory` + `duplicate_decision.action=supersede` 建旧→新替代边；旧节点归档/派生 `superseded`、不删除、正文与来源可回溯；`m2_memory_policy/write/service.py::save`）。它不是自动注入做的事。
- **原地覆盖（原地修订）**：`update_memory` 同一节点 id、revision+1；默认旧正文不保留为可检索版本或独立节点，只追加审计（before/after sha256、revision 等）；`update.keep_previous_body` 默认 false，开启也只写仅审计可读历史、不进检索/注入（KU-PRD-C-6002）。自动注入只读检索结果，不产生新内容，因此不存在「注入保存了旧版/覆盖了新版」。
- **来源过滤（来源门控）**：自动注入按 `inject.source_allow` 过滤候选（默认 `user_direct`/`user_confirmed`）；`agent_inferred`（含旧 `model_save`）与 `external_import` 标 `source_category` 但不自动注入，仍可被 `query_memory` 主动查询。依据 KU-PRD-C-5701、`m2_memory_policy/injection/selection.py`、`plugin/lib/injection.mjs::selectInjectable`。
- **不注入正文**：自动注入块只有 `短id｜标题｜来源类别｜rcpt`（+可选身份行），严格不含正文或摘要；正文由模型按 id 调 `read_memory` 取。`query_memory` 默认返回标题与简单档简短预览（正文长度不超过 `head+tail`、默认 160 码点时预览即全文，不保证不下发全文；不默认强制下发完整正文）。依据 KU-PRD-C-5769、KU-PRD-C-6003、KU-PRD-C-5753、`plugin/lib/injection.mjs::renderInjectionBlock`。
- **新装场景与自动注入**：插件以会话工作区路径为可信上下文，引擎按规范化绝对路径自动匹配/创建场景（KU-PRD-C-6001；`m4_channels_hosts/mcp/scenes.py`、`engine/facade.py::ensure_scene`），因此新工作区首次调用即可读写/注入，无需先 `list_scenes`。边界：拿不到可信上下文/路径不可解析/临时目录返回 `E_SCENE_UNRESOLVED`（多工作区无唯一当前工作区写操作返回 `E_SCENE_AMBIGUOUS`），不回落默认场景；自动注入路径遇到 `E_SCENE_*` 或引擎未就绪时按设计静默跳过该步，显式工具调用才暴露对应错误；`agent/pre-step` 不再等待冷启动的运行时下载/解压/引擎拉起，注入阶段最多等待约 2 秒且随宿主 `signal` 取消，超时/取消只跳过该步注入（可见注入的会话去重与注入计数 `injected` 延后到该步真正接受结果后才提交，超时/取消的晚到响应不写这些状态，下一轮仍可注入；`visible_enabled=false` 的隐藏模式不注入标题，其会话摘要的来源门控/去重跳过计数仍在查询返回时更新，不受该延后影响）。该 hook 自身的注入等待之外仍需 `await next()`（耗时由宿主/其他 pre-step hook 决定）；step 1 托管块刷新为同步执行、锁等待上限 500ms；后台引导的文件锁（`acquireLock`/`Atomics.wait`）在锁竞争时单次同步等待最多 `access.lock.timeout_ms`（默认 5s），极端并发下主线程可能短暂停顿，单实例首装不触发。冷启动时宿主工具注册是异步的，可能在首步前仍在完成（`index.mjs` 的 `toolBridge.ensureRegistered`）。
- **停用竞争 MCP 条目**：`dsh-knowu-access apply` 在 profile `cordis.patch.yml` 中识别竞争性 `knowu` MCP 行（`serverName: knowu` / `name: @local/knowu-mcp`）与旧 hooks 行，只追加 `disabled: true` 覆盖；patch 仅声明竞争 `knowu` MCP 的旧 bundle 从 `dsh.profile.bundles` 移除加载项（依赖/包/代码保留），写前生成 `.bak_knowu_<ts>` 备份，歧义时 fail-closed 零写入（`plugin/lib/host-config.mjs` 的 `planProfileConfig`）。
- **用户确认/来源字段的已知边界**：`source=user_direct`/`user_confirmed`、`confirmed_by=user:<id>`、`user_confirmed` 事件证据都是模型调用时可声明的语义字段，不是宿主密码学验证；危险操作（归档、settings 危险键等）保留 preview + 一次性 token + 调用者确认步骤，但调用者可能是模型；真正的用户确认依赖宿主对话。凭据检测仅按常见模式尽力拒绝，不是完整 DLP。

## 6. 机器可读契约（spec/）

- `spec/ct01_engine_mcp_tools.json`：MCP 工具面快照（工具名/描述/schema/分级），由 `python -m scripts.freeze_runtime_contracts` 生成。
- `spec/ct02_internal_http.json`：内部 HTTP 路由快照（含旧路由去向）；v5.1.3 当前真实运行期路由为 11 条（2 条公开 + 9 条内部，其中新增 3 条日志层路由：`/internal/log-layer/status`、`/internal/log-layer/sync`、`/internal/log-layer/purge-session`），历史快照计数原样保留、不作为当前值。
- `spec/ct03_prompt_block.json`：稳定核心提示块源（静态 sections + `note_taking_rules` 动态模板/兜底文案；插件与引擎 MCP instructions 同源，`block_render` 记录默认参数下的校验哈希）。
- `spec/runtime-interface.appendix.json`：运行时接口附录（基线清单与参数面）。

## 7. 测试与生成

- Python：`python -m unittest discover -s tests -t .`
- Node：`node --test "tests/plugin/*.test.mjs"`；生成物一致性：`node scripts/generate_plugin_generated.mjs --check`
- 派生物再生成顺序：`generate_mcp_catalog` → `freeze_runtime_contracts` → `generate_plugin_generated.mjs` → `generate_parameter_reference`。
- 唯一组件声明：`components.json`（组件、公共入口、依赖、测试命令）。
