# composition（唯一组合根）

全仓唯一的启动接线入口：读取外置配置 → 显式构造并接线组件 → `start()` / `stop()` → 启动诊断。
只允许配置加载、实例构造、依赖传参、生命周期与诊断；禁止业务规则分支、私有子模块导入、运行期服务定位/动态插件注册。

- 公开入口：`composition.create_app(config_path)`，壳层 `python -m composition --config <json> --selfcheck`。
- 常驻引擎入口：`python -m composition.engine_server --config <json>`（回环 HTTP + MCP 传输，单实例）。
- 启动失败抛 `StartupError`，携带 `component_id`、`dependencies`、`cause_code` 与原因摘要。
- 外置配置样例见 [config/app.example.json](../config/app.example.json)；参数覆盖见 [config/parameters.json](../config/parameters.json)。
- 启动时装配：外置配置与参数源 → 存储/检索/注入/写入策略/归档 → 回环 HTTP/MCP 通道 → 模型与运行时管理。
