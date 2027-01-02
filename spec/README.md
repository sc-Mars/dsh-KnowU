# spec — 机器可读契约快照

本目录保存 KnowU v5.1.3 交付所用的运行时接口机器可读契约快照（冻结版本仍为 `v5.1.0-1` / `KU-RT-CONTRACT-v5.1.0-rt1`，契约内容未变），是源码/测试与生成器的输入，供 MCP 工具面、
内部 HTTP 路由、提示词块和运行时接口的自动化校验使用。

| 文件 | 内容 | 生成/校验命令 |
|---|---|---|
| `ct01_engine_mcp_tools.json` | MCP 工具面快照（工具名、描述、input/output schema、分级、别名与变更记录） | `python -m scripts.freeze_runtime_contracts`（`--check` 校验） |
| `ct02_internal_http.json` | 内部 HTTP 路由快照（鉴权、错误信封、路由表、未带入路由去向） | 同上 |
| `ct03_prompt_block.json` | 稳定核心提示块源（MCP instructions 与托管块正文同源） | `python -m scripts.generate_mcp_catalog`、`node scripts/generate_plugin_generated.mjs` |
| `runtime-interface.appendix.json` | 运行时接口附录（基线工具/路由清单与参数面；供快照生成器只读引用） | 由 `freeze_runtime_contracts` 读取 |

说明：

- 上述四个契约 JSON 随 npm 包一并发布（`package.json` 的 `files` 显式包含）；可供安装后核对工具面、HTTP 路由与稳定核心提示块。
- 这些文件是产品接口契约的机器可读形态，不是开发历史记录；请通过生成器更新，不要手工改快照文件。
- 修改 `ct03_prompt_block.json` 后按顺序运行：`python -m scripts.generate_mcp_catalog` →
  `python -m scripts.freeze_runtime_contracts` → `node scripts/generate_plugin_generated.mjs`，确保 ct01/ct02 与生成物中的哈希一致。
- 参数参考（人读）见 [`docs/reference/parameters.md`](../docs/reference/parameters.md)。
