# 安装、首次启动与回滚

本文适用于 `dsh-knowu` `5.1.3`（显示名 `dsh-KnowU`），DSH 插件安装、首次引导、最小接入与卸载回滚。

> **版本状态**：当前版本为 **v5.1.3**，安装请使用 `dsh-knowu@5.1.3`（npm）或本版 tgz；工具契约 45 个名字、默认可见 33 个、参数注册表 1.2.0/238 键、内部 HTTP 路由 11 条、随包引擎源文件 236 个。**正式发布（2027-01-02）**：v5.1.3 已正式发布（[GitHub Release v5.1.3](https://github.com/sc-Mars/dsh-KnowU/releases/tag/v5.1.3)，non-draft/non-prerelease，15 个资产；npm latest 为 `dsh-knowu@5.1.3`，发布时间 `2027-01-02T11:31:34Z`，integrity `sha512-jtt2uuie…`、shasum `b6cdb666…`；附注 tag `v5.1.3` → `bffd3f60…`，代码提交 `321fb328…`）。**先前正式发布版本 v5.1.2**：**v5.1.2 已于 2027-01-02 正式发布**（[GitHub Release v5.1.2](https://github.com/sc-Mars/dsh-KnowU/releases/tag/v5.1.2)，non-draft/non-prerelease，15 个资产；v5.1.2 发布时 npm 上该版本为 `dsh-knowu@5.1.2`，发布时间 `2027-01-02T05:01:33.316Z`；附注 tag `v5.1.2` → `15b2c384…`，代码提交 `00e7264b…`）。**历史发布**：**v5.1.1 已于 2027-01-01 正式发布**（[GitHub Release v5.1.1](https://github.com/sc-Mars/dsh-KnowU/releases/tag/v5.1.1)，15 个资产正式发布；v5.1.1 发布时 npm 上该版本为 `dsh-knowu@5.1.1`；CI run `53083819192` 三 job success，`event=release` 发布 run `53086886277` success）。原定 v5.1.0 因 Windows CI 失败未发布：`v5.1.0` tag 保留历史、不发布，GitHub Release/npm 无 5.1.0，活动 `index.json` 已撤回 5.1.0 条目（当时仅保留 5.0.1/5.0.0；后于 `c2eb653` 新增置顶 5.1.1 条目，仍未加回 5.1.0）；用户已明确选择方案 A，以 v5.1.1 补丁版正式交付，功能范围仍为完整 V2（10 个父范围/55 条 leaf 条款，验收口径不变）。最终 v5.1.1 tag 制品重打、隔离安装/迁移/ToolCatalog 44/list_tools 32/自检、UA=5.1.1 真实下载与干净首启回归已完成。v5.0.1 的 runtime manifest 主源已修正为 `scMars`；ModelScope 运行时数据集 `scMars/knowu-runtime` 已上传（匿名 resolve 地址可下载），v5.0.0 已发布清单仍是旧地址，首次运行时会回退 GitHub Release 保底源。v5.1.1 沿用现有运行时归档 `knowu-runtime-5.0.0-win-x64.zip`（270,011,845B / SHA-256 `9979bced…4109` / 26,824 个文件，不重打）与未变的模型清单。**真实公网/无缓存首启验证已完成（v5.1.0 实现的工作树候选包、隔离环境）**，属 v5.1.0 历史证据，不等同于 v5.1.1 最终包重验：首条真实 headless 会话消息在 runtime 尚未下载时即时回复、不被 bootstrap 阻塞；从 ModelScope 主源下载 runtime 约 10 秒（270,011,845B、SHA-256 一致），模型从默认 hf-mirror 下载约 21 分钟（12/12 校验），超过 5 分钟预热阈值仍保持 `warming`、完成后自动 `ready`（无需 retry）；selfcheck 三项 ok、工具 32；真实 dev Web 完成 3 个会话、30 次记忆工具调用与 3 次真实用户停止。网页界面“下载中发送+停止按钮”未直接实测（下载中首条消息由 headless 真实会话覆盖；干净首启 Web 已直接点击停止 3 次，均 aborted/user，并由自动化覆盖 abort/停止语义）；候选包/隔离环境验证不等同于最终 Release 制品在干净 VM 实测。已知限制与例外见仓库 README「v5.1.3 已知限制与验证边界」与用户指南。

## 1. 前置条件与平台

| 项目 | 要求 |
|---|---|
| DeepSeek Harness | `^0.4.0-rc.1`（已在 `0.4.0-rc.1` 验证） |
| 操作系统 | Windows x64（V1 便携运行时仅 `win-x64`） |
| 系统 Python / Node | **不需要**：第三方便携运行时提供 Python 解释器与依赖，KnowU 引擎源码随插件包分发；MCP 代理使用 DSH 自带运行时（`ELECTRON_RUN_AS_NODE=1`） |
| 磁盘 | 首次运行约需 1.35GB 运行时（归档约 258MiB / 270MB + 解压约 906MB + 256MiB 预留）与约 2.3GB 模型，建议约 3.5GB 以上空闲 |
| 网络 | 需要访问 ModelScope 公开数据集（主源）或 GitHub Releases（保底）下载运行时；模型来源 `hf-mirror.com` / `modelscope.cn`（魔搭）/ `huggingface.co`（按序自动回退） |

插件本身零 npm 依赖，`dsh-knowu` 不需要额外 MCP 配置包，也不依赖旧版 hooks 包。

## 2. 安装插件

### 2.1 通过 DSH 插件管理器（推荐）

- **Agent 代装**：让 Agent 按 [Agent 代装指引](agent-install.md) 用官方 `plugin_manager install_bundle` 安装
  `github:sc-Mars/dsh-KnowU`，再执行 `apply`/`selfcheck`。
- **手动添加**：DSH GUI「插件 → 添加插件」填写 `github:sc-Mars/dsh-KnowU`。仓库根目录即插件，不要写 `#path:`；
  npm 包 `dsh-knowu` 可直接填包名（[npm 包页](https://www.npmjs.com/package/dsh-knowu)，npm latest 为 `dsh-knowu@5.1.3`）；安装本版请使用 `dsh-knowu@5.1.3`（已发布版本以 npm registry 为准），原定 v5.1.0 未发布（v5.1.0 tag 保留历史、索引已撤回）。
- **自定义插件索引**（实验性）：开启内置实验性「自定义插件索引」，发现页添加索引源
  `git+https://github.com/sc-Mars/dsh-KnowU.git`（读取默认分支根目录 `index.json`；也支持直接 JSON 地址
  `https://raw.githubusercontent.com/sc-Mars/dsh-KnowU/main/index.json`）。仓库首页 URL 不是有效索引源。

### 2.2 官方 CLI 安装本地包（已验证通道）

```powershell
dsh plugin --profile <目标profile> add <绝对路径>\dsh-knowu-5.1.3.tgz
```

也可以把 tgz 解包到本地目录后用 `dsh plugin --profile <目标profile> add <绝对目录>` 或 `link:<绝对目录>` 安装。

安装后核对：目标 profile 的 `package.json` 中 `dsh.profile.bundles` 应包含 `dsh-knowu`，并在
`node_modules/dsh-knowu` 出现包内容。不要手工改在役 profile 的 `package.json` / `cordis.patch.yml`
（由宿主插件管理器写入/备份）；不要修改正在运行的 DSH 进程。

## 3. 首次启动与运行时落位

启动/重启目标 profile 后，插件加载：

- Host 插件写激活标记 `{DSH_HOME}/knowu/data/connect/plugin-state.json`（`state=active`、`host_pid` 等）；
- 包内 `cordis.patch.yml` 只声明 Host 插件行 `dsh-knowu`。插件加载后把引擎 MCP 工具目录注册为 DSH 宿主工具
  （`mcp__knowu__*`），每次调用经宿主会话/工作区记录解析出可信调用者上下文后走本机回环 `/mcp`；
  profile 不需要再额外挂 `knowu-mcp` stdio 客户端。`bin/knowu-mcp.mjs` 仅保留给其他可配置工作区级
  适配器环境变量的 MCP 宿主（未配置 `KNOWU_CALLER_*` 时场景类工具返回 `E_SCENE_UNRESOLVED`）；
- 插件先探测/复用健康兼容引擎；无兼容引擎时按 `data_root` 启动锁双检后拉起唯一引擎；
- 安装的插件包本身包含 JS 插件与完整的 Python 引擎源码（AGPL-3.0-only，`common/`、`composition/`、`m1_memory_core/`–`m6_experience/`）。
- 首次启动按 `config/runtime_manifest.json` 按序下载**仅含第三方运行环境**的运行时归档（26,824 个文件，数量/哈希与 manifest 逐项一致）：主源为 ModelScope 公开数据集
  `https://www.modelscope.cn/datasets/scMars/knowu-runtime/resolve/master/knowu-runtime-5.0.0-win-x64.zip`，
  失败后回退 GitHub Releases 资产
  `https://github.com/sc-Mars/dsh-KnowU/releases/download/v5.0.0/knowu-runtime-5.0.0-win-x64.zip`；
  请求携带 `User-Agent: dsh-knowu/5.1.3`。下载后校验归档大小、SHA-256、逐文件清单与磁盘空间，解压到
  `{DSH_HOME}\knowu\runtime\<runtime-version>\`（当前版本号后缀 `-2`，写 `runtime-install.json`）。
- 解压校验通过后、启动引擎前，插件把随包自带的 Python 引擎源码（236 个文件：`.py`、参数注册表、迁移 SQL、
  `tool_specs.json`）同步到 `{DSH_HOME}\knowu\runtime\<runtime-version>\engine_src\`，再用该运行时的
  `python.exe` 启动引擎（`cwd` 为运行时根目录；`python311._pth` 已含 `engine_src`）。同步通过
  `engine_src/.knowu-engine-src.json` 记录源码摘要：命中且文件一致则跳过；插件升级后引擎源码变化会在下一次引擎
  启动（或重启 DSH）时自动覆盖更新（旧引擎仍在运行时插件先复用现有进程），无需重新下载运行时。
  运行时 zip 内不含 KnowU 源码，第三方文件仍逐项校验哈希。

> **验证状态（v5.1.0 历史证据，不等同于 v5.1.1 最终包重验）**：v5.1.0 工作树候选包（版本号仍为 5.0.1）已在隔离环境完成无缓存公网首启：runtime 从 ModelScope `scMars` 主源约 10 秒完成（270,011,845B、SHA-256 与清单一致，26,824 文件校验、engine_src 233、引擎启动）；模型下载约 21 分钟、12/12 校验并自动 `ready`，下载超过 5 分钟预热阈值仍保持 `warming`；selfcheck 三项 ok、工具 32，真实 Web 3 次停止均为用户中止、就绪后下一轮注入成功。网页界面“下载中发送+停止按钮”未直接实测（下载中首条消息由 headless 真实会话覆盖；干净首启 Web 已直接点击停止 3 次，并由自动化覆盖 abort/停止语义）；候选包/隔离环境验证不等同于最终 Release 制品在干净 VM 实测；本地回环下载 → 校验 → 解压 → 引擎导入冒烟与清单一致性验证均通过。

### 落位核对

```powershell
Get-Content $env:DSH_HOME\knowu\data\connect\plugin-state.json
Get-Content $env:DSH_HOME\knowu\data\connect\plugin-engine.json
Get-Content $env:DSH_HOME\knowu\runtime\<runtime-version>\runtime-install.json
```

默认 `DSH_HOME` = `%USERPROFILE%\.dsh`；`KNOWU_PLUGIN_DIR` 可整体覆盖 `<DSH_HOME>\knowu` 这一运行期根目录。
激活标记存在不等于自检通过，以包内 CLI 的 `selfcheck` 为准（调用方式见 §4；`dsh-knowu-access` 不在 PATH）。

若运行时尚未就绪，插件如实报告 `degraded`（`runtime_manifest_pending` / `runtime_install_failed` 等），不会伪报 `ok`。

## 4. 最小接入与自检

`dsh-knowu-access` 是包内 CLI 名（`bin/dsh-knowu-access.mjs`），标准 DSH 会话**不会**把它加入 PATH；没有系统 Node 时 `node_modules\.bin\` 下的 `.cmd` shim 也不可用。请在 DSH 会话中用 DSH 自带运行时直接执行 profile 内已安装的 `.mjs`（`$env:DSH_PROFILE_DIR`、`$env:DSH_NODE_EXECUTABLE` 由 DSH 会话环境给出）：

```powershell
$cli = Join-Path $env:DSH_PROFILE_DIR "node_modules\dsh-knowu\bin\dsh-knowu-access.mjs"
if (-not (Test-Path $cli)) { throw "未找到已安装的 dsh-knowu CLI：$cli（先安装插件，或把 DSH_PROFILE_DIR 指向目标 profile）" }
$env:ELECTRON_RUN_AS_NODE = "1"

# 写入 AGENTS.md 托管块 + 按需停用旧 hooks / 竞争性 knowu MCP 条目（只停不删、写前备份）
& $env:DSH_NODE_EXECUTABLE $cli apply --json

# 四项：plugin_loaded / mcp_endpoint / memory_roundtrip / managed_block
& $env:DSH_NODE_EXECUTABLE $cli selfcheck --hard-fail --json

# 撤销本次 apply 的改动（托管块 + 追加的停用行 + 移除的 bundle；profile 被其它操作改过时如实提示手动恢复）
& $env:DSH_NODE_EXECUTABLE $cli rollback --json

# 查看引擎状态 / 安全停止引擎（/health 的 pid+port 必须与 engine-runtime.json 一致）
& $env:DSH_NODE_EXECUTABLE $cli engine status --json
& $env:DSH_NODE_EXECUTABLE $cli stop --json

# 只移除 AGENTS.md 中的 KnowU 托管块；不撤销 profile 改动、不卸载插件、不删备份
& $env:DSH_NODE_EXECUTABLE $cli unapply --json
```

- `apply`：只在 `AGENTS.md` 中以原子方式写入 `<!-- knowu:begin --> … <!-- knowu:end -->` 托管块，块外字节逐字保留；
  重复 `apply` 为 `unchanged`（零写入、无新备份）；实际改动前在同目录生成 `<目标>.bak_knowu_<UTC 时间戳>` 备份
  （`AGENTS.md`、profile `cordis.patch.yml`、以及发生改动的 `package.json` 各一份）并校验 sha256。
  托管块正文与 MCP `instructions` 同源（静态稳定核心 + 按当前参数渲染的「主动记笔记」规则段）。
  正常运行时 `note_taking.*` 参数变化由插件自动幂等刷新既有托管块（内容未变不写，读取/渲染/锁失败保留旧块并告警）；
  自动刷新不会创建或修复缺失/结构异常的托管块——初始接入（缺失）仍需显式执行 `dsh-knowu-access apply`；
  结构异常（标记非法/多个托管块）时自动刷新与 `apply` 都会拒绝写入并保留原字节，须按安装文档先备份再人工修复
  （生效时机见[用户指南](user-guide.md) §4.1）。
- `apply` 按需停用旧 hooks / 竞争性 `knowu` MCP 条目：profile `cordis.patch.yml` 中旧 hooks 行
  （`@local/knowu-dsh-hooks` / `knowu-dsh-hooks`）和竞争性 `knowu` MCP 行（`serverName: knowu` 或
  `name: @local/knowu-mcp`）在文件尾追加 `- id: <旧行 id>` + `disabled: true` 覆盖行；
  patch 中只声明竞争性 `knowu` MCP 的旧 bundle 从 `dsh.profile.bundles` 移除加载项（`dependencies`、
  包目录与旧代码都保留，其 patch 文件不改）。不删除旧包与旧代码，不改写第三方条目；
  无法安全判定时 fail-closed（`duplicate_knowu_mcp_entry` / `host_config_invalid` /
  `legacy_hooks_disable_failed`），零写入，不静默报成功。
- 名词解释「竞争性 MCP 条目」：旧安装或手工配置留在目标 profile 里、与 `dsh-knowu` 自带工具重复的 KnowU MCP
  服务声明（或 patch 只声明竞争 KnowU MCP 的旧 bundle）。停用它们是为了避免同一批工具重复出现、
  旧规则/旧注入与服务冲突（单 owner 防双注入）；由用户执行 `dsh-knowu-access apply` 检测并停用，
  只停不删、写前备份，可在回滚时用对应 `.bak_knowu_<ts>` 备份恢复。
- 首次会话提示：插件已加载但提示词尚未接入时，下一轮真实用户输入（`agent/pre-step` step 1）会向本轮决策追加一条一次性
  KnowU 插件通知（会话内 `role:"user"`、`source.kind:"plugin:dsh-knowu"` 注入，不是用户发言；在真实 DSH 头宿主（无界面）+ 本地脚本模型端点验证中，一次性通知进入请求对话存储；不保证真实模型必定转达，也不保证人类 GUI 直接可见；设置页/斜杠命令不在本版）。提示不依赖记忆注入命中、工作区解析或引擎就绪：
  缺块（文件不存在或无托管块）要求模型用白话告诉用户「还差一步提示词接入」、说明影响并先征得明确同意，才按安装文档用
  DSH 自带 Node 执行已安装包内 `bin/dsh-knowu-access.mjs` 的 `apply`（`dsh-knowu-access` 不在 PATH；写前自动备份、块外文本逐字保留）；
  结构异常（标记非法/重复块）告知自动刷新与 `apply` 都会拒绝写入并保留原字节、需按文档备份后人工修复，不会建议直接运行 apply；
  合法块仅过期（`stale`）不提示，由会话边界/下一轮刷新修正、未修好时由 selfcheck 报 `managed_block_stale`；
  非法 UTF-8/不可读不提示，由 selfcheck 报 `prompt_file_unreadable`。同一 `data_root` 的每个缺失周期、每个
  `notice_id`（`prompt_block_missing_v1` / `prompt_block_abnormal_v1`）只提示一次，状态原子写入
  `{data_root}/connect/prompt-block-notice.json`（`schema_version=1`，`notices` 以 `notice_id` 为键，记录
  `state: "delivered"|"declined"`、`reason_code`、`updated_at`，投递记录可带 `session_id`）；仅在消息确实追加进本轮决策后写
  `delivered`，标记写失败时本进程仍至多提示一次；真实成功的 `apply`（含 `unchanged`）或刷新读到已存在且合法块会清除/复位标记
  （之后再次缺失是新周期）；真实成功的 `unapply`（含本就无块时显式执行）与完整成功的 `rollback` 写入 `declined` 并不再提示，
  `--dry-run`、失败或部分失败不写，`runApply --dry-run` 不清标记。
- `selfcheck`：`plugin_loaded`（激活标记版本、进程存活、心跳）、`mcp_endpoint`（真实启动包内代理完成
  `initialize` + `tools/list`，必需工具齐全）、`memory_roundtrip`（经同一 MCP 端点以受信任的自检工作区上下文
  （`KNOWU_SELFCHECK_WORKSPACE` 可覆盖探针工作区，默认位于数据目录 `connect/scenes/knowu-selfcheck`，不得等于用户场景）
  `save_memory → read_memory`
  读回一致，并追加探针账本 `{data_root}/connect/selfcheck-probes.jsonl`）、`managed_block`（只读检查 `{DSH_HOME}/AGENTS.md`：
  托管块存在、合法且与当前有效参数（含热改 `note_taking.*`）渲染结果一致；不创建/刷新/修复/写备份，不要求
  `apply-receipt.json` 存在；`managed_block_missing`/`managed_block_malformed`/`managed_block_duplicate`/`managed_block_stale`/
  `prompt_file_unreadable` 均报 `degraded` 并在 `reasons[]` 附 `hint`）。四项全 `ok` 才整体 `ok`，否则
  `degraded/absent`。插件已安装并启用（profile + 运行态 `plugin_loaded`）不等于提示词已接入；提示词接入以
  `managed_block` 合法存在且与当前有效参数一致为准，不以 apply 收据为条件。插件未安装时仍返回 4 条 checks，后三项
  `skipped`/`blocked_by_plugin_not_installed`。默认退出码 0（degraded 也写出结果并返回 0），`--hard-fail` 仅 `ok` 为 0；
  缺块/异常/过期时由 `ok` 变 `degraded`、`--hard-fail` 由 0→1；结果写失败返回 2。结果写
  `{data_root}/connect/access-selfcheck.json`。
- 路径覆盖参数：`--dsh-home <dir> --profile-dir <dir> --data-root <dir> --plugin-dir <dir>`（供隔离测试）。
- `rollback`：优先于手动恢复备份的回滚命令。`apply` 成功后在 `{data_root}/connect/apply-receipt.json`
  记录本次**追加的停用行文本 id**、**移除的 bundle 名**、备份路径与前后哈希；`rollback` 只在
  `cordis.patch.yml` 仍以 KnowU 追加的那段文本结尾时精确剥除，只把依赖仍存在的旧 bundle 加回
  `dsh.profile.bundles`，并移除 AGENTS.md 托管块——不会用整文件备份覆盖 apply 之后的其它插件改动。
  若 profile 在 apply 后被修改，`status=manual_required` 并保留收据与当前文件，提示按收据/备份手动恢复；
  依赖已不存在的 bundle 会跳过并在 `profile.package.skipped_bundles` 列明。`rollback --dry-run --json` 可预演。
- `engine status` / `stop`：引擎启动成功后写 `{data_root}/connect/engine-runtime.json`（pid、port、
  started_at、protocol_version；POSIX 下尝试 0600，Windows 不单独设 ACL、继承用户目录 ACL（chmod 仅尽力而为）），退出时清理；`/health` 额外返回 `pid`。`stop` 先校验运行记录与
  `/health` 的 pid/port/protocol_version 一致，再写入一次性停止请求让引擎优雅退出（进程不存在则仅清理匹配的
  残留运行记录/端口文件）；不一致、或仅有旧版引擎无运行记录时拒绝并返回 `engine_identity_mismatch` /
  `engine_pid_unknown`，不会按未校验的 pid 结束进程。`engine status` 区分 `running` / `not_running` /
  `stale` / `unresponsive` / `running_unmanaged`。
- 引擎日志：每次启动的 stdout+stderr 追加到 `{data_root}/connect/engine.log`（`open` 时尝试 0600：POSIX 生效，Windows 继承用户目录 ACL、chmod 仅尽力而为；每次启动
  打开日志时若当前文件已达 2 MiB 则轮转保留 `engine.log.1`，长期不重启期间可能略超 2 MiB）；启动失败/提前退出时 `plugin-engine.json` 记录
  `engine_log` 与 `engine_log_tail`（最后 20 行、最多 8KB），`degraded.message` 也会指向日志。日志不写
  内部 token；引擎侧避免记录记忆正文，但仍属本机诊断材料，外发前请先检查并脱敏。
- 托管块行尾/链接：托管块被 Windows 编辑器整体转成 CRLF 时仍可识别，下一次 `apply`/自动刷新会写回 LF 块
  并逐字保留块外字节（块外原有 CRLF 不变）；目标 `AGENTS.md` 或 profile 文件若为符号链接/junction，写入会
  以 `atomic_write_symlink` 拒绝并保留链接，需先解除链接或改在真实文件上操作。备份文件继承原文件权限位
  （新文件尝试 0600：POSIX 生效，Windows 继承用户目录 ACL、权限位仅尽力而为）。

最小试用：新会话里说「查一下 KnowU 记忆状态」→ 模型调 `memory_status`；说「记住：…（附可解析来源）」→ `save_memory`；
说「查一下 …」→ `query_memory`（默认返回标题+简单档简短预览；正文≤`search.snippet.head_chars+tail_chars`（默认 160 码点）时预览即全文；需要完整正文时传 `include_content=true` 或按节点 id 用 `read_memory` 钻取）；确实采用/否决返回节点时用
`memory_feedback` 回写。工具定义以运行期 schema 为准。

自动注入与场景：插件以当前会话**最新一条用户消息**为检索种子，并用宿主会话工作区路径作为可信上下文
自动匹配/创建场景（场景=规范化工作区绝对路径；无需先 `list_scenes`，也不传 `scene_id`）。自动注入块只含
`短id｜标题｜来源类别` 和 `rcpt`，不含正文；需要正文按 id 调 `read_memory`。全新安装不再因「没有预绑定场景」
而永久不注入；但若会话拿不到可信工作区（上下文缺失、路径不可解析或临时目录），或引擎/运行时/模型尚未就绪，
该步自动注入按设计静默跳过（不会回落到默认场景，也不阻塞回答），显式工具调用则返回
`E_SCENE_UNRESOLVED` / `E_SCENE_AMBIGUOUS`。关于停用竞争 MCP/旧 hooks 的细节见 §4 上文。

## 5. 模型获取（BAAI/bge-m3）

- 模型**不随 npm 包、wheel、便携运行时归档或数据集分发**，由引擎按随包 `model_manifest.json` 从 hf-mirror、ModelScope、Hugging Face 等上游源下载：12 个文件、
  2,295,419,991 字节（约 2.3GB），逐文件校验大小 + SHA-256；仅从 M2 参数 `model.embedding.sources`
  （默认 `https://hf-mirror.com` → `https://modelscope.cn`（魔搭）→ `https://huggingface.co`，按序多源回退、
  可续传/加锁/重试）获取。ModelScope 使用清单 `source_url_templates` / `source_revisions` 声明的
`/models/.../resolve/master/...` 直链；下载请求统一带 `User-Agent: dsh-knowu/5.1.3`，重定向只允许
  https（或本机回环 http 测试源）、最多 5 跳、目标主机限配置源主机或同厂商许可 CDN。不请求清单外文件，
不携带记忆内容/用户原文/查询，不带 Cookie/鉴权；本版（v5.1.3）不含版本检查/自动升级，不发起相关外联（已规划于 v5.4.0 受控出网白名单 KU-PRD-C-6005）。
- 上游模型卡/元数据标注 MIT，提供方/版权方 BAAI（北京智源人工智能研究院），上游链接
  https://huggingface.co/BAAI/bge-m3 与 https://www.modelscope.cn/models/BAAI/bge-m3 ，详见 [第三方声明](../THIRD_PARTY_NOTICES.md)；若以后随包分发，需保留 MIT 许可与版权声明。
- **验证状态（v5.1.0 历史证据，不等同于 v5.1.1 最终包重验）**：默认顺序的 hf-mirror 已在 v5.1.0 工作树候选包无缓存公网首启中实际下载成功（约 21 分钟、12/12 校验、自动 `ready`）；其余模型源、CDN 重定向与 ModelScope 直链未逐一实测。
- 模型未就绪不阻塞引擎启动、写入与关键词检索；语义检索按状态降级并在 `memory_status` / `/health` 如实反馈
  `warming → ready | failed`。
- `/health` 的 `engine_state` 与模型预热解耦：回环 HTTP 服务开始监听即为 `running`（停止服务后为 `stopped`），
  `model_ready` / `warmup` 单独表达嵌入模型是否就绪。
- 首启/冷启动：运行时的逐文件校验/解压（约 906MB、26,824 个文件）在 Node worker 线程执行，不阻塞 DSH 主线程
  事件循环；但每次启动仍会做完整 SHA-256 校验（不牺牲完整性），校验完成前不会拉起引擎。模型预热在引擎后台
  线程完整校验 12 个文件（约 2.3GB），因此语义检索可能晚于引擎进入 `running`；关键词检索、写入、详情与
  反馈在模型未就绪时仍可用。若长时间未就绪，请先查看 `data/connect/engine.log` 与 `model status`，不要反复
  强杀 DSH。
- 进度与控制：

```powershell
$cli = Join-Path $env:DSH_PROFILE_DIR "node_modules\dsh-knowu\bin\dsh-knowu-access.mjs"
$env:ELECTRON_RUN_AS_NODE = "1"
& $env:DSH_NODE_EXECUTABLE $cli model status --json
& $env:DSH_NODE_EXECUTABLE $cli model retry --json
& $env:DSH_NODE_EXECUTABLE $cli model auto-download off --json
& $env:DSH_NODE_EXECUTABLE $cli model auto-download on --json
```

开关保存在 `<plugin_dir>/runtime/.knowu-state/preferences.json` 的 `auto_download` 字段；关闭后自动触发直接返回
`auto_download_disabled`，不影响已就绪推理；手动 `retry` 始终允许。
- 离线预置模型（可选）：把已有 12 个清单文件放到 `<plugin_dir>/runtime/BAAI__bge-m3`（或
  `KNOWU_MODEL_INSTALL_ROOT` 对应根目录下的 `BAAI__bge-m3`），或保持 `auto_download=false` 使用关键词模式。
  模型目录内 12 个文件逐一哈希校验通过才为 `ready`。

## 6. 离线与降级

- 无网络：引擎仍可启动（运行时已安装时），关键词写入/检索/详情/反馈可用；模型未就绪时语义检索降级。
- 运行时未安装且无网络：插件报告 `degraded`（`runtime_install_failed` / `runtime_download_failed`），不影响 DSH 其他功能。
- 磁盘不足：运行时预检按 `归档大小 + 解压总大小 + model.embedding.disk_reserve_bytes（默认 256MB）` 计算；
  不足时返回 `DISK_SPACE_INSUFFICIENT`，不发起下载。

## 7. 回滚与卸载

0. 先停 KnowU 引擎：在 DSH 会话按 §4 的调用方式执行 `stop --json`（可用 `engine status --json` 先确认 pid/port）。
   引擎单实例可能被其它 DSH 窗口复用，重置/卸载前显式停止可避免 Windows 上 `main.knowu.db`、运行时或归档文件
   被占用；`stop` 校验 `/health` 的 pid+port 与 `engine-runtime.json` 一致，不会误杀其它进程。卸载后重启
   DSH 前也建议确认 `engine status` 为 `not_running`；若 DSH 仍加载插件，重新打开会话可能再次拉起引擎。
1. 撤销接入（保留插件安装）：优先执行包内 CLI `rollback --json`——依据 `apply-receipt.json` 只撤销 KnowU
   追加的停用行/移除的 bundle 并移除托管块，不覆盖 apply 之后的其它插件改动；返回 `manual_required` 时按
   `receipt_file` 与 `apply` 返回的 `.bak_knowu_<时间戳>` 备份人工核对恢复。`unapply --json` 只移除
   AGENTS.md 托管块，**不会**撤销 profile 的停用行/bundle 移除；`rollback` 不可用或无收据时，先完全退出
   DSH，再按备份逐项恢复并复核第三方条目（不要无脑覆盖整文件）。
2. 卸载插件：通过 DSH 插件管理器移除 `dsh-knowu`（以该 DSH 版本界面/CLI 支持为准），并重启目标 profile。
3. 运行期数据可选保留或移除：`{DSH_HOME}\knowu\data\`（记忆库、回滚收据、运行记录与 `connect/engine.log`）、
   `{DSH_HOME}\knowu\runtime\`（运行时与模型）、`{DSH_HOME}\knowu\config\`。移除前请先备份 `data/`，并确认
   引擎已停止且没有 DSH 窗口仍占用文件。
4. 注意：正在运行的 DSH 不会自动重载插件；修改在役 profile 配置或重启应由用户在安全窗口操作，并用隔离 profile 先验证。

## 8. 在役 profile 操作提醒

- 不要在 DSH 运行中手工编辑在役 profile 的 `package.json` / `cordis.patch.yml` / `AGENTS.md`；
  使用插件管理器和 `dsh-knowu-access apply`（自带备份与幂等）。
- 如需在役 profile 立即生效，请在安全窗口重启/重载 DSH。
- 任何失败都保留现场：`plugin-state.json`、`plugin-engine.json`（含 `engine_log` / `engine_log_tail`）、
  `access-selfcheck.json`、`data/connect/engine.log` 与备份文件可用于排查；日志可能包含本机路径，外发前请脱敏。
