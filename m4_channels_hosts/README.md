# M4 配置：通道与宿主（m4_channels_hosts）

负责 DSH 插件薄适配、MCP 基础接口适配、本机内部 HTTP 入口、协议转换与工具 schema、提示词托管块接入；
不承载领域检索/存储/治理实现与业务策略。内部服务只允许绑定回环地址（默认 `127.0.0.1`，可选 `::1`）。
不得 import M5/M6 或 `composition`。组件声明见根 [components.json](../components.json)。

## 组件

- `loopback/`（`m4_channels_hosts.loopback`）：回环 IP 字面量约束与 `engine_port` 编解码。
- `runtime/`（`m4_channels_hosts.runtime`）：端口选择/监听后原子发布端口文件、`PortResolver` 单源解析、
  socket HTTP/1.1 回环传输、`LoopbackHttpClient` 漂移重读自愈、`RuntimeStatus`（六态 + warmup）。
- `mcp/`（`m4_channels_hosts.mcp`）：`tool_specs.json` 共 45 个契约名（当前 v5.1.2：29 个已接线规范工具、4 个已接线兼容别名、12 个未接线占位；规范名 `archive_memory`/`restore_memory`，旧名 `delete_memory`/`restore_card` 为 deprecated 兼容别名）；12 个未接线占位为 conditional（`mcp.tools.unwired.enabled` 默认 false，默认隐藏），`memory_feedback` 亦为 conditional（`mcp.tools.memory_feedback.enabled` 默认 true，默认可见）；默认 `tools/list` 暴露 33 个可调用工具（29 规范 + 4 兼容别名）；`ToolCatalog` 生成 `tools/list`
  与同源描述（`stable_core.py` 由 CT-3 生成）；`ToolDispatcher` 三分级/危险默认拒绝/别名路由；`query_memory`
  `query_id` 与无命中结构；`feedback.py` 曝光归因、限速、幂等、证据账本；`protocol.py` JSON-RPC；
  `proxy.py` `--port-file` stdio 轻代理；`facade.py` 引擎门面端口。
- `http/`（`m4_channels_hosts.http`）：内部 HTTP 路由表、鉴权（外置随机 token）、错误信封与 `/health`。
- `engine/`（`m4_channels_hosts.engine`）：引擎门面实现（记忆工具、设置通道、归档工具）。
- `bridge/`（`m4_channels_hosts.bridge`）：宿主原文桥读取（只接受回环地址）。
- `selfcheck/`（`m4_channels_hosts.selfcheck`）：L1/L2/L3 连接自检与 `ok/degraded/absent` 聚合。

## 契约快照

- MCP 工具面：`spec/ct01_engine_mcp_tools.json`（由 `python -m scripts.freeze_runtime_contracts` 从运行时事实生成）。
- 内部 HTTP 路由：`spec/ct02_internal_http.json`。
- 稳定核心提示块：`spec/ct03_prompt_block.json`（`python -m scripts.generate_mcp_catalog` 生成同源模块）。
