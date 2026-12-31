# Changelog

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
