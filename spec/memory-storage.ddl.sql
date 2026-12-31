-- KnowU v5.1.0 记忆模型与存储契约 · 参考 DDL（全量目标 schema v5）
-- 契约 ID: KU-MEM-CONTRACT-v5.1.0-mem1
-- schema 版本: 5 ｜ 迁移链: 0001_initial_v5 → 0002_edge_event_archive_segments
--            → 0003_edge_lifecycle_and_relations → 0004_feedback_ledger → 0005_governance_stores
-- 配套契约: KU-MEM-CONTRACT-v5.1.0-mem1（memory-storage）
--
-- 使用约定（实现与自检共同遵守）:
--   1. 生产连接必须开启 PRAGMA foreign_keys = ON；数据库启用 PRAGMA journal_mode = WAL。
--   2. 本文件是 v5 目标 schema 全量 DDL（与迁移链逐表/列/触发器的结果一致，供契约校验与文档）；
--      在线迁移仍按 0001..0005 编号脚本执行，各脚本 checksum 记录在 schema_migrations。
--   3. 本文件中的 CHECK/触发器只固化结构不变量；标题长度、正文长度、通道上限等
--      策略数值由 M2 参数源提供、经构造函数注入 M1 校验，不写死在本 DDL。
--   4. 要求 SQLite >= 3.38（内置 JSON1 函数）；实际运行版本由自检报告记录。
--   5. 仅 edge_snapshot / edge_exposure_state 是派生缓存，允许清空重建（DELETE）；
--      nodes / scenes / edges / edge_events / node_relation_ops / edge_revocations /
--      feedback_events / candidate_nodes 等不允许物理删除历史行（触发器/契约约束）。
--   6. edges 不保留 status 列：边生命周期由追加事件 edge_events（edge_archive/edge_restore）
--      与 edge_revocations 派生，唯一读时真源为视图 edge_effective_state
--      （revoked > archived > active）。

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
    -- v5.1（0003）：可空 ISO-8601 时间排序字段，只用于时间检索排序，不改 U/A/P。
    valid_from          TEXT,
    valid_until         TEXT,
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
-- 3. 三类边统一表：related / structural / supersede（v5.1：无 status 列）
--    （u/a/p/weight 不属于本表；相关边通道与派生分数在 edge_snapshot）
-- ---------------------------------------------------------------------------
CREATE TABLE edges (
    id          TEXT PRIMARY KEY CHECK (length(id) > 0),
    type        TEXT NOT NULL CHECK (type IN ('related', 'structural', 'supersede')),
    src_id      TEXT NOT NULL REFERENCES nodes(id),
    dst_id      TEXT NOT NULL REFERENCES nodes(id),
    evidence    TEXT NOT NULL DEFAULT '[]' CHECK (json_valid(evidence) AND json_type(evidence) = 'array'),
    created_by  TEXT NOT NULL CHECK (length(trim(created_by)) > 0),
    created_at  TEXT NOT NULL CHECK (length(created_at) >= 20),
    updated_at  TEXT NOT NULL CHECK (length(updated_at) >= 20),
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
-- 4. 边事件账本（只追加；边生命周期唯一真源）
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

-- ---------------------------------------------------------------------------
-- 6. 边事件归档段（0002；只追加，逻辑移出主账本读取视图，不删事件行）
-- ---------------------------------------------------------------------------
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
    CHECK (event_count = seq_to - seq_from + 1),
    CHECK (record_kind <> 'archive' OR actor_kind IN ('program', 'migration')),
    CHECK (record_kind = 'restore' OR rollback_of_batch_id IS NULL),
    UNIQUE (segment_id, record_kind)
);

-- ---------------------------------------------------------------------------
-- 7. 只追加关系操作/判读记录（0003；append-only，更正追加引用原记录）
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

-- ---------------------------------------------------------------------------
-- 8. 只追加撤销表（0003；仅 supersede 边；一行一边，永久失效，不删边行）
-- ---------------------------------------------------------------------------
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
-- 9. 边派生有效性视图（唯一读时真源；不存表；revoked > archived > active）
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
-- 10. edge_events 生命周期守卫（基于派生状态）
-- ---------------------------------------------------------------------------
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
-- 11. edge_snapshot 守卫
-- ---------------------------------------------------------------------------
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
-- 12. edge_event_segments 只追加/区间/重叠/恢复守卫（0002）
-- ---------------------------------------------------------------------------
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

CREATE TRIGGER trg_edge_event_segments_guard_archive_range
BEFORE INSERT ON edge_event_segments
WHEN NEW.record_kind = 'archive' AND (
    (SELECT COUNT(*) FROM edge_events WHERE seq BETWEEN NEW.seq_from AND NEW.seq_to) <> NEW.event_count
    OR (SELECT MAX(seq) FROM edge_events WHERE seq BETWEEN NEW.seq_from AND NEW.seq_to) IS NOT NEW.seq_to
)
BEGIN
    SELECT RAISE(ABORT, 'edge_event_segment_range_invalid');
END;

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

-- ---------------------------------------------------------------------------
-- 13. edge_revocations 只追加与守卫触发器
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

CREATE TRIGGER trg_edge_revocations_guard
BEFORE INSERT ON edge_revocations
WHEN (SELECT type FROM edges WHERE id = NEW.edge_id) IS NOT 'supersede'
BEGIN
    SELECT RAISE(ABORT, 'revoke_only_for_supersede');
END;

-- ---------------------------------------------------------------------------
-- 14. node_relation_ops 只追加与字段守卫触发器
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
-- 15. 反馈账本（0004；只追加真源）与曝光派生状态
-- ---------------------------------------------------------------------------
CREATE TABLE feedback_events (
    seq                INTEGER PRIMARY KEY AUTOINCREMENT,
    event_id           TEXT NOT NULL UNIQUE CHECK (length(event_id) > 0),
    idempotency_key    TEXT NOT NULL UNIQUE CHECK (length(idempotency_key) > 0),
    scene_id           TEXT NOT NULL,
    session_id         TEXT,
    query_id           TEXT,
    rcpt               TEXT,
    effect             TEXT CHECK (effect IS NULL OR effect IN ('helped','referenced','irrelevant','wrong')),
    tier               TEXT CHECK (tier IS NULL OR tier IN ('T1','T2','T3','T4','T5','T6','T7')),
    direction          TEXT CHECK (direction IS NULL OR direction IN ('+','-')),
    used_ids           TEXT NOT NULL CHECK (json_valid(used_ids) AND json_type(used_ids) = 'array'),
    unused_ids         TEXT NOT NULL CHECK (json_valid(unused_ids) AND json_type(unused_ids) = 'array'),
    rejected_ids       TEXT NOT NULL CHECK (json_valid(rejected_ids) AND json_type(rejected_ids) = 'array'),
    exposed_snapshot   TEXT CHECK (exposed_snapshot IS NULL OR (json_valid(exposed_snapshot) AND json_type(exposed_snapshot) = 'array')),
    channel_deltas     TEXT NOT NULL CHECK (json_valid(channel_deltas) AND json_type(channel_deltas) = 'array'),
    attribution        TEXT CHECK (attribution IS NULL OR (json_valid(attribution) AND json_type(attribution) = 'object')),
    params_hash        TEXT NOT NULL CHECK (length(params_hash) = 64),
    params_snapshot    TEXT NOT NULL CHECK (json_valid(params_snapshot) AND json_type(params_snapshot) = 'object'),
    evidence           TEXT NOT NULL CHECK (json_valid(evidence) AND json_type(evidence) = 'array'),
    reason             TEXT,
    confidence         REAL,
    actor_id           TEXT NOT NULL CHECK (length(trim(actor_id)) > 0),
    created_at         TEXT NOT NULL CHECK (length(created_at) >= 20),
    operation_id       TEXT NOT NULL CHECK (length(trim(operation_id)) > 0),
    batch_id           TEXT,
    rollback_of_event_id TEXT REFERENCES feedback_events(event_id),
    CHECK (
        (batch_id IS NULL AND tier IS NOT NULL AND effect IS NOT NULL)
        OR (batch_id IS NOT NULL AND tier IS NULL AND effect IS NULL)
    )
);

CREATE TABLE edge_exposure_state (
    edge_id               TEXT PRIMARY KEY REFERENCES edges(id),
    consecutive_unadopted INTEGER NOT NULL DEFAULT 0 CHECK (consecutive_unadopted >= 0),
    last_signal_seq       INTEGER NOT NULL DEFAULT 0,
    updated_at            TEXT NOT NULL CHECK (length(updated_at) >= 20)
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

-- ---------------------------------------------------------------------------
-- 16. 治理存储（0005）：候选/词键/锚点绑定/巩固队列
-- ---------------------------------------------------------------------------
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

-- ---------------------------------------------------------------------------
-- 17. 索引（仅结构/查询加速；type 索引只服务展示筛选，不参与权重）
-- ---------------------------------------------------------------------------
CREATE INDEX idx_nodes_scene_status      ON nodes (scene_id, status);
CREATE INDEX idx_nodes_status_updated    ON nodes (status, updated_at);
CREATE INDEX idx_nodes_title             ON nodes (title);
CREATE INDEX idx_nodes_type              ON nodes (type);

CREATE INDEX idx_edges_src_type          ON edges (src_id, type);
CREATE INDEX idx_edges_dst_type          ON edges (dst_id, type);
CREATE INDEX idx_edges_type_src_dst      ON edges (type, src_id, dst_id);

CREATE INDEX idx_edge_events_edge_seq    ON edge_events (edge_id, seq);
CREATE INDEX idx_edge_events_kind_seq    ON edge_events (kind, seq);
CREATE INDEX idx_edge_events_operation   ON edge_events (operation_id);

CREATE INDEX idx_edge_snapshot_last_seq  ON edge_snapshot (last_event_seq);

CREATE INDEX idx_edge_event_segments_range     ON edge_event_segments (seq_from, seq_to);
CREATE INDEX idx_edge_event_segments_batch     ON edge_event_segments (batch_id);
CREATE INDEX idx_edge_event_segments_operation ON edge_event_segments (operation_id);

CREATE INDEX idx_node_relation_ops_batch    ON node_relation_ops (batch_id);
CREATE INDEX idx_node_relation_ops_rollback ON node_relation_ops (rollback_of_op_id);
CREATE INDEX idx_node_relation_ops_time     ON node_relation_ops (created_at);
CREATE INDEX idx_edge_revocations_rollback  ON edge_revocations (rollback_op_id);

CREATE INDEX idx_feedback_events_query          ON feedback_events (query_id);
CREATE INDEX idx_feedback_events_scene_created  ON feedback_events (scene_id, created_at);
CREATE INDEX idx_feedback_events_session        ON feedback_events (session_id, created_at);
CREATE INDEX idx_feedback_events_batch          ON feedback_events (batch_id);

CREATE INDEX idx_candidate_nodes_scene_status ON candidate_nodes (scene_id, status);
CREATE INDEX idx_candidate_nodes_status       ON candidate_nodes (status);
CREATE INDEX idx_candidate_events_candidate   ON candidate_events (candidate_id, seq);
CREATE INDEX idx_anchor_bindings_kind_time    ON anchor_bindings (anchor_kind, last_activated_at);
CREATE INDEX idx_consolidation_jobs_status    ON consolidation_jobs (status, available_at);
CREATE INDEX idx_term_keys_node               ON term_keys (node_id);
