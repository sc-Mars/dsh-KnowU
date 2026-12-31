# M2 注入控制与注入策略组件（m2_memory_policy.injection）

> 契约依据：`KU-POL-CONTRACT-v5.0.0-pol1`（INJ-01..12）。
> 关联：检索两档返回、`query_id`/rcpt 与无命中结构、CT-3/CT-1 稳定核心。
> 本组件不直连数据库、不 import 宿主适配层；参数与检索/存储能力全部经构造函数注入。

## 职责与边界

- **接口 A：自动/循环注入块**（本组件）只输出节点标题与必要元信息（短 id、来源类别、可选分数/结构），
  不含正文、参考原文、证据原文；与**接口 B：检索接口**的两档返回严格分离。
- 参数唯一源是 `m2_memory_policy/parameters/registry.json`；本组件只按 key 读取，无默认值兜底、
  无内联阈值/开关；`InjectionService` 每次调用重新读取参数，热更新参数下次调用生效。
- 注入阶段不做敏感度过滤/拦截；不按 token/字数截断标题。

## 模块结构

- `policy.py`：来源门控、去重窗口、条目上限与锚点排除等选择规则。
- `selection.py`：候选选择与渲染顺序。
- `render.py`：标题粒度呈现与身份行。
- `no_hit.py`：主动查询无命中的结构化结果。
- `state.py` / `stats.py`：注入状态与统计。
- `service.py`：注入服务入口（读取参数、调用检索端口、产出注入块）。
- `ports.py` / `adapters.py`：检索与存储端口及其适配器。
