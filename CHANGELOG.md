# Changelog

## 5.1.1 – 2027-01-01

v5.1.1 是 v5.1.0 的补丁发行版：功能范围仍为完整 V2（10 个父范围 / 55 条 leaf 条款，不新增产品需求，验收口径不变）。原定 v5.1.0 因 Windows CI 失败未发布：`v5.1.0` tag（`915ceec1…` → `cb07bf3c…`）保留历史、不发布，GitHub Release 与 npm 无 5.1.0，活动 `index.json` 已撤回 5.1.0 条目（`8c1f856`，当时仅保留 5.0.1/5.0.0；后于 `c2eb653` 新增置顶 5.1.1 条目，仍未加回 5.1.0）。用户于 2027-01-01 明确选择方案 A：保留 `v5.1.0` tag 不发布，以 `v5.1.1` 正式交付完整 V2；历史 tag、历史段与历史快照均不改动。**v5.1.1 已于 2027-01-01 正式发布**（GitHub Release：https://github.com/sc-Mars/dsh-KnowU/releases/tag/v5.1.1 ，15 个资产正式发布；当前 npm latest 为 `dsh-knowu@5.1.1`）。本条目记录已发生的发布事实；未发生/未重做项不写成通过。

### 修复

- **Windows CI 冻结 SQL 换行失败**：新增 `.gitattributes`（`*.sql text eol=lf`）与 LF 守卫测试（`ceeee144`）；0001/0002 冻结摘要、5 个迁移 SQL 字节内容与既有断言均未变。此前 v5.1.0 的 run `53042896631` 因 SQL 被检出为 CRLF 导致 checksum 不一致而 Windows/Python 3.11 job 失败。
- **Windows CI 阻尼方向测试失败**：根因是测试数学前提不成立——该分支图中 `seed_share = 1/(1+β)` 与 up/down 方向系数无关，原 `assertLess(strong_up["seed_share"], weak_up["seed_share"])` 只能靠浮点舍入碰巧成立；最小修复仅改 `tests/m1_memory_core/test_assoc_damping.py`（`8ffa9c9`），改为验证结构支/相关支能量反向重分配，并新增 up/down 稳态能量比精确断言（0.35/0.0875、0.13125/0.04375，`places=6`），未改生产实现或默认值。此前 run `53044934637` 在 Windows 上以 `0.5532974071945511 not less than 0.5532974071945511` 失败。
- **索引提前登记的事故处置**：`8c1f856` 撤回未发布的 5.1.0 条目；`v5.1.1` 的索引按发布前清单顺序处理（代码提交不含 index → index 只新增置顶 5.1.1 条目 → 三 job 全绿后打新附注 tag → 从 tag 干净树重打并重验；准备提交当时不修改仓库 `index.json`，索引条目后于 `c2eb653` 新增置顶 5.1.1）。

### 版本与文档

- 当前版本声明统一为 `5.1.1`：`package.json`、`package-lock.json`、`pyproject.toml`、`uv.lock`、两处下载 `User-Agent`（`m5_platform/download/policy.py`、`plugin/lib/runtime-bootstrap.mjs`）、README、安装/配置/用户指南/随包手册/架构文档、`NOTICE`、`THIRD_PARTY_NOTICES.md` 与相关测试断言。
- 历史 5.0.x/5.1.0 记录、冻结契约标识（`v5.1.0-1` / `KU-RT-CONTRACT-v5.1.0-rt1`）、迁移与规范快照不改；便携运行时未重打（仍为 `knowu-runtime-5.0.0-win-x64.zip`，270,011,845 B / SHA-256 `9979bced…4109` / 26,824 个文件），模型清单未变。

### 验证

- **基线 CI（v5.1.1 版本提交前）**：run `53046913664`（event=push，head `8ffa9c9cd5699ffb1bc1dde069b624232356fc83`）三 job 全 success：Linux `quality-gates`（974 tests OK/skipped=1、Node 91/91、包成员 295/233 引擎文件）、`README / docs sync`、`Windows / Python 3.11 regression`（974 tests OK/skipped=1，生成器 freshness 与 Node 91/91 均真实执行成功，无 skipped）。该 run 通过的是 v5.1.1 版本升级前的候选修复提交，不是最终 v5.1.1 提交/最终包。
- **本地质量门（2027-01-01，版本统一 5.1.1 后的工作树，实际执行；原始日志见交付报告）**：Python 全量 `python -m unittest discover -s tests -t . -q` → **975 tests OK（skipped=1）**（基线 974 + 新增 1 项当前版本一致性断言；既有 Windows symlink 权限跳过）；Node 插件测试 **91 项：90 pass / 1 skip / 0 fail**；四个生成器 `--check` 均 FRESH（CT-1/CT-2、plugin generated、参数参考、MCP catalog/stable core）；`verify_runtime_surfaces` **11/11 PASS**；README 文档同步静态 2/2、工作区 3/3 通过；npm `--dry-run` 295 个成员、0 禁项、233 个引擎文件；候选 wheel 239 个成员、隔离安装后导入冒烟通过（ToolCatalog 44 / 默认 `list_tools` 32；候选仅检查用，非最终制品）；`git diff --check` 通过；5 个迁移 SQL LF（CR=0），0001/0002 冻结摘要不变（`c8bab8aa…` / `7bd7f46f…`）。
- **v5.1.0 历史验证（属 v5.1.0 历史证据，不等同于 v5.1.1 最终包重验）**：55 条验收矩阵 46 PASS / 9 PASS_WITH_EXCEPTION / 0 FAIL；真实 dsh-dev Web E2E 3 个会话/30 次记忆工具调用/3 次真实用户停止；v5.1.0 工作树候选包/隔离环境干净首启（真实 `scMars` 运行时下载、模型 12/12、首条消息不阻塞、自检三项 ok、工具 32）；候选 tgz 295 成员/wheel 239 成员等（详见下方 `5.1.0` 段与历史交付报告）。
- **正式发布流程实际完成并回填（2027-01-01）**：最终 v5.1.1 tag 与三 job 全绿（CI run `53083819192`，三个 job 均 success）、从 tag 干净树重打 tgz/wheel 的最终哈希、隔离安装/迁移/ToolCatalog 44/list_tools 32/自检、UA=5.1.1 真实下载与干净首启回归、GitHub Release v5.1.1（15 个资产正式发布；https://github.com/sc-Mars/dsh-KnowU/releases/tag/v5.1.1 ）、event=release 触发的 publish run `53086886277`（completed/success）、npm latest 为 `dsh-knowu@5.1.1`（provenance/attestations 与 tarball 对账一致）、发布后回读均已完成；原定 v5.1.0 未发布。

### 已知限制与验证边界

- **继承的 9 条 PASS_WITH_EXCEPTION（不转 PASS）**：`KU-PRD-C-5696`、`5697`、`5715`、`5720`、`5754`、`5758`、`5766`、`5783`、`5784`。包括真实宿主 `capture.log_layer=true` / DSH 原文读取器回读未做端到端验证（5 条）；概念升格边型待定（F1，部分落实 4/5）；抽词/原文 P 交叠策略默认 A（F2）；锚点初值待校准（F3）；旧仓 10 张同标题归档候选挂起（F4）。F1–F4（含旧仓同标题归档候选）不在 v5.1.1 决策或门禁内。
- **其他已知限制**：真实 Web 未直接触发时间/结构/相关检索、负反馈静默/恢复、合并/拆分、维护 apply/rollback、`consolidate`、候选 reject、`capture.log_layer=true`（由独立后端/集成测试覆盖）；隔离首启使用本地 OpenAI 兼容桩，未在隔离首启环境使用真实 LLM；默认阻尼参数下带环图常落 L1（链式 A）而非 L0；候选确认两事务、跨进程不保证原子；维护 op 仅 5/12 真实处理（其余 7 类返回结构化错误）；多指针出处未校验覆盖全文（单指针强制且不受影响）；超过 8 个连续无标点 CJK 字符不抽词；默认模型首启约 20 分钟、`.part` 曾 0B 停留、下载中 `model retry` 可能超时、`plugin-engine.json` 可能滞后；抽词可能生成空正文词壳、helped 后下一轮同卡分数可能不变；`source`/`user_confirmed`/`confirmed_by`/确认令牌为模型声明字段与流程令牌，不是宿主级认证，自动注入只含标题/短标识/来源类别，不含正文。
- **安全与许可**：默认出网仅模型下载与运行时引导，不含版本检查/自动升级；bge-m3 上游标注 MIT（BAAI，北京智源人工智能研究院），不随 npm 包、wheel、便携运行时归档、Release 或数据集分发；本项目 AGPL-3.0-only。

## 5.1.0 – 2027-01-01

v5.1.0 是 v5 的完整记忆范围（V2）版本：在 V1 长期记忆基础上补齐替代/合并/拆分与回滚、反馈与遗忘、候选与巩固、词/概念与结构边、四类检索、原文日志溯源与同标题批治理。本条目记录候选实现与验收状态；截至整理时 v5.1.0 尚未发布，实际发布状态以 npm 与 GitHub Release 为准。验证：Python 全量 973 项 OK（skipped=1）、Node 91 项（90 pass / 1 skip / 0 fail）、四个生成器 `--check` 均 FRESH、`verify_runtime_surfaces` 11/11 PASS、README 文档同步（静态与工作区）通过、npm 包 295 个成员且无禁用内容、`git diff --check` 通过、wheel 构建与导入冒烟通过；55 条验收矩阵为 46 PASS / 9 PASS_WITH_EXCEPTION / 0 FAIL。真实 dsh-dev Web 端到端完成 3 个会话、30 次记忆工具调用与 12 条清单截图，验证保存/检索/反馈/候选打标确认及跨两次重启持久化；干净首启完成真实 ModelScope `scMars` 运行时下载（270,011,845B、SHA-256 一致、26,824 个文件）、首条消息不阻塞、3 次真实 Web 停止（均为用户中止）、默认模型源与 ModelScope-only 下载并自动 `ready`（12/12 校验）。

### 新增与接线

- **V2 完整记忆范围**：替代（supersede）、合并（merge）、拆分（split）与原子回滚（关系操作记录 + 故障注入无半提交）；边生命周期改为事件化零删除（不物理删除边/事件/操作记录，仅撤销事件）；反馈账本先账后改、持久幂等与确定性回放；T1–T7 分级反馈、弱化与静默归零/恢复；候选队列与持久巩固；词/概念与抽词回写；结构边/锚点治理与层级摘要；关键词/语义/时间/结构四类检索、替代链、多路种子、场景软路由与 L0–L3 阻尼降级；原文日志索引、双层 `log_search` 与四元出处溯源；同标题巡检、批治理与维护工具。
- **工具面 43→44**：新增只读 `log_search`（记忆层 + DSH 宿主原文日志层统一查询；默认 `capture.log_layer=false` 时只回记忆层并显式 `degraded=true` / `degraded_reasons=["log_layer_disabled"]`；不签发 query_id、不写曝光、不触发 P 连边/抽词回写）。默认 `tools/list` 21→32（28 规范 + 4 兼容别名）；全目录 43→44；未接线占位 22→12（仍由 `mcp.tools.unwired.enabled=false` 默认隐藏）。
- **10 个占位接线为真实实现**：`label_pending` / `label_submit` / `label_confirm`（候选队列读取、打标、confirm/reject 准入，`label_confirm` 新增 `decision`/`reason`，confirm 需 `user_confirmed=true` 且经完整写门）、`consolidate`（持久 consolidation_jobs 入队/处理，退出 hook drain/persist）、`maintenance_preview` / `maintenance_apply` / `maintenance_rollback`（op 12 值枚举含 `rollback`/`history_backfill`，preview→一次性 token→apply/dry-run rollback）、`memory_merge` / `memory_split`（新契约：结果新节点、旧节点 archived、每旧→新一条 supersede 边、preview→token→confirmed_by，旧占位字段不兼容并拒绝）、`memory_duplicate_check`（只读同标题/近似查重）。
- **反馈闭环 T1–T7**：账本先行、持久幂等（默认 24h 窗口）、U/A/P 统一策略与四档幅度、确定性回放、历史弱 U 回填（`history_backfill` 维护批）、`memory_feedback` 支持 `tier`/`tier_direction` 与回执 `ledger_event_id`/`applied_edges`/`correction_required` 等；生产 `write.apply_feedback` 走 ForgettingService：弱化后同事务静默归零、低权审计（`query_memory(include_low_weight=true)`）与正向恢复。
- **检索扩容**：关键词/语义/时间/结构四类模式、多路种子（keyword/semantic/alias 并行且单路超时隔离）、相关边带重启阻尼扩散与 L0–L3 降级预算、替代边链式检索、场景软路由/当前会话加权/融合上限、RRF 影子观测、`retrieval` 元数据与匹配项 additive 字段；`query_memory` 生产装配 RelatedExpansionAdapter、SeedCollector 与 T10/原文 P 端口。
- **存储与治理**：迁移 0003/0004/0005（边零删除事件化生命周期/撤销表、反馈账本与曝光状态、候选/巩固/词键/锚点绑定表），`LATEST_SCHEMA_VERSION` 2→5；关系操作记录与 merge/split/rollback；锚点治理（分层上限/日限速/archive_lru 或 reject_new）与结构边自动维护 hook、层级摘要与旧层级迁移；同标题三选一（keep/supersede/merge）、存量判读批治理与回滚；候选队列与持久巩固；词/概念节点与抽词回写；DSH 原文索引、双层 log_search、四元出处溯源。
- **参数唯一源**：149→237 键（+88 新键，全部 V1 生效；6 项既有键启用/改默认；`wired=false` 仅剩 7 个 `engine.*` 预留；可校准 28 键）；`mcp.tools.unwired.enabled` 描述 22→12；`edge.channel_step.*` 语义收窄为创建时信号与检索 P 增量；`docs/reference/parameters.md` 与 `plugin/generated/parameters.mjs` 自动重生成。
- **契约与打包**：CT-1 冻结版本 `v5.1.0-1` / `KU-RT-CONTRACT-v5.1.0-rt1`，含 `breaking_changes: CT1-BC-01`（仅 memory_merge/memory_split 新契约，其余既有已接线工具 additive-only）；CT-2 路由仍 8 条、响应 additive；运行时接口附录追加 v5.1 事实区块；`pyproject.toml` 补齐 forgetting/terms/concepts/candidates/consolidation/duplicates/provenance 子包；`components.json` 补齐对应组件声明；插件随包引擎源码 185→233 个文件。

### 测试与质量门

- Python 全量 `python -m unittest discover -s tests -t . -q`：973 项 OK（skipped=1，既有 Windows symlink 权限跳过）；Node 插件测试 91 项（90 pass / 1 skip / 0 fail）；生成器 `--check`（CT-1/CT-2、plugin generated、参数参考、MCP catalog/stable core）均 FRESH；`verify_runtime_surfaces` 11/11 PASS；README 文档同步静态 2 项与工作区 3 项通过；npm `--dry-run` 295 个成员且无 tests/证据/内部文档/日志/缓存；`git diff --check` 通过；wheel 构建后在隔离目录安装并导入全部新增子包成功。
- 独立验收：55 条验收矩阵 46 PASS / 9 PASS_WITH_EXCEPTION / 0 FAIL；dsh-dev 真实 Web 端到端 3 个真实会话、30 次 `mcp__knowu__*` 调用、3 张新知识节点、12 条清单截图与跨两次重启持久化；干净首启真实下载运行时/模型，验证首条消息不阻塞、真实 Web 停止 3 次（均为用户中止）与下一轮注入；详细证据见交付报告。

### 已知限制与验证边界

- **默认交付范围与例外**：55 条验收矩阵的 9 条例外为 `KU-PRD-C-5696`、`5697`、`5715`、`5720`、`5754`、`5758`、`5766`、`5783`、`5784`（真实宿主 `capture.log_layer=true` / DSH 原文读取器回读未端到端验证 5 条；概念升格边型待定、抽词/原文 P 交叠策略默认 A、锚点初值待确认、旧仓同标题归档候选挂起共 4 条）。
- **真实宿主日志层**：`capture.log_layer` 默认 `false`；此时 `log_search` 只查记忆层并显式 `degraded=true`/`log_layer_disabled`。组件、适配器和后端测试存在，但真实 DSH 开启后的原文索引/回读未做端到端验证；开启真实数据须用户书面确认，不属于默认交付范围，不得宣称真实日志层已验证。
- **Web 未直接触发的功能**：真实 Web 只直接覆盖默认路径（关键词+语义检索、正向反馈、候选打标确认等）；时间/结构/相关检索模式、负反馈静默与恢复、合并/拆分、维护 apply/rollback、`consolidate`、候选 reject、`capture.log_layer=true` 由独立后端/集成测试覆盖，不代表 Web 端到端通过。
- **干净首启验证边界**：隔离首启使用本地 OpenAI 兼容桩验证 DSH / 运行时 / 注入 / 停止链路，未在隔离首启环境使用真实 LLM（dev Web 端到端使用真实模型完成）；运行时下载中的 Web 首条消息组合未直接点测（由 headless 真实会话覆盖）；真实 load/probe 卡死→`failed`→retry 仅自动化覆盖；默认源逐文件来源未抓包。
- **概念升格（部分落实）**：暂定 `concept.promote_edge_type="none"`，仅节点复用、阈值、证据与操作记录，不写连接边（5 项中 4 项）；连接边型与对应查询/扩散语义待用户确认后再实现，不得写成完整通过。
- **抽词回写默认 A**：首轮检索即写词节点与普通 related 边（`retrieval.writeback_terms_enabled=true`、首轮开关默认开、无影子），首轮不写原文 P，钻取/完整档才写；同查询去重、P 累计 ≤0.3；词节点与原文之间的最终交叠策略待定。
- **锚点初值待校准**：锚点分层上限 16/64/256、每日 50 次、`archive_lru` 为可校准暂定初值（可热调）；旧仓 10 张同标题归档候选保持挂起，未静默归档/替代，需逐张确认后另案处理。
- **默认阻尼**：默认 `search.related.max_iters=20`、`epsilon=1e-4` 下带环图常不收敛并降级到 L1（链式 A），不是默认 L0 稳定收敛；参数可热调。
- **候选 confirm 两事务**：先写节点、再置 confirmed；单进程 RLock，跨进程不保证原子；第二步失败可能留下已写节点且候选仍为 submitted，需重试/对账，不得宣传为原子。
- **维护 op 仅 5/12 真实处理**：`maintenance_preview/apply/rollback` 的 12 个 op 枚举值中，仅 `duplicates`、`duplicate_review`、`structural`、`rollback`、`history_backfill` 真实处理；其余 7 类（`anchors`、`types`、`coretrieval`、`zombie_edges`、`evo`、`retitle`、`archive`）返回结构化 `internal_error`（details 带 capability/op），不伪成功、不半改库，不得宣传为 12 类可执行。
- **多指针出处尾部校验**：多指针仅按累计 span 切片比对，未校验 span 之和覆盖 `reference_text` 全文；当前单指针引用强制且不受影响，启用多指针前须补全文/尾部覆盖校验与回归。
- **长 CJK 抽词边界**：超过 8 个连续无标点字符的运行不产生词，可能因此没有词节点/原文 P。
- **默认模型首启与网络**：默认来源首启约 20m18s 才 `warming→ready`；`.part` 曾在多个环境 0B 停留数分钟；ModelScope-only 下载约 91s；下载中执行 `model retry` 可能返回 `engine_unavailable timeout`（根因待查）；`plugin-engine.json` 是 ensureEngine 启动快照，实时 ready 后仍可能显示 warming/model_ready=false（实时 `/health` 与模型状态正确）；长句种子可能 0 命中导致该轮不注入。
- **已知体验观察**：默认抽词可能生成空正文词壳，与用户消息同名时可能拦截首次同标题保存（显式 supersede/keep 可处理）；词壳可能排在真实知识节点前；非法 evidence 的重复决策报错合并多种原因、诊断不精确；helped 后 U 边/账本/g_t 增长但下一轮同卡分数可能不变，是否预期待确认。
- **安全边界**：`source`、`user_confirmed`、`confirmed_by`、确认令牌是模型声明的语义字段与流程令牌，不是宿主级认证；本版没有 UI 人工审批；自动注入只含标题/短标识/来源类别，不含正文；默认出网仅模型下载与运行时下载，不含版本检查/自动升级。

## 5.0.1 – 2026-12-31

补丁版：修复换机/无缓存首次启动时 DSH 会话卡死的问题，补齐 README 文档同步门禁，并更新发布后的状态、校验与许可声明。验证：v5.0.1 候选包（rc1/rc2，同一套核心代码；rc2 含 manager.py warmup 修复）在隔离环境完成无缓存公网首启——runtime 尚未下载时首条真实 headless 会话消息即时回复（不阻塞首条消息，后台继续 bootstrap）；rc2 从 ModelScope `scMars` 主源下载 runtime 约 10 秒（270,011,845B、SHA-256 与清单一致），模型从默认 hf-mirror 下载约 21 分钟（12/12 校验），超过 5 分钟预热阈值仍保持 `warming`、下载完成后自动 `ready`（无需 retry），selfcheck 三项 ok、工具 21、真实会话 save/query/inject 成功。网页界面“下载中发送+停止按钮”未直接实测（由 headless 真实会话与自动化 abort/停止语义测试覆盖）；候选包/隔离环境验证不等同于最终 Release 制品在干净 VM 实测。

### 修复

- **换机/无缓存首启会话卡死**：`agent/pre-step` 不再等待引擎 bootstrap（下载/校验/解压/启动）完成；引擎尚未就绪时跳过本轮自动注入，已有注入请求最多等待 2 秒并响应中止，停止按钮保持可用；注入改为延迟提交，超时或中止后才到达的晚到结果不记入会话去重/计数，后续轮次仍可注入（F1 边界：bootstrap 未就绪/结束后恢复、超时与中止晚到结果不污染后续轮，均有插件单测覆盖）。
- **运行时下载超时**：运行时归档下载的 socket 超时改用 `max(model.embedding.connect_timeout_ms, model.embedding.read_timeout_ms)`（默认 10s/60s，故至少 60s），避免首次 TLS 连接或大文件传输中途暂停被 10 秒连接超时误中断。
- **慢网首启模型下载误判 warmup 超时**：模型生命周期拆为「校验/下载」与「load+probe」两阶段——校验/下载阶段不再套用 `warmup_timeout`（由下载器自身的 connect/read 超时与重试兜底），准备超预算时保持 `warming` 返回，不取消下载、不写 `failed`、不递增 epoch；`load+probe` 从真正开始加载时起重新计完整 `warmup_timeout`。下载完成且 probe 在预算内会自动转为 `ready`（无需手动 `retry`）；真正 load/probe 卡死仍为 `failed/warmup_timeout`（`retryable=true`），迟到完成仍被 epoch 拦截，手动 `retry` 行为不变。新增 2 个回归测试。

### 流程与 CI

- **README 文档同步门禁（强制）**：新增 `readme-sync` 门禁与本地脚本 `scripts/check_readme_sync.py`——改到用户可见面
  （插件 / CLI / 配置 / 引擎 / 工具面 / 参数 / 契约 / 包元数据）时，同一提交/PR 必须同步至少一份公开文档：
  `README.md`、`CHANGELOG.md`、`docs/**/*.md`、`plugin/user-guide.md`、`spec/README.md` 或
  `THIRD_PARTY_NOTICES.md`（`docs/` 下图片等非 Markdown 资源不算；改名按旧/新路径两侧计入）。只改
  `.github/`、`tests/`、`scripts/`、`fixtures/`、锁文件/许可证或仅改文档自动豁免；确无文档影响时，必须把整行
  `Docs-Impact: none — 具体原因`（原因至少 4 个字，不接受占位符）写在**最终进入 main 的提交信息**里——
  push 看本次 head 提交，PR 看 PR 的 head 提交（不是 PR 说明），旧提交里的声明不算；merge/squash 合并须把该行
  保留在最终合并/压缩提交信息里。静态校验 README 的文档索引覆盖（`docs/**/*.md`、`CHANGELOG.md`、
  `spec/README.md`、`plugin/user-guide.md`）与相对链接有效性；相关要求已写入 `AGENTS.md` 与 README「本地开发」，
  并接入 `.github/workflows/quality-gates.yml` 的 `readme-sync` job（含脚本单测）。
- **Linux CI 兼容与发布状态文档**（已推送 9718a01、b4e85b3、566c1f0）：参数生成物哈希与比较按 LF 规范化；POSIX 回环端口允许 TIME_WAIT 复用（Windows 维持不共享端口）、识别 Linux zombie 进程；注入测试改用真实工作区路径；停止重试测试兼容 POSIX `signalCode`；按 npm/GitHub Release 上线状态刷新 README、安装/配置/用户文档与发布状态断言。

### 发布与许可

- **发布后校验与说明**：Release 的 `SHA256SUMS.txt` 改为面向下载目录的扁平文件名清单（覆盖除校验文件自身外的全部 14 个资产，`sha256sum -c` 可用），`delivery-manifest.json` 更新发布状态与扁平路径并重算哈希；GitHub Release 说明按上线后状态修订；历史发布记录与旧发布说明标注「已过期，仅存档」。
- **ModelScope 运行时主源**：运行时数据集命名空间确认为 `scMars`（`https://www.modelscope.cn/datasets/scMars/knowu-runtime/...`）；v5.0.1 的 `config/runtime_manifest.json` 主源已修正为 `scMars`。v5.0.0 已发布清单仍是旧地址，首次运行时会回退 GitHub Release 保底源（运行时归档仍为 `knowu-runtime-5.0.0-win-x64.zip`，大小、SHA-256 与 26,824 个文件不变）。同步更新 README、安装、Agent、配置、用户文档与测试。
- **bge-m3 第三方声明定稿**：BAAI/bge-m3 的上游模型卡与元数据标注 MIT（提供方/版权方 BAAI，北京智源人工智能研究院）；模型不随 npm 包、wheel、便携运行时归档或数据集分发，由引擎按 `model_manifest.json` 从上游源校验下载；若以后随包分发，需保留 MIT 许可与版权声明。相关声明与链接已同步到 `NOTICE`、`THIRD_PARTY_NOTICES.md`、README 及安装/用户文档。

## 5.0.0 – 2026-12-31

KnowU v5 首个开源版本（V1）：DSH 本地优先长期记忆插件。

### 新增

- DSH 插件 `dsh-knowu`：托管提示块（`AGENTS.md` 安全写入与备份）、每轮标题注入、MCP stdio 代理、接入 CLI
  （`dsh-knowu-access apply|rollback|unapply|selfcheck|stop|engine status|model`）、健康探测与单实例引擎启动/复用；
  插件包同时携带完整的
  Python 引擎源码（`common/`、`composition/`、`m1_memory_core/`–`m6_experience/`，AGPL-3.0-only）。
- 本机 Python 引擎：稳定记忆存储（节点/边/场景/归档）、读写策略、注入策略、关键词与语义检索、曝光归因与反馈、
  数据治理（归档/恢复、迁移/对账）、回环内部 HTTP 与 MCP 工具面（43 个契约工具名：17 个已接线规范工具 +
  4 个已接线别名 + 22 个未接线占位；22 个占位默认隐藏，`mcp.tools.unwired.enabled=true` 时才在 tools/list 暴露，
  调用返回「尚未接入」，不是可用功能）。
- 便携运行时首次引导：下载**仅含第三方运行环境**的运行时归档（26,824 个文件，不含 KnowU 源码），按清单校验
  大小/SHA-256/逐文件哈希后解压到 `{DSH_HOME}\knowu\runtime\<version>\`；随后插件把随包引擎源码同步到
  `<version>/engine_src/`（`.knowu-engine-src.json` 摘要命中则跳过，插件升级导致源码变化时自动覆盖，新引擎源码在下一次引擎启动 / 重启 DSH 后生效，无需重下运行时），
  并支持磁盘空间预检、下载缓存、损坏隔离与多源回退。
- 嵌入模型管理：BAAI/bge-m3（12 文件，约 2.3GB）按 `model_manifest.json` 校验下载；支持状态查询、手动重试、
  关闭/开启自动下载与关键词检索降级；模型不随包分发。
- 机器可读契约快照（`spec/`）：MCP 工具面、内部 HTTP 路由、稳定核心提示块与运行时接口附录，均提供生成/校验命令。
- 自动生成的参数参考（`docs/reference/parameters.md`）与唯一参数源注册表（`m2_memory_policy/parameters/registry.json`）。
- 公开文档：README、安装与回滚、用户指南、Agent 代装指引、配置说明、架构概览。

### 变更

- 工具命名纠偏：单条记忆归档的规范工具名由 `delete_memory` 改为 `archive_memory`（实际语义是可恢复归档、非物理删除，仍需 preview → 一次性 `confirm_token` → 用户确认流程（`confirmed_by` 为模型声明字段，不是宿主认证）；返回主字段为 `archived`，`deleted` 仅作 deprecated 兼容字段），恢复工具规范名由 `restore_card` 改为 `restore_memory`；旧名保留为 deprecated 兼容别名，调用仍可用并返回弃用提示。MCP 工具快照、schema/描述/错误文案与文档同步更新。
- 文档与工具契约对齐：节点标题建议 ≤16 字（软限，不校验）、硬上限 32 字；节点正文硬上限 500 字（schema 与写入校验一致）。场景由可信调用上下文的规范化工作区路径自动识别，`scene_id`/`project_id` 仅为已弃用可选兼容覆盖；`type` 为可选自由内容标签；工具描述统一使用「节点/场景」术语并清理旧版口径；设置项数量不写死（以 M2 参数注册表为准）。

### 修复与加固（发布前中低项）

- 引擎生命周期：引擎启动成功后写 `{data_root}/connect/engine-runtime.json`（pid/port/started_at；POSIX 下尝试 0600，Windows 继承用户目录 ACL/chmod 仅尽力而为），
  正常退出清理；`/health` 增加 `pid`；新增 `dsh-knowu-access stop` 与 `engine status`，仅停止
  `/health` 的 pid/port/protocol_version 与运行记录一致的 KnowU 引擎（不存在只清残留，不一致拒绝，不误杀）。
- 引擎日志：插件启动引擎时把 stdout+stderr 追加到 `{data_root}/connect/engine.log`（2 MiB 轮转保留 `.1`，
  尝试 0600（POSIX 生效；Windows 继承用户目录 ACL、chmod 仅尽力而为），不写 token/记忆正文）；启动失败/提前退出把最后 20 行写入 `plugin-engine.json` 的 `engine_log_tail`
  并在 `message` 指向日志路径。
- 冷启动：运行时的逐文件校验/解压（约 906MB、26,824 文件）移到 Node worker 线程，主线程保持响应；下载缓存哈希
  与流式接收上限保留。每次冷启动仍完整校验运行时与模型（不牺牲完整性）；模型预热保持在引擎后台线程。
- 引擎状态语义：`engine_state=running` 从“模型 ready”解耦为“HTTP 服务已监听”（`RuntimeServer.start` 设置、
  `stop` 置 `stopped`），`model_ready`/`warmup` 单独表达模型状态；模型未就绪不再让插件把可用引擎误判为
  `engine_reuse_wait_timeout` 或长时间 `starting`。
- 回滚：`apply` 写 `{data_root}/connect/apply-receipt.json`（追加文本/停用 id/移除 bundle/前后哈希/备份）；
  新增 `rollback` 命令精确撤销 KnowU 记录（profile 被其它改动过则 `manual_required` 并保留收据，不覆盖）；
  `unapply` 仍在结果中明示只移除托管块并给出 `rollback_hint`。
- Windows 文件处理：托管块识别 CRLF 标记/版本行，写回 LF 并逐字保留块外字节；符号链接/junction 目标以
  `atomic_write_symlink` 拒绝（保留链接）；备份继承原文件权限位，新建原子文件尝试 0600（POSIX 生效；Windows 继承用户目录 ACL、权限位仅尽力而为）。
- 参数诚实性：`prompt.stable_core.max_chars` 在 Python MCP instructions 与 JS 托管块两侧实际执行（按 Unicode
  码点截断并告警，默认 1599≤1600 不触发）；10 个未引用参数登记为 `wired:false` + 只读并在 `settings_list`
  标注、`settings_set` 返回 `SETTINGS_READ_ONLY`；参数参考/生成物同步。
- 供应链与文档：CI Actions 全部 pin 到完整 commit SHA 并配 Dependabot（github-actions 月度）；
  新增 `SECURITY.md`；`.gitignore` 增加 `*.tgz`/`pack.json`；安装/用户/Agent 文档补 stop、engine.log、
  rollback、CRLF/symlink、冷启动预期与默认主动笔记不自动注入提示。

### 已知边界（V1）

- 仅支持 Windows x64 便携运行时与 DSH `^0.4.0-rc.1`；无自有 GUI / 面板 / 设置页。
- 完整两层动态提示词、快慢路、完整任务树种子、非 DSH 宿主适配等不在本版本范围。
- 运行时/模型下载需要网络；无网络时引擎在运行时已安装的前提下可用关键词模式降级运行。

### 许可

- AGPL-3.0-only；第三方组件与运行时归档分发软件许可见 `NOTICE`、`THIRD_PARTY_NOTICES.md` 与 `licenses/`。
