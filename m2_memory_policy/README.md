# M2 常调记忆策略（m2_memory_policy）

负责常调策略规则与**全仓唯一业务参数源**。参数唯一权威定义在
`m2_memory_policy/parameters/registry.json`；外置配置只承载覆盖值（默认位于 [config/parameters.json](../config/parameters.json)），
业务代码按 key 经 `ParameterStore` 读取，禁止在业务函数中写死默认值或兜底数值。
参数参考由 `python -m scripts.generate_parameter_reference` 从注册表生成（勿手改）。
组件声明见根 [components.json](../components.json)。

## 组件

- `m2_memory_policy.parameters`：唯一参数源（注册表、覆盖加载校验、参数参考生成）。
  参数含义与默认值见 [docs/reference/parameters.md](../docs/reference/parameters.md)。
- `m2_memory_policy.injection`：注入门控与标题粒度呈现（来源门控默认仅 `user_direct`/`user_confirmed`，条目上限与去重不补位、只注入标题与必要元信息而不注入正文、
  锚点排除与身份行、可见开关与无命中、rcpt 曝光绑定、状态统计）。接口与接线方式见
  [injection/README.md](injection/README.md)。
- `m2_memory_policy.write`：写入闸门、查重三选一、U/A/P 边通道与合成策略、反馈路由与 P 连边，
  经 `WritePolicyService` 调用 M1 `MemoryEngine` 落库。`write/note_taking.py` 提供
  `note_taking.*` 运行时策略（开关/触发/scope/置信度参数快照、凭据与高敏内容检测、每轮/每会话主动写入限流）；
  规则段的动态渲染在 `m4_channels_hosts/mcp/note_rules.py`（模板与兜底文案来自 CT-03，参数来自本注册表）。
- `m2_memory_policy.retrieval`：检索策略参数加载与只读端口适配。

## 约束

- 只允许依赖 `common` 与 `m1_memory_core`；禁止 import M3–M6 或 `composition`。
- 所有阈值/开关/默认值只从 `ParameterStore` 读取，参数注册表是唯一权威源。
