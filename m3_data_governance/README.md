# M3 数据：内容与治理（m3_data_governance）

负责导入导出、归档/恢复、一次性迁移与对账、数据治理工具；不得 import M4–M6 或 `composition`。
组件声明见根 [components.json](../components.json)。

- `m3_data_governance.archive`：四类归档对象的权限编排（节点/锚点人工归档需用户确认流程 + 引擎确认凭证；confirmed_by 由调用者声明，不是宿主认证，
  迁移清理仅 migration + reason_code；边归档仅 program/migration）、preview→confirm 一次性确认台账
  （只存 token 哈希/引用）、节点/锚点归档/恢复与 `batch_id` 按批回滚（归档批回滚=恢复、恢复批回滚=对称重归档，
  冲突跳过不覆盖后续变更）、审计报告；边事件归档段以 `edge_event_segments` 为真源。
- `m3_data_governance.migration`：一次性迁移/核对行批次规划（`MigrationPlanner`）与迁移编排入口
  （`DatabaseMigrationService`，调用 M1 公共 `SchemaMigrator` 执行/对账/回滚，不维护第二套 schema 规则）。

M1 公共入口 `m1_memory_core.storage` 提供全部存储/账本/快照/sidecar/迁移能力；M3 只经公共入口调用。
