# dsh-KnowU

KnowU 的 v5 版本：面向 DeepSeek Harness（DSH）的**本地优先长期记忆插件**。它由三部分组成：

- **DSH 插件**（`dsh-knowu`）：托管提示块、宿主工具桥（把 MCP 工具目录注册为 DSH 宿主工具，并随每次调用携带可信会话/工作区上下文；另保留供其他 MCP 宿主使用的 stdio 代理）、接入/自检 CLI、便携运行时首次引导，并**随包携带完整的 Python 引擎源码**（`common/`、`composition/`、`m1_memory_core/`–`m6_experience/`，AGPL-3.0-only）；
- **本机记忆引擎**（Python，随插件包分发）：存储、检索、写入策略、注入策略、归档与数据治理；
- **便携运行时**（Windows x64）：**仅第三方运行环境**（嵌入式 Python + CPU 推理依赖，不含 KnowU 源码），首次启动时自动下载并校验，随后由插件把包内引擎源码同步到运行时目录的 `engine_src/`。

**隐私边界**：KnowU 自身只在本地存储与回环通信，不把记忆上传外部服务器、无额外上报；模型/运行时下载请求不携带记忆内容。但被宿主 Agent 选入上下文的记忆标题/正文会随宿主对话进入你正在使用的模型（若为云端模型，模型提供方会收到该对话内容，属宿主通道，不归 KnowU 控制）。详见[用户指南](docs/user-guide.md) §4.4。

## 环境要求

| 项目 | 要求 |
|---|---|
| DeepSeek Harness | `^0.4.0-rc.1`（已在 `0.4.0-rc.1` 验证） |
| 操作系统 | Windows x64（V1 便携运行时仅 `win-x64`） |
| Python | **无需系统 Python**：第三方便携运行时提供 Python 解释器与依赖；KnowU 引擎源码随插件包提供并在启动前同步到运行时目录 |
| Node.js | 运行插件自带代理**无需**系统 Node（使用 DSH 自带运行时）；仅本地开发/打包需要 Node ≥ 24 |
| 磁盘 | 首次运行约需 1.35GB 运行时（归档约 258MiB / 270MB + 解压约 906MB + 256MiB 预留）与约 2.3GB 模型，建议预留约 3.5GB 以上空闲 |
| 网络 | 首次安装/启动需要联网下载便携运行时与嵌入模型；之后仅按需访问白名单源 |

> **当前版本**：`dsh-knowu@5.1.3`（本仓库当前产品版本；安装请使用 `dsh-knowu@5.1.3`）。本版为 v5.1.2 之上的修复版本：`selfcheck` 新增第 4 项只读 `managed_block` 检查（四项全 `ok` 才整体 `ok`），并新增提示词接入的一次性通知（任意真实用户会话的下一步（step 1）检测到托管块缺失或结构异常时提示助手；每 `data_root` × 缺失周期 × `notice_id` 只提示一次；缺块或结构异常时不会静默创建/修复，缺失需用户明确同意后才由助手按文档显式执行 CLI `apply`，结构异常只提醒备份后人工修复；已有合法托管块（包括合法但 stale 的块）仍按既有行为自动刷新跟随当前参数）；完整口径见 [CHANGELOG](CHANGELOG.md) 与[用户指南](docs/user-guide.md)。

> **正式发布**：**v5.1.3 已于 2027-01-02 正式发布**（[GitHub Release v5.1.3](https://github.com/sc-Mars/dsh-KnowU/releases/tag/v5.1.3)，id `507536702`，non-draft/non-prerelease，published `2027-01-02T11:27:07Z`，15 个资产；附注 tag `v5.1.3` 对象 `986ae355…` → peeled `bffd3f60…`，代码提交 `321fb328…`、索引提交 `bffd3f60…`）。npm latest 为 `dsh-knowu@5.1.3`（`dist-tags.latest=5.1.3`），发布时间 `2027-01-02T11:31:34Z`，integrity `sha512-jtt2uuie2GvOzxL5kbK/Sc2pbBUcX0vJKap+Y1At2fDOVkhprw8Ovoqhs4/NHYqPsmzEtXdvp3WNkSc/cPQiXg==`、shasum `b6cdb6664aa912b54f6a8ac9799f0d2b300c0849`；npm tarball 与 Release 的 `dsh-knowu-5.1.3.tgz` 逐字节一致（2,235,882B、SHA-256 `949c86f566761cff3556830d7b47be17a9fba8098f4b14b5c536cb5eb30ef6ad`、304 个文件），provenance/attestations（npm publish attestation v0.1 + SLSA provenance v1，2 条）已核对。代码 CI run `53278781729` 三 job success（Linux quality-gates：Python 1235 项 OK、skip 1，Node 214 pass / 0 skip / 0 fail；Windows Python 3.11：Python 1235 项 OK、skip 1，Node 214 pass / 0 skip / 0 fail；包成员 304；本机 Windows Node 214 项为 213 pass / 1 skip / 0 fail，该 skip 因本机无 symlink 权限、未在 CI 出现），索引 CI run `53280265831` 三 job success（Linux quality-gates 与 Windows Python 3.11 均 Python 1235 项 OK、skip 1，Node 214 pass / 0 skip / 0 fail），`event=release` 的 publish run `53290847517` success（npm 发布步骤成功；registry 传播/轮询验证步骤按设计在未即时可见时 warning 后 exit 0）。最终 Release 资产：tgz `949c86f5…`、wheel `e5349b03…`（768,312B）、runtime zip `9979bced…`（270,011,845B，沿用未重打）、delivery-manifest `ca199fb4…`（8,799B）、SHA256SUMS.txt `38cea98d…`（1,245B）、runtime-build-info `a4da4750…`（1,892B）；完整哈希与资产清单见 [CHANGELOG](CHANGELOG.md) 5.1.3 段。

> **先前正式发布版本 v5.1.2**：**v5.1.2 已于 2027-01-02 正式发布**（[GitHub Release v5.1.2](https://github.com/sc-Mars/dsh-KnowU/releases/tag/v5.1.2)，non-draft/non-prerelease，published `2027-01-02T04:57:02Z`，15 个资产；附注 tag `v5.1.2` 对象 `afcf9bec…` → peeled `15b2c384…`，代码提交 `00e7264b…`、索引提交 `15b2c384…`）。v5.1.2 发布时 npm 上该版本为 `dsh-knowu@5.1.2`，发布时间 `2027-01-02T05:01:33.316Z`；npm tarball 与 Release 的 `dsh-knowu-5.1.2.tgz` 逐字节一致（2,216,448B、SHA-256 `b0f08f114d53b12a586d163822b4559a877da191c52ee9762cca4ff22f6e8347`、303 个文件），provenance/attestations（npm publish attestation + SLSA provenance v1）已核对。代码 CI run `53246220060` 三 job success（38/38 steps；Python 1228 OK、skip 1；Node 196/196），索引 CI run `53247151809` 三 job success（38/38 steps），`event=release` 的 publish run `53251065147` success（12 steps success、1 条件 skip；registry 轮询验证步骤按设计在未即时可见时 warning 后 exit 0）。最终 Release 资产：tgz `b0f08f11…`、wheel `a881ad02…`（768,310B）、runtime zip `9979bced…`（270,011,845B，沿用未重打）、delivery-manifest `0f9834f9…`（7,002B）、SHA256SUMS.txt `f1f203ef…`（1,245B）、runtime-build-info `702134ca…`（1,892B）；完整哈希与资产清单见 [CHANGELOG](CHANGELOG.md) 5.1.2 段。

> **先前正式发布版本 v5.1.1**：**v5.1.1 已于 2027-01-01 正式发布**（[GitHub Release v5.1.1](https://github.com/sc-Mars/dsh-KnowU/releases/tag/v5.1.1)，15 个资产正式发布；v5.1.1 发布时 npm 上该版本为 `dsh-knowu@5.1.1`；CI run `53083819192` 三 job success，`event=release` 发布 run `53086886277` success）。原定 v5.1.0 因 Windows CI 失败未发布：`v5.1.0` tag 保留历史、不发布，GitHub Release/npm 无 5.1.0，活动 `index.json` 已撤回 5.1.0 条目（当时仅保留 5.0.1/5.0.0；后于 `c2eb653` 新增置顶 5.1.1 条目，仍未加回 5.1.0）；用户已明确选择方案 A，以 v5.1.1 补丁版正式交付，功能范围仍为完整 V2（10 个父范围/55 条 leaf 条款，验收口径不变）。最终 v5.1.1 tag 制品重打、隔离安装/迁移/ToolCatalog 44/list_tools 32/自检、UA=5.1.1 真实下载与干净首启回归已完成。v5.0.1 的 runtime manifest 主源已修正为 `scMars`；ModelScope 运行时数据集 `scMars/knowu-runtime` 已上传（匿名 resolve 地址可下载），v5.0.0 已发布清单仍是旧地址，首次运行时会回退 GitHub Release 保底源。v5.1.1 沿用现有运行时归档 `knowu-runtime-5.0.0-win-x64.zip`（270,011,845B / SHA-256 `9979bced…4109` / 26,824 个文件，不重打）与未变的模型清单。**真实公网/无缓存首启验证已完成（v5.1.0 实现的工作树候选包、隔离环境）**，属 v5.1.0 历史证据，不等同于 v5.1.1 最终包重验：首条真实 headless 会话消息在 runtime 尚未下载时即时回复、不被 bootstrap 阻塞；从 ModelScope 主源下载 runtime 约 10 秒（270,011,845B、SHA-256 一致），模型从默认 hf-mirror 下载约 21 分钟（12/12 校验），超过 5 分钟预热阈值仍保持 `warming`、完成后自动 `ready`（无需 retry）；selfcheck 三项 ok、工具 32；真实 dev Web 完成 3 个会话、30 次记忆工具调用与 3 次真实用户停止。网页界面“下载中发送+停止按钮”未直接实测（下载中首条消息由 headless 真实会话覆盖；干净首启 Web 已直接点击停止 3 次，均 aborted/user，并由自动化覆盖 abort/停止语义）；候选包/隔离环境验证不等同于最终 Release 制品在干净 VM 实测。

> **v5.1.1（2027-01-01 已发布，补丁版）**：不新增产品需求，功能范围与 55 条验收口径继承 v5.1.0；v5.1.0 历史证据为 55 条验收矩阵 46 PASS / 9 PASS_WITH_EXCEPTION / 0 FAIL，v5.1.1 的版本定稿、tag 制品重打与正式发布均已完成。v5.1.1 当时的功能与工具/参数计数以 [CHANGELOG](CHANGELOG.md) 的 5.1.1 段为准；当前（v5.1.3）的口径以本 README、[CHANGELOG](CHANGELOG.md) 5.1.3 段与[用户指南](docs/user-guide.md)为准。

> **5.0.0 对照**：npm 5.0.0 在默认 10 秒连接超时下首次公网下载可能失败；调大 `model.embedding.connect_timeout_ms` 后可经 GitHub Release 保底源完成首启（runtime 约 30 分钟、模型 ready、自检通过），但其主源旧 `sc-Mars` 地址 404、默认 10 秒超时过紧且仍会卡首条消息，建议升级到当前版本 v5.1.3。

**v5.1.3 已知限制与验证边界**

- **提示词接入通知与 selfcheck 边界**：插件已加载但托管块缺失或结构异常时，插件会在任意真实用户会话的下一步（`agent/pre-step` step 1）给助手一条一次性提示，每 `data_root` × 缺失周期 × `notice_id` 只提示一次；缺块或结构异常时不会静默创建/修复——缺失（文件不存在或无托管块）时提示模型先说明影响并征得用户明确同意，才由助手按文档用 DSH 自带 Node 显式执行已安装包内 CLI 的 `apply`（写前自动备份、块外文本逐字保留），结构异常（标记非法/多个托管块）只提示按文档备份后人工修复、不提示直接运行 `apply`；已有合法托管块（包括合法但 stale 的块）仍按既有行为自动刷新跟随当前参数，`stale` 与不可读不发提示（分别由边界刷新/selfcheck 报告）。`selfcheck` 新增的 `managed_block` 为只读检查（不创建/刷新/修复、不写备份、不要求 apply 收据），四项全 `ok` 才整体 `ok`；缺块/异常/过期/不可读时整体 `degraded`，`--hard-fail` 由 0→1，默认仍返回 0、结果写失败返回 2。在真实 DSH 头宿主（无界面）+ 本地脚本模型端点验证中，一次性通知进入请求对话存储（会话内 `role:"user"`、`source.kind:"plugin:dsh-knowu"` 的插件注入，不是用户发言）；不保证真实模型必定转达，也不保证人类 GUI 直接可见；设置页/斜杠命令不在本版。
- **真实 DSH E2E 与最终制品**：原文日志默认开/设置页开关/重启/迁移/关闭即停/删除会话、锚点真实双会话自动创建等真实 DSH 端到端验收以对应版本的隔离验证记录为准；最终 Release 制品与干净 VM 首启回归以发布通道的实际制品与验证留档为准，本版文档不预写未验证的通过结论。干净首启隔离验证使用本地 OpenAI 兼容桩。
- **原文日志边界**：默认开启只作用于 DSH 的 append 来源用户本人原文，不覆盖其他宿主，不包含助手/工具/系统/注入或 surface 替换副本；KnowU 只存指针与可重建派生索引，不另存原文全文，原文由宿主回读。不自动脱敏；检索返回的原文会作为工具结果进入模型上下文，可能随宿主对话发给模型提供方。关闭后立即停新采集/索引并显式降级，不删除会话或记忆，重新开启后补齐。
- **阻尼**：默认 `search.related.max_iters=64` 固定不派生（范围 1..200、热可调）；`residual` 仅最终 `degraded_level=L0` 且 `method=B` 时为数值，其余为 `null`。超大/稠密慢混合图仍可能在默认时间片内 `b_timeout` 降级到 L1–L3，不承诺任何规模带环图都无条件 L0。
- **空词壳与历史数据**：空词壳不参与同名三选一、不排在实质卡之前，首次同名实质保存会在同一原子提交内退役同标题空词壳并重绑词条；历史库中空壳与实质卡并存、词条索引仍指向空壳的脏数据规模未扫描，本版不自动清洗/删除/批量改造，按读时分层与门禁处理。
- **helped 反馈**：helped 后不保证每张卡原始总分严格上升——种子自身、单出边归一化、竞争边再分配、U/权重饱和等为可复现的正确行为；权重 before/after、饱和与未生效原因等字段仅在响应回执内联，不写账本、不改 `g_t` 与权重公式。
- **继承的已知限制**：候选确认两事务（单进程 RLock，跨进程不保证原子）；维护工具 12 个 op 中仅 5 类真实处理（`duplicates`、`duplicate_review`、`structural`、`rollback`、`history_backfill`），其余 7 类（`anchors`、`types`、`coretrieval`、`zombie_edges`、`evo`、`retitle`、`archive`）返回结构化错误，不伪成功、不半改库；多指针出处仅按累计 span 切片比对，未校验覆盖 `reference_text` 全文（当前单指针强制且不受影响）；超过 8 个连续无标点 CJK 字符不抽词；默认模型首启约 20m18s、`.part` 曾 0B 停留、下载中 `model retry` 可能超时、`plugin-engine.json` 可能滞后于实时状态、长句种子可能 0 命中；旧仓 10 张同标题归档候选保持挂起、不归档/不改标题/不碰旧数据（不属本版范围）。
- **Web 端到端范围**：时间/结构/相关检索模式、负反馈静默/恢复、合并/拆分、维护 apply/rollback、`consolidate`、候选 reject 等由独立后端/集成测试覆盖，不代表真实 Web 端到端直接通过。
- **安全边界**：`source`、`user_confirmed`、`confirmed_by`、确认令牌是模型声明的语义字段与流程令牌，不是宿主级认证；危险操作仍无 UI 人工审批；自动注入只含标题/短标识/来源类别，不含正文。默认出网仅模型下载与运行时下载，不含版本检查/自动升级。

## 安装

### 方式一：让 Agent 代装（推荐）

把下面这句话发给你的 DSH Agent：

> 请按 dsh-KnowU 仓库 README 的「Agent 代装指引」安装本插件（`github:sc-Mars/dsh-KnowU`）。

Agent 会调用 DSH 官方插件管理器的 `plugin_manager install_bundle`（目标 `github:sc-Mars/dsh-KnowU`）安装插件，
并按[Agent 代装指引](docs/agent-install.md)完成 `apply` 与 `selfcheck`。完整步骤与禁止事项见该文档。

### 方式二：手动添加插件

在 DSH GUI 打开「插件 → 添加插件」，填入：

```
github:sc-Mars/dsh-KnowU
```

- 仓库根目录即插件本身，**不要**追加 `#path:` 子目录写法；
- npm 包名 `dsh-knowu` 可直接填（[npm 包页](https://www.npmjs.com/package/dsh-knowu)，npm latest 为 `dsh-knowu@5.1.3`）；安装本版请使用 `dsh-knowu@5.1.3`（已发布版本以 npm registry 为准），原定 v5.1.0 未发布（v5.1.0 tag 保留历史、索引已撤回）；也可使用上面的仓库地址。

### 方式三：通过自定义插件索引发现

开启 DSH 内置实验性「自定义插件索引」，在发现页添加索引源：

```
git+https://github.com/sc-Mars/dsh-KnowU.git
```

这是 DSH 插件市场支持的 Git 索引源写法（读取默认分支根目录 `index.json`）；也可填直接索引 JSON 地址
`https://raw.githubusercontent.com/sc-Mars/dsh-KnowU/main/index.json`。仓库首页 `https://github.com/sc-Mars/dsh-KnowU`
是 HTML 页面、不是有效索引源。`index.json` 随仓库提供，其中各版本条目的 `source.commit`/`publishTimestamp` 以仓库当前文件为准。

### 本地 / 开发安装

如果要安装本地构建的包或调试源码（Node 打包 + DSH 官方 CLI 已验证通道）：

```powershell
# 生成插件安装包（生成本地 dsh-knowu-<version>.tgz）
npm pack

# 用官方 CLI 安装到目标 profile（tgz 绝对路径、解包后的目录或 link:<目录> 均可）
dsh plugin --profile <目标profile> add <绝对路径>\dsh-knowu-5.1.3.tgz
```

安装后确认该 profile 的 `package.json` 中 `dsh.profile.bundles` 包含 `dsh-knowu`，并在
`node_modules/dsh-knowu` 出现包内容。详细步骤与回滚见[安装与回滚](docs/install.md)。

## Agent 代装指引

如果你希望由 DSH Agent 完成安装，把下面这句话发给它即可：

> 请按 dsh-KnowU 仓库 README 的「Agent 代装指引」安装本插件（`github:sc-Mars/dsh-KnowU`）。

Agent 应执行：

1. 确认目标机为 Windows x64、DSH 满足 `^0.4.0-rc.1`、磁盘约 3.5GB 空闲、网络可达 ModelScope / GitHub 与模型来源；
2. 调用 DSH 官方插件管理器 `plugin_manager` 的 `install_bundle`，目标 `github:sc-Mars/dsh-KnowU`
   （根目录即插件，不要加 `#path:`；需要用户授权时走宿主审批）；
3. 确认目标 profile 已加载 `dsh-knowu` 后，在 DSH 会话中用自带 Node 直接执行已安装的包内 CLI（`dsh-knowu-access` 不在 PATH；见下方「接入与自检」）完成 `apply` 与 `selfcheck`；
4. 以 `selfcheck` 四项 `plugin_loaded`/`mcp_endpoint`/`memory_roundtrip`/`managed_block` 全 `ok` 为完整接入验收标准；`degraded` 时按
   `reason_code`/`hint` 排查（首次启动可能正在下载运行时与模型），不把降级说成成功；
   「插件已安装并启用」看 profile 安装/启用与 `plugin_loaded` 运行态；「提示词已接入」看 `{DSH_HOME}/AGENTS.md` 中托管块存在、合法且与当前有效参数渲染结果一致（`managed_block`），不以 apply 收据存在为条件；
5. 禁止手工修改在役 profile 的 `package.json`/`cordis.patch.yml`、禁止删除旧 hooks 包或跳过失败断言；
6. 回滚：在同一 DSH 会话先执行包内 CLI 的 `rollback --json`（撤销 KnowU 托管块、apply 追加的停用行与移除的 bundle；仅撤销 KnowU 记录的改动，profile 在 apply 后被其它操作改过时会如实提示手动恢复），再执行 `stop --json` 停止引擎，最后通过插件管理器卸载 `dsh-knowu`（写法见「接入与自检」）；`unapply --json` 只移除托管块，不撤销 profile 改动。

完整前置、验收与禁止事项见 [Agent 代装指引](docs/agent-install.md)。

## 首次启动与下载

插件加载后会自动确保引擎运行；首次启动会按 `config/runtime_manifest.json` 校验大小、SHA-256 与逐文件清单后：

1. 从插件清单配置的公网 HTTPS 源下载 **约 258MiB（270MB）** 的便携运行时归档（按序回退：主源为 ModelScope 公开数据集
   `https://www.modelscope.cn/datasets/scMars/knowu-runtime/resolve/master/knowu-runtime-5.0.0-win-x64.zip`，
   失败后回退 GitHub Releases 资产
   `https://github.com/sc-Mars/dsh-KnowU/releases/download/v5.0.0/knowu-runtime-5.0.0-win-x64.zip`；
   请求携带 `User-Agent: dsh-knowu/5.1.3`）。归档**仅含第三方运行环境**（嵌入式 Python 3.11.9 与 CPU
   torch / sentence-transformers / transformers 等第三方依赖，共 26,824 个文件，不含 KnowU 源码）；校验归档
   SHA-256 与逐文件清单后解压到 `{DSH_HOME}\knowu\runtime\<runtime-version>\`（当前版本号后缀 `-2`）；
2. 解压校验通过后、启动引擎前，插件把**随包自带**的 Python 引擎源码（`common/`、`composition/`、
`m1_memory_core/`–`m6_experience/`，共 236 个文件：`.py`、参数注册表、迁移 SQL、`tool_specs.json`）同步到
   `{DSH_HOME}\knowu\runtime\<runtime-version>\engine_src\`，随后用该运行时的 `python.exe` 启动引擎。
   同步是幂等的：`engine_src/.knowu-engine-src.json` 记录源码摘要，命中且文件一致时直接跳过；插件升级后若引擎
   源码有变化，会在下一次引擎启动（或重启 DSH）时自动用新源码整体覆盖更新（旧引擎仍在运行时插件会先复用现有
   进程；无需重新下载运行时）；
3. 引擎按 `model_manifest.json` 下载 **BAAI/bge-m3** 嵌入模型（12 个文件，约 2.3GB），默认按
   `https://hf-mirror.com` → 魔搭（`https://modelscope.cn`）→ `https://huggingface.co` 顺序自动回退
   （`model.embedding.sources` 可配置）。ModelScope 的直链是 `/models/{model_id}/resolve/master/{path}`，
   由清单的 `source_url_templates` / `source_revisions` 声明；其余源沿用 HF 布局。下载器只在 https 下
   跟随重定向（最多 5 跳），目标主机限配置源主机或同厂商许可 CDN（`*.huggingface.co`、`*.hf.co`、
    `*.modelscope.cn`、`*.modelscope.ai`），请求统一带 `User-Agent: dsh-knowu/5.1.3`；
4. 模型不随 npm 包、wheel、便携运行时归档或数据集分发，只从上游源下载清单内文件，逐文件校验大小与 SHA-256；上游模型卡/元数据标注 MIT，提供方/版权方 BAAI（北京智源人工智能研究院），详见[第三方声明](THIRD_PARTY_NOTICES.md)。

> **验证状态**：已随 v5.1.0 工作树候选包完成无缓存公网首启验证——模型从默认顺序的 hf-mirror 实际下载约 21 分钟、12/12 校验并自动 `ready`（`model-status` 在超过 5 分钟预热阈值时保持 `warming`）；其余模型源、CDN 重定向与 ModelScope 直链未逐一实测，目前只完成本地回环下载管线与各源文件元数据（size/sha256）核验。

磁盘预检：运行时下载前要求可用空间 ≥ 归档大小 + 解压后文件总大小（约 906MB）+ 256MiB 预留（合计约 1.35GB）；
加上模型约 2.3GB，建议整体预留约 3.5GB 以上空闲。插件包本身（含 JS 插件与 Python 引擎源码）约 2MB 量级。

> **验证状态**：v5.1.0 工作树候选包（版本号仍为 5.0.1）已在隔离环境完成无缓存公网首启：runtime 从 ModelScope `scMars` 主源约 10 秒下载完成（270,011,845B、SHA-256 一致，26,824 文件校验、engine_src 233、引擎启动），模型下载超过 5 分钟后仍为 `warming`、最终自动 `ready`，selfcheck 三项 ok、工具 32，真实 Web 3 次停止均为用户中止、就绪后下一轮注入成功；GitHub Release 保底源在 5.0.0 公网首启中实际可用（约 30 分钟）。
> 验证范围为候选包/隔离环境，不等同于最终 Release 制品在干净 VM 实测；本地回环下载 → 校验 → 解压 → 引擎导入冒烟与清单一致性验证均通过。

**默认落位**：

| 内容 | 位置（默认） |
|---|---|
| 数据（记忆库、端口/令牌、自检状态、apply 回滚收据、引擎运行记录） | `{DSH_HOME}\knowu\data\` |
| 引擎诊断日志 | `{DSH_HOME}\knowu\data\connect\engine.log`（stdout+stderr；启动打开时若已达 2 MiB 则轮转保留 `.1`；权限：POSIX 下尝试 0600，Windows 不单独设 ACL、继承用户目录 ACL（chmod 仅尽力而为）；启动失败摘要见 `plugin-engine.json` 的 `engine_log_tail`） |
| 配置（`app.json`、`parameters.json`） | `{DSH_HOME}\knowu\config\` |
| 便携运行时（按版本隔离） | `{DSH_HOME}\knowu\runtime\<runtime-version>\` |
| 嵌入模型 | `{DSH_HOME}\knowu\runtime\BAAI__bge-m3\`（可用 `KNOWU_MODEL_INSTALL_ROOT` 覆盖） |
| 模型状态与自动下载开关 | `{DSH_HOME}\knowu\runtime\.knowu-state\` |
| 下载缓存 / 临时解压 / 隔离区 | `{DSH_HOME}\knowu\runtime\.downloads\`、`.staging\`、`.knowu-quarantine\` |

`{DSH_HOME}` 默认是 `%USERPROFILE%\.dsh`（可用 `DSH_HOME` 覆盖）；`KNOWU_PLUGIN_DIR` 可整体覆盖插件的
运行期目录（默认 `{DSH_HOME}\knowu`）。

## 接入与自检

`dsh-knowu-access` 是包内 CLI 名（`bin/dsh-knowu-access.mjs`），标准 DSH 会话**不会**把它加入 PATH；没有系统 Node 时 `node_modules\.bin` 的 `.cmd` shim 也不可用。请在 DSH 会话中用 DSH 自带运行时直接执行已安装包内的 `.mjs`（`$env:DSH_PROFILE_DIR`、`$env:DSH_NODE_EXECUTABLE` 由 DSH 会话环境给出；普通 PowerShell 需先指向实际 profile 与 DSH 可执行文件）：

```powershell
# 确认已安装的 CLI 存在（按目标 profile 调整 DSH_PROFILE_DIR）
$cli = Join-Path $env:DSH_PROFILE_DIR "node_modules\dsh-knowu\bin\dsh-knowu-access.mjs"
if (-not (Test-Path $cli)) { throw "未找到已安装的 dsh-knowu CLI：$cli（先安装插件，或把 DSH_PROFILE_DIR 指向目标 profile）" }
$env:ELECTRON_RUN_AS_NODE = "1"

# 最小接入：写入 AGENTS.md 托管块，并按需停用旧 hooks / 竞争性 knowu MCP 条目（只停不删、写前备份）
& $env:DSH_NODE_EXECUTABLE $cli apply --json

# 四项自检：plugin_loaded / mcp_endpoint / memory_roundtrip / managed_block（全部 ok 才整体 ok）
& $env:DSH_NODE_EXECUTABLE $cli selfcheck --hard-fail --json

# 撤销本次接入的改动（托管块 + apply 追加的停用行/移除的 bundle；仅撤销 KnowU 记录，必要时提示手动恢复）
& $env:DSH_NODE_EXECUTABLE $cli rollback --json

# 引擎状态 / 安全停止（停止前校验 /health 的 pid+port 与 engine-runtime.json 一致）
& $env:DSH_NODE_EXECUTABLE $cli engine status --json
& $env:DSH_NODE_EXECUTABLE $cli stop --json

# 只移除托管块（不撤销 profile 改动、不卸载插件、不删备份）
& $env:DSH_NODE_EXECUTABLE $cli unapply --json
```

`apply` 会先备份再改动目标文件（`<目标>.bak_knowu_<UTC 时间戳>`），不删除旧包/旧代码，不改写任何非 KnowU 的第三方条目；
无法安全判定时零写入并报错。旧 hooks 与竞争性 `knowu` MCP 条目的判定/停用规则见[安装与回滚](docs/install.md) §4。
完整说明见[安装与回滚](docs/install.md)。

插件已安装并启用（profile 中存在且启用 dsh-knowu，`plugin_loaded` 检查宿主运行态激活标记）不等于提示词已接入：
提示词接入以 `{DSH_HOME}/AGENTS.md` 中存在合法 KnowU 托管块且与当前有效参数渲染结果一致为准（`managed_block` 只读检查，
不要求 `apply-receipt.json` 存在，也不会创建/刷新/修复或写备份）。

引擎每次启动的 stdout/stderr 追加到 `{DSH_HOME}\knowu\data\connect\engine.log`（每次启动打开时若文件已达
2 MiB 则轮转保留 `engine.log.1`，创建时尝试设 0600（POSIX 生效；Windows 不单独设 ACL，继承用户目录 ACL，chmod 仅尽力而为）；
不写内部 token，也不记录记忆正文）。启动失败或提前退出时，
`plugin-engine.json` 的 `engine_log_tail` 带最后 20 行/最多 8KB 诊断摘要，`engine_log` 给出完整日志路径。
`stop --json` 只停止同时满足「`engine-runtime.json` 记录的 pid/port」与「`/health` 返回的 pid/port/protocol_version」
校验的 KnowU 引擎；进程不存在时只清理匹配的残留记录，身份不一致时拒绝（不会误杀其它进程）。

安装接入后，`note_taking.*` 参数的动态规则段无需再次手动 `apply`：DSH 下引擎 MCP `instructions` 在下一次
`initialize` 时热重载更新；`AGENTS.md` 托管块由插件在启动/重载、下一次新会话创建（`agent/created`，会话就绪前）
与已开会话下一轮用户输入开始（step 1）时自动幂等刷新（仅渲染内容有变化才写：写前备份、锁内原子替换；未变不写，
字节稳定、无备份；读取/渲染/锁失败保留旧块并告警，不阻塞会话）。当轮是否已读旧块取决于宿主提示拼装时机，
至少下一轮/下一会话可见，并非实时对所有已开会话立即生效。自动刷新不会创建或修复缺失/结构异常的托管块——
初始接入（缺失）仍需显式执行 `dsh-knowu-access apply`；结构异常（标记非法/多个托管块）时自动刷新与 apply 都会拒绝写入
并保留原字节，须按安装文档先备份再人工修复。

插件已加载但托管块缺失或结构异常时，插件会在任意真实用户会话的下一步（step 1，`agent/pre-step`）向本轮决策追加一条一次性 KnowU 插件通知
（`role:"user"`、`source.kind:"plugin:dsh-knowu"` 的会话内注入，不是用户发言；在真实 DSH 头宿主（无界面）+ 本地脚本模型端点验证中，一次性通知进入请求对话存储；不保证真实模型必定转达，也不保证人类 GUI 直接可见；设置页/斜杠命令不在本版）。
提示不依赖记忆注入是否命中、工作区解析或引擎是否就绪：缺块（文件不存在或无托管块）要求模型用白话告诉用户「还差一步提示词接入」、
说明影响并先征得明确同意，才按安装文档用 DSH 自带 Node 执行已安装包内 `bin/dsh-knowu-access.mjs` 的 `apply`（`dsh-knowu-access` 不在 PATH；
写前自动备份、块外文本逐字保留）；结构异常（标记非法/重复块）告知自动刷新与 apply 都会拒绝写入并保留原字节、需按文档备份后人工修复，
不会建议直接运行 apply；合法块仅过期（stale）不提示，由边界刷新修正、未修好时由 selfcheck 报 `managed_block_stale`；
非法 UTF-8/不可读不提示，由 selfcheck 报 `prompt_file_unreadable`。同一 `data_root` 的每个缺失周期、每个 `notice_id`
（`prompt_block_missing_v1` / `prompt_block_abnormal_v1`）只提示一次，状态原子写入 `{data_root}/connect/prompt-block-notice.json`
（`schema_version=1`，`notices` 以 `notice_id` 为键，记录 `state: "delivered"|"declined"`、`reason_code`、`updated_at`，投递记录可带 `session_id`）；
仅在消息确实追加进本轮决策后写 `delivered`，标记写失败时本进程仍至多提示一次且不影响会话；真实成功的 `apply`（含 `unchanged`）
或刷新读到已存在且合法的块会清除/复位标记（之后再次缺失是新周期）；真实成功的 `unapply`（含本就无块时显式执行）与完整成功的 `rollback`
写入 `declined` 并不再提示；`--dry-run`、失败或部分失败不写，`runApply --dry-run` 不清标记。详见[用户指南](docs/user-guide.md) §4.1。

## 使用

安装并接入后，在对话中直接说「记住：…」「查一下 …」「查一下我的记忆状态」即可；模型会按需调用 MCP 工具
（`query_memory`、`read_memory`、`save_memory`、`update_memory`、`memory_status`、`memory_feedback`、`list_scenes` 等；
归档/恢复规范名为 `archive_memory` / `restore_memory`，旧名 `delete_memory` / `restore_card` 仅作 deprecated 兼容别名，调用时会提示改名与弃用）。

场景不再由模型通过工具入参传入：DSH 插件把每次工具调用的调用者 session 与工作区根路径作为受信任上下文传给引擎，
引擎按规范化绝对路径自动识别并绑定场景（同一规范路径=同一场景，子目录不归并；新工作区首次调用自动建场景）。
多工作区读取覆盖调用者的场景集合，写入落在当前会话工作区；无唯一当前工作区时返回 `E_SCENE_AMBIGUOUS`，
缺少可信上下文或路径不可解析时返回 `E_SCENE_UNRESOLVED`，不会回落到默认场景。旧 `scene_id`/`project_id`
仅作为兼容期 deprecated override：匹配才接受，不匹配返回 `E_SCENE_MISMATCH`。
工具一览、典型流程与常见问题见[用户指南](docs/user-guide.md)。

**当前工具面（v5.1.3）**：45 个契约名；默认 `tools/list` 可见 33 个（29 个已接线规范工具 + 4 个兼容别名），未接线占位 12 个默认隐藏；唯一参数源 1.2.0 / 238 键；内部 HTTP 路由 11 条（2 条公开 + 9 条内部）。沿自 v5.1.2 的受控写工具 `promote_concept`（概念升格唯一显式入口；保存/写后钩子/后台不自动触发，快照式不追新引用），`log_search` 按 DSH 原文日志语义更新。`query_memory` 的 `retrieval.assoc` 公开 `iterations`/`converged`/`stop_reason`/`residual`；`memory_feedback`/`query_memory` 的 helped 回执含权重前后与未生效原因，仅在响应内联。关键参数：`concept.promote_edge_type` 默认 `related`（`none` 关闭）、`concept.promote_min_refs` 默认 2（范围 2..20）、`search.related.max_iters` 默认 64（范围 1..200）、`anchor.max_per_session`/`max_per_ide`/`max_per_global` 默认 256/16/8、`anchor.create_rate_per_day` 默认 50（只告警不拦新建）、`anchor.host_auto_create_enabled` 默认开。

### DSH 会话原文日志（默认开启）

- v5.1.2 起，DSH 场景下的原文日志链路在用户未显式关闭时**默认开启**，且仅限 DSH 宿主（不连带启用其他宿主、旧 hooks/capture 链路）。DSH 插件设置页提供「DSH 会话原文检索」开关（字段 `dshSourceLogEnabled`，默认显示开启，可键盘操作/读屏，持久化到当前 DSH profile）。
- 索引对象只有你在 DSH 会话中**本人发送、以追加提交（append）方式落盘**的原文文本块；助手回答、工具调用/结果、系统消息、插件/运行时注入、surface 替换/压缩产生的 model-only 副本都不计入。KnowU 只保存稳定指针与可重建派生索引，不另存原文全文或全量会话副本；原文始终由 DSH 会话存储回读，回读前校验 offset（Unicode 码点）/sha256（精确切片的 UTF-8 字节）等完整性要素，篡改/越界/缺失/损坏会明确报错，不返回伪造正文。
- `log_search` 逐条标注 `source_layer=memory|log`（记忆层/原文层）；`source_layer=memory` 只查记忆层、不报原文层降级，`source_layer=log` 不把记忆命中冒充原文层，`source_layer=all` 只对回读校验通过的原文项给 `snippet`/`content`（`include_content=true` 才给正文）；同片段与记忆命中时优先记忆节点。查询只读：不签 `query_id`、不写曝光、不连 P、不抽词、不自动建节点。
- 旧键 `capture.log_layer` 已退役：设置列表中隐藏，只可经 `settings_get`/`settings_history` 只读回显并标 `deprecated`；任何写入/确认/重置返回 `SETTINGS_KEY_DEPRECATED` 且零写入，替代入口是插件设置页。升级时旧显式关闭保持关闭，旧无覆盖/旧开按新默认开，迁移不改写旧 KnowU 参数文件；读不到/无法判定/保存失败时闭闸（fail-closed）。
- 关闭提交成功后立即停止读取新原文和写入索引、清空待办并丢弃在途迟到结果；已开始的一次只读查询可完成，已沉淀记忆节点经既有指针的显式出处回读仍可用。`log_search` 原文层明确返回 `log_layer_disabled` + 原因，不伪装为“无结果”，记忆层照常可用；关闭不删除 DSH 会话或 KnowU 记忆，重新开启后补齐关闭期间及此前已落盘未索引的会话。
- **隐私**：KnowU 不会自动脱敏；检索返回的原文会作为工具结果进入当前模型上下文，可能随 DSH 对话发给模型提供方。索引与回读桥只走本机回环与随机凭据，不记录原文/查询文本到日志、不向外部发送原文或派生数据；索引异步、有界、幂等，不阻塞 DSH 对话/设置页。

模型下载控制（不需要 GUI）：

```powershell
$cli = Join-Path $env:DSH_PROFILE_DIR "node_modules\dsh-knowu\bin\dsh-knowu-access.mjs"
$env:ELECTRON_RUN_AS_NODE = "1"
& $env:DSH_NODE_EXECUTABLE $cli model status --json            # 状态、进度、自动下载开关与联网说明
& $env:DSH_NODE_EXECUTABLE $cli model retry --json             # 手动触发/重试（auto_download=false 时也允许）
& $env:DSH_NODE_EXECUTABLE $cli model auto-download off --json # 关闭自动下载（之后自动触发直接返回，不发请求）
& $env:DSH_NODE_EXECUTABLE $cli model auto-download on --json  # 重新开启
```

**默认行为提示**：默认主动记笔记开启，但 `agent_inferred`（模型主动写入）的笔记默认**不会**自动注入提醒，
只能被 `query_memory` 主动检索；需要自动提醒时可在 `inject.source_allow` 中显式加入 `agent_inferred`
（会扩大自动注入范围，请自行评估提示注入风险），或用模型声明的 `source=user_direct` 保存。详见用户指南。

## 联网例外与降级

除以下白名单例外，KnowU 只做本机回环通信，不发起外部网络请求：

- **嵌入模型下载**：只请求配置的 `model.embedding.sources` 白名单（默认 `hf-mirror.com` → `modelscope.cn` → `huggingface.co`，按序自动回退）
  中 `model_manifest.json` 清单内的 12 个文件，逐文件校验大小与 SHA-256；请求不携带记忆内容、用户原文或查询，
  不带 Cookie/鉴权。复用已就绪模型时不再下载。
- **便携运行时首次引导**：仅首次安装/启动时按清单先从 ModelScope（国内）下载运行时归档，失败后回退 GitHub Releases 资产，并校验归档 SHA-256 与逐文件清单；运行时归档只含第三方运行环境，KnowU 引擎源码随插件包分发、不经网络额外下载，不碰记忆数据。

本版（v5.1.3）不包含版本检查与自动升级，不发起版本检查/升级外联。版本检查与自动升级规划在 v5.4.0 的受控出网白名单（KU-PRD-C-6005），本版不启用；规划包含开关、告知、版本元数据与升级包校验、失败回滚。

**降级**：模型未就绪（未下载、下载中或失败）不阻塞引擎启动、写入与关键词检索；语义检索按状态如实降级为
关键词检索。关闭自动下载后，可在 DSH 会话执行包内 CLI 的 `model retry` 手动重试。运行时尚未就绪时插件如实报告
`degraded`，不会伪报 `ok`。

首次运行会在 `memory_status` 的 `network_notice` 字段返回一次性联网例外提示。

**首启/冷启动耗时与完整性**：运行时下载后的校验与解压，以及每次冷启动对运行时清单（26,824 个文件、约 906MB）
的逐文件 SHA-256 校验都在 Node worker 线程执行，不再阻塞 DSH 主进程事件循环；但完整性校验没有降级——每次启动
仍完整校验运行时清单（此后才拉起引擎），模型预热也会在引擎后台线程完整校验 12 个文件（约 2.3GB）。因此
DSH 保持响应，但引擎启动/语义检索就绪可能需要等待；模型未就绪不影响引擎 `engine_state=running`、写入与关键词检索。
详见[用户指南](docs/user-guide.md) §3.5 与[安装与回滚](docs/install.md)。

## 文档

- [安装与回滚](docs/install.md)：公开安装方式、首次启动与落位校验、接入/自检、停用旧 hooks/竞争性 MCP 条目、模型获取、离线降级、卸载与回滚。
- [用户指南](docs/user-guide.md)：工具与典型用法、模型控制、联网例外、故障排查。
- [Agent 代装指引](docs/agent-install.md)：给 Agent 的前置检查、命令、验收与禁止事项。
- [配置说明](docs/configuration.md)：外置配置、参数覆盖文件与关键参数。
- [架构概览](docs/design.md)：模块边界、数据流与运行目录。
- [参数参考](docs/reference/parameters.md)：由参数注册表自动生成的完整参数表。
- [机器可读契约](spec/README.md)：MCP 工具面、内部 HTTP 路由、提示词块与运行时接口契约快照。
- [更新日志](CHANGELOG.md)
- 随包手册：[plugin/user-guide.md](plugin/user-guide.md)（模型获取与联网例外）。

## 本地开发

在本仓库动手的 Agent 请先读 [AGENTS.md](AGENTS.md)。用户与安装说明以本 README 与 `docs/` 为准。

环境：Python ≥ 3.11（便携运行时为 3.11.9）、Node ≥ 24、uv 与 npm。

```powershell
uv sync --frozen          # Python 依赖（uv.lock 为唯一锁）
npm ci                    # Node 依赖（无第三方运行时依赖）
python -m unittest discover -s tests -t .
node scripts/generate_plugin_generated.mjs --check
node --test "tests/plugin/*.test.mjs"
python -m scripts.freeze_runtime_contracts --check
python -m scripts.generate_parameter_reference --check
```

重新生成派生物：

```powershell
python -m scripts.generate_mcp_catalog          # spec/ct03_prompt_block.json -> m4_channels_hosts/mcp/stable_core.py
python -m scripts.freeze_runtime_contracts      # 运行时事实 -> spec/ct01_engine_mcp_tools.json、spec/ct02_internal_http.json
node scripts/generate_plugin_generated.mjs      # spec/ct03_prompt_block.json + registry -> plugin/generated/{stable-core.mjs,parameters.mjs}
python -m scripts.generate_parameter_reference  # registry.json -> docs/reference/parameters.md
```

只读冷启动冒烟：`python -m composition --config config/app.example.json --selfcheck`。

CI（`.github/workflows/quality-gates.yml`）在 Linux（Python 3.12）与 Windows（Python 3.11，接近便携运行时版本）各跑一遍全量 Python/Node 测试与生成物检查；Linux 另校验依赖 lock、wheel 安装导入冒烟与 npm 包成员（含引擎源码/数据）。同一分支上的旧 PR 运行会被自动取消，`main` 上的验证运行不互相取消。

### 文档同步检查（改代码前先看）

改到**用户可见面**（`index.mjs`、`plugin/`、`bin/`、`config/`、`cordis.patch.yml`、`locale/`、引擎包
`common/`+`composition/`+`m1_memory_core/`–`m6_experience/`、`m4_channels_hosts/mcp/tool_specs.json`、
`m2_memory_policy/parameters/registry.json`、`spec/`、`package.json`、`pyproject.toml`、`model_manifest.json`、
`components.json`、`index.json`）时，**同一个提交/PR 必须同步更新至少一份公开文档**：`README.md`、
`CHANGELOG.md`、`docs/**/*.md`、`plugin/user-guide.md`、`spec/README.md` 或 `THIRD_PARTY_NOTICES.md`
（`docs/` 下图片等非 Markdown 资源不算）。只改 `.github/`、`tests/`、`scripts/`、锁文件/许可证或仅改文档不需要同步文档；
改名按旧、新路径两侧计入（改名进 `tests/` 等豁免目录同样会触发）。确无文档影响（纯重构/格式化等）时，在**最终进入 main 的提交信息**里写一行
`Docs-Impact: none — 具体原因`（整行格式，原因至少 4 个字，不照抄占位符；PR 说明不算）。正常推送看本次 head 提交；PR 看 PR 的 head 提交；
merge/squash 合并时须把该行保留在最终合并/压缩提交信息里，否则合并后的 push 检查会失败。

CI 的 `readme-sync` job 与本地检查跑同一个脚本：

```powershell
python scripts/check_readme_sync.py                                # 本地：工作区 vs HEAD
python scripts/check_readme_sync.py --base origin/main --head HEAD # 分支/提交区间（按 merge-base）
python scripts/check_readme_sync.py --static-only                  # 只查 README 文档索引与相对链接
python -m unittest tests.test_readme_sync                          # 脚本单测
```

脚本还会静态校验：README「文档」索引必须覆盖 `docs/**/*.md`、`CHANGELOG.md`、`spec/README.md`、
`plugin/user-guide.md`，且 README 中的相对链接必须指向存在的文件。失败时会列出触发的路径分组、
需要核对的文档章节，以及豁免写法。

## 目录与组件

- `m1_memory_core/`：稳定记忆对象、存储、检索与嵌入端口。
- `m2_memory_policy/`：唯一参数源、注入策略、写入策略与检索策略。
- `m3_data_governance/`：归档/恢复、迁移与对账。
- `m4_channels_hosts/`：DSH 插件适配、MCP、内部 HTTP、回环运行时、自检。
- `m5_platform/`：模型与运行时下载、校验、模型生命周期、运行时监督。
- `m6_experience/`：V1 仅保留边界说明。
- `common/`（L0 基础）、`composition/`（唯一组合根）、`plugin/`（插件 JS 侧）、`bin/`（MCP 代理与接入 CLI）、
  `spec/`（机器可读契约快照）、`docs/`（公开文档）、`tests/`（产品测试）、`scripts/`（生成器与校验工具）。
- 组件、依赖与测试命令的唯一机器可读声明：根 `components.json`。

## 许可

[AGPL-3.0-only](LICENSE)（KnowU 自有 JS 插件与随插件包分发的 Python 引擎源码均为 AGPL-3.0-only）。第三方组件与随运行时归档分发的第三方软件许可见 [NOTICE](NOTICE)、
[THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md) 与 `licenses/`；完整机器可读第三方清单已随 Release 资产分发。
BAAI/bge-m3 模型不随 npm 包、wheel、便携运行时归档或数据集分发，由引擎按 `model_manifest.json` 从 hf-mirror、ModelScope、Hugging Face 等上游源下载并校验 12 个文件的大小与 SHA-256；上游模型卡与元数据标注 MIT，提供方/版权方为 BAAI（北京智源人工智能研究院），上游链接见 [Hugging Face](https://huggingface.co/BAAI/bge-m3) 与 [ModelScope](https://www.modelscope.cn/models/BAAI/bge-m3)；若以后随包分发，需保留 MIT 许可与版权声明。
