-- KnowU v5.0.0 V1 归档代删与可恢复契约 · 边事件归档段追加迁移参考 DDL
-- 契约 ID: KU-ARCHIVE-CONTRACT-v5.0.0-arc1
-- 迁移编号: 0002_edge_event_archive_segments ｜ 前置 schema: 1 (0001_initial_v5) -> 2
-- 配套契约: KU-ARCHIVE-CONTRACT-v5.0.0-arc1（archive-governance）
-- 上游承载: KU-MEM-CONTRACT-v5.0.0-mem1（memory-storage）
--
-- 使用约定：
--   1. 本文件是**追加迁移**：在已执行 0001_initial_v5 的库上应用；不改 0001 的任何表/列/触发器，
--      不删/不改 edge_events 行。应用后 PRAGMA user_version = 2，schema_migrations 追加
--      version=2 / name=0002_edge_event_archive_segments / checksum=本文件 sha256（小写 hex）。
--   2. edge_events 是边数据唯一真源且 append-only；本表只存「逻辑归档段」元数据，把连续 seq 区间
--      从主账本（热段）读取视图逻辑移出，事件行原位保留。全量/区间回放/审计合并读取热段 + 归档段。
--   3. 本表只追加：UPDATE/DELETE 被触发器拒绝；恢复=追加 record_kind='restore' 记录。
--   4. 事件哈希 events_hash 的逐行核验（引擎层）与段重叠/范围守卫由引擎在写事务内完成；
--      本文件触发器对结构不变量做数据库级兜底。
--   5. 归档段不改变 edges / edge_snapshot / 通道 / 权重 / 派生状态，不产生 edge_archive / edge_restore 事件。

CREATE TABLE edge_event_segments (
    record_seq           INTEGER PRIMARY KEY AUTOINCREMENT,
    segment_id           TEXT NOT NULL CHECK (length(trim(segment_id)) > 0),
    record_kind          TEXT NOT NULL CHECK (record_kind IN ('archive', 'restore')),
    batch_id             TEXT NOT NULL CHECK (length(trim(batch_id)) > 0),
    rollback_of_batch_id TEXT,
    seq_from             INTEGER NOT NULL CHECK (seq_from >= 1),
    seq_to               INTEGER NOT NULL CHECK (seq_to >= seq_from),
    event_count          INTEGER NOT NULL CHECK (event_count >= 1),
    events_hash          TEXT NOT NULL CHECK (length(events_hash) = 64),
    actor_kind           TEXT NOT NULL CHECK (actor_kind IN ('program', 'migration', 'user')),
    actor_id             TEXT NOT NULL CHECK (length(trim(actor_id)) > 0),
    at                   TEXT NOT NULL CHECK (length(at) >= 20),
    operation_id         TEXT NOT NULL CHECK (length(trim(operation_id)) > 0),
    -- 区间长度与事件条数一致。
    CHECK (event_count = seq_to - seq_from + 1),
    -- 仅 archive 记录允许 program/migration（不得是 user/agent 代归档）。
    CHECK (record_kind <> 'archive' OR actor_kind IN ('program', 'migration')),
    -- 只有 restore 记录可携带 rollback_of_batch_id。
    CHECK (record_kind = 'restore' OR rollback_of_batch_id IS NULL),
    -- 同一 segment_id 最多一条 archive 与一条 restore。
    UNIQUE (segment_id, record_kind)
);

CREATE INDEX idx_edge_event_segments_range     ON edge_event_segments (seq_from, seq_to);
CREATE INDEX idx_edge_event_segments_batch     ON edge_event_segments (batch_id);
CREATE INDEX idx_edge_event_segments_operation ON edge_event_segments (operation_id);

-- 只追加：禁止改/删历史记录。
CREATE TRIGGER trg_edge_event_segments_no_update
BEFORE UPDATE ON edge_event_segments
BEGIN
    SELECT RAISE(ABORT, 'append_only:edge_event_segments');
END;

CREATE TRIGGER trg_edge_event_segments_no_delete
BEFORE DELETE ON edge_event_segments
BEGIN
    SELECT RAISE(ABORT, 'physical_delete_forbidden:edge_event_segments');
END;

-- archive 记录：区间必须是 edge_events 中已存在的连续完整区间（行数与最大 seq 对齐）。
CREATE TRIGGER trg_edge_event_segments_guard_archive_range
BEFORE INSERT ON edge_event_segments
WHEN NEW.record_kind = 'archive' AND (
    (SELECT COUNT(*) FROM edge_events WHERE seq BETWEEN NEW.seq_from AND NEW.seq_to) <> NEW.event_count
    OR (SELECT MAX(seq) FROM edge_events WHERE seq BETWEEN NEW.seq_from AND NEW.seq_to) IS NOT NEW.seq_to
)
BEGIN
    SELECT RAISE(ABORT, 'edge_event_segment_range_invalid');
END;

-- archive 记录：不得与任何当前已归档且未恢复的段重叠。
CREATE TRIGGER trg_edge_event_segments_guard_archive_overlap
BEFORE INSERT ON edge_event_segments
WHEN NEW.record_kind = 'archive' AND EXISTS (
    SELECT 1 FROM edge_event_segments s
    WHERE s.record_kind = 'archive'
      AND NOT EXISTS (
          SELECT 1 FROM edge_event_segments r
          WHERE r.segment_id = s.segment_id AND r.record_kind = 'restore'
      )
      AND NOT (NEW.seq_to < s.seq_from OR NEW.seq_from > s.seq_to)
)
BEGIN
    SELECT RAISE(ABORT, 'edge_event_segment_overlap');
END;

-- restore 记录：必须对应尚未恢复的归档段，且区间/计数/哈希完全一致。
CREATE TRIGGER trg_edge_event_segments_guard_restore
BEFORE INSERT ON edge_event_segments
WHEN NEW.record_kind = 'restore' AND NOT EXISTS (
    SELECT 1 FROM edge_event_segments a
    WHERE a.segment_id = NEW.segment_id
      AND a.record_kind = 'archive'
      AND a.seq_from = NEW.seq_from
      AND a.seq_to = NEW.seq_to
      AND a.event_count = NEW.event_count
      AND a.events_hash = NEW.events_hash
      AND NOT EXISTS (
          SELECT 1 FROM edge_event_segments r
          WHERE r.segment_id = NEW.segment_id AND r.record_kind = 'restore'
      )
)
BEGIN
    SELECT RAISE(ABORT, 'edge_event_segment_restore_invalid');
END;
