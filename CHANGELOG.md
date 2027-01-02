# Changelog

## 5.1.3 – 2027-01-02

v5.1.3 是 v5.1.2 之上的修复版本：`selfcheck` 新增第 4 项只读 `managed_block` 检查（四项全 `ok` 才整体 `ok`），并新增提示词接入的一次性通知（任意真实用户会话的下一步（step 1）检测到托管块缺失或结构异常时提示助手；每 `data_root` × 缺失周期 × `notice_id` 只提示一次；缺块或结构异常时不会静默创建/修复，缺失需用户明确同意后才由助手按文档显式执行 CLI `apply`，结构异常只提醒备份后人工修复；已有合法托管块（包括合法但 stale 的块）仍按既有行为自动刷新跟随当前参数）；v5.1.2/v5.1.1/v5.1.0 的历史发布记录不变。**版本状态**：本版为当前版本 **v5.1.3**，安装请使用 `dsh-knowu@5.1.3`。**正式发布（2027-01-02）**：v5.1.3 已正式发布（[GitHub Release v5.1.3](https://github.com/sc-Mars/dsh-KnowU/releases/tag/v5.1.3)，id `507536702`，non-draft/non-prerelease，published `2027-01-02T11:27:07Z`，15 个资产正式发布；附注 tag `v5.1.3` 对象 `986ae35574c4ce885e2ae43837ddab2a14c86d31` → peeled `bffd3f604b50d4240bdf6bf0ab5a8cbc5acc2b05`，代码提交 `321fb328…`、索引提交 `bffd3f60…`）。npm latest 为 `dsh-knowu@5.1.3`（`dist-tags.latest=5.1.3`），发布时间 `2027-01-02T11:31:34Z`；npm tarball 与 Release 的 `dsh-knowu-5.1.3.tgz` 逐字节一致（2,235,882B、SHA-256 `949c86f566761cff3556830d7b47be17a9fba8098f4b14b5c536cb5eb30ef6ad`、304 个文件），integrity `sha512-jtt2uuie2GvOzxL5kbK/Sc2pbBUcX0vJKap+Y1At2fDOVkhprw8Ovoqhs4/NHYqPsmzEtXdvp3WNkSc/cPQiXg==`、shasum `b6cdb6664aa912b54f6a8ac9799f0d2b300c0849`，provenance/attestations（npm publish attestation v0.1 + SLSA provenance v1，2 条）已核对。代码 CI run `53278781729` 三 job（quality-gates / readme-sync / windows-python311）success（Linux quality-gates：Python 1235 项 OK、skip 1，Node 214 pass / 0 skip / 0 fail；Windows Python 3.11：Python 1235 项 OK、skip 1，Node 214 pass / 0 skip / 0 fail；包成员 304；本机 Windows Node 214 项为 213 pass / 1 skip / 0 fail，该 skip 因本机无 symlink 权限、未在 CI 出现），索引 CI run `53280265831` 三 job success（Linux quality-gates 与 Windows Python 3.11 均 Python 1235 项 OK、skip 1，Node 214 pass / 0 skip / 0 fail），`event=release` 的 publish run `53290847517` success（npm 发布步骤成功；registry 传播/轮询验证步骤按设计在未即时可见时 warning 后 exit 0，真实 registry 出现时间以 `2027-01-02T11:31:34Z` 记录）。v5.1.3 只做一次正式发布。

### 修复

- **selfcheck 增加第 4 项只读 `managed_block`（#6）**：检查 `{DSH_HOME}/AGENTS.md` 中托管块实际生效情况，沿用既有 7 字段检查结构，不新增顶层字段或 status。判定：文件不存在或无 begin/end 块 → `managed_block_missing`；标记结构非法 → `managed_block_malformed`（内联多个 begin 仍归 malformed，不误判 duplicate）；多个托管块 → `managed_block_duplicate`；存在合法块但与当前有效参数（含热改 `note_taking.*`）渲染结果不一致 → `managed_block_stale`；非法 UTF-8/读取失败 → `prompt_file_unreadable`。均报 `degraded` 并写入 `reasons[]` 附 `hint`。该检查只读，不创建/刷新/修复/写备份，不要求 `apply-receipt.json` 存在；期望块与 MCP instructions 校验共用同一有效 `params` 与 `desiredBlock(params, {silent:true})`。插件已安装时无论前三项结果如何都照常执行；插件未安装时整体状态为 `absent`（不是 `degraded`），仍返回 4 条 checks，第 4 条为 `skipped`/`blocked_by_plugin_not_installed`。整体 `ok` 收紧为「4 条 checks 全 ok」。
- **提示词接入的一次性通知（#5）**：在任意真实用户会话的下一步（`agent/pre-step` step 1）的真实用户输入（`latestUserText` 非空、`sessionId` 存在、未 abort、decision 非 reject）上，独立于记忆注入是否命中、工作区解析与引擎就绪，追加一条 `pluginMessage`（会话内 `role:"user"`、`source.kind:"plugin:dsh-knowu"` 注入，不是用户发言；在真实 DSH 头宿主（无界面）+ 本地脚本模型端点验证中，一次性通知进入请求对话存储；不保证真实模型必定转达，也不保证人类 GUI 直接可见；设置页/斜杠命令不在本版）。缺块时要求模型用白话告知用户「还差一步提示词接入」、说明影响并先征得明确同意，才按安装文档用 DSH 自带 Node 执行已安装包内 `bin/dsh-knowu-access.mjs` 的 `apply`（`dsh-knowu-access` 不在 PATH；写前自动备份、块外文本逐字保留）；结构异常（malformed/duplicate）告知自动刷新与 apply 都会拒绝写入并保留原字节、需按文档备份后人工修复，不提示直接运行 apply；`stale` 与 `prompt_file_unreadable` 不发提示（分别由边界刷新/selfcheck 报告）。状态独立于记忆注入去重/计数，不依赖 cwd/引擎。
- **提示状态机与接入命令联动**：每个 `data_root` × 每个缺失周期 × 每个 `notice_id` 最多提示一次；`notice_id` 为 `prompt_block_missing_v1`（缺块）与 `prompt_block_abnormal_v1`（结构异常，`reason_code` 区分 malformed/duplicate）。状态原子写入 `{data_root}/connect/prompt-block-notice.json`（`schema_version=1`，`notices` 以 `notice_id` 为键，记录 `notice_id`、`state: "delivered"|"declined"`、`reason_code`、`updated_at`，投递记录可带 `session_id`）。仅在消息确实追加进本轮决策后写 `delivered`；标记写失败时本进程仍至多提示一次且不影响会话；进程内闭包标志防并发重复。块恢复为合法存在（真实成功 `apply` 含 `unchanged`，或刷新读到已存在且合法块）清除/复位标记，之后再次缺失是新周期；进程内按状态文件绝对路径维护恢复代际，`clearPromptBlockNoticeState` 成功（含状态文件不存在）即递增，控制器在 evaluate/commit 前采纳并复位写失败回退与在途认领，旧代际 plan 提交不再写 delivered（commit 前复查块状态，已恢复合法块时同样不写）；真实成功 `unapply`（含本就无块时显式执行）与完整成功 `rollback` 写入 `declined` 并不再提示；`--dry-run`、失败或部分失败不写，`runApply --dry-run` 不清标记。不新增关闭提示的 UI 或配置开关，不改 M2 参数 registry，不改 AGENTS 写入安全边界。
- **共享只读分类与安全边界**：`plugin/lib/managed-block.mjs` 抽出纯函数 `classifyManagedBlock(buf, params)` 与只读文件包装 `inspectManagedBlockFile(targetPath, params)`（返回 `status`/`reason_code`/`message`/`hint`/`present`/`structure_valid`/`block_count`/`block_version`/`block_sha256`/`outside_sha256`/`expected_sha256` 等），供 selfcheck、提示词接入一次性通知与刷新侧的「合法块存在」判定共用；`managedBlockPath(paths)` 移入该模块并由 `managed-block-refresh.mjs` 兼容再导出。既有自动刷新语义不变：不创建缺失块、不修复结构异常块、仅对已有合法块按当前参数幂等更新、写前备份、锁内原子替换、块外字节逐字保留、失败保留旧块并告警。`runApply`/`runUnapply`/`runRollback` 仅在真实成功路径联动提示状态（dry-run 不写）。

### 行为变化与兼容性

- **已安装并启用 dsh-knowu 的场景，`selfcheck` 从 3 条 checks 变为 4 条**：末尾新增 `managed_block`。整体 `ok` 的含义收紧为「插件已安装并启用（profile + 运行态 `plugin_loaded`）」**且**「提示词已接入（`{DSH_HOME}/AGENTS.md` 托管块存在、合法且与当前有效参数渲染结果一致）」。未 apply 或托管块异常/过期/不可读时，结果由原来的 `ok` 变为 `degraded`，`--hard-fail` 由返回 0 变为返回 1。
- **硬编码检查数量的外部脚本需调整**：`checks.length === 3`（或假定恰有三项）应改为按 `id` 查找 `managed_block`，或使用「四项全 `ok` / 整体 `status === "ok"` / `--hard-fail` 退出码」判定。`schema_version=1`、`contract_version`（`KU-PLUGIN-CONTRACT-v5.0.0-1`）、status 三值（`ok`/`degraded`/`absent`）、check 的 7 字段、退出码数值与档位（默认写出即 0、`--hard-fail` 仅非 ok 为 1、结果写失败为 2）均不变；行为变化仅在缺块/异常/过期时 `ok→degraded`、`--hard-fail` 0→1。插件未安装时整体状态为 `absent`（不是 `degraded`），仍返回 4 条 checks，第 4 条为 `skipped`/`blocked_by_plugin_not_installed`；默认档（包括 `absent`）写出结果即 exit 0，`--hard-fail` 对任何非 `ok`（含 `absent`）均返回 1，结果写失败返回 2；前两项与第 4 条的未安装行为同构。
- **新增一次性提示，但未改变任何写入授权**：提示只发生在插件已加载后任意真实用户会话的下一步（step 1）的会话内注入中；提示本身不自动执行 apply、不静默创建缺失块、不静默修复结构异常块；`apply` 仍需用户明确同意；已有合法托管块（包括合法但 stale 的块）仍按既有行为自动刷新跟随当前参数。缺块提示与结构异常提示分开，结构异常不会提示直接运行 apply。`stale` 与 `prompt_file_unreadable` 不发提示。提示状态文件位于 `{data_root}/connect/prompt-block-notice.json`，不按 profile/版本重复；新 `data_root` 自然重新提示一次。
- **未改动的契约与默认值**：M2 参数 registry/默认值（1.2.0 / 238 键）、CT-3 stable-core 提示词文本与默认渲染哈希、工具面、MCP instructions 校验逻辑、AGENTS 托管块字节算法与安全承诺（不静默创建/修复、写前备份、块外逐字保留）均未改动；生成物 `node scripts/generate_plugin_generated.mjs --check`、契约冻结与参数参考 `--check` 不变。

### 正式发布核验（2027-01-02）

- 代码 CI run `53278781729` 三 job（`quality-gates` / `README / docs sync` / `Windows / Python 3.11 regression`）success（Linux `quality-gates`：Python 1235 项 OK、skip 1，Node 214 pass / 0 skip / 0 fail；Windows `Python 3.11 regression`：Python 1235 项 OK、skip 1，Node 214 pass / 0 skip / 0 fail；包成员 304 文件 / 2,235,882B / 236 个引擎文件）；索引 CI run `53280265831` 三 job success（Linux `quality-gates` 与 Windows `Python 3.11 regression` 均 Python 1235 项 OK、skip 1，Node 214 pass / 0 skip / 0 fail）；本机 Windows 质量门（`prep-v513/logs/gates-code`，2027-01-02）Node 214 项：213 pass / 1 skip / 0 fail（skip 项为 `atomicReplace/runManagedOperation refuse symlink targets…`，原因 `symlink creation unavailable on this host: EPERM`；CI 两平台无此 skip）；附注 tag `v5.1.3` 对象 `986ae35574c4ce885e2ae43837ddab2a14c86d31` → peeled `bffd3f604b50d4240bdf6bf0ab5a8cbc5acc2b05`，代码提交 `321fb328f6924d72e7b05f9d589570b043e3c2d1`、索引提交 `bffd3f604b50d4240bdf6bf0ab5a8cbc5acc2b05`；GitHub Release v5.1.3 id `507536702`，non-draft/non-prerelease，published `2027-01-02T11:27:07Z`，15 个资产正式发布（总字节 273,197,345）；`event=release` 的 publish run `53290847517` success（npm 发布步骤成功；registry 传播/轮询验证步骤按设计在未即时可见时 warning 后 exit 0）；npm `dsh-knowu@5.1.3` 已发布且 npm latest 为 `5.1.3`，发布时间 `2027-01-02T11:31:34Z`（独立核验首见 `2027-01-02T11:31:36Z`），integrity `sha512-jtt2uuie2GvOzxL5kbK/Sc2pbBUcX0vJKap+Y1At2fDOVkhprw8Ovoqhs4/NHYqPsmzEtXdvp3WNkSc/cPQiXg==`、shasum `b6cdb6664aa912b54f6a8ac9799f0d2b300c0849`，tarball 2,235,882B、SHA-256 `949c86f566761cff3556830d7b47be17a9fba8098f4b14b5c536cb5eb30ef6ad`、304 个文件（unpackedSize 8,614,871B），与 Release tgz 及本地最终 tgz 逐字节一致，`_npmUser=GitHub Actions`、signatures 2，provenance/attestations（npm publish attestation v0.1 + SLSA provenance v1，2 条）已核对。最终资产哈希：tgz `949c86f566761cff3556830d7b47be17a9fba8098f4b14b5c536cb5eb30ef6ad`、wheel `e5349b039c6d3c900cf02b7f3183f1012d242091884bcf627582d30a6a7a0c02`（768,312B）、runtime zip `9979bced324d19fff3a94d6976768c053be4d9fbe5dc4ffdbc2b774511354109`（270,011,845B，沿用未重打）、delivery-manifest `ca199fb41387c69a9aba47845303ab6b780974b0f591c5c1abb0990ee0dd1d2a`（8,799B）、SHA256SUMS.txt `38cea98dbf5efb7314f7135567894d81a96fbb737761fef5a8233c835a1315c5`（1,245B）、runtime-build-info `a4da4750d9c3b04ad30312476c0882b878c21a19e710a18e3f075effe4882849`（1,892B）。

### 验证与边界

- 在真实 DSH 头宿主（无界面）+ 本地脚本模型端点验证中，一次性通知进入请求对话存储（会话内 `role:"user"`、`source.kind:"plugin:dsh-knowu"` 的插件注入，不是用户发言）；不保证真实模型必定转达，也不保证人类 GUI 直接可见；设置页/斜杠命令不在本版。
- 缺块或结构异常时不会静默创建/修复托管块；缺失时提示模型先说明影响并征得用户明确同意，才由助手按安装文档用 DSH 自带 Node 显式执行已安装包内 CLI `apply`；已有合法托管块（包括合法但 stale 的块）仍按既有行为自动刷新跟随当前参数；结构异常（malformed/duplicate）时自动刷新与 `apply` 都拒绝写入并保留原字节，只提示按文档备份后人工修复、不自动写入；`stale` 与 `prompt_file_unreadable` 不发提示。
- 本版未追加真实模型转达或人类 GUI 测试；上述边界即本版的验证结论范围。

## 5.1.2 – 2027-01-02

v5.1.2 是 v5.1.1 之上的 **b 级增量版本**：v5.1.1 为不新增产品需求的补丁发行版，继承 v5.1.0 的完整 V2 记忆范围（10 个父范围 / 55 条叶条款）；v5.1.0 未发布、v5.1.1 已于 2027-01-01 正式发布的历史保持不变。本版新增 16 条独立可验收叶条款，覆盖 DSH 原文日志层、F2/M-160 抽词回写与原文片段 P 口径、F1/M-158 概念升格、F3 锚点治理与 IDE/全局自动创建、行为体验优化及发布文档一致性；旧条款原文、已发布 v5.1.1 制品、旧 tag、历史 CHANGELOG 段与旧目录均不改。**版本状态**：本版为当前版本 **v5.1.2**，安装请使用 `dsh-knowu@5.1.2`；历史版本 v5.1.0 未发布、v5.1.1 已于 2027-01-01 正式发布的事实保持不变。**正式发布（2027-01-02）**：v5.1.2 已正式发布（[GitHub Release v5.1.2](https://github.com/sc-Mars/dsh-KnowU/releases/tag/v5.1.2)，non-draft/non-prerelease，published `2027-01-02T04:57:02Z`，15 个资产正式发布；附注 tag `v5.1.2` 对象 `afcf9bec5be0168c100ab5d11349fcd6cd3d0167` → peeled `15b2c384039eca4dd631217a804a80cecb1e53ab`，代码提交 `00e7264b…`、索引提交 `15b2c384…`）。npm latest 为 `dsh-knowu@5.1.2`（`dist-tags.latest=5.1.2`），发布时间 `2027-01-02T05:01:33.316Z`；npm tarball 与 Release 的 `dsh-knowu-5.1.2.tgz` 逐字节一致（2,216,448B、SHA-256 `b0f08f11…`、303 个文件），provenance/attestations（npm publish attestation + SLSA provenance v1）已核对。代码 CI run `53246220060` 三 job（quality-gates / readme-sync / windows-python311）success（38/38 steps；Python 1228 OK、skip 1；Node 196/196），索引 CI run `53247151809` 三 job success（38/38 steps），`event=release` 的 publish run `53251065147` success（12 steps success、1 条件 skip；registry 轮询验证步骤按设计在未即时可见时 warning 后 exit 0，真实 registry 出现时间以 `2027-01-02T05:01:33.316Z` 记录）。v5.1.2 只做一次正式发布。

### 新增与变更

- **DSH 会话原文日志层（默认开启）**：DSH 场景下，面向最终用户的原文日志链路在用户未显式关闭时默认开启，只支持 DSH 宿主，只启用 DSH 已落盘会话的用户原文链路；不连带启用其他宿主（Trae/WorkBuddy/豆包等）、旧 hooks/capture 或其他旧采集链路，旧 capture 的默认关闭状态不变。DSH 插件设置页提供清晰、可键盘操作、可读屏的原文日志开关（字段 `dshSourceLogEnabled`，默认显示开启）与当前状态说明，值持久化到当前 DSH profile，重启后保持；保存失败/冲突/断连时控件回到宿主最新值并就地显示错误，不谎称生效、不出现半开状态。
- **原文范围与来源判定**：索引对象仅限 DSH 会话中用户本人发送、以追加提交（append）方式落盘的原文文本块；助手回答、工具调用/结果、系统/开发者消息、插件与运行时注入不进入原文索引；由 surface 替换/压缩产生的 model-only 替换副本不是用户发送原文，不计入（旧事件无 `surfaceOp` 的兼容口径按定稿设计固定并有测试）。索引器与宿主回读使用同一来源判定（用户来源 + append 来源）。KnowU 仅保存稳定指针与可重建的派生索引/检索数据，不另存原文全文或全量会话副本，原文始终由宿主会话存储回读。该链路不承诺自动敏感信息脱敏；检索返回的原文会作为工具结果进入模型上下文，可能随宿主对话发给模型提供方，设置页与文档已如实说明。
- **旧键退役与迁移**：旧 `capture.log_layer` 对用户退役——在设置列表中隐藏，只可经 `settings_get`/`settings_history` 只读回显并标注 `deprecated`；任何写入/确认/重置请求返回 `SETTINGS_KEY_DEPRECATED`、零写入、不签发也不消费 token，并引导到 DSH 插件设置页；旧键不得与新开关双写，也不再是运行时权威。升级时旧显式关闭保持关闭；旧无覆盖/旧开在未显式关闭时按新默认开；迁移不改写旧 KnowU 参数文件内容；无法判定或失败时关闭闸门（fail-closed），不因读不到旧设置而暗中默认开启；用户新的显式选择优先并跨重启保持。旧显式 `anchor.overflow_policy=reject_new` 兼容加载并归一为 `archive_lru`（见下）。
- **关闭即停与重开补齐**：关闭提交成功后立即停止读取新的宿主原文、写入索引，清空待办并丢弃在途迟到结果；已开始的一次只读查询可完成；已沉淀记忆节点经既有指针的显式出处回读（`read_memory`）保留，不属于新采集；此后新落盘内容不得新增索引行。`log_search` 原文层明确返回已关闭/降级状态与原因（`log_layer_disabled` + `disabled_cause`），不静默伪装成“无结果”，也不把记忆层结果冒充原文层；记忆层仍正常可用。关闭不删除任何 DSH 会话或 KnowU 记忆；重新开启后补齐关闭期间及此前已落盘但未索引的会话。
- **索引、双层检索与指针回读**：对 DSH 真实已落盘、append 来源的用户原文自动建立可重建、按场景归属的派生索引；重复同步幂等、不产生重复索引；turn 内容/切片变化时原子替换旧片段；会话删除只清理该会话派生索引行，一次删除事件含多个会话时逐个清理，幂等且不阻塞宿主删除。索引实例变化时对账，旧数据可重建、不残留过期片段。索引异步、有界、幂等，不阻塞 DSH 对话/设置页；索引与回读桥只用本机回环与随机凭据，不记录原文/查询文本到日志，不向外部发送原文或派生数据。`log_search` 逐条保留并明确 `source_layer=memory|log`（另给记忆层/原文层标签）；memory 条带 `node_id`，log 条带 `ref_id`、`reference_pointers`、`readback_status`；`source_layer=memory` 不查询原文层、不报原文层降级；`source_layer=log` 不把记忆命中伪装为原文层；`source_layer=all` 只对回读校验通过的原文项给 `snippet`/`content`；同片段与记忆节点同时命中时去重并优先返回记忆节点。查询只读：不签 `query_id`、不写曝光、不连 P、不抽词回写、不自动建节点。原文指针包含 host（=dsh）、session、turn、offset（Unicode 码点）、sha256（精确回读切片的 UTF-8 字节）等稳定定位与完整性要素；只有回读与完整性校验通过才给 `snippet`，`include_content=true` 才给正文；篡改 1 字节、offset 越界/跨度不符、会话/指针缺失、索引损坏/不可用等分别返回明确可区分的错误/降级原因，失败项不排成正常命中、不返回伪造或错配文本，原文层失败不影响记忆层。新增 3 条日志层内部路由（状态/同步/按会话清理），内部 HTTP 路由仍为 11 条（2 条公开 + 9 条内部）。
- **F2/M-160 六条长期口径**：①首轮原文路线不连 P——普通检索第一轮/简单档不调用原文片段路线（沉淀节点 A ↔ 查询侧词节点 B），不产生或增强该路线 P，第一轮即使命中已沉淀节点也不连 A—B，只有完整档/钻取轮可连（最强路径等既有 P 路由不变）；②节点抽词回写总开关与首轮开关默认均为开且首轮运行，热参数可显式关闭（关首轮只停首轮、完整档仍运行；关总开关两档都不写、查询结果照常返回），不以影子模式替代真写；③同轮重复节点对只加一次且持久成立——以持久边账本为权威，同一 `(edge, query_id, 轮次)` 的去重在同一次原子存储事务内完成（事务内账本精确回查 + 原子 P-link 写入，不依赖进程内存锁），跨进程重启、清缓存/淘汰、并发/重试、正反序重放与两路同时命中均不双记，轮次键（`query_id` + 轮次标识）显式一致；④两路共用受控 P 入口、同一通道上限与饱和步长，单点累计始终 ≤0.3（默认步长 0.05），到 0.3 后继续为 noop，两路不各记独立上限，U/A 独立通道不变；⑤原文片段不拆词——原文路线 B 端只来自查询侧（关键词取被查关键词节点、语义取查询语句拆词节点），不得从原文片段/参考原文文本抽词、派生词节点或边，查询侧无词时返回 `no_query_terms` 且零节点/零边写入；⑥不自动建沉淀节点——没有 active 且带参考原文、指针命中该片段的既有沉淀节点时整条原文路线 no-op。删去参数描述中 M-160“暂定”字样，写入长期口径。
- **F1/M-158 概念升格**：`concept.promote_edge_type` 默认 `related`，`none` 保留为关闭值（照常完成节点/阈值/证据/操作记录但不写连接边），非法值拒绝，热生效；`concept.promote_min_refs` 真正接通，默认 2、范围 2..20、越界拒绝、热改即时生效。同一场景内同一名词被足够数量**不同、有效、非空壳**的源卡引用时，创建/复用一个普通上位节点（标题=概念名、正文空、普通节点属性），为每个“源卡—概念节点”对写一条普通 `related` 边；不新增节点/边类型，不建 hub/term 边、不写 `promote_bias`、不伪造 U/A。同卡多次提及只算一张；锚点、空壳词节点、空正文节点、异场景节点、概念节点自身不计；仅 active 且未被替代的普通节点有效。升格只能由唯一显式受控产品入口 MCP 工具 `promote_concept` 触发（不接受由宿主/调用方伪造场景，场景取当前上下文，入参不暴露 `scene_id`/`caller`/`host`）；保存记忆、写后钩子、后台任务、定期反思均不自动触发。升格为**快照式**：以操作记录固定的源卡集为准，后续新增引用卡不自动补边；重复升格只补齐记录源卡集的缺失边与受控 P。未显式覆盖的安装取新默认 `related`；显式覆盖 `none` 保持关闭；旧升格记录原样可复用、启动/后台不回填；旧 `none` 记录仅在用户显式再次升格（re-promote）且当前参数为 `related` 时，按记录源卡补齐一次 related 边与受控 P，切回 `none` 后不再补边。规则型 P 经既有受控 P 写入入口（统一上限/步长/证据/账本），每对每升格操作至多一次、单边累计 ≤0.3、跨重启/清缓存幂等、同对已有其他来源 related 边则复用不建第二条；按“概念节点 → 操作记录（固定 `source_node_ids`）→ 补齐 P”可自愈，故障注入重试后节点与操作记录各至多 1、每对恰一次 P。
- **F3 锚点治理**：分层容量默认值改为 **会话 256 / IDE 16 / 全局 8**（`anchor.max_per_session` / `anchor.max_per_ide` / `anchor.max_per_global`），均为热参数、下一次 ensure/新建即生效；场景锚点一场景一张、不占三层容量、不被三层容量归档，但仍计入每日告警；降低默认值/升级/启动/迁移/reconcile 均不扫描或归档既有锚点（存量 active/archived 状态与行数不变、不新增归档审计），只有此后新建超限时才按容量治理。超限唯一策略 `archive_lru`：只归档同层最近最少使用的 active 锚点直至 ≤ 上限，零物理删除、审计 `rows_deleted=0`、`recoverable=true`，普通知识节点与场景锚点不动；恢复保留原 id/created_at 并补齐缺失父边，恢复不算新建、不立即批量归档。`reject_new` 硬拒路径停用：不再保留该枚举或“拒绝建锚点”现行口径，不再抛 `E_ANCHOR_LIMIT`、不记 `anchor_limit_rejected`（删除旧 `E_ANCHOR_RATE_LIMITED`/`anchor_rate_limited` 拒绝路径）；新写 `reject_new` 被设置校验拒绝；旧显式配置兼容加载并在内存归一为 `archive_lru`（仅内存，不改文件），持久迁移（备份/原子改写/审计/二次启动不重复/仅改该键）在版本级先行门通过后进行，写失败本次仍按 `archive_lru` 运行并下次重试。`anchor.create_rate_per_day` 默认 50、类型/范围/热属性保留，语义修订为**全库每日新建锚点告警阈值（场景/会话/IDE/全局合计）**：按 `nodes.created_at` 落在同一 **UTC** 自然日的四类 `anchor:v1:` 实际新建成功计数（含当天随后归档的，事务回滚的不计）；复用、恢复、补绑定/reconcile、场景复用不计；超过阈值后每次真实新建仍成功，仅追加 `severity=warning` 审计（含阈值、当日已用数、kind/id、`created=true`），不拒绝、不回滚、不阻断。
- **IDE/全局锚点自动创建**：IDE 层=宿主接入域（如一个 DSH profile，不是工作区/会话/窗口），作用域键由已鉴权调用上下文中的可信宿主身份生成（DSH 插件基于当前 profile 的稳定标识），不使用 PID/端口/session/agent/workspace/窗口名/客户端自报版本；同一 profile 下跨 session/workspace 复用同一张 IDE 锚点，换非临时 profile 才新增；全局锚点每库唯一、键固定为 `global`。只在正常 `query_memory` 调用（含 DSH 自动注入的内部检索）且场景解析成功后自动 ensure：会话（既有，父=场景）、全局（无父）、IDE（父=全局，先全局后 IDE）；不在 save/read/list/settings 上创建 host 层；缺失/一半/非法宿主身份、临时/测试 profile、场景未解析/临时工作区时跳过且不报错、不降级 query、不回退猜测；父边为 structural 有向、程序自动维护并带程序证据，不写 U/A/P、`edge_snapshot` 或 snapshot 通道权重；结构边自动维护关闭时仍建/复用锚点、不写新边，再开启后续 ensure 补齐。旧库首次升级只幂等补齐既有绑定/父边，不新建锚点、不改状态、不归档、不计日阈值；历史 IDE/全局由升级后首次正常 DSH query 惰性各建一张。确定性 ID + 唯一约束 + 冲突复用 + 进程内串行保证重复/并发/重启只保留一份。单热开关 `anchor.host_auto_create_enabled` 默认开，关闭只停 IDE/全局新建、不删已有，再开后下一次 query 创建。四类锚点均计入日告警；仅 session/IDE/global 受三层容量约束；自动创建锚点仍受既有锚点排除开关（默认开启）排除，不进入召回/注入、不参与标题查重与合并，仍计入 `memory_status.anchor_count`（`card_count` 不含锚点，`type_counts` 不含锚点）。
- **默认阻尼收敛与可观测**：`search.related.max_iters` 出厂默认固定为 **64**，不按运行参数派生（范围 1..200、热可调、显式覆盖优先）；存在环或慢混合结构的 related 图在默认迭代上限与默认时间片内完成 L0 带重启阻尼扩散并收敛，不再因固定迭代上限过小系统性降级到 L1；α/μ/ε、λ/μ、转移归一化、扩散公式、边权重口径与 200ms/300ms 时间片预算不变，快收敛图的迭代次数、能量（容差 1e-12）与候选顺序不回归。`query_memory` 的 `retrieval.assoc` 以 additive 字段暴露 `iterations`、`converged`、`stop_reason`、`residual`；`residual` **仅最终结果由 B 真实执行迭代产生（`degraded_level=L0` 且 `method=B`）时为数值**（该次实际 `max_delta`），A/seed、L1–L3（含 B 后转 A）为 `null`，不对 L1/L2/L3 伪造 B 残差；超大/稠密慢混合图仍可能在时间片内降级（如 `b_timeout`），如实报告 `method`/原因/`stop_reason`/`residual`（`null`），不伪报预算结果。
- **空词壳、首次同名保存与 T10 不改写实质卡**：空词壳（`term_shell`）指正文归一化为空且来源为检索事件的 active 非锚点普通节点，不是实质知识卡。非空正文保存请求中，同场景同标题的活动词壳不计入 `same_title`/`exact` 实质候选，不触发 keep/supersede/merge 三选一；同标题仅有词壳时，第一次同名实质保存直接成功（`ok=true`、`node_id` 存在、无 `requires_choice`、无需 `duplicate_decision`）；同标题同时存在实质卡时，实质卡对实质卡的三选一语义不变、候选不含词壳。首次同名实质卡保存成功时，在同一原子提交中完成：落点实质卡落库；该场景同标题全部活动空词壳退出实质检索（以可回溯的替代关系保留、不删除）；该标题词条绑定改指落点实质卡；任一步失败全部回滚，不出现半退役/半重绑/悬挂/错误指向，重复保存幂等。检索排序在 `top_k` 截断之前完成内容层级分层：所有实质卡排在所有词壳之前、层内保持既有 `score` 顺序，`top_k=1`、简单档/预览与 agent 注入/内部检索同样不让词壳挤占实质卡位次；仅词壳命中时可返回（`simple_tier.source_field=title`、`has_body=false`），不把词壳从检索排除；`list_memory`/`memory_status`/`list_scenes` 继续隐藏词壳且计数不变。T10 抽词回写复用实质节点作为词条时，只允许词条绑定/重绑与既有 P 边写入，不得改写该实质卡的 `body`、`title`、`type`、`source_kind`、`source_refs`、`reference_text`、`reference_pointers`、`status`、`revision` 与 `updated_at`，不发起节点更新，`source_refs_added=0`；既有“复用实质卡追加来源引用/revision+1”的旧断言已按新语义改写。历史库中空壳与实质卡并存、词条索引仍指向空壳等情况本版以读时排序分层与门禁层级覆盖，不在升级时自动清洗/删除/批量改造旧数据（已知边界，规模未扫描）。
- **写入证据与重复决策分因诊断**：`save_memory` / `update_memory` 及写门禁拦截时，错误信封保留 `E_CARD_GATE_BLOCKED`、既有 `reason_code`、`findings`、`field` 兼容，新增机器可读 `details.issues[]`（每项含 `code`、`path`（JSON 路径，如 `evidence[1].source_ref.uri`），必要处含 `index`/`allowed`/`expected`/`message`）、稳定子因码 `details.sub_reason` 与 `details.field`；`error.message` 指出首个具体原因（含字段/下标）；多因场景 `findings` 与 `details.issues` 同时暴露全部原因并各自带 `field`/`path`，顶层 `reason_code` 仍为首个阻断原因以兼容旧消费方。区分证据缺失（省略或空数组 → `evidence_missing`）与证据非法（非数组、元素非对象、未知 `kind`、`observation.note` 缺失/空白、`citation.source_ref` 非法、`event.event_id` 缺失/空白、`reference_text` 不可用等 → `evidence_invalid` 及各子因）；区分 `duplicate_decision` 缺失与非法及子因（非对象、未知/已移除字段、`action` 缺失或非法、`candidate_card_id` 缺失或不属于本次同标题回执、其内 `evidence` 非法、`reason` 类型非法、`keep_title` 非法、`confirm`/`preview` 非布尔、`confirm_token` 非法、`confirmed_by` 非字符串、merge 确认流错误等）。MCP 入口层不把显式非法 `evidence` 静默改写为 citation、过滤非法元素后改报缺失，也不把非对象/非法 `duplicate_decision` 丢弃后改报“需三选一”；仅 `evidence` 键完全缺省时才沿用由 `source_refs` 生成 citation 的既有便利行为。保持严格输入 schema（`evidence=array`、`duplicate_decision=object` 声明不放宽）：真实 `/mcp` 传输层对“非数组 `evidence`/非对象 `duplicate_decision`”等类型错误按 schema 层 `invalid_argument` 先行拒绝（仅 `path`），gate 级 `issues`/`sub_reason`/`field` 分因走 handler/gate 层（含合法数组内的语义错误）。**兼容变更披露**：显式传入非数组 `evidence` 由旧归类 `evidence_missing` 改归 `evidence_invalid`（`not_an_array`，`path=evidence`），工具说明与测试已同步；被拦截请求零节点、零边、零账本变更。
- **helped 反馈一致性与回执**：相关边上的 helped 反馈（T2，U+）在 `feedback_events` 账本行、相关边 U 通道（事件与快照）与按既有公式 `w = edge.w_cap × min(1, edge.w_cap_ratio × (U+A+P))` 重算的权重同一事务中一致更新；未饱和时 U 与权重随有效反馈单调上升；已到 U cap（默认 1.0）或权重 cap（默认 0.8）时不得虚报生效，回执以机器可读方式给出未生效原因（如 `at_cap`、`weight_saturated`）；`g_t` 只累计实际生效的 U 净增量（含 cap/clamp 后），不因饱和/重复/失败反馈虚增；相同 `feedback_event_id` 重放不重复加 U/`g_t`；失败时账本/边/权重同事务回滚。U/A/P 语义、权重公式与 cap 默认值不变。查询侧可从 `matches[].score_components.related` 与 `retrieval.assoc`（含 `level`/`method`/`iterations`/`converged`/`stop_reason`/`residual`）核验受控前后权重变化对 related 分/后续召回的贡献，或从回执与查询元数据复现分数不变的原因（U/权重钳制或饱和、边未参与、出归一化抵消（唯一出边）、目标是直接种子、多条边同时增强导致相对再分配等）。回执新增 additive 字段（如 `weight_before`/`weight_after`/`weight_cap`/`weight_saturated`/`weight_delta`、`not_effective_reasons`、`channel_deltas[]`），**仅在响应回执内联计算**，不写入 `feedback_events` 或 `channel_deltas` 账本、不改账本 schema/行/回放/重算、不改 `g_t` 与权重公式/cap，不改变既有分数字段。不要求每张卡原始总分严格上升：helped 种子自身 `score`/`components` 不变、单出边权重增加而 related 分不变（L0 归一化抵消）、竞争边同时增强致某卡分下降均属允许的正确行为；说明已写入文档。读路径须读到新值（同进程写后查询、关闭重开 engine 后查询、adapter 候选权重与快照一致），写后旧值即缺陷。
- **工具面、参数与契约（最终事实）**：MCP 工具面 **45 个契约名**（默认 `tools/list` 可见 **33** 个：29 个已接线规范工具 + 4 个兼容别名；未接线占位 12 个，默认由 `mcp.tools.unwired.enabled=false` 隐藏）；新增受控写工具 `promote_concept`，只读 `log_search` 的描述与输出为上述原文日志语义更新；`query_memory`/`memory_feedback` 增补 `retrieval.assoc.residual` 与反馈回执 additive 字段；`save_memory`/`update_memory` 说明补分因诊断与 evidence 兼容变更；`settings_*` 说明补退役键与 `SETTINGS_KEY_DEPRECATED`。唯一参数源升级为 **1.2.0 / 238 键**（全部 V1 生效，`inactive_keys=[]`）；`anchor.*`、`concept.promote_*`、`search.related.max_iters`、`retrieval.writeback_terms_*` 等默认值/枚举/描述按上述口径更新；`capture.log_layer` 仅保留加载兼容与退役描述（默认仍为 false），不再影响 DSH 原文日志运行时判定。内部 HTTP 真实路由表 **11 条**（2 公开 + 9 内部，v5.1.2 新增 3 条日志层路由）；历史快照中的旧计数原样保留，不作为当前值。CT-1/CT-2/stable-core/参数参考/插件生成物/运行时接口附录同源重生成并通过新鲜度校验；CT-3 稳定核心与默认提示词块不改。
- **随包引擎源码与包成员**：插件随包同步的 Python 引擎源文件为 **236 个**（`.py`、参数注册表、迁移 SQL、`tool_specs.json` 等）；`package.json`/`package-lock.json`/`pyproject.toml`/`uv.lock`、下载 `User-Agent` 与系列当前版本文档统一为 **5.1.2**。README、用户指南、随包手册与架构文档同步本版口径；`docs/reference/parameters.md` 由注册表自动重生成（1.2.0 / 238）；历史 5.0.x/5.1.0/5.1.1 记录、冻结契约标识、迁移与规范快照不改；旧 v5.1.1 已发布制品与 tag 不修。
- **发布与文档一致性门**：v5.1.2 构建制品、tag、npm 包在发布前完成上述文档与制品口径核对；发布包不得残留草稿或旧版本宣称；发布事实仅在真实发布完成后据实登记发布台账/分发记录（不预登记、同渠道不重复 publish），并回读 npm/GitHub Release 实际内容与源树一致。历史只追加：历史 CHANGELOG 条目不重写、不删除，旧 tag/旧发布记录/旧五条例外记录原样保留。

### 自验（2027-01-02，最终 tag 树与正式发布）

- 文档自验命令：`python scripts/check_readme_sync.py --static-only`（静态检查通过）、`python scripts/check_readme_sync.py`（工作区 vs HEAD 通过）、`python -m unittest tests.test_readme_sync`（通过）、`python -m unittest tests.m4_channels_hosts.test_v5_docs_alignment`（通过）、`git diff --check`（通过，无空白错误）；旧句全文扫描（README / docs / plugin guide / 本 CHANGELOG 新段，排除历史 CHANGELOG 段）无现行旧句。
- 契约与实现证据：四组契约/生成物/参数参考一次性重生成 `--check` 全 Fresh；`verify_runtime_surfaces` 11/11 PASS；工具面 33/45、参数 1.2.0/238/238、内部路由 11 条经契约测试与运行期核对；引擎源文件 236 个且同步幂等；`npm pack --dry-run` 通过（303 个成员）。实现侧的逐条回归、隔离库与真实 DSH 证据见发布交付报告；本条目写入时不以设计稿、组件单测或假宿主替代真实 DSH E2E 结论。
- 正式发布核验（2027-01-02）：代码 CI run `53246220060` 三 job success（38/38 steps；Python 1228 项 OK、skip 1；Node 196/196）；索引 CI run `53247151809` 三 job success（38/38 steps）；附注 tag `v5.1.2` 对象 `afcf9bec…` → peeled `15b2c384…`，代码提交 `00e7264b…`、索引提交 `15b2c384…`（仅 `index.json` +12 行，5.1.2 条目 `source.commit=00e7264b…`、`publishTimestamp=1798863448`）；GitHub Release v5.1.2 id `RE_kwDOWiNqs84ePBLx`，non-draft/non-prerelease，published `2027-01-02T04:57:02Z`，15 个资产正式发布；`event=release` 的 publish run `53251065147` success（12 steps success、1 条件 skip；registry 轮询验证步骤按设计在未即时可见时 warning 后 exit 0）；npm `dsh-knowu@5.1.2` 已发布且 npm latest 为 `5.1.2`，发布时间 `2027-01-02T05:01:33.316Z`，tarball 2,216,448B、SHA-256 `b0f08f11…`、303 个文件，与 Release tgz 逐字节一致，provenance/attestations（npm publish attestation + SLSA provenance v1）已核对。最终 tag 树 495 文件 / 0 CRLF；tgz 303 成员 / 236 个引擎文件；wheel 242 成员（5.1.2）。最终资产哈希：tgz `b0f08f114d53b12a586d163822b4559a877da191c52ee9762cca4ff22f6e8347`、wheel `a881ad02ffa2c5fde44e98922d721a299c59e05af9e144cc42fdff940f258051`、runtime zip `9979bced324d19fff3a94d6976768c053be4d9fbe5dc4ffdbc2b774511354109`、delivery-manifest `0f9834f91349af1db5baadce4800dec1f10939cc36ca1deb458a5018199986e3`、SHA256SUMS.txt `f1f203ef84c3e67addb54fa7656618ed73671657a5b37225e4de137be939b31a`、runtime-build-info `702134ca1905207ba5439419707a3a8429362fbf9468b0fe2868f70322b36ca5`。Release notes 正文 SHA-256 `e2a2ec88050b01311d8ea644591d6b0e3e5dbabd210a01651c8f25383e8aa1ce`。

### 已知限制与验证边界

- **真实 DSH E2E 与最终制品**：原文日志默认开/设置页开关/重启/迁移/关闭即停/删除会话、锚点真实双会话自动创建等真实 DSH 端到端验收由版本级独立验证在隔离临时 profile 执行；最终 Release 制品与干净 VM 首启回归以发布通道的实际制品与验证留档为准，本版不预写未验证的通过结论。真实模型对话仍以 dev Web 端到端为准。
- **原文日志**：不自动脱敏；原文回读依赖宿主会话存储，宿主不可用/索引损坏/回读失败时结构化降级且不给伪造正文；仅支持 DSH，不覆盖其他宿主；旧 `capture.log_layer` 仅迁移输入。
- **阻尼**：超大/稠密慢混合图仍可能在默认时间片内 `b_timeout` 降级到 L1–L3；不承诺任何规模带环图都无条件 L0。
- **空词壳**：历史库空壳与实质卡并存、词条索引指向空壳等脏数据规模未扫描，本版不自动清洗；历史数据仍按读时分层与门禁处理。
- **helped 分数**：helped 后不保证每张卡原始总分严格上升——种子自身、单出边归一化、竞争边再分配、U/权重饱和等为可复现的正确行为；`score_components.related` 与回执可解释。
- **继承的已知限制**：候选确认两事务（单进程 RLock，跨进程不保证原子）；维护 op 12 个枚举仅 5 类真实处理（`duplicates`、`duplicate_review`、`structural`、`rollback`、`history_backfill`，其余 7 类返回结构化错误）；多指针出处仅按累计 span 切片，未校验覆盖 `reference_text` 全文（当前单指针强制且不受影响）；超过 8 个连续无标点 CJK 字符不抽词；默认模型首启较慢（约 20 分钟）、`.part` 曾 0B 停留、下载中 `model retry` 可能超时、`plugin-engine.json` 可能滞后于实时状态；旧仓 10 张同标题归档候选保持挂起、不归档/不改标题/不碰旧数据（不属本版范围）；`source`/`user_confirmed`/`confirmed_by`/确认令牌为模型声明字段与流程令牌，不是宿主级认证，危险操作仍无 UI 人工审批；自动注入只含标题/短标识/来源类别，不含正文；默认出网仅模型下载与运行时下载，不含版本检查/自动升级。安全与许可：bge-m3 上游标注 MIT（BAAI，北京智源人工智能研究院）不随包分发；本项目 AGPL-3.0-only。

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
