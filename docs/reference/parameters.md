# M2 参数参考（自动生成，请勿手改）

> 由 `scripts/generate_parameter_reference.py` 从 `m2_memory_policy/parameters/registry.json` 生成；修改参数请改唯一注册表后重跑生成器（`python -m scripts.generate_parameter_reference`）。

- 注册表：`KU-M2-PARAM-REGISTRY` v1.2.0（owner: `m2_memory_policy`）
- 键总数：238；V1 生效：238；V1 不启用：0（无）
- 来源去重：5 份冻结契约附录原始行 167，按 key 折叠镜像行 18，唯一键 149。
- 重载语义：`hot` 可经 `ParameterStore.reload()` 生效；`restart` 在下次启动生效（reload 时保留启动值并告警 `PARAM_RESTART_REQUIRED`）。

## 参数表

| 键 | 组 | 类型 | 默认值 | 约束 | 重载 | V1 启用 | 状态 | 可校准 | 来源 | 说明 |
|---|---|---|---|---|---|---|---|---|---|---|
| `access.lock.timeout_ms` | access | integer | 5000 | 1..600000 | restart | 是 | initial | 是 | plugin-access | 最小接入写配置文件锁的有界等待 |
| `chat.list.preview_items` | chat | integer | 8 | 1..50 | restart | 是 | initial | 是 | plugin-access | 对话中长清单默认展开条数；其余折叠为总数+按 id 钻取 |
| `dedupe.body_similarity_merge_threshold` | dedupe | number | 0.5 | 0 <= x <= 1 | hot | 是 | initial | 否 | write-policy | same_title 候选中推荐动作取 merge（正文相似度 >= 阈值）还是 supersede 的阈值（仅建议） |
| `dedupe.cross_scene_hint` | dedupe | boolean | false | true\|false | hot | 是 | initial | 否 | write-policy | 是否把跨场景的同标题/近标题作为 near_title 提示候选（默认仅同场景；跨场景同标题不作为 same_title 三选一） |
| `dedupe.max_candidates` | dedupe | integer | 5 | 1..50 | hot | 是 | initial | 否 | write-policy | duplicate_candidates 单次返回候选上限 |
| `dedupe.similarity_threshold` | dedupe | number | 0.92 | 0 <= x <= 1 | hot | 是 | initial | 否 | write-policy | near_title 候选的最小归一化标题相似度（Levenshtein 比值） |
| `dedupe.title_normalize.case_fold_latin` | dedupe | boolean | true | true\|false | hot | 是 | initial | 否 | write-policy | 标题归一化步骤⑤：是否将 ASCII A-Z 折叠为 a-z（不做 locale/繁简/词干化） |
| `dedupe.title_normalize.collapse_whitespace` | dedupe | boolean | true | true\|false | hot | 是 | initial | 否 | write-policy | 标题归一化步骤③：是否折叠内部连续空白为单个空格 |
| `dedupe.title_normalize.nfkc` | dedupe | boolean | true | true\|false | hot | 是 | initial | 否 | write-policy | 标题归一化步骤①：是否做 Unicode NFKC |
| `dedupe.title_normalize.strip_trailing_punctuation` | dedupe | boolean | true | true\|false | hot | 是 | initial | 否 | write-policy | 标题归一化步骤④：是否去掉末尾连续标点（固定标点集合） |
| `dedupe.title_normalize.trim` | dedupe | boolean | true | true\|false | hot | 是 | initial | 否 | write-policy | 标题归一化步骤②：是否去首尾空白 |
| `edge.channel_cap.a` | edge | number | 0.7 | > 0 | restart | 是 | initial | 否 | memory-storage | A 通道（中置信 Agent 语义判断，须证据）单边上限 |
| `edge.channel_cap.p` | edge | number | 0.3 | 0 < x <= 0.3 | restart | 是 | initial | 否 | memory-storage | P 通道（低置信程序统计信号）单边上限，单点约束 <= 0.3 |
| `edge.channel_cap.u` | edge | number | 1 | > 0 | restart | 是 | initial | 否 | memory-storage | U 通道（高置信用户显式行为）单边上限 |
| `edge.channel_step.a` | edge | number | 0.2 | 0 < x <= edge.channel_cap.a | hot | 是 | initial | 否 | write-policy | A 通道创建时 edge_signals 的单次默认信号步长（不是 feedback tier 步长；T1–T4 用 feedback.tier.*） |
| `edge.channel_step.p` | edge | number | 0.05 | 0 < x <= edge.channel_cap.p | hot | 是 | initial | 否 | write-policy | P 通道单次统计信号默认饱和步长（用于创建时 edge_signals 与检索 P 连边增量；不是 feedback tier 步长） |
| `edge.channel_step.u` | edge | number | 0.25 | 0 < x <= edge.channel_cap.u | hot | 是 | initial | 否 | write-policy | U 通道创建时 edge_signals 的单次默认信号步长（不是 feedback tier 步长；T1–T4 用 feedback.tier.*） |
| `edge.create_link.enabled` | edge | boolean | true | true\|false | hot | 是 | initial | 否 | write-policy | 节点创建时是否同步执行创建请求携带的 U/A/P 通道赋值（默认 true）；false 仅跳过创建瞬间同步赋值，后续反馈/统计路径仍生效；不是建边总开关 |
| `edge.edge_floor` | edge | number | 0 | 0 <= x <= 0.2 | hot | 是 | initial | 否 | write-policy | 检索侧可选边分下限（V1 启用，默认 0=关闭）：>0 时仅过滤检索/联想候选中 w < 该值的相关边，不改变存储通道/边生命周期/快照 |
| `edge.existence_threshold` | edge | number | 0.05 | 0 <= x < edge.w_cap | hot | 是 | initial | 否 | write-policy | 无边判定阈值（V1 启用）：active 相关边存在当且仅当 w >= 阈值；w < 阈值视为无边，不参与检索/传播/注入候选；严格小于边界 |
| `edge.silent_zero_threshold` | edge | number | 0.05 | 0 <= x <= edge.w_cap | hot | 是 | initial | 否 | write-policy | 静默置零阈值（生命周期）：弱化到 w <= 阈值时置 0 权但保留行；v5.1 启用并接线，可由 settings_set 覆盖（hot）。 |
| `edge.snapshot.replay_tolerance` | edge | number | 1e-09 | >= 0 | restart | 是 | initial | 否 | memory-storage | 快照/重放通道与权重浮点比较绝对容差；diff=0 指 max_abs_diff <= tolerance 且精确字段相等 |
| `edge.structural.down_weight` | edge | number | 0.3 | 0 <= x <= 1 | hot | 是 | initial | 否 | write-policy | 结构边向下方向扩散系数，用于扩散与结构查询排序（不改边 w/U/A/P）；v5.1 接线并开放覆盖（hot）。 |
| `edge.structural.up_weight` | edge | number | 0.8 | 0 <= x <= 1 | hot | 是 | initial | 否 | write-policy | 结构边向上方向扩散系数，用于扩散与结构查询排序（不改边 w/U/A/P）；v5.1 接线并开放覆盖（hot）。 |
| `edge.w_cap` | edge | number | 0.8 | > 0 | restart | 是 | initial | 否 | memory-storage | 相关边合成强度上限（读时合成公式） |
| `edge.w_cap_ratio` | edge | number | 0.9 | > 0 | restart | 是 | initial | 否 | memory-storage | 相关边合成比例 |
| `engine.bind_host` | engine | string | "127.0.0.1" | fixed 127.0.0.1 (loopback only) | restart | 是 | initial | 否 | runtime-interface | 固定回环；禁止非回环值 |
| `engine.cache_ttl_ms` | engine | integer | 1000 | 0..60000 | restart | 是 | initial | 否 | runtime-interface | 引擎连接信息/端口解析缓存有效期（毫秒） |
| `engine.connect_timeout_ms` | engine | integer | 1000 | 1..60000 | restart | 是 | initial | 否 | runtime-interface | 引擎连接建立超时（毫秒） |
| `engine.discovery_timeout_ms` | engine | integer | 10000 | 1..600000 | restart | 是 | initial | 否 | runtime-interface | 引擎端口发现/连接整体超时（毫秒） |
| `engine.heartbeat.failure_threshold` | engine | integer | 3 | 1..100 | restart | 是 | initial | 否 | runtime-interface | 心跳连续失败阈值（达到后判定引擎失联）（v5.0.0 未接线：仅登记默认值，不可通过 settings_set 修改，修改不生效；后续版本接线后再开放覆盖） |
| `engine.heartbeat.interval_ms` | engine | integer | 5000 | 100..60000 | restart | 是 | initial | 否 | runtime-interface | 引擎心跳探测间隔（毫秒）（v5.0.0 未接线：仅登记默认值，不可通过 settings_set 修改，修改不生效；后续版本接线后再开放覆盖） |
| `engine.model.warmup_timeout_ms` | engine | integer | 300000 | 1000..86400000 | restart | 是 | initial | 否 | runtime-interface | 模型预热等待上限（毫秒） |
| `engine.port.end` | engine | integer | 8790 | start..65535 | restart | 是 | initial | 否 | runtime-interface | 引擎候选端口范围上界（含）；须 >= engine.port.start（CKC-06） |
| `engine.port.start` | engine | integer | 8765 | 1..65535 | restart | 是 | initial | 否 | runtime-interface | 引擎候选端口范围下界（含） |
| `engine.reconnect.backoff_ms` | engine | array<integer> | [100,300,900] | array<integer>=0 | restart | 是 | initial | 否 | runtime-interface | 重连退避序列（毫秒数组）（v5.0.0 未接线：仅登记默认值，不可通过 settings_set 修改，修改不生效；后续版本接线后再开放覆盖） |
| `engine.reconnect.max_attempts` | engine | integer | 3 | 1..20 | restart | 是 | initial | 否 | runtime-interface | 单次重连最大尝试次数（v5.0.0 未接线：仅登记默认值，不可通过 settings_set 修改，修改不生效；后续版本接线后再开放覆盖） |
| `engine.request_timeout_ms` | engine | integer | 15000 | 1..600000 | restart | 是 | initial | 否 | runtime-interface | 内部 HTTP 请求超时（毫秒） |
| `engine.restart.backoff_ms` | engine | array<integer> | [0,1000,3000] | array<integer>=0 | restart | 是 | initial | 否 | runtime-interface | 引擎重启退避序列（毫秒数组）（v5.0.0 未接线：仅登记默认值，不可通过 settings_set 修改，修改不生效；后续版本接线后再开放覆盖） |
| `engine.restart.max_in_window` | engine | integer | 3 | 1..100 | restart | 是 | initial | 否 | runtime-interface | 重启窗口内最大重启次数（v5.0.0 未接线：仅登记默认值，不可通过 settings_set 修改，修改不生效；后续版本接线后再开放覆盖） |
| `engine.restart.window_seconds` | engine | integer | 60 | 1..3600 | restart | 是 | initial | 否 | runtime-interface | 重启次数统计窗口（秒）（v5.0.0 未接线：仅登记默认值，不可通过 settings_set 修改，修改不生效；后续版本接线后再开放覆盖） |
| `engine.retry_interval_ms` | engine | integer | 200 | 1..60000 | restart | 是 | initial | 否 | runtime-interface | 端口发现/连接重试间隔（毫秒） |
| `engine.wake_timeout_ms` | engine | integer | 30000 | 1..3600000 | restart | 是 | initial | 否 | runtime-interface | 唤醒等待引擎就绪超时（毫秒） |
| `feedback.exposure.max_ids` | feedback | integer | 500 | 1..10000 | restart | 是 | initial | 否 | runtime-interface | 曝光记录保留的节点 id 上限 |
| `feedback.exposure.window_seconds` | feedback | integer | 86400 | 1..2592000 | restart | 是 | initial | 否 | runtime-interface | 曝光记录有效窗口（秒） |
| `feedback.idempotency_window_seconds` | feedback | integer | 86400 | 1..604800 | restart | 是 | initial | 否 | runtime-interface | 反馈幂等窗口（秒）；v5.1 默认 86400（24h，restart 生效）。 |
| `feedback.max_ids_per_request` | feedback | integer | 20 | 1..200 | restart | 是 | initial | 否 | runtime-interface | 单次反馈请求的节点 id 上限 |
| `feedback.rate_limit.max_requests` | feedback | integer | 60 | 1..100000 | restart | 是 | initial | 否 | runtime-interface | 反馈限速窗口内最大请求数 |
| `feedback.rate_limit.window_seconds` | feedback | integer | 3600 | 1..86400 | restart | 是 | initial | 否 | runtime-interface | 反馈限速窗口长度（秒） |
| `gate.fail_open.enabled` | gate | boolean | true | true\|false | hot | 是 | initial | 否 | write-policy | 门禁自身故障时是否 fail-open（默认 true）；false 即 fail-closed 返回 E_GATE_UNAVAILABLE |
| `gate.pre_write.exact_duplicate.level` | gate | enum | "block" | block\|warn\|off | hot | 是 | initial | 否 | write-policy | pre_write.exact_duplicate 规则级别（PRD 默认 block） |
| `gate.pre_write.near_title.level` | gate | enum | "warn" | block\|warn\|off | hot | 是 | initial | 否 | write-policy | pre_write.near_title 规则级别 |
| `gate.pre_write.same_title.level` | gate | enum | "block" | block\|warn\|off | hot | 是 | initial | 否 | write-policy | pre_write.same_title 规则级别；block=未显式选择前拒绝写入，warn=允许并存写入但既有节点零改动且仍返回候选/三动作，off=不报该类别 |
| `gate.quality.body_equals_title.level` | gate | enum | "warn" | block\|warn\|off | hot | 是 | initial | 否 | write-policy | quality.body_equals_title 规则级别 |
| `gate.quality.body_placeholder.level` | gate | enum | "warn" | block\|warn\|off | hot | 是 | initial | 否 | write-policy | quality.body_placeholder 规则级别 |
| `gate.quality.body_too_short.level` | gate | enum | "warn" | block\|warn\|off | hot | 是 | initial | 否 | write-policy | quality.body_too_short 规则级别 |
| `gate.write.granularity.level` | gate | enum | "warn" | block\|warn\|off | hot | 是 | initial | 否 | write-policy | write.granularity 规则级别 |
| `gate.write.title_specific.level` | gate | enum | "warn" | block\|warn\|off | hot | 是 | initial | 否 | write-policy | write.title_specific 规则级别；off 表示关闭该规则（不是第三档分级） |
| `inject.anchor_exclusion_enabled` | inject | boolean | true | true\|false | hot | 是 | initial | 否 | write-policy | 锚点内容排除开关（默认 true=知识召回/注入知识池排除锚点内容）；关闭后锚点内容可进入召回，但锚点仍参与图传播与边演化、仍不参与标题查重；身份行与统计不受此开关控制 |
| `inject.dedupe.max_seen_ids` | inject | integer | 500 | 1..10000 | hot | 是 | initial | 否 | write-policy | 已注入/已钻取集合容量上限，超出按最近使用淘汰（LRU） |
| `inject.dedupe.window_scope` | inject | enum | "session" | session\|turns | hot | 是 | initial | 否 | write-policy | 注入去重集合（已注入/已钻取）窗口口径；默认 session |
| `inject.dedupe.window_turns` | inject | integer | 20 | 1..200 | hot | 是 | initial | 否 | write-policy | window_scope=turns 时保留已注入/已钻取记录的最近轮数 |
| `inject.max_titles` | inject | integer | 20 | 1..200 | hot | 是 | initial | 否 | write-policy | 自动/循环注入唯一数量预算：返回标题条数上限 n（只按条数，不按字数/token 截断） |
| `inject.session_summary.enabled` | inject | boolean | true | true\|false | hot | 是 | initial | 否 | write-policy | visible_enabled=false 时是否输出会话结束的 1 行计数摘要（默认 true） |
| `inject.source_allow` | inject | array<enum> | ["user_direct","user_confirmed"] | 唯一元素，取值∈{user_direct,user_confirmed,agent_inferred,external_import} | hot | 是 | initial | 否 | write-policy | 自动注入允许的来源类别集合（默认仅前两类用户直接告知/用户确认过）；未允许类别标注类别但不自动注入、不阻断主动查询 |
| `inject.visible_enabled` | inject | boolean | true | true\|false | hot | 是 | initial | 否 | write-policy | 注入可见开关（默认开启可关闭）：false 时不输出记忆标题块与身份行，仅按 session_summary.enabled 输出 1 行会话结束计数摘要 |
| `mcp.tools.memory_feedback.enabled` | mcp | boolean | true |  | restart | 是 | initial | 否 | runtime-interface | 默认开启；false 时快照 conditional 求值为不在线 |
| `mcp.tools.unwired.enabled` | mcp | boolean | false |  | restart | 是 | initial | 否 | runtime-interface | 默认 false：仍未接线的 12 个占位工具不在 tools/list 暴露给模型；仅调试/兼容时设为 true 可重新发现（调用仍返回未接入） |
| `model.embedding.circuit.cooldown_ms` | model | integer | 30000 | 100..3600000 | hot | 是 | initial | 否 | retrieval | 熔断冷却期；冷却后探测成功即恢复语义 |
| `model.embedding.circuit.failure_threshold` | model | integer | 3 | 1..20 | hot | 是 | initial | 否 | retrieval | 推理/加载连续失败熔断阈值 |
| `model.embedding.connect_timeout_ms` | model | integer | 10000 | 100..600000 | hot | 是 | initial | 否 | retrieval | 模型下载连接超时 |
| `model.embedding.dim` | model | integer | 1024 | 1..8192 | restart | 是 | initial | 否 | retrieval | 向量维度；须与清单/模型输出一致 |
| `model.embedding.disk_reserve_bytes` | model | integer | 268435456 | 0..107374182400 | hot | 是 | initial | 否 | retrieval | 下载前磁盘可用空间预留预检阈值 |
| `model.embedding.manifest_file` | model | string | "model_manifest.json" |  | restart | 是 | initial | 否 | retrieval | 模型清单文件名（外置配置提供相对定位，不写死绝对路径） |
| `model.embedding.max_retries` | model | integer | 3 | 0..10 | hot | 是 | initial | 否 | retrieval | 每文件每源有界重试次数 |
| `model.embedding.model_id` | model | string | "BAAI/bge-m3" |  | restart | 是 | initial | 否 | retrieval | 默认嵌入模型标识（模型逻辑标识，不是本机路径；版本/精度可配） |
| `model.embedding.precision` | model | string | "fp32" | fp32\|fp16\|int8 | restart | 是 | initial | 否 | retrieval | 默认精度；改精度/维度需重建向量索引 |
| `model.embedding.probe_interval_ms` | model | integer | 5000 | 100..3600000 | hot | 是 | initial | 否 | retrieval | 模型状态/恢复探测间隔 |
| `model.embedding.read_timeout_ms` | model | integer | 60000 | 100..3600000 | hot | 是 | initial | 否 | retrieval | 模型下载读超时 |
| `model.embedding.resume_enabled` | model | boolean | true |  | hot | 是 | initial | 否 | retrieval | 断点续传开关 |
| `model.embedding.retry_backoff_base_ms` | model | integer | 1000 | 10..600000 | hot | 是 | initial | 否 | retrieval | 重试退避基数 |
| `model.embedding.retry_backoff_max_ms` | model | integer | 30000 | 100..3600000 | hot | 是 | initial | 否 | retrieval | 重试退避上限；须 >= base |
| `model.embedding.revision` | model | string | "" |  | restart | 是 | initial | 否 | retrieval | 模型版本/修订；空=采用清单声明版本 |
| `model.embedding.sources` | model | array<string> | ["https://hf-mirror.com","https://modelscope.cn","https://huggingface.co"] | array<https_uri> | hot | 是 | initial | 否 | retrieval | 有序模型源/镜像白名单（默认 hf-mirror → 魔搭 → huggingface，多源回退）；仅取清单内模型文件；源特定路径模板/分支由 model_manifest.json 的 source_url_templates/source_revisions 提供 |
| `node.body.max_chars` | node | integer | 500 | >= 1 | restart | 是 | initial | 否 | memory-storage | 节点正文硬上限（Unicode code point，默认 500）；超过拒绝并提示拆分，不静默截断 |
| `node.reference_text.max_chars` | node | integer | 2000 | >= 1 | restart | 是 | initial | 是 | memory-storage | 节点参考原文留档片段最大 Unicode code point 数（初值，可校准） |
| `node.scope.max_chars` | node | integer | 64 | >= 1 | restart | 是 | initial | 否 | memory-storage | sidecar scope 最大字数 |
| `node.title.max_chars` | node | integer | 32 | >= 1 | restart | 是 | initial | 否 | memory-storage | 节点标题硬上限（Unicode code point，默认 32）；「≤16 字」为写作建议软限、不校验 |
| `note_taking.default_retention` | note_taking | enum | "long_term" | long_term\|session | hot | 是 | initial | 否 | write-policy | 默认保留口径（默认 long_term；task_context 可默认 session）；v5.0.0 作为规则段指引渲染，不实施自动过期删除。 |
| `note_taking.enabled` | note_taking | boolean | true | true\|false | hot | 是 | initial | 否 | write-policy | 主动记笔记规则段/主动写入开关（默认 true，非协议层硬阻断）：false 时不注入规则段、模型声明的主动写入返回 E_NOTE_TAKING_DISABLED；source=user_direct/user_confirmed 是模型声明字段，不是宿主认证，模型仍可声明 user_direct 绕过此开关（凭据拒绝与来源格式闸门仍在）。 |
| `note_taking.max_writes_per_session` | note_taking | integer | 20 | 1..500 | hot | 是 | initial | 否 | write-policy | 每个会话最多成功主动写入条数（默认 20）；按可信 caller 的 session_id 计数；用户明示保存不计入、不受限（设计意图；source 为模型声明字段，非宿主认证）；引擎重启后内存计数清零。 |
| `note_taking.max_writes_per_turn` | note_taking | integer | 3 | 1..100 | hot | 是 | initial | 否 | write-policy | 每个会话每轮最多成功主动写入条数（默认 3）；按可信 caller 的 session_id+turn_id 计数（无 turn_id 时按会话内未分轮桶计数）；用户明示保存不计入、不受限（设计意图；source 为模型声明字段，非宿主认证）。 |
| `note_taking.min_confidence` | note_taking | number | 0.6 | 0 <= x <= 1 | hot | 是 | initial | 否 | write-policy | 主动记笔记最低置信度（默认 0.6）；渲染到规则段，并在主动写入提供 confidence 时由运行时按 proactivity 调整后的有效阈值校验。 |
| `note_taking.proactivity` | note_taking | enum | "balanced" | low\|balanced\|high | hot | 是 | initial | 否 | write-policy | 主动记笔记主动程度：low 收紧触发与有效置信门槛（>=0.8），balanced 按 min_confidence，high 放宽触发与有效门槛（<=0.4）；同时改变动态规则文案。 |
| `note_taking.prompt_template_version` | note_taking | string | "note-rules-v1" | 非空字符串 | hot | 是 | initial | 否 | write-policy | 主动记笔记规则模板版本标识（默认 note-rules-v1，与模板正文同步变更）；仅渲染到动态规则段的版本标记，极长值受 prompt.stable_core.max_chars 总上限约束（超限截断并告警） |
| `note_taking.require_source` | note_taking | boolean | true | true\|false | hot | 是 | initial | 否 | write-policy | 主动记笔记是否要求可解析来源/证据（默认 true）；true 时无来源不入库（用户明示保存仍按既有写入闸门，source 为模型声明字段、非宿主认证）；false 时仅对 agent 主动写入放宽来源必填，仍优先记录来源指针。 |
| `note_taking.rule_version` | note_taking | integer | 1 | 1..1000000 | hot | 是 | initial | 否 | write-policy | 主动记笔记规则版本（整数，默认 1）：每次规则/默认值变更递增；通过 settings_* 修改其他 note_taking.* 参数时自动递增并写入覆盖文件；渲染进规则版本行。 |
| `note_taking.scope` | note_taking | array<enum> | ["preferences","rules","facts","decisions","pitfalls","task_context","feedback"] | 非空唯一子集 ∈ {preferences,rules,facts,decisions,pitfalls,task_context,feedback} | hot | 是 | initial | 否 | write-policy | 允许主动记笔记的内容范围（默认全集）；渲染到规则段，并在主动写入提供 note_scope 时由运行时校验。 |
| `note_taking.sensitive_capture` | note_taking | enum | "deny" | deny | hot | 是 | initial | 否 | write-policy | 敏感内容捕获策略（默认且 V1 仅支持 deny）：对常见密码/令牌/私钥/密钥/凭据模式尽力检测并拒绝落库（非完整 DLP，不保证识别所有高敏信息）；不得通过改参数放宽为存储凭据。 |
| `note_taking.trigger_mode` | note_taking | enum | "implicit_and_explicit" | explicit_only\|implicit_and_explicit | hot | 是 | initial | 否 | write-policy | 触发模式：implicit_and_explicit（默认）不等用户说「记住」也主动识别；explicit_only 仅用户明示要求/采纳时写入，主动写入被运行时门禁拒绝。 |
| `paths.internal_token_file` | paths | string | "{data_root}/internal_token" |  | restart | 是 | initial | 否 | runtime-interface | 首启生成随机内部 token；仅属主可读 |
| `paths.port_file` | paths | string | "{data_root}/engine_port" |  | restart | 是 | initial | 否 | runtime-interface | 纯 ASCII 十进制端口数字，允许一个可选结尾换行 |
| `paths.selfcheck_file` | paths | string | "{data_root}/connect/selfcheck.json" |  | restart | 是 | initial | 否 | runtime-interface | 连接自检结果 JSON 文件相对 data_root 的路径模板 |
| `prompt.feedback.retry_max` | prompt | integer | 1 | 0..3 | restart | 是 | initial | 是 | plugin-access | memory_feedback 回写失败的最多重试次数；不阻塞主回答。v5.1 接线并开放覆盖（restart 生效）。 |
| `prompt.stable_core.max_chars` | prompt | integer | 1600 | 1..20000 | hot | 是 | initial | 是 | plugin-access | 稳定核心渲染文本的字符上限（含标题与段落，不含托管标记与版本行）；按 Unicode 码点，超限时在 Python 引擎与插件 JS 两侧一致截断并告警（默认 1600，当前默认渲染 1599）；hot：下一次 MCP initialize / 托管块刷新即生效 |
| `reference.index.rebuild_batch_size` | reference | integer | 64 | 1..1000 | hot | 是 | initial | 否 | retrieval | 节点级参考原文索引条目重建/回填批大小 |
| `reference.readback.host_timeout_ms` | reference | integer | 3000 | 50..60000 | hot | 是 | initial | 否 | retrieval | 宿主原文回读超时 |
| `reference.readback.verify_host` | reference | boolean | true |  | hot | 是 | initial | 否 | retrieval | 回读默认同时经 HostOriginalReader 校验宿主明文；false 仅关闭宿主回读，本地归档哈希校验仍强制 |
| `reference.slice.max_chars` | reference | integer | 2000 | 1..2000 | hot | 是 | initial | 是 | retrieval | 原文命中片段切片/留档最大长度；须 <= node.reference_text.max_chars；与 memory-storage 2000 初值对齐，可据实测校准 |
| `reference.slice.prefer_natural_boundary` | reference | boolean | true |  | hot | 是 | initial | 否 | retrieval | 切片优先按消息/turn 自然边界，再按最大长度切 |
| `scene.cross_scene_weight_factor` | scene | number | 0.8 | 0 < x <= 1 | restart | 是 | initial | 是 | memory-storage | 跨场景命中略降权系数，仅对 scene_id 非空且不同于当前场景的节点生效；v5.1 启用，初值 0.8（可校准占位，待用户确认），运行期不再硬编码兜底。 |
| `search.action.window_seconds` | search | integer | 86400 | 60..86400 | hot | 是 | initial | 否 | retrieval | query_id 有效期/动作关联窗口；须 <= feedback.exposure.window_seconds |
| `search.candidate.top_k` | search | integer | 30 | 1..500 | hot | 是 | initial | 是 | retrieval | 每路召回进入融合的候选上限；须 >= search.result.top_k |
| `search.feedback.counter_query_enabled` | search | boolean | true |  | hot | 是 | initial | 否 | retrieval | 待反馈计数查询接口开关 |
| `search.feedback.hint_max_pending` | search | integer | 20 | 1..100 | hot | 是 | initial | 否 | retrieval | 单次提示携带的待反馈节点 id 最大条数；count 始终为完整 n |
| `search.feedback.pending_window_seconds` | search | integer | 86400 | 60..86400 | hot | 是 | initial | 否 | retrieval | 待反馈记录统计窗口；须 <= feedback.exposure.window_seconds |
| `search.fusion.keyword_weight` | search | number | 0.5 | 0..10 | hot | 是 | initial | 是 | retrieval | 关键词路融合权重（初值，可实测校准） |
| `search.fusion.semantic_weight` | search | number | 0.5 | 0..10 | hot | 是 | initial | 是 | retrieval | 语义路融合权重（初值，可实测校准） |
| `search.result.max_top_k` | search | integer | 500 | 1..10000 | hot | 是 | initial | 否 | retrieval | 显式 top_k 的可配置安全上限（参数化可调，默认 500；不预设业务硬上限，不把默认 30 暗降为 10；显式 top_k 超过该上限时明确返回 invalid_argument 而不是静默截断） |
| `search.result.top_k` | search | integer | 30 | 1..500 | hot | 是 | initial | 是 | retrieval | 最终返回条数默认值（result top_k，默认 30，不是 10）；显式正整数 top_k 覆盖默认且不暗降（受 search.result.max_top_k 安全上限约束，超过明确报错）；默认只回标题/简短预览（简单档；正文≤search.snippet.head_chars+tail_chars 时预览即全文，不保证不下发全文；不默认强制下发完整正文）；须 <= search.result.max_top_k 与 search.candidate.top_k |
| `search.semantic.backfill_batch_size` | search | integer | 32 | 1..512 | hot | 是 | initial | 否 | retrieval | 模型就绪后待回填节点向量每批条数 |
| `search.semantic.embed_batch_size` | search | integer | 16 | 1..256 | hot | 是 | initial | 否 | retrieval | 查询/文档嵌入批大小 |
| `search.semantic.enabled` | search | boolean | true |  | hot | 是 | initial | 否 | retrieval | V1 语义路开关；false 为配置关闭（degraded=false），不是故障降级 |
| `search.semantic.min_similarity` | search | number | 0.35 | 0..1 | hot | 是 | initial | 是 | retrieval | 语义余弦相似度阈值（初值，可用 bge-m3 实测校准） |
| `search.semantic.query_timeout_ms` | search | integer | 2000 | 50..60000 | hot | 是 | initial | 否 | retrieval | 语义推理超时；超时按 embedding_timeout 降级关键词 |
| `search.snippet.head_chars` | search | integer | 80 | 1..1000 | hot | 是 | initial | 是 | retrieval | 简单档主片段首 N 字（初值，可校准） |
| `search.snippet.tail_chars` | search | integer | 80 | 1..1000 | hot | 是 | initial | 是 | retrieval | 简单档主片段尾 N 字（初值，可校准） |
| `selfcheck.handshake` | selfcheck | enum | "http_health" | http_health\|mcp | restart | 是 | initial | 否 | runtime-interface | 自检握手方式：http_health 或 mcp |
| `selfcheck.hard_fail` | selfcheck | boolean | false |  | restart | 是 | initial | 否 | runtime-interface | 自检失败是否作为硬失败（默认 false） |
| `selfcheck.probe_query` | selfcheck | string | "knowu-selfcheck" |  | restart | 是 | initial | 否 | runtime-interface | L3 只读探针使用的查询文本 |
| `selfcheck.probe_scene_id` | selfcheck | string | "main" |  | restart | 是 | initial | 否 | runtime-interface | L3 只读探针使用的场景 id |
| `selfcheck.probe_top_k` | selfcheck | integer | 1 | 1..5 | restart | 是 | initial | 否 | runtime-interface | L3 只读探针使用的 top_k（1..5） |
| `selfcheck.rw_scene_id` | selfcheck | string | "knowu-selfcheck" |  | restart | 是 | initial | 是 | plugin-access | 最小接入自检专用读写场景；不得等于用户工作区绑定场景 |
| `selfcheck.step_timeout_ms` | selfcheck | integer | 5000 | 100..600000 | restart | 是 | initial | 否 | runtime-interface | 自检各步骤超时（毫秒） |
| `storage.busy_timeout_ms` | storage | integer | 5000 | >= 1 | restart | 是 | initial | 否 | memory-storage | SQLite busy_timeout（写等锁超时） |
| `storage.log.segment_max_bytes` | storage | integer | 4194304 | >= 1024 | restart | 是 | initial | 否 | memory-storage | store_log JSONL 分段最大字节数 |
| `storage.migration.batch_rows` | storage | integer | 1000 | >= 1 | restart | 是 | initial | 否 | memory-storage | 一次性迁移/核对分批行数（M3 迁移工具使用） |
| `storage.snapshot.rebuild_batch_events` | storage | integer | 1000 | >= 1 | restart | 是 | initial | 否 | memory-storage | 快照全量/增量重放的每批事件条数（处理粒度，不改变最终一致结果） |
| `storage.tx_batch_max` | storage | integer | 500 | >= 1 | restart | 是 | initial | 否 | memory-storage | 单个写事务批量条数上限 |
| `storage.wal_autocheckpoint_pages` | storage | integer | 1000 | >= 0 | restart | 是 | initial | 否 | memory-storage | SQLite WAL autocheckpoint 页数（0=关闭自动 checkpoint） |
| `storage.write_queue_max` | storage | integer | 1024 | >= 1 | restart | 是 | initial | 否 | memory-storage | 单库写队列最大等待条目数；满返回 E_WRITE_QUEUE_FULL |
| `update.keep_previous_body` | write | boolean | false |  | hot | 是 | initial | 否 | write-policy | update_memory 原地修订时是否把被替换的旧正文写入只追加审计日志（store_log，仅审计可读、不进入节点表/检索/注入）；默认 false=旧正文不保留（只记 before/after sha256 与 revision）；开启不改变零删除底线。 |
| `write.granularity.max_units` | write | integer | 1 | 1..10 | hot | 是 | initial | 否 | write-policy | 允许的独立语句单元最大个数；超过触发 write.granularity 拆分提示（默认 warn） |
| `write.granularity.min_unit_chars` | write | integer | 4 | 1..100 | hot | 是 | initial | 否 | write-policy | 切分后计入单元数的最小长度（Unicode code point），过短的碎片不计入 |
| `write.granularity.sentence_delimiters` | write | array<string> | ["。","！","？","!","?",";","；","\n"] | 非空字符串数组（元素非空） | hot | 是 | initial | 否 | write-policy | 颗粒度判定的语句分隔符集合 |
| `write.low_quality.min_body_chars` | write | integer | 4 | 1..100 | hot | 是 | initial | 否 | write-policy | 非空正文的最小长度（Unicode code point）；低于触发 quality.body_too_short（默认 warn） |
| `write.low_quality.placeholder_bodies` | write | array<string> | ["待补充","待定","TODO","TBD","..."] | 非空字符串数组（元素非空） | hot | 是 | initial | 否 | write-policy | 占位正文词表；归一化后相等触发 quality.body_placeholder（默认 warn） |
| `write.title.generic_titles` | write | array<string> | ["笔记","记录","备忘","其他","杂项","待补充","总结"] | 非空字符串数组（元素去重） | hot | 是 | initial | 否 | write-policy | 标题空泛词表；归一化后命中的标题触发 write.title_specific（默认 warn） |
| `write.title.min_chars` | write | integer | 2 | 1..64 且 <= node.title.max_chars | hot | 是 | initial | 否 | write-policy | 标题最小 Unicode code point 数；短于该值触发 write.title_specific（默认 warn） |
| `feedback.tier.t1.magnitude` | feedback | number | 0.1 | 0.08..0.12 | hot | 是 | initial | 否 | v5.1-spec | T1 纠正强负，逐通道饱和扣减 |
| `feedback.tier.t2.magnitude` | feedback | number | 0.06 | 0.05..0.08 | hot | 是 | initial | 否 | v5.1-spec | T2 显式采纳 U+ |
| `feedback.tier.t3.magnitude` | feedback | number | 0.04 | 0.03..0.05 | hot | 是 | initial | 否 | v5.1-spec | T3 A± |
| `feedback.tier.t4.magnitude` | feedback | number | 0.02 | 0.01..0.05 | hot | 是 | initial | 否 | v5.1-spec | T4 弱正 A+ |
| `feedback.max_edges_per_update` | feedback | integer | 20 | 1..200 | hot | 是 | initial | 否 | v5.1-spec | 单次通道更新边数上限 |
| `feedback.attribution.path_decay` | feedback | number | 0.5 | 0 < x <= 1 | hot | 是 | initial | 否 | v5.1-spec | 路径归因每跳衰减 |
| `feedback.attribution.max_hops` | feedback | integer | 4 | 1..20 | hot | 是 | initial | 否 | v5.1-spec | 路径归因最大跳数 |
| `evo_enabled` | edge | boolean | true | true\|false | hot | 是 | initial | 否 | v5.1-spec | 遗忘总开关默认开 |
| `edge.evo_consecutive_n` | edge | integer | 3 | 2..20 | hot | 是 | initial | 否 | v5.1-spec | 连续 n 次曝光未采纳后弱化 |
| `edge.evo_weaken_step` | edge | number | 0.02 | 0 < x <= 0.2 | hot | 是 | initial | 否 | v5.1-spec | 弱化扣减步长 |
| `edge.history_u_cap` | edge | number | 0.5 | 0..1 | hot | 是 | initial | 否 | v5.1-spec | history_backfill 弱 U 上限 |
| `edge.structural.auto_maintain_enabled` | edge | boolean | true | true\|false | hot | 是 | initial | 否 | v5.1-spec | 锚点间结构边自动维护 |
| `search.keyword.enabled` | search | boolean | true | true\|false | hot | 是 | initial | 否 | v5.1-spec | 关键词路开关 |
| `search.keyword.timeout_ms` | search | integer | 1000 | 50..60000 | hot | 是 | initial | 否 | v5.1-spec | 关键词/别名种子路超时 |
| `search.fusion.time_weight` | search | number | 0.3 | 0..10 | hot | 是 | initial | 是 | v5.1-spec | 时间路融合权重初值 |
| `search.fusion.structural_weight` | search | number | 0.3 | 0..10 | hot | 是 | initial | 是 | v5.1-spec | 结构路融合权重初值 |
| `search.time.enabled` | search | boolean | true | true\|false | hot | 是 | initial | 否 | v5.1-spec | 时间检索开关 |
| `search.time.window_days` | search | integer | 30 | 1..3650 | hot | 是 | initial | 是 | v5.1-spec | 时间窗天数初值 |
| `search.time.decay_per_day` | search | number | 0.02 | 0..1 | hot | 是 | initial | 是 | v5.1-spec | 时间排序衰减初值，不改 U/A/P |
| `search.structural.enabled` | search | boolean | true | true\|false | hot | 是 | initial | 否 | v5.1-spec | 结构检索开关 |
| `search.structural.max_depth` | search | integer | 3 | 1..10 | hot | 是 | initial | 否 | v5.1-spec | 结构查询最大深度 |
| `search.structural.max_display_paths` | search | integer | 3 | 1..10 | hot | 是 | initial | 否 | v5.1-spec | 结构路径最多展示条数 |
| `search.related.enabled` | search | boolean | true | true\|false | hot | 是 | initial | 否 | v5.1-spec | 相关检索开关 |
| `search.related.restart_alpha` | search | number | 0.15 | 0.05..0.35 | hot | 是 | initial | 是 | v5.1-spec | 阻尼 alpha 初值 |
| `search.related.max_iters` | search | integer | 64 | 1..200 | hot | 是 | initial | 否 | v5.1-spec | 带重启阻尼扩散迭代上限：出厂默认固定为 64，不按运行参数派生；允许范围 1..200，hot 可调、显式覆盖优先。 |
| `search.related.epsilon` | search | number | 0.0001 | 0 < x <= 0.1 | hot | 是 | initial | 否 | v5.1-spec | 阻尼收敛阈值 |
| `search.related.fanout` | search | integer | 50 | 10..100 | hot | 是 | initial | 是 | v5.1-spec | 阻尼扇出上限 |
| `search.related.lambda` | search | number | 0.35 | 0..1 | hot | 是 | initial | 否 | v5.1-spec | assoc_lambda 映射 |
| `search.related.mu` | search | number | 0.05 | 0..1 | hot | 是 | initial | 否 | v5.1-spec | assoc_mu 映射 |
| `search.related.diversity_weight` | search | number | 0.2 | 0..1 | hot | 是 | initial | 否 | v5.1-spec | 多样性权重 |
| `search.related.validity_weight` | search | number | 0.2 | 0..1 | hot | 是 | initial | 否 | v5.1-spec | 有效性权重 |
| `search.related.max_nodes` | search | integer | 20000 | 100..1000000 | hot | 是 | initial | 否 | v5.1-spec | 阻尼最大节点护栏 |
| `search.assoc.budget_ms` | search | integer | 300 | 10..100000 | hot | 是 | initial | 否 | v5.1-spec | 相关检索总预算 |
| `search.assoc.damping_budget_ms` | search | integer | 200 | 1..100000 | hot | 是 | initial | 否 | v5.1-spec | L0 B 时间片 |
| `search.assoc.a_budget_ms` | search | integer | 100 | 1..100000 | hot | 是 | initial | 否 | v5.1-spec | L1 A 独立时间片 |
| `search.candidate.threshold` | search | number | 0.05 | 0..1 | hot | 是 | initial | 是 | v5.1-spec | 候选阈值初值 |
| `search.candidate.cap` | search | integer | 100 | 20..500 | hot | 是 | initial | 是 | v5.1-spec | 候选上限初值 |
| `search.explore.enabled` | search | boolean | true | true\|false | hot | 是 | initial | 否 | v5.1-spec | 探索配额开关 |
| `search.explore.quota_ratio` | search | number | 0.15 | 0.1..0.2 | hot | 是 | initial | 是 | v5.1-spec | 探索配额比例初值 |
| `search.explore.budget_ms` | search | integer | 30 | 2..1000 | hot | 是 | initial | 否 | v5.1-spec | 探索预算毫秒 |
| `search.query_opt.enabled` | search | boolean | false | true\|false | hot | 是 | initial | 否 | v5.1-spec | 查询优化/RRF 正式启用，默认 false |
| `search.query_opt.observe` | search | boolean | true | true\|false | hot | 是 | initial | 否 | v5.1-spec | 关闭正式启用时影子观测 |
| `search.query_opt.extract_enabled` | search | boolean | true | true\|false | hot | 是 | initial | 否 | v5.1-spec | 六要素/查询改写抽取开关 |
| `search.query_opt.max_rewrites` | search | integer | 3 | 1..20 | hot | 是 | initial | 否 | v5.1-spec | 最大改写数 |
| `search.query_opt.max_terms` | search | integer | 8 | 1..50 | hot | 是 | initial | 否 | v5.1-spec | 多词最大词数 |
| `search.query_opt.per_term_top_k` | search | integer | 10 | 1..100 | hot | 是 | initial | 否 | v5.1-spec | 单路 top-k |
| `search.query_opt.task_fields` | search | array<enum> | ["意图","动作","对象","约束","角色","风险"] | array<enum>(意图\|动作\|对象\|约束\|角色\|风险)，1..6 个，unique | hot | 是 | initial | 否 | v5.1-spec | 任务六要素字段开关 |
| `search.rrf.k` | search | integer | 60 | 1..1000 | hot | 是 | initial | 否 | v5.1-spec | RRF k |
| `supersede_search.enabled` | supersede_search | boolean | false | true\|false | hot | 是 | initial | 否 | v5.1-spec | 替代链检索开关，默认关 |
| `supersede_search.max_hops` | supersede_search | integer | 20 | 1..100 | hot | 是 | initial | 否 | v5.1-spec | 替代链最大追溯层数 |
| `scene.route.enabled` | scene | boolean | true | true\|false | hot | 是 | initial | 否 | v5.1-spec | 场景软路由开关 |
| `scene.route.max_fused_scenes` | scene | integer | 5 | 1..50 | hot | 是 | initial | 否 | v5.1-spec | 融合场景数上限 |
| `scene.route.current_session_weight` | scene | number | 1.5 | 0..10 | hot | 是 | initial | 否 | v5.1-spec | 当前 session 场景权重 |
| `scene.route.cross_scene_enabled` | scene | boolean | true | true\|false | hot | 是 | initial | 否 | v5.1-spec | 跨场景 fan-out 开关 |
| `retrieval.writeback_terms_enabled` | retrieval | boolean | true | true\|false | hot | 是 | initial | 否 | v5.1-spec | T10 抽词回写总开关（长期口径）：默认开；开启后命中即建/复用词节点并经受控 P 入口写普通 related 边；关闭后首轮与完整档都不写，查询结果照常返回；hot、可覆盖。 |
| `retrieval.writeback_terms_first_round_enabled` | retrieval | boolean | true | true\|false | hot | 是 | initial | 否 | v5.1-spec | T10 首轮回写开关（长期口径）：默认开、首轮也运行；关闭仅停首轮回写，完整档仍运行；hot、可覆盖。 |
| `term_extract.max_terms_per_query` | term_extract | integer | 8 | 1..50 | hot | 是 | initial | 否 | v5.1-spec | 单查询最大抽词数 |
| `term_extract.normalize.traditional_simplified` | term_extract | boolean | false | true\|false | hot | 是 | initial | 否 | v5.1-spec | 繁简转换，默认 false；内置固定小表 |
| `concept.promote_enabled` | concept | boolean | true | true\|false | hot | 是 | initial | 否 | v5.1-spec | 概念升格动作开关 |
| `concept.promote_min_refs` | concept | integer | 2 | 2..20 | hot | 是 | initial | 否 | v5.1-spec | 同一名词引用节点数阈值，不要求跨会话 |
| `concept.promote_edge_type` | concept | enum | "related" | enum(related,none) | hot | 是 | initial | 否 | v5.1-spec | 概念升格连边形态：related=用普通 related 边连接普通上位节点（出包默认）；none=关闭写边（照常升格节点/阈值/证据/操作记录，不写连接边）；非法值拒绝；hot、可覆盖。 |
| `capture.log_layer` | capture | boolean | false | true\|false | hot | 是 | initial | 否 | v5.1-spec | 已退役（deprecated）：仅作 v5.1.1 显式关闭的迁移输入，不再参与 DSH 原文日志层运行时判定；新开关在 DSH 插件设置页。默认值保持 false，仅保留参数文件加载兼容。 |
| `candidate.queue_max` | candidate | integer | 500 | 1..100000 | hot | 是 | initial | 否 | v5.1-spec | 候选队列上限 |
| `candidate.expire_warn_days` | candidate | integer | 30 | 1..3650 | hot | 是 | initial | 否 | v5.1-spec | 超期提示天数，仅提示不自动删 |
| `candidate.batch_confirm_max` | candidate | integer | 10 | 1..100 | hot | 是 | initial | 否 | v5.1-spec | 批量确认上限 |
| `candidate.batch_submit_max` | candidate | integer | 10 | 1..100 | hot | 是 | initial | 否 | v5.1-spec | 批量打标提交上限 |
| `consolidate.enabled` | consolidate | boolean | true | true\|false | hot | 是 | initial | 否 | v5.1-spec | 巩固管道开关 |
| `consolidate.on_exit_enabled` | consolidate | boolean | true | true\|false | hot | 是 | initial | 否 | v5.1-spec | 退出触发持久化/执行 |
| `consolidate.batch_size` | consolidate | integer | 20 | 1..500 | hot | 是 | initial | 否 | v5.1-spec | 每批处理条数 |
| `consolidate.max_extract` | consolidate | integer | 20 | 1..200 | hot | 是 | initial | 否 | v5.1-spec | 每批最大提取数 |
| `consolidate.max_concurrency` | consolidate | integer | 1 | 1..8 | restart | 是 | initial | 否 | v5.1-spec | 并发 worker 数 |
| `consolidate.timeout_ms` | consolidate | integer | 30000 | 100..600000 | hot | 是 | initial | 否 | v5.1-spec | 单批超时 |
| `consolidate.dedupe_window_seconds` | consolidate | integer | 3600 | 60..604800 | hot | 是 | initial | 否 | v5.1-spec | 重跑幂等去重窗口 |
| `anchor.max_per_session` | anchor | integer | 256 | 1..1000 | hot | 是 | initial | 是 | v5.1-spec | 会话层锚点容量上限（默认 256）。hot、可覆盖；修改默认或降低容量只治理其后新建，不在启动、升级或迁移时清理/归档既有锚点。 |
| `anchor.max_per_ide` | anchor | integer | 16 | 1..10000 | hot | 是 | initial | 是 | v5.1-spec | IDE 层（DSH profile 域）锚点容量上限（默认 16）。hot、可覆盖；修改默认或降低容量只治理其后新建，不在启动、升级或迁移时清理/归档既有锚点。 |
| `anchor.max_per_global` | anchor | integer | 8 | 1..100000 | hot | 是 | initial | 是 | v5.1-spec | 全局层锚点容量上限（默认 8）。hot、可覆盖；修改默认或降低容量只治理其后新建，不在启动、升级或迁移时清理/归档既有锚点。 |
| `anchor.create_rate_per_day` | anchor | integer | 50 | 1..10000 | hot | 是 | initial | 否 | v5.1-spec | 全库每日新建锚点告警阈值（场景/会话/IDE/全局合计）：按 UTC 自然日统计全库四类锚点实际新建成功数，超过只追加告警不拒绝；默认 50。 |
| `anchor.overflow_policy` | anchor | enum | "archive_lru" | enum(archive_lru) | hot | 是 | initial | 否 | v5.1-spec | 超限唯一策略 archive_lru：只归档同层最久未激活的 active 锚点（置 archived，零删除、可恢复）；reject_new 已停用，不再作为可选值（旧显式配置仅作迁移输入由设置迁移处理，新写拒绝）。 |
| `anchor.host_auto_create_enabled` | anchor | boolean | true | true\|false | hot | 是 | initial | 否 | v5.1.2-spec | IDE/全局锚点自动创建开关（kill switch）：默认 true；false 只停 IDE/全局新建、不删除已有锚点，session/scene 锚点不受影响；hot、可覆盖。 |
| `dup_check.patrol_enabled` | dup_check | boolean | true | true\|false | hot | 是 | initial | 否 | v5.1-spec | 只读巡检开关 |
| `dup_check.patrol_interval_days` | dup_check | integer | 7 | 1..365 | hot | 是 | initial | 否 | v5.1-spec | 巡检周期天数 |
| `dup_check.report_dir` | dup_check | string | "{data_root}/patrol" |  | hot | 是 | initial | 否 | v5.1-spec | 巡检报告目录（路径模板） |
| `dup_check.review_sample_groups` | dup_check | integer | 20 | 0..1000 | hot | 是 | initial | 否 | v5.1-spec | 抽样人工复核组数 |
| `dup_check.review_agreement_threshold` | dup_check | number | 0.8 | 0..1 | hot | 是 | initial | 否 | v5.1-spec | 抽样复核一致率阈值 |
| `maintenance.batch_max_nodes` | maintenance | integer | 200 | 1..1000 | hot | 是 | initial | 否 | v5.1-spec | 批治理/历史回填每批节点上限 |
| `inject.hierarchy.enabled` | inject | boolean | true | true\|false | hot | 是 | initial | 否 | v5.1-spec | 层级摘要注入开关 |
| `inject.hierarchy.max_items` | inject | integer | 5 | 1..50 | hot | 是 | initial | 否 | v5.1-spec | 层级摘要注入条数上限 |
| `inject.hierarchy.max_members` | inject | integer | 20 | 1..200 | hot | 是 | initial | 否 | v5.1-spec | 层级摘要成员上限 |
| `inject.hierarchy.max_levels` | inject | integer | 3 | 1..10 | hot | 是 | initial | 否 | v5.1-spec | 层级摘要层级上限 |

## 跨键约束

- `CKC-01`：`search.candidate.top_k >= search.result.top_k`（retrieval cross-key constraints）
- `CKC-02`：`reference.slice.max_chars <= node.reference_text.max_chars`（retrieval cross-key constraints）
- `CKC-03`：`search.action.window_seconds <= feedback.exposure.window_seconds`（retrieval cross-key constraints）
- `CKC-04`：`search.feedback.pending_window_seconds <= feedback.exposure.window_seconds`（retrieval cross-key constraints）
- `CKC-05`：`model.embedding.retry_backoff_max_ms >= model.embedding.retry_backoff_base_ms`（retrieval cross-key constraints）
- `CKC-06`：`engine.port.end >= engine.port.start`（runtime-interface engine.port range semantics）
- `CKC-07`：`search.result.max_top_k >= search.result.top_k`（retrieval result top_k safety cap）

## 运行期约束（非参数开关）

- `ROC-01`：`model.embedding.dim == manifest/model embedding output dimension`（执行方：runtime model manifest validation）
- `ROC-02`：`reference.readback.verify_host=false disables only host re-read; local archive hash check remains mandatory`（执行方：runtime reference readback path）
