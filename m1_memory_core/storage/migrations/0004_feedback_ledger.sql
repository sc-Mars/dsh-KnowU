-- KnowU v5.1.0 反馈账本与曝光派生状态迁移
-- schema 版本: 4 ｜ 迁移编号: 0004_feedback_ledger
-- 前置 schema: 3 (0003_edge_lifecycle_and_relations) -> 4
-- 配套规格: v5.1.0-spec C.1/C.2（feedback_events 只追加账本真源、edge_exposure_state 派生缓存）
--
-- 使用约定：普通单事务（FK ON）。feedback_events 只追加，UPDATE/DELETE 被触发器拒绝；
-- edge_exposure_state 是派生计数器，允许清空重建，不作为第二真源。

CREATE TABLE feedback_events (
    seq                  INTEGER PRIMARY KEY AUTOINCREMENT,
    event_id             TEXT NOT NULL UNIQUE CHECK (length(event_id) > 0),
    idempotency_key      TEXT NOT NULL UNIQUE CHECK (length(idempotency_key) > 0),
    scene_id             TEXT NOT NULL,
    session_id           TEXT,
    query_id             TEXT,
    rcpt                 TEXT,
    effect               TEXT CHECK (effect IS NULL OR effect IN ('helped','referenced','irrelevant','wrong')),
    tier                 TEXT CHECK (tier IS NULL OR tier IN ('T1','T2','T3','T4','T5','T6','T7')),
    direction            TEXT CHECK (direction IS NULL OR direction IN ('+','-')),
    used_ids             TEXT NOT NULL CHECK (json_valid(used_ids) AND json_type(used_ids) = 'array'),
    unused_ids           TEXT NOT NULL CHECK (json_valid(unused_ids) AND json_type(unused_ids) = 'array'),
    rejected_ids         TEXT NOT NULL CHECK (json_valid(rejected_ids) AND json_type(rejected_ids) = 'array'),
    exposed_snapshot     TEXT CHECK (exposed_snapshot IS NULL OR (json_valid(exposed_snapshot) AND json_type(exposed_snapshot) = 'array')),
    channel_deltas       TEXT NOT NULL CHECK (json_valid(channel_deltas) AND json_type(channel_deltas) = 'array'),
    attribution          TEXT CHECK (attribution IS NULL OR (json_valid(attribution) AND json_type(attribution) = 'object')),
    params_hash          TEXT NOT NULL CHECK (length(params_hash) = 64),
    params_snapshot      TEXT NOT NULL CHECK (json_valid(params_snapshot) AND json_type(params_snapshot) = 'object'),
    evidence             TEXT NOT NULL CHECK (json_valid(evidence) AND json_type(evidence) = 'array'),
    reason               TEXT,
    confidence           REAL,
    actor_id             TEXT NOT NULL CHECK (length(trim(actor_id)) > 0),
    created_at           TEXT NOT NULL CHECK (length(created_at) >= 20),
    operation_id         TEXT NOT NULL CHECK (length(trim(operation_id)) > 0),
    batch_id             TEXT,
    rollback_of_event_id TEXT REFERENCES feedback_events(event_id),
    -- 实时反馈行（batch_id IS NULL，tier/effect 均非空）与历史回填批行（batch_id 非空，
    -- tier/effect 均 NULL）互斥。
    CHECK (
        (batch_id IS NULL AND tier IS NOT NULL AND effect IS NOT NULL)
        OR (batch_id IS NOT NULL AND tier IS NULL AND effect IS NULL)
    )
);

CREATE TABLE edge_exposure_state (
    edge_id              TEXT PRIMARY KEY REFERENCES edges(id),
    consecutive_unadopted INTEGER NOT NULL DEFAULT 0 CHECK (consecutive_unadopted >= 0),
    last_signal_seq      INTEGER NOT NULL DEFAULT 0,
    updated_at           TEXT NOT NULL CHECK (length(updated_at) >= 20)
);

CREATE TRIGGER trg_feedback_events_no_update
BEFORE UPDATE ON feedback_events
BEGIN
    SELECT RAISE(ABORT, 'append_only:feedback_events');
END;

CREATE TRIGGER trg_feedback_events_no_delete
BEFORE DELETE ON feedback_events
BEGIN
    SELECT RAISE(ABORT, 'physical_delete_forbidden:feedback_events');
END;

CREATE INDEX idx_feedback_events_query          ON feedback_events (query_id);
CREATE INDEX idx_feedback_events_scene_created  ON feedback_events (scene_id, created_at);
CREATE INDEX idx_feedback_events_session        ON feedback_events (session_id, created_at);
CREATE INDEX idx_feedback_events_batch          ON feedback_events (batch_id);
