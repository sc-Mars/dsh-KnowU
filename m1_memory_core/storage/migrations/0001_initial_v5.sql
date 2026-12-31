-- KnowU v5.0.0 记忆模型与存储契约 · 参考 DDL
-- 契约 ID: KU-MEM-CONTRACT-v5.0.0-mem1
-- schema 版本: 1 ｜ 迁移编号: 0001_initial_v5
-- 配套契约: KU-MEM-CONTRACT-v5.0.0-mem1（memory-storage）
--
-- 使用约定（实现与自检共同遵守）:
--   1. 生产连接必须开启 PRAGMA foreign_keys = ON；数据库启用 PRAGMA journal_mode = WAL。
--   2. 迁移器在单个写事务内执行本 DDL，写入 schema_migrations(version=1) 记录与
--      PRAGMA user_version = 1；迁移记录 checksum = 本文件的 sha256（小写 hex）。
--   3. 本文件中的 CHECK/触发器只固化结构不变量；标题长度、正文长度、通道上限等
--      策略数值由 M2 参数源提供、经构造函数注入 M1 校验，不写死在本 DDL。
--   4. 要求 SQLite >= 3.38（内置 JSON1 函数）；实际运行版本由自检报告记录。
--   5. 仅 edge_snapshot 是派生缓存，允许清空重建（DELETE）；nodes / scenes / edges /
--      edge_events / schema_migrations 不允许物理删除（触发器/契约约束）。

-- ---------------------------------------------------------------------------
-- 0. 迁移记录
-- ---------------------------------------------------------------------------
CREATE TABLE schema_migrations (
    version      INTEGER PRIMARY KEY CHECK (version >= 1),
    name         TEXT NOT NULL CHECK (length(trim(name)) > 0),
    checksum     TEXT NOT NULL CHECK (length(checksum) = 64),
    applied_at   TEXT NOT NULL CHECK (length(applied_at) >= 20),
    report_ref   TEXT,
    duration_ms  INTEGER NOT NULL DEFAULT 0 CHECK (duration_ms >= 0)
);

-- ---------------------------------------------------------------------------
-- 1. 统一节点表（普通节点 / 锚点 / 词节点 / 概念节点 共用）
-- ---------------------------------------------------------------------------
CREATE TABLE nodes (
    id                  TEXT PRIMARY KEY CHECK (length(id) > 0),
    scene_id            TEXT REFERENCES scenes(scene_id),
    title               TEXT NOT NULL CHECK (length(trim(title)) > 0),
    body                TEXT NOT NULL DEFAULT '',
    source_kind         TEXT NOT NULL CHECK (length(trim(source_kind)) > 0),
    source_refs         TEXT NOT NULL CHECK (
                            json_valid(source_refs) AND json_type(source_refs) = 'array'
                            AND json_array_length(source_refs) >= 1
                        ),
    evidence            TEXT NOT NULL CHECK (
                            json_valid(evidence) AND json_type(evidence) = 'array'
                            AND json_array_length(evidence) >= 1
                        ),
    reference_text      TEXT,
    reference_pointers  TEXT NOT NULL DEFAULT '[]' CHECK (
                            json_valid(reference_pointers) AND json_type(reference_pointers) = 'array'
                        ),
    original_index_refs TEXT NOT NULL DEFAULT '[]' CHECK (
                            json_valid(original_index_refs) AND json_type(original_index_refs) = 'array'
                        ),
    type                TEXT,
    status              TEXT NOT NULL DEFAULT 'active'
                            CHECK (status IN ('active', 'archived', 'rejected')),
    created_at          TEXT NOT NULL CHECK (length(created_at) >= 20),
    updated_at          TEXT NOT NULL CHECK (length(updated_at) >= 20),
    revision            INTEGER NOT NULL DEFAULT 1 CHECK (revision >= 0),
    -- 正文可空仅限检索抽词回写创建的词节点（来源必须是检索事件）；禁止无来源预建空壳。
    CHECK (length(trim(body)) > 0 OR source_kind = 'retrieval_event'),
    -- 参考原文与指针成对；正文绝不与参考原文同值（原文片段不直接作正文的存储兜底）。
    CHECK (
        (reference_text IS NULL AND json_array_length(reference_pointers) = 0)
        OR (
            reference_text IS NOT NULL
            AND length(trim(reference_text)) > 0
            AND json_array_length(reference_pointers) >= 1
            AND reference_text <> body
        )
    )
);

-- ---------------------------------------------------------------------------
-- 2. 场景表（一个规范化工作区一个场景；一个场景唯一场景锚点）
-- ---------------------------------------------------------------------------
CREATE TABLE scenes (
    scene_id         TEXT PRIMARY KEY CHECK (length(trim(scene_id)) > 0),
    workspace_path   TEXT NOT NULL UNIQUE CHECK (length(trim(workspace_path)) > 0),
    scene_anchor_id  TEXT NOT NULL UNIQUE REFERENCES nodes(id),
    created_at       TEXT NOT NULL CHECK (length(created_at) >= 20),
    updated_at       TEXT NOT NULL CHECK (length(updated_at) >= 20)
);

-- 节点不可物理删除（归档/拒绝保留行）；
CREATE TRIGGER trg_nodes_no_delete
BEFORE DELETE ON nodes
BEGIN
    SELECT RAISE(ABORT, 'physical_delete_forbidden:nodes');
END;

-- 节点身份与创建时间不可改；
CREATE TRIGGER trg_nodes_immutable_identity
BEFORE UPDATE OF id, created_at ON nodes
BEGIN
    SELECT RAISE(ABORT, 'immutable_column:nodes');
END;

-- 锚点（anchor:v1: 前缀）不得带内容标签 type；锚点不是节点类型。
CREATE TRIGGER trg_nodes_anchor_type_insert
BEFORE INSERT ON nodes
WHEN substr(NEW.id, 1, 10) = 'anchor:v1:' AND NEW.type IS NOT NULL
BEGIN
    SELECT RAISE(ABORT, 'anchor_type_must_be_null');
END;

CREATE TRIGGER trg_nodes_anchor_type_update
BEFORE UPDATE OF type ON nodes
WHEN substr(NEW.id, 1, 10) = 'anchor:v1:' AND NEW.type IS NOT NULL
BEGIN
    SELECT RAISE(ABORT, 'anchor_type_must_be_null');
END;

-- 场景锚点必须使用 anchor:v1:scene: 前缀的确定性锚点。
CREATE TRIGGER trg_scene_anchor_prefix
BEFORE INSERT ON scenes
WHEN substr(NEW.scene_anchor_id, 1, 16) <> 'anchor:v1:scene:'
BEGIN
    SELECT RAISE(ABORT, 'scene_anchor_prefix_required');
END;

CREATE TRIGGER trg_scene_anchor_prefix_update
BEFORE UPDATE OF scene_anchor_id ON scenes
WHEN substr(NEW.scene_anchor_id, 1, 16) <> 'anchor:v1:scene:'
BEGIN
    SELECT RAISE(ABORT, 'scene_anchor_prefix_required');
END;

-- ---------------------------------------------------------------------------
-- 3. 三类边统一表：related / structural / supersede
--    （u/a/p/weight 不属于本表；相关边通道与派生分数在 edge_snapshot）
-- ---------------------------------------------------------------------------
CREATE TABLE edges (
    id          TEXT PRIMARY KEY CHECK (length(id) > 0),
    type        TEXT NOT NULL CHECK (type IN ('related', 'structural', 'supersede')),
    src_id      TEXT NOT NULL REFERENCES nodes(id),
    dst_id      TEXT NOT NULL REFERENCES nodes(id),
    evidence    TEXT NOT NULL DEFAULT '[]' CHECK (
                    json_valid(evidence) AND json_type(evidence) = 'array'
                ),
    created_by  TEXT NOT NULL CHECK (length(trim(created_by)) > 0),
    created_at  TEXT NOT NULL CHECK (length(created_at) >= 20),
    updated_at  TEXT NOT NULL CHECK (length(updated_at) >= 20),
    status      TEXT NOT NULL DEFAULT 'active' CHECK (status IN ('active', 'archived')),
    CHECK (src_id <> dst_id),
    CHECK (type <> 'related' OR src_id < dst_id),                      -- 无向边规范序
    CHECK (type NOT IN ('structural', 'supersede') OR json_array_length(evidence) >= 1),
    UNIQUE (type, src_id, dst_id)
);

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

-- ---------------------------------------------------------------------------
-- 4. 边事件账本（只追加；边数据唯一真源）
--    kind: edge_created / related_delta / edge_archive / edge_restore
-- ---------------------------------------------------------------------------
CREATE TABLE edge_events (
    seq           INTEGER PRIMARY KEY AUTOINCREMENT,
    event_id      TEXT NOT NULL UNIQUE CHECK (length(event_id) > 0),
    edge_id       TEXT NOT NULL REFERENCES edges(id),
    kind          TEXT NOT NULL
                      CHECK (kind IN ('edge_created', 'related_delta', 'edge_archive', 'edge_restore')),
    actor_kind    TEXT CHECK (actor_kind IS NULL OR actor_kind IN ('U', 'A', 'P')),
    direction     TEXT NOT NULL CHECK (direction IN ('+', '-', 'none')),
    magnitude     REAL NOT NULL CHECK (magnitude >= 0),
    evidence      TEXT NOT NULL CHECK (
                      json_valid(evidence) AND json_type(evidence) = 'array'
                  ),
    time          TEXT NOT NULL CHECK (length(time) >= 20),
    operation_id  TEXT NOT NULL CHECK (length(trim(operation_id)) > 0),
    -- 相关边数值调整才允许 actor_kind/direction/magnitude；其余事件一律无通道、无调整量。
    CHECK (
        (
            kind = 'related_delta'
            AND actor_kind IS NOT NULL
            AND direction IN ('+', '-')
            AND magnitude > 0
        )
        OR (
            kind <> 'related_delta'
            AND actor_kind IS NULL
            AND direction = 'none'
            AND magnitude = 0
        )
    )
);

-- related_delta 只能写在 active 的相关边上。
CREATE TRIGGER trg_edge_events_guard_related_delta
BEFORE INSERT ON edge_events
WHEN NEW.kind = 'related_delta' AND (
    (SELECT type FROM edges WHERE id = NEW.edge_id) IS NOT 'related'
    OR (SELECT status FROM edges WHERE id = NEW.edge_id) = 'archived'
)
BEGIN
    SELECT RAISE(ABORT, 'related_delta_requires_active_related_edge');
END;

-- edge_created：每边恰好一条、必须首条、边为 active；结构/替代边证据必填。
CREATE TRIGGER trg_edge_events_guard_created
BEFORE INSERT ON edge_events
WHEN NEW.kind = 'edge_created' AND (
    EXISTS (SELECT 1 FROM edge_events WHERE edge_id = NEW.edge_id AND kind = 'edge_created')
    OR (SELECT status FROM edges WHERE id = NEW.edge_id) IS NOT 'active'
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
    OR (SELECT status FROM edges WHERE id = NEW.edge_id) IS NOT 'active'
)
BEGIN
    SELECT RAISE(ABORT, 'invalid_edge_archive_event');
END;

-- edge_restore：证据必填且只能恢复 archived 边。
CREATE TRIGGER trg_edge_events_guard_restore
BEFORE INSERT ON edge_events
WHEN NEW.kind = 'edge_restore' AND (
    json_array_length(NEW.evidence) < 1
    OR (SELECT status FROM edges WHERE id = NEW.edge_id) IS NOT 'archived'
)
BEGIN
    SELECT RAISE(ABORT, 'invalid_edge_restore_event');
END;

CREATE TRIGGER trg_edge_events_no_update
BEFORE UPDATE ON edge_events
BEGIN
    SELECT RAISE(ABORT, 'append_only:edge_events');
END;

CREATE TRIGGER trg_edge_events_no_delete
BEFORE DELETE ON edge_events
BEGIN
    SELECT RAISE(ABORT, 'physical_delete_forbidden:edge_events');
END;

-- ---------------------------------------------------------------------------
-- 5. 相关边快照（派生缓存；仅 related 边；允许清空重建）
-- ---------------------------------------------------------------------------
CREATE TABLE edge_snapshot (
    edge_id         TEXT PRIMARY KEY REFERENCES edges(id),
    u               REAL NOT NULL DEFAULT 0 CHECK (u >= 0),
    a               REAL NOT NULL DEFAULT 0 CHECK (a >= 0),
    p               REAL NOT NULL DEFAULT 0 CHECK (p >= 0),
    weight          REAL NOT NULL DEFAULT 0 CHECK (weight >= 0),
    params_hash     TEXT NOT NULL CHECK (length(params_hash) = 64),
    last_event_seq  INTEGER NOT NULL REFERENCES edge_events(seq),
    updated_at      TEXT NOT NULL CHECK (length(updated_at) >= 20)
);

CREATE TRIGGER trg_snapshot_related_only_insert
BEFORE INSERT ON edge_snapshot
WHEN COALESCE((SELECT type FROM edges WHERE id = NEW.edge_id), '') <> 'related'
BEGIN
    SELECT RAISE(ABORT, 'snapshot_only_for_related_edges');
END;

CREATE TRIGGER trg_snapshot_related_only_update
BEFORE UPDATE OF edge_id ON edge_snapshot
WHEN COALESCE((SELECT type FROM edges WHERE id = NEW.edge_id), '') <> 'related'
BEGIN
    SELECT RAISE(ABORT, 'snapshot_only_for_related_edges');
END;

-- 快照水位必须指向同一条边的事件。
CREATE TRIGGER trg_snapshot_watermark_insert
BEFORE INSERT ON edge_snapshot
WHEN (SELECT edge_id FROM edge_events WHERE seq = NEW.last_event_seq) IS NOT NEW.edge_id
BEGIN
    SELECT RAISE(ABORT, 'snapshot_watermark_not_same_edge');
END;

CREATE TRIGGER trg_snapshot_watermark_update
BEFORE UPDATE OF last_event_seq ON edge_snapshot
WHEN (SELECT edge_id FROM edge_events WHERE seq = NEW.last_event_seq) IS NOT NEW.edge_id
BEGIN
    SELECT RAISE(ABORT, 'snapshot_watermark_not_same_edge');
END;

-- ---------------------------------------------------------------------------
-- 6. 索引（仅结构/查询加速；type 索引只服务展示筛选，不参与权重）
-- ---------------------------------------------------------------------------
CREATE INDEX idx_nodes_scene_status      ON nodes (scene_id, status);
CREATE INDEX idx_nodes_status_updated    ON nodes (status, updated_at);
CREATE INDEX idx_nodes_title             ON nodes (title);
CREATE INDEX idx_nodes_type              ON nodes (type);

CREATE INDEX idx_edges_src_type          ON edges (src_id, type);
CREATE INDEX idx_edges_dst_type          ON edges (dst_id, type);
CREATE INDEX idx_edges_type_status       ON edges (type, status);

CREATE INDEX idx_edge_events_edge_seq    ON edge_events (edge_id, seq);
CREATE INDEX idx_edge_events_kind_seq    ON edge_events (kind, seq);
CREATE INDEX idx_edge_events_operation   ON edge_events (operation_id);

CREATE INDEX idx_edge_snapshot_last_seq  ON edge_snapshot (last_event_seq);
