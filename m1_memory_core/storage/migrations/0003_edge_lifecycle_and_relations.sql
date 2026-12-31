-- KnowU v5.1.0 边生命周期事件化与替代关系操作迁移
-- schema 版本: 3 ｜ 迁移编号: 0003_edge_lifecycle_and_relations
-- 前置 schema: 2 (0002_edge_event_archive_segments) -> 3
-- 配套规格: v5.1.0-spec C.1/C.2、B.1、B.2.6
--
-- 使用约定：
--   1. 本迁移由 migrator 在 BEGIN IMMEDIATE 之前执行 PRAGMA foreign_keys = OFF，
--      事务提交后恢复 foreign_keys = ON 并执行 PRAGMA foreign_key_check（无违规才成功）。
--   2. edges 按 SQLite 标准重建法原位重建并去掉 status 列；旧行只复制保留列，行数不减。
--   3. 旧 edges.status='archived' 在缺少归档事件时补一条 edge_archive 事件；
--      旧 edges.status='active' 但事件派生态为 archived 时补一条 edge_restore 纠正事件。
--      正常一致的行不追加任何事件；对账由迁移报告 warnings 提示（如相关边快照需重算）。
--   4. 本迁移不物理删除 nodes/edges/edge_events/edge_snapshot 业务行；仅删除迁移内部
--      临时表 _v2_edge_status 与旧 edges 物理表定义（其全部行已复制到新 edges）。

-- ---------------------------------------------------------------------------
-- 0. 捕获旧 status（迁移内部临时表）并移除引用旧列/旧表的触发器
-- ---------------------------------------------------------------------------
CREATE TABLE _v2_edge_status AS SELECT id, status FROM edges;

DROP TRIGGER IF EXISTS trg_edge_events_guard_related_delta;
DROP TRIGGER IF EXISTS trg_edge_events_guard_created;
DROP TRIGGER IF EXISTS trg_edge_events_guard_archive;
DROP TRIGGER IF EXISTS trg_edge_events_guard_restore;

-- ---------------------------------------------------------------------------
-- 1. 重建 edges（无 status 列）；保留行、修改列与约束不变
-- ---------------------------------------------------------------------------
CREATE TABLE edges_new (
    id          TEXT PRIMARY KEY CHECK (length(id) > 0),
    type        TEXT NOT NULL CHECK (type IN ('related', 'structural', 'supersede')),
    src_id      TEXT NOT NULL REFERENCES nodes(id),
    dst_id      TEXT NOT NULL REFERENCES nodes(id),
    evidence    TEXT NOT NULL DEFAULT '[]' CHECK (json_valid(evidence) AND json_type(evidence) = 'array'),
    created_by  TEXT NOT NULL CHECK (length(trim(created_by)) > 0),
    created_at  TEXT NOT NULL CHECK (length(created_at) >= 20),
    updated_at  TEXT NOT NULL CHECK (length(updated_at) >= 20),
    CHECK (src_id <> dst_id),
    CHECK (type <> 'related' OR src_id < dst_id),
    CHECK (type NOT IN ('structural', 'supersede') OR json_array_length(evidence) >= 1),
    UNIQUE (type, src_id, dst_id)
);

INSERT INTO edges_new (id, type, src_id, dst_id, evidence, created_by, created_at, updated_at)
SELECT id, type, src_id, dst_id, evidence, created_by, created_at, updated_at FROM edges;

DROP TABLE edges;
ALTER TABLE edges_new RENAME TO edges;

-- ---------------------------------------------------------------------------
-- 2. nodes 追加时间排序字段（只用于时间检索排序，不改 U/A/P；默认 NULL）
-- ---------------------------------------------------------------------------
ALTER TABLE nodes ADD COLUMN valid_from TEXT;
ALTER TABLE nodes ADD COLUMN valid_until TEXT;

-- ---------------------------------------------------------------------------
-- 3. 只追加关系操作/判读记录（必须在 edge_revocations 之前创建）
-- ---------------------------------------------------------------------------
CREATE TABLE node_relation_ops (
    op_id             TEXT PRIMARY KEY CHECK (length(op_id) > 0),
    action            TEXT NOT NULL CHECK (action IN ('supersede','merge','split','keep','review','rollback','promote','history_backfill')),
    actor_id          TEXT NOT NULL CHECK (length(trim(actor_id)) > 0),
    created_at        TEXT NOT NULL CHECK (length(created_at) >= 20),
    operation_id      TEXT NOT NULL CHECK (length(trim(operation_id)) > 0),
    source_node_ids   TEXT NOT NULL CHECK (json_valid(source_node_ids) AND json_type(source_node_ids) = 'array'),
    target_node_ids   TEXT NOT NULL CHECK (json_valid(target_node_ids) AND json_type(target_node_ids) = 'array'),
    basis             TEXT,
    reviewer_kind     TEXT CHECK (reviewer_kind IS NULL OR reviewer_kind IN ('llm','human','rule')),
    reviewer          TEXT,
    confidence        REAL CHECK (confidence IS NULL OR (confidence >= 0 AND confidence <= 1)),
    batch_id          TEXT,
    manifest_ref      TEXT,
    before_snapshot   TEXT NOT NULL CHECK (json_valid(before_snapshot) AND json_type(before_snapshot) = 'object'),
    after_snapshot    TEXT NOT NULL CHECK (json_valid(after_snapshot) AND json_type(after_snapshot) = 'object'),
    evidence          TEXT NOT NULL CHECK (json_valid(evidence) AND json_type(evidence) = 'array'
                                              AND json_array_length(evidence) >= 1),
    rollback_of_op_id TEXT REFERENCES node_relation_ops(op_id),
    metadata          TEXT NOT NULL DEFAULT '{}' CHECK (json_valid(metadata) AND json_type(metadata) = 'object')
);

-- 只追加撤销表（仅 supersede 边；一行一边；语义=永久失效，不 DELETE 边行）
CREATE TABLE edge_revocations (
    edge_id          TEXT PRIMARY KEY REFERENCES edges(id),
    created_by_op_id TEXT NOT NULL,
    rollback_op_id   TEXT NOT NULL REFERENCES node_relation_ops(op_id),
    actor_id         TEXT NOT NULL CHECK (length(trim(actor_id)) > 0),
    evidence         TEXT NOT NULL CHECK (json_valid(evidence) AND json_type(evidence) = 'array'
                                              AND json_array_length(evidence) >= 1),
    created_at       TEXT NOT NULL CHECK (length(created_at) >= 20)
);

-- ---------------------------------------------------------------------------
-- 4. 派生有效性视图（唯一读时真源；不存表；revoked > archived > active）
-- ---------------------------------------------------------------------------
CREATE VIEW edge_effective_state AS
SELECT e.id AS edge_id,
       CASE
         WHEN EXISTS (SELECT 1 FROM edge_revocations r WHERE r.edge_id = e.id) THEN 'revoked'
         WHEN (SELECT ev.kind FROM edge_events ev
                WHERE ev.edge_id = e.id AND ev.kind IN ('edge_archive', 'edge_restore')
                ORDER BY ev.seq DESC LIMIT 1) = 'edge_archive' THEN 'archived'
         ELSE 'active'
       END AS state
FROM edges e;

-- ---------------------------------------------------------------------------
-- 5. 重建 edges / edge_events 触发器（条件改为读派生状态）
-- ---------------------------------------------------------------------------
CREATE TRIGGER trg_edges_no_delete
BEFORE DELETE ON edges
BEGIN
    SELECT RAISE(ABORT, 'physical_delete_forbidden:edges');
END;

CREATE TRIGGER trg_edges_immutable_identity
BEFORE UPDATE OF id, type, src_id, dst_id, created_by, created_at ON edges
BEGIN
    SELECT RAISE(ABORT, 'immutable_column:edges');
END;

-- related_delta 只能写在 active 的相关边上。
CREATE TRIGGER trg_edge_events_guard_related_delta
BEFORE INSERT ON edge_events
WHEN NEW.kind = 'related_delta' AND (
    (SELECT type FROM edges WHERE id = NEW.edge_id) IS NOT 'related'
    OR (SELECT state FROM edge_effective_state WHERE edge_id = NEW.edge_id) IS NOT 'active'
)
BEGIN
    SELECT RAISE(ABORT, 'related_delta_requires_active_related_edge');
END;

-- edge_created：每边恰好一条、必须首条、边为 active；结构/替代边证据必填。
CREATE TRIGGER trg_edge_events_guard_created
BEFORE INSERT ON edge_events
WHEN NEW.kind = 'edge_created' AND (
    EXISTS (SELECT 1 FROM edge_events WHERE edge_id = NEW.edge_id AND kind = 'edge_created')
    OR (SELECT state FROM edge_effective_state WHERE edge_id = NEW.edge_id) IS NOT 'active'
    OR (
        (SELECT type FROM edges WHERE id = NEW.edge_id) IN ('structural', 'supersede')
        AND json_array_length(NEW.evidence) < 1
    )
)
BEGIN
    SELECT RAISE(ABORT, 'invalid_edge_created_event');
END;

-- edge_archive：证据必填且只能归档 active 边。
CREATE TRIGGER trg_edge_events_guard_archive
BEFORE INSERT ON edge_events
WHEN NEW.kind = 'edge_archive' AND (
    json_array_length(NEW.evidence) < 1
    OR (SELECT state FROM edge_effective_state WHERE edge_id = NEW.edge_id) IS NOT 'active'
)
BEGIN
    SELECT RAISE(ABORT, 'invalid_edge_archive_event');
END;

-- edge_restore：证据必填且只能恢复 archived 边（revoked 不可 restore）。
CREATE TRIGGER trg_edge_events_guard_restore
BEFORE INSERT ON edge_events
WHEN NEW.kind = 'edge_restore' AND (
    json_array_length(NEW.evidence) < 1
    OR (SELECT state FROM edge_effective_state WHERE edge_id = NEW.edge_id) IS NOT 'archived'
)
BEGIN
    SELECT RAISE(ABORT, 'invalid_edge_restore_event');
END;

-- ---------------------------------------------------------------------------
-- 6. edge_revocations 只追加与守卫触发器
-- ---------------------------------------------------------------------------
CREATE TRIGGER trg_edge_revocations_no_update
BEFORE UPDATE ON edge_revocations
BEGIN
    SELECT RAISE(ABORT, 'append_only:edge_revocations');
END;

CREATE TRIGGER trg_edge_revocations_no_delete
BEFORE DELETE ON edge_revocations
BEGIN
    SELECT RAISE(ABORT, 'append_only:edge_revocations');
END;

-- 仅允许撤销 supersede 边，否则 ABORT 'revoke_only_for_supersede'。
CREATE TRIGGER trg_edge_revocations_guard
BEFORE INSERT ON edge_revocations
WHEN (SELECT type FROM edges WHERE id = NEW.edge_id) IS NOT 'supersede'
BEGIN
    SELECT RAISE(ABORT, 'revoke_only_for_supersede');
END;

-- ---------------------------------------------------------------------------
-- 7. node_relation_ops 只追加与字段守卫触发器
-- ---------------------------------------------------------------------------
CREATE TRIGGER trg_node_relation_ops_no_update
BEFORE UPDATE ON node_relation_ops
BEGIN
    SELECT RAISE(ABORT, 'append_only:node_relation_ops');
END;

CREATE TRIGGER trg_node_relation_ops_no_delete
BEFORE DELETE ON node_relation_ops
BEGIN
    SELECT RAISE(ABORT, 'append_only:node_relation_ops');
END;

CREATE TRIGGER trg_node_relation_ops_guard_review
BEFORE INSERT ON node_relation_ops
WHEN NEW.action = 'review' AND (
    NEW.basis IS NULL OR length(trim(NEW.basis)) = 0
    OR NEW.reviewer_kind IS NULL
    OR NEW.confidence IS NULL
)
BEGIN
    SELECT RAISE(ABORT, 'relation_review_fields_required');
END;

CREATE TRIGGER trg_node_relation_ops_guard_merge_split
BEFORE INSERT ON node_relation_ops
WHEN NEW.action IN ('merge', 'split') AND (
    NEW.basis IS NULL OR length(trim(NEW.basis)) = 0
)
BEGIN
    SELECT RAISE(ABORT, 'relation_basis_required');
END;

CREATE TRIGGER trg_node_relation_ops_guard_keep_batch
BEFORE INSERT ON node_relation_ops
WHEN NEW.action = 'keep' AND NEW.batch_id IS NOT NULL AND (
    NEW.basis IS NULL OR length(trim(NEW.basis)) = 0
)
BEGIN
    SELECT RAISE(ABORT, 'relation_basis_required');
END;

CREATE TRIGGER trg_node_relation_ops_guard_promote
BEFORE INSERT ON node_relation_ops
WHEN NEW.action = 'promote' AND (
    NEW.basis IS NULL OR length(trim(NEW.basis)) = 0
    OR NEW.reviewer_kind IS NULL
)
BEGIN
    SELECT RAISE(ABORT, 'relation_promote_fields_required');
END;

CREATE TRIGGER trg_node_relation_ops_guard_history_backfill
BEFORE INSERT ON node_relation_ops
WHEN NEW.action = 'history_backfill' AND (
    NEW.batch_id IS NULL OR length(trim(NEW.batch_id)) = 0
    OR NEW.basis IS NULL OR length(trim(NEW.basis)) = 0
)
BEGIN
    SELECT RAISE(ABORT, 'relation_history_backfill_fields_required');
END;

-- ---------------------------------------------------------------------------
-- 8. 旧 edges.status 数据规范化（单事务；仅追加必要事件）
-- ---------------------------------------------------------------------------
-- 旧 archived 但派生状态非 archived（缺归档事件）→ 补 edge_archive。
INSERT INTO edge_events(event_id, edge_id, kind, actor_kind, direction, magnitude, evidence, time, operation_id)
SELECT 'migration:0003:archive:' || s.id,
       s.id,
       'edge_archive',
       NULL,
       'none',
       0.0,
       json_array(json_object('kind', 'observation', 'note', 'migration_0003: v2 edges.status=archived')),
       strftime('%Y-%m-%dT%H:%M:%fZ', 'now'),
       'migration:0003'
FROM _v2_edge_status s
WHERE s.status = 'archived'
  AND COALESCE(
        (SELECT ev.kind FROM edge_events ev
          WHERE ev.edge_id = s.id AND ev.kind IN ('edge_archive', 'edge_restore')
          ORDER BY ev.seq DESC LIMIT 1),
        ''
      ) <> 'edge_archive';

-- 旧 active 但派生状态为 archived（事件与旧 status 矛盾）→ 补 edge_restore 纠正。
INSERT INTO edge_events(event_id, edge_id, kind, actor_kind, direction, magnitude, evidence, time, operation_id)
SELECT 'migration:0003:restore:' || s.id,
       s.id,
       'edge_restore',
       NULL,
       'none',
       0.0,
       json_array(json_object('kind', 'observation', 'note', 'migration_0003: v2 edges.status=active conflicts with archived event state')),
       strftime('%Y-%m-%dT%H:%M:%fZ', 'now'),
       'migration:0003'
FROM _v2_edge_status s
WHERE s.status = 'active'
  AND COALESCE(
        (SELECT ev.kind FROM edge_events ev
          WHERE ev.edge_id = s.id AND ev.kind IN ('edge_archive', 'edge_restore')
          ORDER BY ev.seq DESC LIMIT 1),
        ''
      ) = 'edge_archive';

-- 旧 archived 且缺归档事件的相关边：补事件后同步快照水位（数值仍为 0，不改通道）；
-- 旧 active 但事件派生态 archived 的异常行不改快照，由迁移报告 warnings 提示重算。
UPDATE edge_snapshot
SET last_event_seq = (
    SELECT MAX(ev.seq) FROM edge_events ev WHERE ev.edge_id = edge_snapshot.edge_id
)
WHERE EXISTS (
    SELECT 1 FROM edges e WHERE e.id = edge_snapshot.edge_id AND e.type = 'related'
)
AND EXISTS (
    SELECT 1 FROM edge_events ev
    WHERE ev.edge_id = edge_snapshot.edge_id
      AND ev.kind = 'edge_archive'
      AND ev.operation_id = 'migration:0003'
);

DROP TABLE _v2_edge_status;

-- ---------------------------------------------------------------------------
-- 9. 索引（idx_edges_type_status 随旧表删除，不再重建）
-- ---------------------------------------------------------------------------
CREATE INDEX idx_edges_src_type         ON edges (src_id, type);
CREATE INDEX idx_edges_dst_type         ON edges (dst_id, type);
CREATE INDEX idx_edges_type_src_dst     ON edges (type, src_id, dst_id);

CREATE INDEX idx_node_relation_ops_batch    ON node_relation_ops (batch_id);
CREATE INDEX idx_node_relation_ops_rollback ON node_relation_ops (rollback_of_op_id);
CREATE INDEX idx_node_relation_ops_time     ON node_relation_ops (created_at);
CREATE INDEX idx_edge_revocations_rollback  ON edge_revocations (rollback_op_id);
