# Agent 代装指引（dsh-KnowU）

本文给 DSH Agent 使用：按步骤为用户安装 `dsh-KnowU` 插件（当前版本 v5.1.3，安装请使用 `dsh-knowu@5.1.3`）并完成接入与自检。任何一步失败都如实报告，不伪造成功。

> **版本状态**：当前版本为 **v5.1.3**，安装请使用 `dsh-knowu@5.1.3`（npm）或本版 tgz；工具契约 45 个名字、默认可见 33 个、参数注册表 1.2.0/238 键、内部 HTTP 路由 11 条、随包引擎源文件 236 个。**正式发布（2027-01-02）**：v5.1.3 已正式发布（[GitHub Release v5.1.3](https://github.com/sc-Mars/dsh-KnowU/releases/tag/v5.1.3)，non-draft/non-prerelease，15 个资产；npm latest 为 `dsh-knowu@5.1.3`，发布时间 `2027-01-02T11:31:34Z`，integrity `sha512-jtt2uuie…`、shasum `b6cdb666…`；附注 tag `v5.1.3` → `bffd3f60…`，代码提交 `321fb328…`）。**先前正式发布版本 v5.1.2**：**v5.1.2 已于 2027-01-02 正式发布**（[GitHub Release v5.1.2](https://github.com/sc-Mars/dsh-KnowU/releases/tag/v5.1.2)，non-draft/non-prerelease，15 个资产；v5.1.2 发布时 npm 上该版本为 `dsh-knowu@5.1.2`，发布时间 `2027-01-02T05:01:33.316Z`；附注 tag `v5.1.2` → `15b2c384…`，代码提交 `00e7264b…`）。**历史发布**：**v5.1.1 已于 2027-01-01 正式发布**（[GitHub Release v5.1.1](https://github.com/sc-Mars/dsh-KnowU/releases/tag/v5.1.1)，15 个资产正式发布；v5.1.1 发布时 npm 上该版本为 `dsh-knowu@5.1.1`；CI run `53083819192` 三 job success，`event=release` 发布 run `53086886277` success）。原定 v5.1.0 因 Windows CI 失败未发布：`v5.1.0` tag 保留历史、不发布，GitHub Release/npm 无 5.1.0，活动 `index.json` 已撤回 5.1.0 条目（当时仅保留 5.0.1/5.0.0；后于 `c2eb653` 新增置顶 5.1.1 条目，仍未加回 5.1.0）；用户已明确选择方案 A，以 v5.1.1 补丁版正式交付，功能范围仍为完整 V2（10 个父范围/55 条 leaf 条款，验收口径不变）。最终 v5.1.1 tag 制品重打、隔离安装/迁移/ToolCatalog 44/list_tools 32/自检、UA=5.1.1 真实下载与干净首启回归已完成。v5.0.1 的 runtime manifest 主源已修正为 `scMars`；ModelScope 运行时数据集 `scMars/knowu-runtime` 已上传（匿名 resolve 地址可下载），v5.0.0 已发布清单仍是旧地址，首次运行时会回退 GitHub Release 保底源。v5.1.1 沿用现有运行时归档 `knowu-runtime-5.0.0-win-x64.zip`（270,011,845B / SHA-256 `9979bced…4109` / 26,824 个文件，不重打）与未变的模型清单。**真实公网/无缓存首启验证已完成（v5.1.0 实现的工作树候选包、隔离环境）**，属 v5.1.0 历史证据，不等同于 v5.1.1 最终包重验：首条真实 headless 会话消息在 runtime 尚未下载时即时回复、不被 bootstrap 阻塞；从 ModelScope 主源下载 runtime 约 10 秒（270,011,845B、SHA-256 一致），模型从默认 hf-mirror 下载约 21 分钟（12/12 校验），超过 5 分钟预热阈值仍保持 `warming`、完成后自动 `ready`（无需 retry）；selfcheck 三项 ok、工具 32；真实 dev Web 完成 3 个会话、30 次记忆工具调用与 3 次真实用户停止。网页界面“下载中发送+停止按钮”未直接实测（下载中首条消息由 headless 真实会话覆盖；干净首启 Web 已直接点击停止 3 次，均 aborted/user，并由自动化覆盖 abort/停止语义）；候选包/隔离环境验证不等同于最终 Release 制品在干净 VM 实测。已知限制与例外见仓库 README「v5.1.3 已知限制与验证边界」与用户指南。

## 1. 前置检查

1. 目标机为 Windows x64（V1 便携运行时仅 `win-x64`）；DSH 版本满足插件 `engines.dsh: ^0.4.0-rc.1`。
2. 磁盘可用空间：建议 ≥ 3.5GB（运行时归档约 258MiB / 270MB + 解压约 906MB + 模型约 2.3GB + 预留）。
3. 网络可访问 GitHub（获取插件与运行时 Release 资产）以及 `https://hf-mirror.com` / `https://modelscope.cn`（魔搭）/ `https://huggingface.co`（模型，按序自动回退）。
4. 确认这次安装针对哪个 DSH profile；不要擅自在役 profile 上做未经用户确认的写入。

## 2. 安装插件

使用 DSH 官方插件管理器（工具 `plugin_manager`，action `install_bundle`），目标：

```
github:sc-Mars/dsh-KnowU
```

- 仓库根目录即插件本身，**不要**追加 `#path:` 子目录；
- 安装过程需要用户授权时按宿主正常审批流程处理；被拒则停止并报告；
- 若用户改用 GUI：让用户在「插件 → 添加插件」中填 `github:sc-Mars/dsh-KnowU`，或 npm 包名 `dsh-knowu`（[npm 包页](https://www.npmjs.com/package/dsh-knowu)，npm latest 为 `dsh-knowu@5.1.3`；安装本版请使用 `dsh-knowu@5.1.3`，已发布版本以 npm registry 为准；原定 v5.1.0 未发布：tag 保留历史、索引已撤回）；
- 也可由用户开启内置实验性「自定义插件索引」并添加索引源 `git+https://github.com/sc-Mars/dsh-KnowU.git`（或直接 JSON 地址 `https://raw.githubusercontent.com/sc-Mars/dsh-KnowU/main/index.json`；仓库首页 URL 不是有效索引源）。

安装完成后确认目标 profile 已加载 `dsh-knowu` 插件（宿主插件管理器生效；必要时由用户重载/重启目标 profile）。

## 3. 接入与自检

在目标 profile 的 **DSH 会话**中执行（`DSH_HOME` / `DSH_PROFILE_DIR` / `DSH_NODE_EXECUTABLE` 由宿主环境给出，也可显式传 `--dsh-home/--profile-dir/--data-root/--plugin-dir`）。注意：`dsh-knowu-access` 是包内 CLI 名，**不在 PATH**；标准 DSH 会话没有系统 Node 时 `.cmd` shim 也不可用。必须用 DSH 自带运行时直接执行已安装包内的 `.mjs`：

```powershell
$cli = Join-Path $env:DSH_PROFILE_DIR "node_modules\dsh-knowu\bin\dsh-knowu-access.mjs"
if (-not (Test-Path $cli)) { throw "未找到已安装的 dsh-knowu CLI：$cli（先安装插件，或把 DSH_PROFILE_DIR 指向目标 profile）" }
$env:ELECTRON_RUN_AS_NODE = "1"
& $env:DSH_NODE_EXECUTABLE $cli apply --json
& $env:DSH_NODE_EXECUTABLE $cli selfcheck --hard-fail --json
```

验收标准：

- `apply` 返回成功（或 `unchanged`）：写入/更新 `{DSH_HOME}/AGENTS.md` 的 KnowU 托管块（`<!-- knowu:begin -->` … `<!-- knowu:end -->`），块外字节未变；如发生改动，同目录有 `<目标>.bak_knowu_<UTC 时间戳>` 备份。`apply` 还可能按需停用旧 hooks/竞争性 `knowu` MCP 条目（profile patch 行以 `disabled: true` 停用；只声明竞争 KnowU MCP 的旧 bundle 仅从 `dsh.profile.bundles` 移除加载项；不删除包与代码，写前备份，失败零写入）。初始接入或托管块缺失时必须显式 `apply`；结构异常（标记非法/多个托管块）时自动刷新与 `apply` 都会拒绝写入并保留原字节，须按文档先备份再人工修复；正常运行时 `note_taking.*` 参数变化由插件自动幂等刷新既有托管块（见[用户指南](user-guide.md) §4.1）；
- `selfcheck` 四项 `plugin_loaded`、`mcp_endpoint`、`memory_roundtrip`、`managed_block` 全为 `ok`（整体 `ok`）：`plugin_loaded` 验收插件已在 profile 安装并启用且宿主运行态激活标记有效；`managed_block` 验收提示词已接入——`{DSH_HOME}/AGENTS.md` 中托管块存在、合法且与当前有效参数渲染结果一致（只读检查，不创建/刷新/修复/写备份，不要求 `apply-receipt.json` 存在）。「插件已安装并启用」不等于「提示词已接入」；结果写 `{DSH_HOME}/knowu/data/connect/access-selfcheck.json`；
- 首次会话提示：插件已加载但提示词尚未接入时，下一轮真实用户输入（`agent/pre-step` step 1）会向本轮决策追加一条一次性 KnowU 插件通知（会话内 `role:"user"`、`source.kind:"plugin:dsh-knowu"` 注入，不是用户发言；在真实 DSH 头宿主（无界面）+ 本地脚本模型端点验证中，一次性通知进入请求对话存储；不保证真实模型必定转达，也不保证人类 GUI 直接可见；设置页/斜杠命令不在本版）。缺块（文件不存在或无托管块）提示模型用白话告知用户「还差一步提示词接入」、说明影响并先征得明确同意后，才按安装文档用 DSH 自带 Node 执行已安装包内 `bin/dsh-knowu-access.mjs` 的 `apply`（`dsh-knowu-access` 不在 PATH；写前自动备份、块外文本逐字保留）；结构异常（标记非法/重复块）提示自动刷新与 `apply` 都会拒绝写入并保留原字节、需按文档备份后人工修复；`stale` 与 `prompt_file_unreadable` 不发提示（分别由自动刷新/selfcheck 报告）。同一 `data_root` 的每个缺失周期、每个 `notice_id`（`prompt_block_missing_v1`/`prompt_block_abnormal_v1`）只提示一次，状态在 `{data_root}/connect/prompt-block-notice.json`（`schema_version=1`，记录 `state: delivered|declined`、`reason_code`、`updated_at`）；真实成功 `apply`（含 `unchanged`）或刷新看到合法块清除/复位，真实成功 `unapply`（含无块时显式执行）与完整成功 `rollback` 写 `declined`，`--dry-run` 与失败/部分失败不写；
- 如返回 `degraded`/`absent`：读取 `reason_code`/`hint`、`{DSH_HOME}/knowu/data/connect/plugin-engine.json`（含 `engine_log` / `engine_log_tail`）与 `{DSH_HOME}/knowu/data/connect/engine.log`；首次启动可能正在下载运行时（约 270MB）与模型（约 2.3GB），或在校验/解压运行时（约 906MB，在 worker 线程执行，不阻塞 DSH 主线程），可用 `& $env:DSH_NODE_EXECUTABLE $cli engine status --json` 与 `model status --json`（同一 `$cli` 变量）查看状态，再重跑 `selfcheck`；仍失败如实报告，不跳过、不把降级说成成功。
- 引擎健康：`/health` 的 `engine_state=running` 只表示引擎 HTTP 服务已监听，与模型 `model_ready`/`warmup` 相互独立；模型未就绪时引擎仍可服务写入与关键词检索。引擎身份以 `{data_root}/connect/engine-runtime.json`（pid/port）与 `/health` 返回的 pid/port 一致为准。

## 4. 首次启动预期

- 插件包本身包含 JS 插件与完整的 Python 引擎源码（AGPL-3.0-only）；首次启动从配置的 HTTPS 源下载**仅含第三方运行环境**的便携运行时归档（约 258MiB / 270MB，26,824 个文件）到 `{DSH_HOME}\knowu\runtime\<runtime-version>\`（逐文件校验 SHA-256，写 `runtime-install.json`）；解压校验通过后，插件把随包自带的 Python 引擎源码同步到 `<runtime-version>\engine_src\`（236 个文件，`.knowu-engine-src.json` 记录摘要，命中跳过，插件升级导致源码变化时会在下次引擎启动 / 重启 DSH 后自动覆盖），再用运行时的 `python.exe` 启动引擎（cwd=runtime 根目录）；
- 引擎按 `model_manifest.json` 下载 BAAI/bge-m3（12 个文件，约 2.3GB）到 `{DSH_HOME}\knowu\runtime\BAAI__bge-m3\`；模型未就绪不阻塞写入与关键词检索，语义检索自动降级；
- 不需要系统 Python，也不需要系统 Node（MCP 代理由 DSH 自带运行时运行）。

## 5. 禁止事项

- 不手工修改在役 profile 的 `package.json`、`cordis.patch.yml`、`AGENTS.md`；不手工复制/替换插件包到 profile（走插件管理器与 `apply`）；
- 不修改、删除 `{DSH_HOME}` 下与 KnowU 无关的文件；不删除旧 hooks 包/旧代码（profile patch 行由 `apply` 追加 `disabled: true` 覆盖行；旧 bundle 仅从加载列表移除）；
- 不伪造运行时/模型清单或哈希、不把运行时或模型下载到仓库目录、不改 `config/runtime_manifest.json` 的下载源；
- 不跳过失败断言、不重启在役 DSH 宿主（需要重启/重载时告知用户并等待安全窗口）；
- KnowU 自身不把记忆上传外部服务器、无额外上报，也不在模型/运行时下载请求中携带记忆内容；但记忆标题/正文被宿主选入上下文后会随宿主对话发给所配置模型（若为云端模型，模型提供方会收到，属宿主通道），不要宣称 KnowU 能控制宿主模型传输。不执行未获用户明确确认的危险记忆操作（清空、删除、归档等）；如实说明 `source=user_direct`/`confirmed_by` 等是模型声明字段，不是宿主认证。

## 6. 回滚

```powershell
$cli = Join-Path $env:DSH_PROFILE_DIR "node_modules\dsh-knowu\bin\dsh-knowu-access.mjs"
$env:ELECTRON_RUN_AS_NODE = "1"
& $env:DSH_NODE_EXECUTABLE $cli rollback --json    # 按 apply 收据撤销 KnowU 的托管块/停用行/bundle 移除
& $env:DSH_NODE_EXECUTABLE $cli stop --json        # 停止该 data_root 的 KnowU 引擎（pid+port 经 /health 校验）
```

优先用 `rollback` 精确撤销（不覆盖 apply 之后的其它插件改动）；若返回 `manual_required`（profile 已被其它操作
改动，无法确认哪些行属于 KnowU），按 `apply` 生成的三类备份（`AGENTS.md`、profile `cordis.patch.yml`、
profile `package.json` 的 `.bak_knowu_<ts>`）人工核对恢复。`unapply --json` 只移除 `AGENTS.md` 托管块，
**不撤销** profile 停用行/bundle 移除。回滚/停止后再通过 DSH 插件管理器卸载 `dsh-knowu`。完整步骤见
[用户指南](user-guide.md) §7 与[安装与回滚](install.md) §7。
