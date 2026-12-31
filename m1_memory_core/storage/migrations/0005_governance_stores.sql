-- KnowU v5.1.0 治理存储迁移（候选/词键/锚点绑定/巩固队列）
-- schema 版本: 5 ｜ 迁移编号: 0005_governance_stores
-- 前置 schema: 4 (0004_feedback_ledger) -> 5
-- 配套规格: v5.1.0-spec C.1/C.2（0005 治理存储）
--
-- 使用约定：普通单事务（FK ON）。candidate_nodes 候选行不物理删除（归档/拒绝保留行），
-- candidate_events 只追加；term_keys / anchor_bindings / consolidation_jobs 是可变查找/
-- 队列/派生索引，不是历史真源（允许更新/删除），状态迁移由服务层校验。

CREATE TABLE candidate_nodes (
    candidate_id  TEXT PRIMARY KEY CHECK (length(candidate_id) > 0),
    scene_id      TEXT NOT NULL,
    title         TEXT NOT NULL CHECK (length(trim(title)) > 0),
    body          TEXT NOT NULL DEFAULT '',
    type          TEXT,
    source_kind   TEXT NOT NULL,
    source_refs   TEXT NOT NULL CHECK (json_valid(source_refs) AND json_type(source_refs) = 'array'
                                      AND json_array_length(source_refs) >= 1),
    evidence      TEXT NOT NULL CHECK (json_valid(evidence) AND json_type(evidence) = 'array'
                                      AND json_array_length(evidence) >= 1),
    status        TEXT NOT NULL DEFAULT 'pending' CHECK (status IN ('pending','submitted','confirmed','rejected')),
    actor_id      TEXT NOT NULL,
    session_id    TEXT,
    created_at    TEXT NOT NULL CHECK (length(created_at) >= 20),
    updated_at    TEXT NOT NULL CHECK (length(updated_at) >= 20),
    batch_id      TEXT,
    reason        TEXT,
    confirmed_by  TEXT,
    confirmed_at  TEXT,
    node_id       TEXT REFERENCES nodes(id)
);

CREATE TABLE candidate_events (
    seq           INTEGER PRIMARY KEY AUTOINCREMENT,
    event_id      TEXT NOT NULL UNIQUE,
    candidate_id  TEXT NOT NULL REFERENCES candidate_nodes(candidate_id),
    action        TEXT NOT NULL CHECK (action IN ('captured','submitted','confirmed','rejected','expire_warned')),
    actor_id      TEXT NOT NULL,
    session_id    TEXT,
    created_at    TEXT NOT NULL CHECK (length(created_at) >= 20),
    detail        TEXT NOT NULL DEFAULT '{}' CHECK (json_valid(detail) AND json_type(detail) = 'object')
);

CREATE TABLE term_keys (
    term_key         TEXT PRIMARY KEY CHECK (length(term_key) > 0),
    scene_id         TEXT NOT NULL,
    normalized_title TEXT NOT NULL CHECK (length(normalized_title) > 0),
    node_id          TEXT NOT NULL REFERENCES nodes(id),
    created_at       TEXT NOT NULL CHECK (length(created_at) >= 20),
    UNIQUE (scene_id, normalized_title)
);

CREATE TABLE anchor_bindings (
    anchor_id         TEXT PRIMARY KEY REFERENCES nodes(id),
    anchor_kind       TEXT NOT NULL CHECK (anchor_kind IN ('scene','session','ide','global')),
    scope_key         TEXT NOT NULL CHECK (length(trim(scope_key)) > 0),
    parent_anchor_id  TEXT REFERENCES nodes(id),
    last_activated_at TEXT NOT NULL CHECK (length(last_activated_at) >= 20),
    created_at        TEXT NOT NULL CHECK (length(created_at) >= 20),
    UNIQUE (anchor_kind, scope_key)
);

CREATE TABLE consolidation_jobs (
    job_id           TEXT PRIMARY KEY,
    idempotency_key  TEXT NOT NULL UNIQUE,
    scene_id         TEXT NOT NULL,
    session_id       TEXT NOT NULL,
    turns            TEXT NOT NULL CHECK (json_valid(turns) AND json_type(turns) = 'array'),
    status           TEXT NOT NULL DEFAULT 'pending' CHECK (status IN ('pending','running','done','failed','skipped')),
    attempts         INTEGER NOT NULL DEFAULT 0 CHECK (attempts >= 0),
    available_at     TEXT NOT NULL CHECK (length(available_at) >= 20),
    created_at       TEXT NOT NULL CHECK (length(created_at) >= 20),
    updated_at       TEXT NOT NULL CHECK (length(updated_at) >= 20),
    error            TEXT,
    result           TEXT
);

CREATE TRIGGER trg_candidate_nodes_no_delete
BEFORE DELETE ON candidate_nodes
BEGIN
    SELECT RAISE(ABORT, 'physical_delete_forbidden:candidate_nodes');
END;

CREATE TRIGGER trg_candidate_events_no_update
BEFORE UPDATE ON candidate_events
BEGIN
    SELECT RAISE(ABORT, 'append_only:candidate_events');
END;

CREATE TRIGGER trg_candidate_events_no_delete
BEFORE DELETE ON candidate_events
BEGIN
    SELECT RAISE(ABORT, 'append_only:candidate_events');
END;

CREATE INDEX idx_candidate_nodes_scene_status ON candidate_nodes (scene_id, status);
CREATE INDEX idx_candidate_nodes_status       ON candidate_nodes (status);
CREATE INDEX idx_candidate_events_candidate   ON candidate_events (candidate_id, seq);
CREATE INDEX idx_anchor_bindings_kind_time    ON anchor_bindings (anchor_kind, last_activated_at);
CREATE INDEX idx_consolidation_jobs_status    ON consolidation_jobs (status, available_at);
CREATE INDEX idx_term_keys_node               ON term_keys (node_id);
