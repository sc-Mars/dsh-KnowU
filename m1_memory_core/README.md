# M1 稳定记忆架构（m1_memory_core）

负责稳定对象/结构、存储与一致性不变量、稳定公共契约；**禁止 import M2**（含间接 import）。
可调策略数值、阈值、开关与默认值不在本模块，唯一归属 M2 参数源。
组件声明见根 [components.json](../components.json)。

## 存储（`m1_memory_core.storage`）

- 唯一普通节点表 `nodes`（普通/词/概念节点与 `anchor:v1:` 锚点同表同 schema；场景锚点一场景一张）、
  统一 `scenes`、三类边 `edges`（related 无向规范序 + U/A/P 单行三通道；structural 有向且证据必填；
  supersede 旧→新 DAG 唯一真源）、只追加 `edge_events` 与派生 `edge_snapshot`。
- SQLite 文件库 WAL 单写者：`EngineWritePort`（`MemoryEngine.submit/submit_batch` + 单次 `WriteContext`）
  经有界 FIFO 写队列与单个写连接执行 `BEGIN IMMEDIATE` 单事务；读连接 `query_only=ON` 可并发。
- schema 版本 v5（`LATEST_SCHEMA_VERSION=5`），编号迁移 `0001_initial_v5`、`0002_edge_event_archive_segments`、
  `0003_edge_lifecycle_and_relations`、`0004_feedback_ledger`、`0005_governance_stores`：编号迁移单事务、`user_version` 单调、
  `schema_migrations` 校验和、迁移前 SQLite Online Backup（含已提交 WAL）+ manifest + 报告、失败恢复备份、可回滚。
- 边生命周期事件化零删除（不物理删除边/事件/关系操作记录，仅追加撤销事件）；关系操作记录与合并/拆分/回滚存储原语已交付；
  `feedback_events` 只追加账本 + 派生 `edge_exposure_state`（供上层 T1–T7 反馈策略使用）；候选/词键/锚点绑定/巩固队列等治理存储（0005）已交付。

## 检索（`m1_memory_core.retrieval`）

- 统一检索管线（v5.0.0 起，v5.1.0 扩展）：关键词/语义/时间/结构检索模式、相关边阻尼扩散与替代边链式检索已交付；关键词/语义两路节点召回与融合排序（默认最多 30 条；默认 `include_content=false` 时 `content` 为简单档简短预览，按 `search.snippet.head_chars/tail_chars` 首尾截取，正文不超过两者之和时预览即全文，不默认强制下发完整正文；显式 top_k 覆盖默认）、两档返回（简单档预览与完整正文/参考原文按 id 钻取）、
  来源类别标注、曝光归因与无命中结构；嵌入/反馈/写边能力通过端口注入，检索层不直接写库或写边。
  替代链检索默认关闭（`supersede_search.enabled=false`），开启后沿活动 supersede 边追溯；时间/结构/相关/替代链模式由后端/集成测试覆盖，真实 Web 端到端未直接触发这些模式（见根 README 已知限制）。
- 语义检索依赖嵌入模型端口；模型未就绪时按状态如实降级为关键词检索，不阻塞写入。

## 模型（`m1_memory_core.model`）

- 稳定记忆词汇、节点/边类型与边界常量；只在记忆结构契约变更时修改。

## 测试

```bash
python -m unittest tests.m1_memory_core.test_model tests.m1_memory_core.test_storage_pure tests.m1_memory_core.test_storage_ops tests.m1_memory_core.test_retrieval_pure tests.m1_memory_core.test_retrieval_flow
```
