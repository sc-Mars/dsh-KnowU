"""Freeze CT-1 (MCP tools) and CT-2 (internal HTTP routes) from runtime facts.

The snapshots are generated from the implemented runtime surface:
  - CT-1: m4_channels_hosts.mcp tool catalog / tools-list payload
  - CT-2: m4_channels_hosts.http runtime route table + descriptors
Changelogs explain where every legacy tool name / route went.
"""

from __future__ import annotations

import argparse
import hashlib
import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Sequence

from m2_memory_policy.parameters import ParameterStore
from m4_channels_hosts.http import (
    CT2_ROUTE_DESCRIPTORS,
    InternalTokenStore,
    build_http_application,
)
from m4_channels_hosts.mcp import ToolCatalog
from m4_channels_hosts.mcp.stable_core import (
    STABLE_CORE_ID,
    STABLE_CORE_RENDER_SHA256,
    STABLE_CORE_VERSION,
    SOURCE_CT03_SHA256,
)
from m4_channels_hosts.runtime import RuntimeStatus

ROOT = Path(__file__).resolve().parents[1]
CONTRACTS = ROOT / "spec"
CT1_PATH = CONTRACTS / "ct01_engine_mcp_tools.json"
CT2_PATH = CONTRACTS / "ct02_internal_http.json"
APPENDIX_PATH = CONTRACTS / "runtime-interface.appendix.json"
FREEZE_VERSION = "v5.1.0-1"
CONTRACT_VERSION = "KU-RT-CONTRACT-v5.1.0-rt1"

_V5_1_WIRED_TOOLS = {
    "consolidate": "v5.1 接线占位→真实实现：入队持久 consolidation_jobs 并处理（独立结论经写门/来源/查重成为节点；P≤0.3、A 带证据、不伪造 U），返回 job_id/status/pending/deduplicated/attempts/result/error；退出 hook 触发 on_exit drain/persist。",
    "label_pending": "v5.1 接线占位→真实实现：只读候选队列（candidate_nodes），分页返回 items 与 queue/confirmable 计数、过期提示；不读取/修改正式节点。",
    "label_submit": "v5.1 接线占位→真实实现：1..batch_submit_max 条候选写入标题/类型并提交为 submitted；逐项回执并追加候选审计。",
    "label_confirm": "v5.1 接线占位→真实实现：新增 decision(confirm|reject) 与 reason；confirm 必须 user_confirmed=true 并经完整写门入 nodes；reject 留候选并追加审计；逐项回执。",
    "maintenance_preview": "v5.1 接线占位→真实实现：op 枚举冻结 12 值（含 rollback/history_backfill）；duplicates/duplicate_review/rollback/history_backfill/structural 按已装配服务返回真实 preview/confirm_token/草稿；未装配 op 明确报能力错误。",
    "maintenance_apply": "v5.1 接线占位→真实实现：op 同 preview 的 12 值枚举；必须 confirm=true + preview 签发的一次性 confirm_token + confirmed_by；执行 duplicate_review/rollback(RelationRollbackOp)/history_backfill/structural 并产出 manifest/rollback/报告；无/错 token 零变更。",
    "maintenance_rollback": "v5.1 接线占位→真实实现：op 支持 12 值；apply_changes 默认 false=dry-run；按批 rollback jsonl/manifest 回滚 duplicate_review/rollback/history_backfill，零物理删除、行数不变。",
    "memory_merge": "v5.1 占位→新契约实现（不兼容旧占位字段）：source_node_ids(2..10)+result{title,content,type?,source_refs?,evidence?}+basis+preview/confirm/confirm_token/confirmed_by；结果新节点、旧节点显式 archived、每旧→新各一条 supersede 边、来源/证据/原文不复制；见 CT1-BC-01。",
    "memory_split": "v5.1 占位→新契约实现（不兼容旧占位字段）：source_node_id+parts(2..20)+basis+preview/confirm/confirm_token/confirmed_by；结果新节点、源节点显式 archived、每结果一条 supersede 边、不复制来源/证据/原文；见 CT1-BC-01。",
    "memory_duplicate_check": "v5.1 接线占位→真实实现：只读同标题/近似标题查重（title/content/similarity/limit），返回结构化候选、推荐动作/动作含义/差异与阈值；与保存写门分类器同源，零副作用。",
}

_V5_1_ADDITIVE_NOTES = {
    "query_memory": "v5.1 additive：入参 include_low_weight（true 时顶层返回 low_weight_edges 审计）；retrieval 增 modes_used（time/structural/related/supersede）、degraded_level L0-L3、assoc、scene_routing/seed_routing/query_opt/term_writeback/strongest_path_links 等；matches 增 source_layer/score_components/supersede_hops/supersede_path/structural_paths，hit_channels 枚举扩为 keyword/semantic/structural/related/supersede；顶层 low_weight_edges/hierarchy_summaries 为 additive。旧字段/类型保持。",
    "read_memory": "v5.1 additive：输出增 provenance（source_refs/reference_pointers/original_index_refs/trace/readback_status）、reference_readback_status、term_writeback；旧字段保持。",
    "list_memory": "v5.1 语义修正（effective 口径）：默认只列 effective active（排除 derived superseded/archived/rejected）；显式 status=superseded 返回派生替代旧节点、archived/rejected 返回显式状态；分面计数与列表同一 effective 快照；旧字段不变。",
    "save_memory": "v5.1 additive/语义完善：write_state=proposed 写候选队列并返回 candidate_id/status=pending（不写 nodes）；duplicate_decision 增 keep_title/confirm/confirm_token/confirmed_by/preview/merge_basis（keep 自动生成可区分标题；merge 走 RelationOpsService preview→token→confirm，回执 status=preview/applied、result_node_id、operation_id、supersede_edges、archived_node_ids 等）；supersede 写 node_relation_ops 可回滚；新入参/出参不改变旧字段类型。",
    "memory_status": "v5.1 additive/统计修正：card_count 改为 effective 非锚点普通节点数（排除 superseded/archived/rejected）且 card_count+anchor_count=active_total；新增 anchor_count（=旧 anchor_nodes 同值别名）、superseded_count、archived_count、edge_count、edge_states{active,archived,revoked}、candidate_count（真实 pending+submitted）、g_t、feedback_stats；旧字段保留。",
    "update_memory": "v5.1 schema 文案修正：update_memory 仅原地修订，不接受 duplicate_decision（任何 action 均 invalid_argument + E_WRITE_REQUEST_INVALID，零变更）；同标题三选一改用 save_memory。输入输出字段集合不变。",
}

_V5_RENAMED_ALIASES = {
    "delete_memory": "archive_memory",
    "restore_card": "restore_memory",
}
_V5_RENAMED_CANONICAL = {
    "archive_memory": (
        "delete_memory",
        "语义纠偏改名：旧名 delete_memory 实际执行可恢复归档（置 archived、非物理删除），与名称不符；规范名改为 archive_memory，旧名保留为 alias_of=archive_memory 的 deprecated 兼容别名（调用仍可用，描述/返回提示弃用并指向新名）。输出新增 archived 为主字段；deleted 仅作旧 delete_memory 调用方的 deprecated 兼容字段且恒等于 archived；描述/错误文案/确认流程统一按归档如实表述（preview→一次性 confirm_token→confirmed_by=user:<id>）。",
    ),
    "restore_memory": (
        "restore_card",
        "命名统一：恢复对象是记忆节点，工具名统一为动词+_memory；restore_card 的规范名改为 restore_memory，旧名保留为 alias_of=restore_memory 的 deprecated 兼容别名（调用仍可用，描述/返回提示弃用并指向新名）。",
    ),
}

_OLD_ROUTE_DESTINATIONS = {
    "/internal/anchor_bind": "V1 不开放：锚点绑定由引擎写入口/受控维护流程执行，不经内部 HTTP",
    "/internal/anchor/status": "V1 不开放：锚点状态经节点详情/存储查询读取，不经内部 HTTP",
    "/internal/audit/read": "V1 不开放：审计读取归 M3 存储日志/归档审计，后续版本再评估 additive 回归",
    "/internal/bank/backup": "引擎整库备份由存储层维护入口执行，不经内部 HTTP",
    "/internal/bank/clear": "改走 MCP clear_memory（危险工具默认拒绝，需用户确认 + preview/confirm token）",
    "/internal/bank/create": "改走 MCP create_scene",
    "/internal/bank/current": "场景绑定由宿主工作区绑定 + MCP list_scenes/memory_status 承担",
    "/internal/bank/delete": "改走 MCP delete_scene（危险工具默认拒绝，需确认）",
    "/internal/bank/ensure": "场景绑定由宿主工作区绑定 + MCP list_scenes/memory_status 承担",
    "/internal/bank/export": "改走 MCP export_memory",
    "/internal/bank/import": "改走 MCP import_memory",
    "/internal/bank/import_cancel": "V1 不开放：导入取消待后续版本；导入本身走 MCP import_memory",
    "/internal/bank/import_preview": "V1 不开放：导入预览待后续版本；导入本身走 MCP import_memory",
    "/internal/bank/list": "改走 MCP list_scenes",
    "/internal/bank/switch": "场景切换由宿主工作区绑定承担；MCP 提供 list_scenes/memory_status",
    "/internal/cards/batch_get": "改走 MCP read_memory（按节点 id 钻取）；批量读取待后续版本",
    "/internal/cards/source_refs": "改走 MCP read_memory 的 source_refs/参考原文字段",
    "/internal/conflict/answer": "V1 不实现冲突工作流（非 V1 范围）",
    "/internal/conflict/detect": "V1 不实现冲突工作流（非 V1 范围）",
    "/internal/conflict_guard": "V1 不实现冲突工作流（非 V1 范围）",
    "/internal/consolidate/trigger": "改走 MCP consolidate",
    "/internal/consolidation/config": "运行期配置统一外置到 M2 参数源；不经内部 HTTP 改配置",
    "/internal/detail/config": "运行期配置统一外置到 M2 参数源；不经内部 HTTP 改配置",
    "/internal/guide/summarize": "V1 不提供引导摘要（非 V1 范围）",
    "/internal/hierarchy/by_card": "V1 不使用层级扩展；检索/钻取走 MCP query_memory/read_memory",
    "/internal/hierarchy/expand": "V1 不使用层级扩展；检索/钻取走 MCP query_memory/read_memory",
    "/internal/hierarchy/list": "V1 不使用层级扩展；场景/节点列表走 MCP list_scenes/list_memory",
    "/internal/l1/remind": "自动注入/提醒是 DSH 插件主通道；MCP 不承载循环注入，内部 HTTP 不带入",
    "/internal/l1/report": "自动注入回执是 DSH 插件主通道；V1 不经内部 HTTP 暴露",
    "/internal/perception/resolve-origin": "V1 不开放：来源解析归检索/原文链路，不经内部 HTTP",
    "/internal/relation/confirm": "改走 MCP add_relation / label_confirm 受控写；V1 不开放 HTTP 关系确认",
    "/internal/relation/reject": "改走 MCP reject_memory/label_confirm 等受控写；V1 不开放 HTTP 关系拒绝",
    "/internal/retrieval/config": "检索参数统一外置到 M2 参数源；不经内部 HTTP 改配置",
    "/internal/retrieval/params": "检索参数统一外置到 M2 参数源；不经内部 HTTP 改配置",
    "/internal/scene_route": "场景路由由宿主工作区绑定承担；V1 不经内部 HTTP 暴露",
    "/internal/sensitivity/config": "敏感级配置统一外置到 M2 参数源；不经内部 HTTP 改配置",
    "/internal/source/record": "参考原文/来源记录由节点字段与引擎写入口管理",
    "/internal/source/stats": "来源统计归节点字段/存储查询；V1 不经内部 HTTP 暴露",
    "/internal/telemetry/stats": "改走 MCP memory_status；内部组件可读 /internal/status（additive）",
    "/internal/used_nodes": "反馈/证据归 MCP memory_feedback + 反馈证据账本；V1 不开放 HTTP used_nodes",
    "/internal/warmup/retry": "模型/预热手动重试经受控 additive 内部路由 POST /internal/model/retry（回环 + 外置内部 token）；原旧路由路径不恢复",
}


def _sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _sha256_file(path: Path) -> str:
    # Hash LF-normalized text so snapshots are identical on Windows checkouts
    # (core.autocrlf=true checks out CRLF) and Linux/macOS checkouts (LF).
    return hashlib.sha256(path.read_bytes().replace(b"\r\n", b"\n")).hexdigest()


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def build_ct1_snapshot() -> dict[str, Any]:
    params = ParameterStore()
    catalog = ToolCatalog.load(params)
    appendix = json.loads(APPENDIX_PATH.read_text(encoding="utf-8"))
    baseline = appendix["mcp"]["baseline"]
    canonical_old = list(baseline["canonical"])
    aliases = {item["name"]: item["alias_of"] for item in baseline["aliases"]}
    maintenance = list(baseline["maintenance"])
    feedback_name = baseline["feedback"]["name"]
    tools: list[dict[str, Any]] = []
    entries: list[dict[str, Any]] = []
    for name in catalog.names():
        meta = catalog.get(name)
        if meta is None:
            raise RuntimeError(f"catalog lost tool {name}")
        tools.append(
            {
                "name": meta.name,
                "description": meta.description,
                "input": meta.input,
                "output": meta.output,
                "tier": meta.tier,
                "registration": meta.registration,
                "condition": meta.condition,
                "alias_of": meta.alias_of,
                "deprecated": meta.deprecated,
            }
        )
        if name in _V5_RENAMED_ALIASES:
            entries.append(
                {
                    "name": name,
                    "disposition": "renamed-in-v5+retained-as-deprecated-alias",
                    "note": (
                        f"v5.0.0 命名纠偏：该旧名保留为 alias_of={_V5_RENAMED_ALIASES[name]} 的 deprecated 兼容别名，"
                        "调用仍可用、行为与原实现一致（按规范工具语义执行），描述与返回 deprecation 字段明确提示已弃用并指向新名；"
                        "不删除旧名、不静默破坏调用方。"
                    ),
                }
            )
        elif name in _V5_RENAMED_CANONICAL:
            old_name, note = _V5_RENAMED_CANONICAL[name]
            entries.append(
                {
                    "name": name,
                    "disposition": "renamed-in-v5+new-canonical",
                    "note": f"由旧名 {old_name} 改名（旧名保留为 deprecated 兼容别名）：{note}",
                }
            )
        elif name in _V5_1_WIRED_TOOLS:
            entries.append(
                {
                    "name": name,
                    "disposition": "wired-in-v5.1(replaces-placeholder)",
                    "note": _V5_1_WIRED_TOOLS[name],
                }
            )
        elif name == "promote_concept":
            entries.append(
                {
                    "name": name,
                    "disposition": "added-in-v5.1.2(new-controlled-write-tool)",
                    "note": (
                        "v5.1.2 新增唯一显式概念升格工具（registration=always、tier=controlled-write、additionalProperties=false）："
                        "模型入参仅 name（必填非空）与可选 referenced_node_ids（非空字符串数组）；scene 由可信调用上下文注入，"
                        "不暴露/不接受 scene_id、caller、host。output 含既有 promoted/idempotent/reason/op_id/node_id/source_node_ids/"
                        "edge_type/edges_written 等，并新增 additive edge_ids/p_links/ignored_reference_ids/links_reason/node_created/node_reused。"
                        "保存、写后钩子、后台任务或定期反思不会自动触发；快照式记录固定源卡集不追新引用；默认 related、none 关闭连接边。"
                    ),
                }
            )
        elif name == "log_search":
            entries.append(
                {
                    "name": name,
                    "disposition": "added-in-v5.1(new-read-only-tool)",
                    "note": "v5.1 新增只读工具（registration=always）：双层统一查询 source_layer=all|memory|log、query/top_k/include_content；不签发 query_id、不写曝光、不触发 P 连边/抽词回写；capture.log_layer=false 时显式 degraded/degraded_reasons=['log_layer_disabled'] 而非隐藏或报错。",
                }
            )
        elif name in _V5_1_ADDITIVE_NOTES:
            entries.append(
                {
                    "name": name,
                    "disposition": "retained+additive(v5.1)",
                    "note": _V5_1_ADDITIVE_NOTES[name],
                }
            )
        elif name in canonical_old:
            if name == "query_memory":
                disposition = "retained+additive"
                note = "入参加 include_content/feedback；出参加 query_id（必返）、message/message_code（仅无命中）、scene_id/retrieval/pending_feedback/feedback_receipt/recall_id；matches 项加 node_id/hit_sources/simple_tier/reference_pointers/has_body/has_reference_text，hit_channels 枚举 additive 扩为 keyword/semantic（旧 vec/fts/graph 保留）。"
            elif name == "read_memory":
                disposition = "retained+additive"
                note = "入参加 node_id/query_id/pointer（旧 card_id 仍可用，required 放宽为 card_id|node_id anyOf）；出参加 node_id/revision/retrieval_tier/query_id/reference_text/reference_pointers/original_index_refs/user_original_dialogue_background/pending_feedback，旧 content:string/status/source_refs 等保持不变。"
            elif name == "list_memory":
                disposition = "retained+additive+description-semantic-fix"
                note = "工具名不变；additive：不传 limit 时默认最多展开 chat.list.preview_items 条（M2 参数，默认 8，范围 1..50），默认 preview 条目 content 为短摘要（按 search.snippet.head_chars/tail_chars 截取，不堆长正文），新增 remaining/has_more 与 page.limit 生效值（total 保留）；显式 limit 仍 1..200 分页并保持原完整正文；详情按 id 调 read_memory。并保持 AR-RECALL-02 缺省语义：不传 status 时只返回未归档节点（排除 archived），显式 status=archived 才列出归档，显式 active 等按契约保持；摘要/status/items/content/page 描述同步更新。"
            elif name == "save_memory":
                disposition = "retained+additive"
                note = "additive 合法来源表达：input source 枚举扩为 hook_capture/model_save/user_direct/user_confirmed/agent_inferred（旧值兼容；user_direct→source_kind=user，user_confirmed→source_kind=user_confirmed 且须 evidence 含 user_confirmed: 事件证据，agent_inferred/model_save→source_kind=agent，hook_capture 保留）；新增 evidence 证据数组声明；output source 枚举同步扩展。默认 inject.source_allow 不放宽，按 INJ-05 分类：默认注入仅 user_direct/user_confirmed，agent_inferred 不自动注入但主动查询可见。"
            elif name == "memory_status":
                disposition = "retained+additive"
                note = "additive：output 增加 model（模型状态/下载进度/auto_download，引擎装配模型管理器时下发）与 network_notice（首次运行联网例外说明，首次 memory_status 调用呈现一次后不再下发）；工具名/入参不变。模型下载控制经 dsh-knowu-access model status|retry|auto-download on|off（CT-2 additive 内部路由），不新增 MCP 工具、不改稳定核心常驻文本。"
            else:
                disposition = "retained"
                note = "名称、入参、出参保持；仅描述补「何时该用/何时不该用」。"
            entries.append({"name": name, "disposition": disposition, "note": note})
        elif name in aliases:
            entries.append(
                {
                    "name": name,
                    "disposition": "added-to-snapshot(legacy-alias)",
                    "note": f"旧版运行时已有的兼容别名（alias_of={aliases[name]}），CT-1 v1.1 未收录；v5 快照补录 alias_of/tier/deprecated=true，运行时保持可调用并路由到规范工具。",
                }
            )
        elif name in maintenance:
            entries.append(
                {
                    "name": name,
                    "disposition": "added-to-snapshot(legacy-maintenance)",
                    "note": "旧版运行时已有的维护工具，CT-1 v1.1 未收录；v5 快照补录，schema 保持既有定义；apply/rollback/merge/split 归危险分级默认拒绝。",
                }
            )
        elif name == feedback_name:
            entries.append(
                {
                    "name": name,
                    "disposition": "added-to-snapshot(conditional-default-on)+security-tightening",
                    "note": "旧版条件注册（edge.evo_feedback_tool_enabled 默认 false）；v5 改为默认注册（condition=mcp.tools.memory_feedback.enabled 默认 true）。schema 变更：scene_id 由可选提升为必填（security-tightening，非 additive）；rcpt 与新增 query_id 至少其一；used/unused/rejected 节点 id 数组（maxItems 取反馈参数）；effect/evidence/confidence/reason/session_id 保留；新增 idempotency_key；输出新增 idempotent_replay。服务端新增曝光归因、限速、幂等、证据账本，不直接改节点正文/场景绑定/边权。",
                }
            )
    additive_delta = [
        {
            "id": "CT1-D-01",
            "kind": "snapshot-coverage",
            "change": "CT-1 v1.1 只含 29 个规范名工具；v5 冻结快照保留全部 41 个既有工具名（29 规范 + 5 旧 scene 别名 + 6 维护工具 + memory_feedback），并新增 2 个规范名（archive_memory、restore_memory；旧名 delete_memory、restore_card 作为 deprecated 别名保留），带 tier/registration/condition/alias_of/deprecated 元数据。",
        },
        {
            "id": "CT1-D-02",
            "kind": "additive-input-output",
            "tool": "query_memory",
            "change": "入参加 include_content（默认 false）与反馈对象 feedback；出参加 query_id（所有响应必返）、scene_id、recall_id、retrieval、pending_feedback、feedback_receipt；empty=true 时追加 message=未找到匹配记忆、message_code=no_matching_memory（命中时不返回这两个字段）；matches 项加 node_id/hit_sources/simple_tier/reference_pointers/has_body/has_reference_text。",
        },
        {
            "id": "CT1-D-03",
            "kind": "additive-input-output",
            "tool": "read_memory",
            "change": "入参加 node_id/query_id/pointer，required 由 card_id 放宽为 card_id|node_id anyOf；出参加 node_id/revision/retrieval_tier/query_id/reference_text/reference_pointers/original_index_refs/user_original_dialogue_background/pending_feedback。旧 content 仍为 string（正文）；完整档参考原文以 additive 字段返回，不改旧字段类型。",
        },
        {
            "id": "CT1-D-04",
            "kind": "contract-driven-semantic-note",
            "tool": "query_memory",
            "change": "按 RR-FLOW-10，matches[].content 默认返回简单档预览文本（仍为 string），include_content=true 时返回完整正文；旧键名/类型保留。此项为检索契约要求的语义调整，非工具改名。",
        },
        {
            "id": "CT1-D-05",
            "kind": "registration-change+security-tightening",
            "tool": "memory_feedback",
            "change": "默认注册（kill switch mcp.tools.memory_feedback.enabled 默认 true）；场景由可信调用上下文自动识别，scene_id/project_id 为已弃用可选兼容覆盖（匹配才接受，不匹配 E_SCENE_MISMATCH）；rcpt/query_id anyOf；idempotency_key 新增；输出新增 idempotent_replay；错误码沿用附录 C.1（feedback_scene_required/feedback_ids_required/feedback_ids_too_many/feedback_unattributed/feedback_receipt_mismatch/feedback_rate_limited/feedback_failed 等）。",
        },
        {
            "id": "CT1-D-06",
            "kind": "descriptions-and-same-source",
            "change": "全部工具描述补「何时该用/何时不该用」；危险工具补确认边界；query_memory/read_memory/save_memory/update_memory/memory_status/list_scenes 引用稳定核心 triggers/tools/source-privacy 段，memory_feedback 引用 feedback 段（来自 CT-3 spec/ct03_prompt_block.json，经 generate_mcp_catalog 生成同源模块并留哈希）。",
        },
        {
            "id": "CT1-D-07",
            "kind": "governance",
            "change": "三分级：read-only 默认开放；controlled-write 默认开放且 schema 校验；dangerous 工具服务端默认拒绝（confirmation_required/forbidden，零状态变更），仅服务端授权维护会话可执行；archive_memory（含旧别名 delete_memory）按自身 preview/confirm/用户确认流程执行。旧别名 tier 继承规范工具。",
        },
        {
            "id": "CT1-D-08",
            "kind": "additive-input-output",
            "tool": "save_memory, update_memory",
            "change": "按写入门禁契约登记 additive 传输字段：入参加 duplicate_decision{action,candidate_card_id,reason?,evidence?}（显式三选一；merge 在 V1 被拒）；出参加 node_id/decision/stage_reached/findings/warnings/duplicate_candidates/requires_choice/allowed_actions/chosen_action/existing_node_id/audit（与 WriteGateReceipt 同义，旧输出字段保留）。错误映射：E_CARD_GATE_BLOCKED / E_CHANNEL_EVIDENCE_REQUIRED → invalid_argument 且 details.engine_code 携带引擎码；E_GATE_UNAVAILABLE → internal_error + engine_code。",
        },
        {
            "id": "CT1-D-09",
            "kind": "contract-alignment-semantics-description",
            "tool": "list_memory",
            "change": "按 AR-RECALL-02 与 E08-C5 约定（2026-12-30）：list_memory 缺省（不传 status）只返回未归档节点（active/superseded/proposed/rejected，排除 archived）；显式 status=archived 才列出归档节点；显式 status=active 等按契约保持；默认视图的 total 与分页在排除归档后的集合上计算。工具名、入参/出参 schema 字段不变，仅 status/items 描述与工具摘要/何时该用同步更正；属描述纠偏与缺省语义对齐 v5 归档契约，不是新增/改名/删除工具。",
        },
        {
            "id": "CT1-D-10",
            "kind": "additive-input-output",
            "tool": "list_memory",
            "change": "limit 缺省语义变为 preview 折叠——未显式传 limit 时默认最多展开 chat.list.preview_items 条（M2 参数，默认 8，范围 1..50），items[].content 改为短摘要（按 search.snippet.head_chars/tail_chars 截取），新增输出 remaining/has_more 与 page.limit 生效值（total 保留）；显式 limit 仍按 1..200 分页并保持原完整正文；详情按 id 调 read_memory 钻取。旧字段 items/total/page/items[].card_id/content/status 等保留。",
        },
        {
            "id": "CT1-D-11",
            "kind": "schema-doc-completion",
            "tool": "delete_memory",
            "change": "additive 描述补全，运行时行为不变：input schema 补齐 handler 已支持的可选确认流入参 preview/confirm/confirm_token/confirmed_by（boolean/string）及描述；摘要/确认边界同步注明 V1 语义=归档（可恢复、非物理删除），默认拒绝，先 preview=true 获取一次性 confirm_token，再由用户本人携带 confirm=true、confirm_token、confirmed_by=user:<id> 执行。（2026-12-30 工具命名纠偏起规范名改为 archive_memory，delete_memory 为 deprecated 别名，见 CT1-D-18）",
        },
        {
            "id": "CT1-D-12",
            "kind": "additive-input-output",
            "tool": "save_memory",
            "change": "input source 枚举 additive 扩展为 hook_capture|model_save|user_direct|user_confirmed|agent_inferred（旧值兼容）；新增 source→source_kind 映射（user_direct→user、user_confirmed→user_confirmed、agent_inferred/model_save→agent、hook_capture 保留）；user_confirmed 必须携带 evidence 中 {kind:\"event\", event_id:\"user_confirmed:<确认事件 id>\"} 用户确认证据，否则 invalid_argument 零状态变更（不得以 agent 自述当作用户确认；user_direct 缺 source_ref/evidence 由写入闸门拒绝）；新增 evidence 输入数组声明；output source 枚举 additive 扩展同 5 值。默认 inject.source_allow 保持 [user_direct,user_confirmed]，agent_inferred 不自动注入但主动查询可见并带 source_category。",
        },
        {
            "id": "CT1-D-13",
            "kind": "additive-output",
            "tool": "memory_status",
            "change": "output additive 增加 model（state/warmup/model_ready/auto_download/verified_files/total_files/bytes_verified/bytes_total/downloaded_bytes/reason_code/reason_message/retryable/model_id/revision/precision/dim/updated_at）与 network_notice（{notice_id, first_time, text}，首次运行联网例外说明仅首次 memory_status 呈现一次）；工具名/入参/必填输出不变。首次提示由引擎启动调用 ModelManager.show_network_exception_notice() 触发并由 memory_status 呈现一次；模型进度查看/手动重试/关闭开启自动下载经 dsh-knowu-access model ...（CT-2 additive 内部路由），不新增 MCP 工具、不改稳定核心常驻文本、不新增 M2 参数键。",
        },
        {
            "id": "CT1-D-14",
            "kind": "schema-semantic-alignment",
            "tool": "save_memory, update_memory, list_memory, memory_status, label_submit",
            "change": "按 KU-PRD-C-6004 / KU-PRD-C-5718 / KU-PRD-C-5883 对齐内容标签 type 工具契约（v5.0.0）：save_memory/update_memory/list_memory/label_submit 的 type 改为可选自由字符串（移除固定分类 enum 与类别白名单；空值合法，旧版固定分类字符串自然兼容；标签不参与检索打分/权重）；update_memory 新增可选 type（空串=清空为未分类）；list_memory 支持 type 精确筛选（空串或「未分类」筛选未分类节点；未知标签返回空列表与 total=0）并新增输出 counts_by_type（与列表同一快照、排除 type 筛选的分面计数，空值归「未分类」）与 items[].type；memory_status 实现输出 type_counts（活跃知识节点动态键计数，空值归「未分类」，各键之和=card_count）。",
        },
        {
            "id": "CT1-D-15",
            "kind": "semantic-alignment+additive",
            "tool": "update_memory, query_memory, save_memory",
            "change": "按 KU-PRD-C-6002 对齐记忆更新语义（v5.0.0）：update_memory 明确为原地修订（节点 id 不变、仅替换当前字段、不建新节点/不建替代边/不归档）；input 新增可选 expected_revision（乐观并发，不一致返回 invalid_argument + details.engine_code=E_NODE_REVISION_CONFLICT + details.actual_revision，不覆盖），output 新增 revision（必返）与 changed（false=幂等无变化，revision 不递增、审计不追加）；无变化/失败不加 revision；默认旧正文不保留（审计只追加 op_id/actor/at/before-after sha256/revision/changed_fields），参数 update.keep_previous_body=false 默认关，开启时旧正文仅写只追加审计日志（previous_body/previous_body_scope=audit_only，检索/注入不可见）；save_memory output 增 revision；update 路径收到 duplicate_decision.action=supersede 明确拒绝并引导 save_memory 新建节点走替代边；query_memory 实现 include_superseded：默认 false 只回 active 且排除被 active supersede 边标记的旧节点，true 时按普通关键词/语义检索纳入旧节点（不含沿替代边链式检索，归 v5.1.0）。",
        },
        {
            "id": "CT1-D-16",
            "kind": "semantic-alignment+default-change",
            "tool": "query_memory",
            "change": "按 KU-PRD-C-6003 / KU-PRD-C-5693 / KU-PRD-C-5921 统一检索默认值与范围（v5.0.0）：result top_k 默认由 10 改为 30（注册表 search.result.top_k），显式正整数 top_k 覆盖默认（不再被默认值截断/暗降；超过可配置安全上限 search.result.max_top_k 默认 500 时明确 invalid_argument，不静默截断）；检索元数据新增 result_top_k/candidate_top_k 字段并保留 top_k=effective（result 与 candidate 分离，candidate 用注册表 search.candidate.top_k 默认 30）；默认 include_content=false 时 content 为简单档简短预览（按 search.snippet.head_chars/tail_chars 首尾截取；正文≤head+tail 时预览即全文，不保证不下发全文），不默认强制下发完整正文；自动注入块严格不含正文；融合排序后截断、不补位；空结果明确 empty=true + message_code=no_matching_memory；v5.0.0 只交付关键词+语义两路节点召回与按 id 钻取，时间/结构/相关/替代边链式检索归 v5.1.0（不新增实现、工具描述不宣称已交付，hit_channels 旧值仅兼容保留）。",
        },
        {
            "id": "CT1-D-17",
            "kind": "additive-input-output+dynamic-description",
            "tool": "save_memory",
            "change": "按 KU-PRD-C-6000 新增可选入参 confidence(0..1) 与 note_scope(preferences|rules|facts|decisions|pitfalls|task_context|feedback)：仅 agent 主动写入（source=agent_inferred/model_save）受 note_taking.enabled/trigger_mode/scope/min_confidence/require_source/max_writes_per_turn/max_writes_per_session 参数门禁与限流；用户明示保存（user_direct/user_confirmed）不受主动开关/限流限制，常见凭据/密钥按模式尽力检测并拒绝（非完整 DLP，后续按 S-03/S-05 校准）。save_memory 描述改为 PRD 6000 广口径并指向动态规则段；MCP server instructions 按 M2 note_taking.* 参数在每次 initialize 时动态渲染规则段（enabled=false 时不注入），工具集与既有 schema 字段保持兼容。",
        },
        {
            "id": "CT1-D-18",
            "kind": "naming-correction+alias-preserving",
            "tool": "archive_memory, restore_memory",
            "change": "按用户 2026-12-30 要求纠正工具名实不符：delete_memory 实际执行可恢复归档（置 archived、非物理删除，且需 preview→一次性 confirm_token→confirmed_by=user:<id> 的用户确认流程；该字段为模型声明，不是宿主认证），规范名改为 archive_memory（tier=dangerous，确认流程与行为不变），旧名 delete_memory 保留为 alias_of=archive_memory 的 deprecated 兼容别名；restore_card 规范名改为 restore_memory（tier=controlled-write，行为不变），旧名 restore_card 保留为 alias_of=restore_memory 的 deprecated 兼容别名。描述/错误文案/返回同步如实表达归档与恢复：archive_memory 预览/执行返回 archived 布尔主字段，deleted 仅作旧调用方 deprecated 兼容字段且恒等于 archived；旧别名调用成功时返回 deprecation={deprecated,tool,replaced_by,message}。既有 41 个旧工具名全部保留可用（零删除），新增 2 个规范名；未改其他工具语义。",
        },
        {
            "id": "CT1-D-19",
            "kind": "schema-length-alignment+description-cleanup",
            "tool": "save_memory, update_memory, label_submit",
            "change": "按 KU-PRD-C-5682 / KU-PRD-C-5710 统一长度口径：节点标题建议 ≤16 字（软限，不校验）、硬上限 32 字（schema maxLength=32，超过拒绝）；节点正文硬上限 500 字（schema maxLength=500，超过拒绝）。update_memory 的 input schema 补齐 handler 已支持的 title（maxLength=32）与 source_ref 可选字段。工具描述统一用「节点/场景」术语并清除旧版术语，settings_list 不再写死设置项数量；未接线占位工具在摘要标注「v5.0.0 未接线占位」。不改变工具集合、不改写业务行为。",
        },
        {
            "id": "CT1-D-20",
            "kind": "scene-schema-alignment+description-cleanup",
            "tool": "save_memory, query_memory, list_memory, update_memory, memory_status, memory_feedback 等场景相关工具",
            "change": "按 KU-PRD-C-6001 / KU-PRD-C-5825 / KU-PRD-C-5805 统一场景契约：scene_id/project_id 均为已弃用可选兼容覆盖（不再必填；新调用无需传入），场景由可信调用上下文按规范化工作区绝对路径自动识别与创建；不匹配返回 E_SCENE_MISMATCH；工具描述与稳定核心删除 list_scenes 作为场景前置的旧指引。list_memory 支持 type 精确筛选与 counts_by_type；memory_status 返回动态 type_counts。",
        },
        {
            "id": "CT1-D-21",
            "kind": "description-accuracy+terminology-cleanup",
            "tool": "query_memory, read_memory, list_memory, add_relation, clear_memory, delete_scene, maintenance_preview 等",
            "change": "按 KU-PRD-C-6003 / KU-PRD-C-5753 与实现 m1_memory_core/retrieval/text.py::render_preview 写实：query_memory 默认 include_content=false 时 matches[].content 为简单档简短预览（search.snippet.head_chars/tail_chars 首尾截取，默认 80+80=160 码点），正文长度≤head+tail 时预览即全文，不保证不下发全文；不默认强制下发完整正文，自动注入块严格只含标题/短标识/来源类别与 rcpt、不含正文或摘要。清理工具描述残留 v4「卡」式旧称（统一改为节点/记忆等 v5 用语），不改工具名/行为，未接线占位仍标注。",
        },
        {
            "id": "CT1-D-22",
            "kind": "exposure-hardening",
            "tool": "22 个未接线占位工具",
            "change": "按开源可用性评估 U-04：22 个 v5.0.0 未接线占位工具改为 conditional（condition=mcp.tools.unwired.enabled，默认 false），默认 tools/list 不再向模型暴露必错的占位（默认 21 个可调用工具面）；名称/契约保留，调试或兼容时把 mcp.tools.unwired.enabled 设为 true 可重新发现（调用仍返回未接入）。不删除工具名、不改变已接线工具行为。",
        },
        {
            "id": "CT1-D-23",
            "kind": "trust-boundary-wording",
            "tool": "save_memory, archive_memory, settings_set, settings_confirm",
            "change": "按开源安全评估 S-03/S-05 校准工具描述：source=user_direct/user_confirmed、confirmed_by、user_confirmed 事件证据都是模型调用时可声明的语义字段/流程字段，不是宿主密码学验证；危险操作保留 preview+一次性 token+调用者确认步骤，但调用者可能是模型；凭据检测按常见模式尽力拦截，不是完整 DLP；实际用户确认依赖宿主对话。不改变入参/出参 schema 与既有门禁行为。",
        },
        {
            "id": "CT1-D-24",
            "kind": "v5.1-tool-surface+wiring",
            "tool": "log_search + 10 个 v5.1 接线占位工具",
            "change": "v5.1 工具面：新增只读 log_search；consolidate/label_pending/label_submit/label_confirm/maintenance_preview/maintenance_apply/maintenance_rollback/memory_merge/memory_split/memory_duplicate_check 由占位改为 registration=always、condition=null 并重写 schema/描述；未接线占位 22→12（仍由 mcp.tools.unwired.enabled=false 默认隐藏）；默认 tools/list 21→32、全目录 43→44。",
        },
        {
            "id": "CT1-D-25",
            "kind": "breaking-new-contract",
            "tool": "memory_merge, memory_split",
            "change": "v5.1 新契约（CT1-BC-01）：旧占位字段 keep_card_id/merge_card_ids/merged_content/merged_title/token/dry_run/source_card_id 移除且 invalid_argument 拒绝（旧占位从未接线、只会返回尚未接入）；新 schema/回执/确认流见各工具条目。除此显式例外，既有已接线工具继续 additive-only。",
        },
        {
            "id": "CT1-D-26",
            "kind": "v5.1-additive-input-output",
            "tool": "query_memory",
            "change": "v5.1 additive：入参 include_low_weight；retrieval 增 modes_used/degraded_level(L0-L3)/assoc/scene_routing/seed_routing/query_opt/supersede_search_enabled/truncated/term_writeback/strongest_path_links；matches 增 source_layer/score_components/supersede_hops/supersede_path/structural_paths，hit_channels 枚举扩为 keyword/semantic/structural/related/supersede；顶层 low_weight_edges/hierarchy_summaries；生产 query_memory 装配多路种子（keyword/semantic/alias 独立超时）、RelatedExpansionAdapter（阻尼/L0-L3）、T10 抽词端口与 5754 原文 P 端口；旧字段/类型保持。",
        },
        {
            "id": "CT1-D-27",
            "kind": "v5.1-additive-input-output",
            "tool": "memory_feedback",
            "change": "v5.1 additive：输入 tier(T1..T7)/tier_direction(+/-)，与 effect 至少一个（只传 tier 按 tier 默认 effect）；输出 tier/tier_direction/ledger_event_id/applied_edges[{edge_id,channel,direction,magnitude,before,after}]/correction_required/supersede_candidate_node_ids/warnings/forgetting；observe_only 恒 false；生产路径 write.apply_feedback 使用 ForgettingService（T1–T7 + 同事务静默归零/恢复），账本先行与持久幂等。",
        },
        {
            "id": "CT1-D-28",
            "kind": "v5.1-additive+semantic-fix",
            "tool": "memory_status, list_memory, save_memory, update_memory, read_memory",
            "change": "v5.1：memory_status 统计口径修正并 additive anchor_count/superseded_count/archived_count/edge_count/edge_states/candidate_count/g_t/feedback_stats（card_count+anchor_count=active_total）；list_memory effective 状态过滤；save_memory write_state=proposed 真实候选回执与 duplicate_decision merge 第二段确认/回执、keep_title、supersede 写操作记录；update_memory 明确拒绝任何 duplicate_decision；read_memory 输出 provenance/reference_readback_status/term_writeback additive。",
        },
        {
            "id": "CT1-D-29",
            "kind": "v5.1-maintenance-enum+errors",
            "tool": "maintenance_preview, maintenance_apply, maintenance_rollback",
            "change": "v5.1：维护三工具 op 显式 12 值枚举（anchors/duplicates/types/coretrieval/structural/zombie_edges/duplicate_review/evo/retitle/archive/rollback/history_backfill）；preview→一次性 token→apply；rollback(apply_changes=false dry-run)；真实处理器：duplicate_review/duplicates/relational rollback/history_backfill/structural；工具错误映射 confirmation_required/confirm_token_invalid/confirmation_conflict/invalid_argument。",
        },
        {
            "id": "CT1-D-30",
            "kind": "v5.1.2-new-controlled-write-tool",
            "tool": "promote_concept",
            "change": "v5.1.2 新增概念升格唯一显式受控写工具（always、tier=controlled-write、input additionalProperties=false）：入参仅 name 必填非空 + referenced_node_ids 可选非空字符串数组，不暴露 scene_id/caller/host；scene 由 MCP/引擎可信上下文注入；output 登记既有 promoted/idempotent/reason/op_id/action/node_id/target_node_ids/source_node_ids/edge_type/edges_written/ref_count/min_refs/scene_id/name/normalized_name 及 additive edge_ids/p_links/ignored_reference_ids/links_reason/node_created/node_reused。保存/后台不自动触发，快照源集不追新，默认 related、none 关闭，旧 none 记录仅在显式 re-promote 时按记录源集补边一次。",
        },
        {
            "id": "CT1-D-31",
            "kind": "v5.1.2-additive-observability",
            "tool": "log_search, settings_get, settings_list, settings_set, settings_confirm, settings_reset, query_memory, memory_feedback",
            "change": "v5.1.2 additive：log_search 结果项补 source_layer_label/ref_id/readback_status 等，retrieval.log_layer 补 reason/disabled_cause/source_layer_label，无 host reader 时默认 fail-closed 为 host_reader_unavailable(capture_state_missing)；settings_get/item 补 deprecated/deprecated_message/replacement，settings_list 隐藏已退役 capture.log_layer，settings_set/confirm/reset 对退役键返回 SETTINGS_KEY_DEPRECATED（零写入、不签发/消费 token）；read_memory 保持不变；query_memory.retrieval.assoc.residual 仅最终 L0/B 为数值、其余 null；query_memory.feedback_receipt 与 memory_feedback 响应内联新增 channel_deltas[].weight_before/weight_after/weight_cap/weight_saturated/weight_delta 与 not_effective_reasons（仅响应内联，不写 feedback_events/JSONL 账本/镜像/回放，重复幂等回执不伪造）。",
        },
        {
            "id": "CT1-D-32",
            "kind": "v5.1.2-diagnostics-additive+compat-disclosure",
            "tool": "save_memory, update_memory",
            "change": "v5.1.2 写门禁错误 details 增 issues[]（每项 code/path，必要处 index/allowed/expected/message）/sub_reason（首因 code）/field，保留 E_CARD_GATE_BLOCKED、reason_code、findings/field；message 指首因具体文案；显式非数组 evidence 由 evidence_missing 改归 evidence_invalid(not_an_array)（兼容披露），仅 evidence 键完全缺省时由 source_ref/source_refs 生成 citation；显式非法 evidence/duplicate_decision 原样进入 gate，非法 duplicate_decision 子因含 decision_not_object/unknown_fields/action_missing_or_invalid/candidate_missing_or_not_in_receipt/evidence_not_array/evidence_item_invalid/reason_not_string/keep_title_invalid/confirm_flag_not_boolean/confirm_token_invalid/confirmed_by_not_string；真实 /mcp 传输层保持严格 input schema，类型/未知字段在 handler 前以 invalid_argument（details 仅 path）拒绝，不产出 gate 级 issues。",
        },
    ]
    instructions = catalog.instructions()
    snapshot = {
        "schema": "knowu-v5-ct01-engine-mcp-tools/1",
        "contract_id": "CT-1",
        "contract_version": CONTRACT_VERSION,
        "freeze_version": FREEZE_VERSION,
        "status": "FROZEN",
        "freeze_date": "2027-01-01",
        "release": "v5.1.0",
        "source": {
            "kind": "runtime_tool_catalog",
            "tool_specs": "m4_channels_hosts/mcp/tool_specs.json",
            "tool_specs_sha256": _sha256_file(ROOT / "m4_channels_hosts" / "mcp" / "tool_specs.json"),
            "registry_sha256": _sha256_file(ROOT / "m4_channels_hosts" / "mcp" / "registry.py"),
            "legacy_baseline": "spec/runtime-interface.appendix.json (mcp.baseline, read-only inventory)",
        },
        "governance": {
            "additive_only": True,
            "existing_tool_names_zero_loss": True,
            "count_assertions_forbidden": True,
            "runtime_equality": "tools/list == snapshot (always + conditional evaluated from external params; no unregistered runtime tool)",
            "dangerous_default_deny": True,
            "same_source_stable_core": {
                "stable_core_id": STABLE_CORE_ID,
                "stable_core_version": STABLE_CORE_VERSION,
                "ct03_source_sha256": SOURCE_CT03_SHA256,
                "stable_core_render_sha256": STABLE_CORE_RENDER_SHA256,
                "instructions_sha256": _sha256_text(instructions),
            },
        },
        "condition_parameters": {
            "mcp.tools.memory_feedback.enabled": True,
            "mcp.tools.unwired.enabled": False,
        },
        "tools": tools,
        "breaking_changes": [
            {
                "id": "CT1-BC-01",
                "tools": ["memory_merge", "memory_split"],
                "summary": "v5.1 将从未接线的 memory_merge/memory_split 占位直接替换为新契约（旧占位字段移除且拒绝）；其余既有已接线工具保持 additive-only。",
            }
        ],
        "additive_delta": additive_delta,
        "changelog": {
            "from": "CT-1 v1.1 (2026-11-16, 29 canonical tool names; sha256 f6629d1b...)",
            "to": FREEZE_VERSION,
            "previous_snapshot_preserved_readonly": True,
            "renamed": [
                {
                    "from": "delete_memory",
                    "to": "archive_memory",
                    "disposition": "alias-preserving",
                    "note": "旧名仍可调用（deprecated 别名，alias_of=archive_memory）；规范名如实表达归档而非删除。",
                },
                {
                    "from": "restore_card",
                    "to": "restore_memory",
                    "disposition": "alias-preserving",
                    "note": "旧名仍可调用（deprecated 别名，alias_of=restore_memory）；规范名统一为 restore_memory。",
                },
            ],
            "removed": [],
            "entries": entries,
        },
    }
    return snapshot


def build_ct2_snapshot() -> dict[str, Any]:
    params = ParameterStore()
    dispatcher_stub = _make_dispatcher_stub(params)
    route_temp = ROOT / "spec" / ".ct2-route-probe-token"
    application = build_http_application(
        dispatcher=dispatcher_stub,
        status=RuntimeStatus(),
        token_store=InternalTokenStore(route_temp),
    )
    runtime_routes = application.route_table()
    descriptor_by_key = {(item["method"], item["path"]): item for item in CT2_ROUTE_DESCRIPTORS}
    routes: list[dict[str, Any]] = []
    for runtime_route in runtime_routes:
        key = (runtime_route["method"], runtime_route["path"])
        descriptor = descriptor_by_key.get(key)
        if descriptor is None:
            raise RuntimeError(f"route {key} has no CT-2 descriptor")
        if descriptor["auth"] != runtime_route["auth"] or descriptor["tier"] != runtime_route["tier"]:
            raise RuntimeError(f"route {key} descriptor disagrees with runtime table")
        routes.append(
            {
                "method": runtime_route["method"],
                "path": runtime_route["path"],
                "prefix": "/internal" if runtime_route["path"].startswith("/internal/") else "",
                "auth": runtime_route["auth"],
                "tier": runtime_route["tier"],
                "request": descriptor["request"],
                "response": descriptor["response"],
                "errors": descriptor["errors"],
                "semantics": descriptor["semantics"],
            }
        )
    appendix = json.loads(APPENDIX_PATH.read_text(encoding="utf-8"))
    old_routes = list(appendix["internal_http"]["current_source_routes"])
    old_snapshot_routes = [item["path"] for item in appendix["internal_http"]["ct2_snapshot_routes"]]
    retained = {route["path"] for route in routes if route["path"].startswith("/internal/")}
    legacy_retained = {"/internal/retrieval/query", "/internal/feedback/record"}
    not_brought: list[dict[str, str]] = []
    for path in old_routes:
        if path in retained:
            continue
        destination = _OLD_ROUTE_DESTINATIONS.get(path)
        if destination is None:
            raise RuntimeError(f"old route {path} lacks a recorded destination")
        not_brought.append(
            {
                "method": "POST",
                "path": path,
                "disposition": "not_brought_forward_v5",
                "in_ct2_v11_snapshot": "yes" if path in old_snapshot_routes else "no",
                "destination": destination,
            }
        )
    missing_from_current = [path for path in old_snapshot_routes if path not in old_routes]
    if missing_from_current:
        raise RuntimeError(f"appendix inconsistency: v1.1 routes absent from current list {missing_from_current}")
    snapshot = {
        "schema": "knowu-v5-ct02-internal-http/1",
        "contract_id": "CT-2",
        "contract_version": CONTRACT_VERSION,
        "freeze_version": FREEZE_VERSION,
        "status": "FROZEN",
        "freeze_date": "2027-01-01",
        "release": "v5.1.0",
        "source": {
            "kind": "runtime_route_table",
            "route_table": "m4_channels_hosts.http.HttpApplication.route_table",
            "route_table_sha256": _sha256_text(json.dumps(runtime_routes, sort_keys=True, ensure_ascii=False)),
            "legacy_baseline": "spec/runtime-interface.appendix.json (internal_http)",
        },
        "bind_host": "127.0.0.1",
        "public_exceptions": [
            {"method": "GET", "path": "/health", "purpose": "只读健康探测（端口发现/自检）；仅回环可达"},
            {"method": "POST", "path": "/mcp", "purpose": "MCP 协议传输端点；属 MCP 通道，不是内部业务路由；仅回环"},
        ],
        "auth": {
            "header": "x-knowu-internal",
            "token_external": True,
            "token_file": "paths.internal_token_file (default {data_root}/internal_token)",
            "token_generation": "first run: secrets.token_urlsafe(32) (256-bit), owner-only permissions (0600 best effort), atomic replace",
            "legacy_literal_1_default_allowed": False,
            "missing_status": 401,
            "missing_code": "internal_auth_missing",
            "invalid_status": 401,
            "invalid_code": "internal_auth_invalid",
            "non_loopback_status": 403,
            "non_loopback_code": "non_loopback_peer",
            "constant_time_compare": True,
            "token_never_logged_or_returned": True,
        },
        "error_shape": {"ok": False, "error": {"code": "snake_case", "message": "可操作说明", "details": "optional object"}},
        "http_status_codes": [400, 401, 403, 404, 405, 409, 413, 429, 500, 503],
        "routes": routes,
        "additive_delta": [
            {
                "id": "CT2-D-01",
                "kind": "route-retained",
                "paths": ["/internal/retrieval/query", "/internal/feedback/record"],
                "change": "两条旧路由保留 POST 方法+路径不变，语义委托同一 MCP query/feedback 管线；成功信封 {ok:true,data:...}；错误走 H-05。",
            },
            {
                "id": "CT2-D-02",
                "kind": "route-added",
                "path": "/internal/status",
                "method": "POST",
                "change": "additive 新增只读内部状态路由（health 字段 + checked_at）；不返回记忆内容/token/路径。",
            },
            {
                "id": "CT2-D-03",
                "kind": "auth-external-token",
                "change": "x-knowu-internal 值由旧源码固定字面 1 改为外置随机 token 文件（{data_root}/internal_token）；401/403 语义按 H-02；token 不入日志/响应/URL query。",
            },
            {
                "id": "CT2-D-04",
                "kind": "health-additive",
                "path": "/health",
                "change": "保留 status/model_ready/warmup/embedder/port；additive engine_state/protocol_version；model_ready 仅当 warmup==ready 为 true；status 仅表示服务存活。",
            },
            {
                "id": "CT2-D-05",
                "kind": "scope",
                "change": "CT-2 v1.1 33 条与旧源码 43 条中，V1 只带入 2 条旧路由；其余 41 条逐条在 changelog.not_brought_forward 记录去向，不静默丢失。",
            },
            {
                "id": "CT2-D-06",
                "kind": "route-added",
                "paths": ["/internal/model/status", "/internal/model/retry", "/internal/model/auto-download"],
                "change": "additive 模型控制路由（均 POST、auth=internal、回环+外置内部 token，沿用 CT-2 internal 路由 POST 约定）：POST /internal/model/status 只读返回模型下载进度/自动下载开关/联网说明；POST /internal/model/retry 手动触发/重试下载（manual=True，关闭自动下载时仍可手动重试）；POST /internal/model/auto-download {enabled:boolean} 持久化自动下载偏好（ModelManager preferences.json；关闭仅影响后续自动触发，不影响已就绪推理，未就绪时关键词检索可用）。不返回记忆内容/token/路径；不新增 MCP 工具、不新增 M2 参数键。",
            },
            {
                "id": "CT2-D-07",
                "kind": "auth-hardening",
                "path": "/mcp",
                "change": "按开源安全评估 S-02：/mcp 的 initialize/tools/list/ping 保持匿名可发现，但 tools/call 必须携带有效的 x-knowu-internal 内部适配器 token（缺失 401 internal_auth_missing，错误 401 internal_auth_invalid）；settings_* 等非场景工具另需 x-knowu-caller-context 提供可信宿主调用上下文，否则工具结果为 E_SCENE_UNRESOLVED。插件工具桥、stdio 代理与自检均自动读取同一 token 文件；普通场景工具链路不变。",
            },
        {
            "id": "CT2-D-08",
                "kind": "health-additive+semantics",
                "path": "/health",
            "change": "按 U-12/U-06：engine_state 与模型 warmup 解耦——回环 HTTP 服务开始监听即 running（RuntimeServer.start 设置），模型 warming/ready/failed 仅由 warmup/model_ready 表达，set_warmup 不再改写 engine_state；停止服务时 engine_state=stopped。additive 增加 pid（引擎进程号，仅用于与 engine-runtime.json 做 stop/status 身份校验）；不返回 token/path/user config。",
        },
        {
            "id": "CT2-D-09",
            "kind": "v5.1-additive-response-fields",
            "paths": ["/internal/retrieval/query", "/internal/feedback/record"],
            "change": "v5.1.0 不新增 HTTP 路由（当时仍 8 条；v5.1.2 日志层新增 3 条见 CT2-D-10）：/internal/retrieval/query 响应透传 query_memory 的 additive 字段（modes_used/degraded_level/assoc/scene_routing/seed_routing/term_writeback/strongest_path_links 等与 matches 新字段）；/internal/feedback/record 透传 memory_feedback 的 tier/ledger_event_id/applied_edges/correction_required 等 additive 字段；旧字段保持。",
        },
        {
            "id": "CT2-D-10",
            "kind": "v5.1.2-route-added",
            "path": "/internal/log-layer/status",
            "paths": [
                "/internal/log-layer/status",
                "/internal/log-layer/sync",
                "/internal/log-layer/purge-session",
            ],
            "change": "v5.1.2 原生日志层新增 3 条内部路由（均 POST、auth=internal、仅回环 + 外置 x-knowu-internal 随机 token、统一错误信封）：status 只读返回 gate/index/legacy_source.parameters_file_confirmed（白名单投影，不回显路径/指纹/正文）；sync 受控写按固定顺序校验→gate/generation→scene→unchanged→逐 pointer 回读/完整性→gate/generation 再验→单事务整 turn 替换；purge-session 受控写只删该会话派生行、不查 gate/generation、幂等且不读宿主原文。当前运行期路由表 11 条（2 条公开 /health、/mcp + 9 条 /internal/*）；历史 CT-2 v1.1 33 条与旧源码 43 条基线不重写。",
            "route_count": 11,
        },
        ],
        "changelog": {
            "from": "CT-2 v1.1 (33 routes, EVOLVING; sha256 a330dbc...) / legacy source 43 routes",
            "to": FREEZE_VERSION,
            "previous_snapshot_preserved_readonly": True,
            "renamed": [],
            "not_brought_forward": not_brought,
            "entries": [
                {"method": route["method"], "path": route["path"], "disposition": "retained" if route["path"] in legacy_retained else "added", "note": route["semantics"]}
                for route in routes
            ],
        },
    }
    try:
        route_temp.unlink(missing_ok=True)
    except OSError:
        pass
    return snapshot


def _make_dispatcher_stub(params: ParameterStore):
    import tempfile
    from pathlib import Path

    from m4_channels_hosts.mcp import (
        CallbackFacade,
        ExposureRegistry,
        FeedbackLedger,
        FeedbackService,
        ToolDispatcher,
    )

    catalog = ToolCatalog.load(params)
    facade = CallbackFacade()
    exposures = ExposureRegistry(params)
    with tempfile.TemporaryDirectory(prefix="knowu-ct2-stub-") as temp_name:
        ledger = FeedbackLedger(Path(temp_name) / "ledger.jsonl")
        feedback = FeedbackService(params=params, facade=facade, exposures=exposures, ledger=ledger)
        return ToolDispatcher(catalog=catalog, facade=facade, feedback=feedback, exposures=exposures)


def write_snapshots() -> dict[str, Path]:
    ct1 = build_ct1_snapshot()
    ct2 = build_ct2_snapshot()
    CT1_PATH.write_text(json.dumps(ct1, ensure_ascii=False, indent=2) + "\n", encoding="utf-8", newline="\n")
    CT2_PATH.write_text(json.dumps(ct2, ensure_ascii=False, indent=2) + "\n", encoding="utf-8", newline="\n")
    return {"ct1": CT1_PATH, "ct2": CT2_PATH}


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check", action="store_true", help="do not write; exit 1 when snapshots are stale")
    args = parser.parse_args(argv)
    if args.check:
        fresh_ct1 = json.dumps(build_ct1_snapshot(), ensure_ascii=False, indent=2) + "\n"
        fresh_ct2 = json.dumps(build_ct2_snapshot(), ensure_ascii=False, indent=2) + "\n"
        stale = False
        for label, path, fresh in (("CT-1", CT1_PATH, fresh_ct1), ("CT-2", CT2_PATH, fresh_ct2)):
            if not path.is_file() or path.read_text(encoding="utf-8") != fresh:
                print(f"STALE: {label} snapshot {path.name} does not match runtime facts")
                stale = True
            else:
                print(f"FRESH: {label} snapshot {path.name}")
        return 1 if stale else 0
    written = write_snapshots()
    for label, path in written.items():
        print(f"wrote {label}: {path.relative_to(ROOT).as_posix()}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
