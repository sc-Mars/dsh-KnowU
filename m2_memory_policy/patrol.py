"""Weekly read-only same-title patrol (KU-PRD-C-5717).

``TitlePatrolService`` computes its schedule from ``dup_check.patrol_enabled`` /
``dup_check.patrol_interval_days`` (default 7 days, both hot ParameterStore keys) and
an optional explicit schedule override carrying an audited reason.  It never starts a
background daemon: callers either trigger it manually or check ``schedule()['due']``.

A patrol run is strictly read-only with respect to the memory database: nodes, edges
and edge_events counts are captured before and after and must be identical.  The only writes are
report files (JSON + Markdown), the latest judgment-draft queue file consumed by the
5748 controlled flow, the schedule state file and append-only audit JSONL under
``dup_check.report_dir`` (external output directory, ``{data_root}`` expanded).
"""

from __future__ import annotations

import hashlib
import json
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Mapping, Sequence

from .duplicates.review import DuplicateReviewService
from .write.audit import append_jsonl
from .write.params import resolve_policy_params
from .write.text import is_anchor_id, normalize_title


class PatrolError(Exception):
    """Structured patrol error with a stable code."""

    def __init__(self, code: str, message: str, details: Mapping[str, Any] | None = None) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.details = dict(details or {})


def _iso(moment: datetime) -> str:
    return moment.astimezone(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def _parse_iso(value: Any) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


class TitlePatrolService:
    """Read-only same-title patrol with due calculation, reports and audit."""

    def __init__(
        self,
        engine: Any,
        parameters: Any,
        *,
        data_root: str | Path | None = None,
        duplicate_review: DuplicateReviewService | None = None,
        clock: Any | None = None,
        now_fn: Any | None = None,
        audit_path: str | Path | None = None,
    ) -> None:
        self._engine = engine
        self._parameters = parameters
        self._data_root = Path(data_root) if data_root is not None else None
        self._duplicate_review = duplicate_review
        self._now_fn = now_fn or (lambda: datetime.now(timezone.utc))
        self._audit_path_override = Path(audit_path) if audit_path is not None else None
        self._lock = threading.RLock()

    # ------------------------------------------------------------------ parameters / paths
    def _bool(self, key: str) -> bool:
        getter = getattr(self._parameters, "get_bool", None)
        if callable(getter):
            return bool(getter(key))
        value = self._parameters.get(key)
        if not isinstance(value, bool):
            raise TypeError(f"{key} must be a boolean")
        return value

    def _int(self, key: str) -> int:
        getter = getattr(self._parameters, "get_int", None)
        if callable(getter):
            return int(getter(key))
        value = self._parameters.get(key)
        if isinstance(value, bool) or not isinstance(value, int):
            raise TypeError(f"{key} must be an integer")
        return int(value)

    def _str(self, key: str) -> str:
        value = self._parameters.get(key)
        if not isinstance(value, str):
            raise TypeError(f"{key} must be a string")
        return value

    def report_dir(self) -> Path:
        template = self._str("dup_check.report_dir")
        if "{data_root}" in template:
            if self._data_root is None:
                raise PatrolError(
                    "E_PATROL_DATA_ROOT_REQUIRED",
                    "dup_check.report_dir 使用 {data_root} 模板，但 TitlePatrolService 未注入 data_root",
                )
            template = template.replace("{data_root}", str(self._data_root))
        path = Path(template)
        if not path.is_absolute() and self._data_root is not None:
            path = self._data_root / path
        return path

    def _state_path(self, report_dir: Path | None = None) -> Path:
        return (report_dir or self.report_dir()) / "patrol-state.json"

    def audit_path(self, report_dir: Path | None = None) -> Path:
        if self._audit_path_override is not None:
            return self._audit_path_override
        return (report_dir or self.report_dir()) / "patrol-audit.jsonl"

    def _load_state(self, report_dir: Path) -> dict[str, Any]:
        path = self._state_path(report_dir)
        if not path.exists():
            return {}
        try:
            value = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}
        return dict(value) if isinstance(value, Mapping) else {}

    def _write_state(self, report_dir: Path, state: Mapping[str, Any]) -> None:
        report_dir.mkdir(parents=True, exist_ok=True)
        path = self._state_path(report_dir)
        temp = path.with_suffix(".json.tmp")
        temp.write_text(json.dumps(dict(state), ensure_ascii=False, indent=2), encoding="utf-8")
        temp.replace(path)

    def _audit(self, report_dir: Path, record: Mapping[str, Any]) -> None:
        append_jsonl(self.audit_path(report_dir), record)

    def _now(self, now: Any = None) -> datetime:
        if isinstance(now, datetime):
            moment = now
        elif isinstance(now, str) and now.strip():
            moment = _parse_iso(now.strip()) or self._now_fn()
        else:
            moment = self._now_fn()
            if not isinstance(moment, datetime):
                moment = datetime.now(timezone.utc)
        if moment.tzinfo is None:
            moment = moment.replace(tzinfo=timezone.utc)
        return moment.astimezone(timezone.utc)

    # ------------------------------------------------------------------ schedule
    def schedule(
        self,
        now: Any = None,
        *,
        reason: str | None = None,
        actor: str = "system",
    ) -> dict[str, Any]:
        """Compute due/next_due; records a change entry when the effective interval moved."""

        moment = self._now(now)
        report_dir = self.report_dir()
        state = self._load_state(report_dir)
        enabled = self._bool("dup_check.patrol_enabled")
        parameter_days = self._int("dup_check.patrol_interval_days")
        override_days = state.get("interval_days")
        explicit = state.get("interval_source") == "explicit_config"
        interval = int(override_days) if explicit and isinstance(override_days, int) else parameter_days
        source = "explicit_config" if explicit and isinstance(override_days, int) else "parameter"
        previous = state.get("interval_days")
        if previous != interval or state.get("interval_source") != source:
            recorded_reason = reason
            if not recorded_reason and explicit:
                recorded_reason = state.get("interval_reason")
            if not recorded_reason:
                recorded_reason = "parameter_changed"
            with self._lock:
                self._audit(
                    report_dir,
                    {
                        "kind": "patrol_interval_changed",
                        "at": _iso(moment),
                        "actor": actor,
                        "from": previous,
                        "to": interval,
                        "reason": recorded_reason,
                        "explicit_reason": bool(reason or (explicit and state.get("interval_reason"))),
                        "source": source,
                    },
                )
                state["interval_days"] = interval
                state["interval_source"] = source
                state["updated_at"] = _iso(moment)
                if explicit and state.get("interval_reason"):
                    state["last_interval_reason"] = state.get("interval_reason")
                self._write_state(report_dir, state)
        last_run = _parse_iso(state.get("last_run_at"))
        next_due = (last_run + timedelta(days=interval)) if last_run is not None else moment
        due = bool(enabled) and (last_run is None or moment >= next_due)
        return {
            "enabled": enabled,
            "interval_days": interval,
            "parameter_interval_days": parameter_days,
            "interval_source": source,
            "last_run_at": state.get("last_run_at"),
            "next_due": _iso(next_due),
            "now": _iso(moment),
            "due": due,
            "trigger_modes": ["due", "manual"],
            "background_daemon": False,
            "report_dir": str(report_dir),
        }

    def next_due(self, now: Any = None) -> str:
        return self.schedule(now=now)["next_due"]

    def update_interval(
        self,
        days: int,
        *,
        reason: str,
        actor: str = "user",
        now: Any = None,
    ) -> dict[str, Any]:
        """Explicit schedule override; a non-empty reason is mandatory and audited."""

        if isinstance(days, bool) or not isinstance(days, int) or not (1 <= days <= 365):
            raise PatrolError(
                "E_PATROL_INTERVAL_INVALID",
                "巡检周期必须是 1..365 天的整数",
                {"days": days},
            )
        if not isinstance(reason, str) or not reason.strip():
            raise PatrolError(
                "E_PATROL_REASON_REQUIRED",
                "改巡检周期必须显式记录原因（reason 非空）",
                {"days": days},
            )
        moment = self._now(now)
        report_dir = self.report_dir()
        with self._lock:
            state = self._load_state(report_dir)
            previous = state.get("interval_days")
            current_source = state.get("interval_source")
            if not (current_source == "explicit_config" and isinstance(previous, int)):
                previous = self._int("dup_check.patrol_interval_days")
            state["interval_days"] = days
            state["interval_source"] = "explicit_config"
            state["interval_reason"] = reason.strip()
            state["interval_actor"] = actor
            state["updated_at"] = _iso(moment)
            self._audit(
                report_dir,
                {
                    "kind": "patrol_interval_changed",
                    "at": _iso(moment),
                    "actor": actor,
                    "from": previous,
                    "to": days,
                    "reason": reason.strip(),
                    "explicit_reason": True,
                    "source": "explicit_config",
                },
            )
            self._write_state(report_dir, state)
        schedule = self.schedule(now=moment)
        schedule["reason"] = reason.strip()
        return schedule

    def reset_interval(
        self,
        *,
        reason: str,
        actor: str = "user",
        now: Any = None,
    ) -> dict[str, Any]:
        """Drop the explicit override and follow ``dup_check.patrol_interval_days`` again."""

        if not isinstance(reason, str) or not reason.strip():
            raise PatrolError("E_PATROL_REASON_REQUIRED", "恢复参数周期必须显式记录原因（reason 非空）")
        moment = self._now(now)
        report_dir = self.report_dir()
        with self._lock:
            state = self._load_state(report_dir)
            previous = state.get("interval_days")
            state["interval_source"] = "parameter"
            state["interval_reason"] = reason.strip()
            state["updated_at"] = _iso(moment)
            parameter_days = self._int("dup_check.patrol_interval_days")
            state["interval_days"] = parameter_days
            self._audit(
                report_dir,
                {
                    "kind": "patrol_interval_changed",
                    "at": _iso(moment),
                    "actor": actor,
                    "from": previous,
                    "to": parameter_days,
                    "reason": reason.strip(),
                    "explicit_reason": True,
                    "source": "parameter",
                },
            )
            self._write_state(report_dir, state)
        return self.schedule(now=moment)

    # ------------------------------------------------------------------ report building
    def _group_key(self, scene_id: Any, title: Any, params: Any) -> tuple[Any, str]:
        return (scene_id, normalize_title(title, params))

    def _group_id(self, key: tuple[Any, str]) -> str:
        return "dupg-" + hashlib.sha256(
            f"{key[0]}\x1f{key[1]}".encode("utf-8")
        ).hexdigest()[:16]

    def _rollback_pointer(self, op: Any) -> dict[str, Any]:
        action = op.action
        if action == "merge" or action == "split":
            via = "RelationOpsService.preview_rollback(op_id) -> apply_rollback"
        elif op.metadata.get("target_existing") and op.manifest_ref:
            via = (
                f"maintenance_rollback(op='rollback', rollback_file=<{op.batch_id} batch rollback.jsonl>, "
                "apply_changes=true)"
            )
        else:
            via = "RelationOpsService.preview_rollback(op_id) -> apply_rollback"
        return {
            "op_id": op.op_id,
            "action": action,
            "batch_id": op.batch_id,
            "manifest_ref": op.manifest_ref,
            "rollback_available": True,
            "rollback_via": via,
        }

    def _build_groups(self, params: Any, moment: datetime) -> tuple[list[dict[str, Any]], list[dict[str, Any]], dict[str, Any]]:
        active_nodes = list(self._engine.nodes.list(status="active", exclude_anchors=True))
        node_cache: dict[str, Any] = {node.id: node for node in active_nodes}
        superseded_ids = {
            edge.src_id
            for edge in self._engine.edges.list(edge_type="supersede", status="active")
        }
        ops_all = list(self._engine.relation_ops.list())
        rolled_back = {op.rollback_of_op_id for op in ops_all if op.action == "rollback" and op.rollback_of_op_id}
        active_ops = [
            op
            for op in ops_all
            if op.action in ("merge", "keep", "supersede", "split")
            and not op.metadata.get("correction_of")
            and op.op_id not in rolled_back
        ]
        merge_ops = [op for op in active_ops if op.action == "merge"]
        keep_ops = [op for op in active_ops if op.action == "keep"]
        supersede_ops = [op for op in active_ops if op.action == "supersede"]
        groups_map: dict[tuple[Any, str], dict[str, Any]] = {}

        def ensure(scene_id: Any, title: Any, display: str | None = None) -> dict[str, Any]:
            key = self._group_key(scene_id, title, params)
            entry = groups_map.get(key)
            if entry is None:
                entry = {
                    "key": key,
                    "group_id": self._group_id(key),
                    "scene_id": scene_id,
                    "title": display if display is not None else str(title),
                    "member_ids": [],
                    "merge_op_ids": [],
                    "keep_op_ids": [],
                    "supersede_op_ids": [],
                    "rollback_pointers": [],
                    "basis": None,
                    "draft": None,
                    "_created": [],
                    "_mutated": False,
                }
                groups_map[key] = entry
            return entry

        def add_member(entry: dict[str, Any], node_id: str) -> None:
            if node_id not in entry["member_ids"]:
                entry["member_ids"].append(node_id)
            if node_id not in node_cache:
                node = self._engine.nodes.get(node_id)
                if node is not None:
                    node_cache[node_id] = node

        def attach_pointer(entry: dict[str, Any], op: Any) -> None:
            pointer = self._rollback_pointer(op)
            if all(item["op_id"] != pointer["op_id"] for item in entry["rollback_pointers"]):
                entry["rollback_pointers"].append(pointer)

        for node in active_nodes:
            if is_anchor_id(node.id):
                continue
            entry = ensure(node.scene_id, node.title, display=node.title)
            add_member(entry, node.id)
            created = _parse_iso(node.created_at)
            if created is not None:
                entry["_created"].append(created)

        for op in merge_ops:
            result_nodes = [node_id for node_id in op.target_node_ids]
            source_nodes = [node_id for node_id in op.source_node_ids]
            scene_id = op.metadata.get("scene_id")
            title = None
            snapshots = op.before_snapshot.get("nodes") if isinstance(op.before_snapshot, Mapping) else None
            if isinstance(snapshots, Mapping):
                for source_id in source_nodes:
                    snapshot = snapshots.get(source_id)
                    if isinstance(snapshot, Mapping):
                        if scene_id is None:
                            scene_id = snapshot.get("scene_id")
                        if title is None and snapshot.get("title"):
                            title = snapshot.get("title")
            if scene_id is None:
                for node_id in source_nodes + result_nodes:
                    node = node_cache.get(node_id) or self._engine.nodes.get(node_id)
                    if node is not None:
                        scene_id = node.scene_id
                        title = title or node.title
                        break
            entry = ensure(scene_id, title or "", display=title or "")
            for node_id in source_nodes + result_nodes:
                add_member(entry, node_id)
            entry["merge_op_ids"].append(op.op_id)
            entry["_mutated"] = True
            entry["basis"] = op.basis
            attach_pointer(entry, op)
            for node_id in source_nodes:
                node = node_cache.get(node_id)
                if node is not None and _parse_iso(node.created_at):
                    entry["_created"].append(_parse_iso(node.created_at))

        for op in keep_ops:
            scene_id = op.metadata.get("scene_id")
            old_title = op.metadata.get("old_title")
            source_nodes = list(op.source_node_ids)
            target_nodes = list(op.target_node_ids)
            if old_title is None:
                snapshots = op.before_snapshot.get("nodes") if isinstance(op.before_snapshot, Mapping) else None
                if isinstance(snapshots, Mapping):
                    for source_id in source_nodes:
                        snapshot = snapshots.get(source_id)
                        if isinstance(snapshot, Mapping) and snapshot.get("title"):
                            old_title = snapshot.get("title")
                            scene_id = scene_id or snapshot.get("scene_id")
                            break
            if old_title is None:
                for node_id in source_nodes:
                    node = self._engine.nodes.get(node_id)
                    if node is not None:
                        old_title = node.title
                        scene_id = scene_id or node.scene_id
                        break
            if old_title is None:
                continue
            entry = ensure(scene_id, old_title, display=str(old_title))
            for node_id in source_nodes + target_nodes:
                add_member(entry, node_id)
            entry["keep_op_ids"].append(op.op_id)
            entry["_mutated"] = True
            entry["basis"] = entry["basis"] or op.basis

        for op in supersede_ops:
            source_id = op.source_node_ids[0] if op.source_node_ids else None
            if source_id is None:
                continue
            source = node_cache.get(source_id) or self._engine.nodes.get(source_id)
            scene_id = op.metadata.get("scene_id") or (source.scene_id if source is not None else None)
            old_title = op.metadata.get("old_title") or (source.title if source is not None else None)
            if old_title is None:
                snapshots = op.before_snapshot.get("nodes") if isinstance(op.before_snapshot, Mapping) else None
                if isinstance(snapshots, Mapping):
                    snapshot = snapshots.get(source_id)
                    if isinstance(snapshot, Mapping):
                        old_title = snapshot.get("title")
                        scene_id = scene_id or snapshot.get("scene_id")
            if old_title is None:
                continue
            entry = ensure(scene_id, old_title, display=str(old_title))
            add_member(entry, source_id)
            for target_id in op.target_node_ids:
                add_member(entry, target_id)
            entry["supersede_op_ids"].append(op.op_id)
            entry["_mutated"] = True
            entry["basis"] = entry["basis"] or op.basis
            attach_pointer(entry, op)

        # global rollback pointers (active supersede/merge/split, not yet rolled back)
        rollback_pointers = [
            self._rollback_pointer(op)
            for op in active_ops
            if op.action in ("merge", "supersede", "split")
        ]

        draft_service = self._duplicate_review
        if draft_service is None:
            draft_service = DuplicateReviewService(
                self._engine,
                self._parameters,
                data_root=self._data_root,
                output_dir=self.report_dir() / "batches",
                now_fn=lambda: moment,
            )
        draft = draft_service.judgment_draft(now=moment)
        drafts_by_group = {item["group_id"]: item for item in draft["groups"]}

        groups: list[dict[str, Any]] = []
        for entry in groups_map.values():
            members: list[dict[str, Any]] = []
            active_members = 0
            superseded_members = 0
            archived_members = 0
            for node_id in entry["member_ids"]:
                node = node_cache.get(node_id) or self._engine.nodes.get(node_id)
                if node is None:
                    members.append(
                        {
                            "node_id": node_id,
                            "title": None,
                            "effective_status": "missing",
                            "stored_status": None,
                            "revision": None,
                            "created_at": None,
                            "updated_at": None,
                        }
                    )
                    continue
                if node.status == "active":
                    effective = "superseded" if node_id in superseded_ids else "active"
                else:
                    effective = node.status
                if effective == "active":
                    active_members += 1
                elif effective == "superseded":
                    superseded_members += 1
                else:
                    archived_members += 1
                members.append(
                    {
                        "node_id": node.id,
                        "title": node.title,
                        "effective_status": effective,
                        "stored_status": node.status,
                        "revision": node.revision,
                        "created_at": node.created_at,
                        "updated_at": node.updated_at,
                    }
                )
            if entry["merge_op_ids"]:
                status = "merged"
            elif entry["keep_op_ids"]:
                status = "kept"
            elif active_members >= 2:
                status = "pending_review"
            elif superseded_members >= 1 or entry["supersede_op_ids"]:
                status = "superseded"
            else:
                # singleton with no governance record: not a same-title duplicate group
                continue
            group_id = entry["group_id"]
            draft_entry = drafts_by_group.get(group_id)
            if draft_entry is not None and status in ("pending_review", "superseded"):
                entry["draft"] = {
                    "suggested_action": draft_entry.get("suggested_action"),
                    "basis": draft_entry.get("basis"),
                    "reviewer_kind": draft_entry.get("reviewer_kind"),
                    "confidence": draft_entry.get("confidence"),
                    "reviewed_at": draft_entry.get("reviewed_at"),
                    "similarity": draft_entry.get("similarity"),
                    "cards": draft_entry.get("cards"),
                }
            op_ids = list(entry["merge_op_ids"]) + list(entry["keep_op_ids"]) + list(entry["supersede_op_ids"])
            created_values = sorted(value for value in entry["_created"] if value is not None)
            groups.append(
                {
                    "group_id": group_id,
                    "scene_id": entry["scene_id"],
                    "title": entry["title"],
                    "status": status,
                    "pending_review": status == "pending_review",
                    "member_count": len(members),
                    "active_member_count": active_members,
                    "superseded_member_count": superseded_members,
                    "archived_member_count": archived_members,
                    "node_ids": [member["node_id"] for member in members],
                    "members": members,
                    "created_at": _iso(created_values[0]) if created_values else None,
                    "diff_summary": (entry["draft"] or {}).get("basis") or entry.get("basis"),
                    "basis": (entry["draft"] or {}).get("basis") or entry.get("basis"),
                    "recommended_action": (entry["draft"] or {}).get("suggested_action")
                    or ("merged" if status == "merged" else "kept" if status == "kept" else "superseded" if status == "superseded" else "review"),
                    "reviewer_kind": (entry["draft"] or {}).get("reviewer_kind")
                    or ("human" if entry["merge_op_ids"] else None),
                    "confidence": (entry["draft"] or {}).get("confidence"),
                    "reviewed_at": (entry["draft"] or {}).get("reviewed_at"),
                    "draft": entry["draft"],
                    "op_ids": op_ids,
                    "rollback_pointers": entry["rollback_pointers"],
                }
            )
        groups.sort(key=lambda item: (item["scene_id"] or "", item["title"] or "", item["group_id"]))
        context = {
            "draft": draft,
            "drafts_by_group": drafts_by_group,
            "active_ops": active_ops,
            "merge_ops": merge_ops,
            "active_nodes": active_nodes,
        }
        return groups, rollback_pointers, context

    def _write_report_files(
        self,
        report_dir: Path,
        moment: datetime,
        report: Mapping[str, Any],
        draft: Mapping[str, Any],
        base: str,
    ) -> dict[str, str]:
        report_dir.mkdir(parents=True, exist_ok=True)
        json_path = report_dir / f"{base}.json"
        md_path = report_dir / f"{base}.md"
        draft_path = report_dir / f"judgment-drafts-{base}.json"
        latest_draft_path = report_dir / "judgment-drafts.json"
        latest_report_path = report_dir / "latest.json"
        draft_payload = {
            "generated_at": draft.get("generated_at"),
            "reviewer_kind": draft.get("reviewer_kind"),
            "group_count": draft.get("group_count"),
            "card_count": draft.get("card_count"),
            "groups": draft.get("groups"),
        }
        draft_text = json.dumps(draft_payload, ensure_ascii=False, indent=2)
        draft_path.write_text(draft_text, encoding="utf-8")
        latest_draft_path.write_text(draft_text, encoding="utf-8")
        json_text = json.dumps(report, ensure_ascii=False, indent=2)
        json_path.write_text(json_text, encoding="utf-8")
        latest_report_path.write_text(json_text, encoding="utf-8")
        stats = report.get("stats") or {}
        read_only = report.get("read_only") or {}
        lines = [
            f"# 同标题只读巡检报告（{report.get('generated_at')}）",
            "",
            f"- 触发：{report.get('trigger')}；周期：{report.get('interval_days')} 天（{report.get('interval_source')}）",
            f"- 下次到期：{report.get('next_due')}；上次运行：{report.get('last_run_at')}",
            f"- 只读校验：nodes {read_only.get('nodes_before')}→{read_only.get('nodes_after')}，"
            f"edges {read_only.get('edges_before')}→{read_only.get('edges_after')}，"
            f"edge_events {read_only.get('edge_events_before')}→{read_only.get('edge_events_after')}"
            f"（equal={read_only.get('equal')}）",
            "",
            "## 统计",
            "",
            "| 指标 | 值 |",
            "|---|---:|",
            f"| 本周新增同标题组 | {stats.get('weekly_new_groups')} |",
            f"| 累计待判读组 | {stats.get('pending_total')} |",
            f"| 本周合并操作 | {stats.get('weekly_merged')} |",
            f"| 累计已合并组 | {stats.get('merged_total')} |",
            f"| 累计已 supersede 节点 | {stats.get('superseded_total')} |",
            f"| 显式保留（keep）组 | {stats.get('kept_groups_total')} |",
            f"| 回滚指针 | {stats.get('rollback_pointer_count')} |",
            "",
            "## 分组处置",
            "",
            "| 状态 | 场景 | 标题 | 节点 | 建议 | 回滚指针 |",
            "|---|---|---|---|---|---|",
        ]
        for group in report.get("groups") or ():
            pointers = ", ".join(item["op_id"] for item in group.get("rollback_pointers") or ())
            lines.append(
                f"| {group.get('status')} | {group.get('scene_id') or ''} | {group.get('title') or ''} | "
                f"{group.get('member_count')} | {group.get('recommended_action')} | {pointers} |"
            )
        lines.extend(
            [
                "",
                f"- 待判读草稿：`{report.get('draft_file')}`（{report.get('draft_group_count')} 组，只读生成，不自动合并）",
                "- 本报告由 TitlePatrolService 生成；唯一写库为 0，nodes/edges/edge_events 前后计数严格相等。",
                "",
            ]
        )
        md_path.write_text("\n".join(lines), encoding="utf-8")
        return {
            "report_json": str(json_path),
            "report_md": str(md_path),
            "draft_file": str(draft_path),
            "latest_draft_file": str(latest_draft_path),
            "latest_report_file": str(latest_report_path),
        }

    # ------------------------------------------------------------------ run
    def run(
        self,
        *,
        trigger: str = "manual",
        now: Any = None,
        reason: str | None = None,
        actor: str = "system",
        out_dir: str | Path | None = None,
    ) -> dict[str, Any]:
        """Execute one patrol run. Strictly read-only on nodes/edges."""

        moment = self._now(now)
        now_iso = _iso(moment)
        report_dir = Path(out_dir) if out_dir is not None else self.report_dir()
        schedule = self.schedule(now=moment, reason=reason, actor=actor)
        if not schedule["enabled"]:
            return {
                "ok": True,
                "status": "disabled",
                "skipped": True,
                "reason": "patrol_disabled",
                "schedule": schedule,
                "read_only": True,
            }
        interval = int(schedule["interval_days"])
        state = self._load_state(report_dir)
        previous_last_run = _parse_iso(state.get("last_run_at"))
        window_start = previous_last_run or (moment - timedelta(days=interval))
        nodes_before = self._engine.nodes.count()
        edges_before = len(self._engine.edges.list())
        edge_events_before = len(self._engine.ledger.read_events())
        params = resolve_policy_params(self._parameters)
        groups, rollback_pointers, context = self._build_groups(params, moment)
        draft = context["draft"]
        drafts_by_group = context["drafts_by_group"]
        active_ops = context["active_ops"]
        merge_ops = context["merge_ops"]
        nodes_after = self._engine.nodes.count()
        edges_after = len(self._engine.edges.list())
        edge_events_after = len(self._engine.ledger.read_events())
        if (
            nodes_before != nodes_after
            or edges_before != edges_after
            or edge_events_before != edge_events_after
        ):
            raise PatrolError(
                "E_PATROL_NOT_READ_ONLY",
                "巡检前后 nodes/edges/edge_events 计数不一致，报告作废（严格只读失败）",
                {
                    "nodes_before": nodes_before,
                    "nodes_after": nodes_after,
                    "edges_before": edges_before,
                    "edges_after": edges_after,
                    "edge_events_before": edge_events_before,
                    "edge_events_after": edge_events_after,
                },
            )
        new_groups = [
            group
            for group in groups
            if group.get("created_at") and (_parse_iso(group["created_at"]) or moment) >= window_start
        ]
        pending_groups = [group for group in groups if group["status"] == "pending_review"]
        merged_groups = [group for group in groups if group["status"] == "merged"]
        kept_groups = [group for group in groups if group["status"] == "kept"]
        superseded_groups = [group for group in groups if group["status"] == "superseded"]
        superseded_total = sum(group.get("superseded_member_count", 0) for group in groups)
        weekly_merged = sum(
            1
            for op in merge_ops
            if (_parse_iso(op.created_at) or moment) >= window_start
        )
        stats = {
            "new_same_title_groups": len(new_groups),
            "weekly_new_groups": len(new_groups),
            "pending_review_groups": len(pending_groups),
            "pending_total": len(pending_groups),
            "pending_cards": sum(group.get("active_member_count", 0) for group in pending_groups),
            "merged_total": len(merged_groups),
            "merged_groups_total": len(merged_groups),
            "weekly_merged": weekly_merged,
            "weekly_merged_ops": weekly_merged,
            "superseded_groups": len(superseded_groups),
            "superseded_total": superseded_total,
            "kept_groups_total": len(kept_groups),
            "kept_total": len(kept_groups),
            "rollback_pointer_count": len(rollback_pointers),
            "group_total": len(groups),
        }
        next_due_dt = moment + timedelta(days=interval)
        base = f"patrol-{moment.strftime('%Y%m%dT%H%M%SZ')}-{self._engine.id_factory.new('patrol').split(':')[-1][:8]}"
        # draft file path is needed inside the report before writing
        draft_file_planned = str(report_dir / f"judgment-drafts-{base}.json")
        report: dict[str, Any] = {
            "report_version": 1,
            "kind": "title_patrol",
            "generated_at": now_iso,
            "trigger": trigger,
            "enabled": True,
            "interval_days": interval,
            "interval_source": schedule["interval_source"],
            "last_run_at": state.get("last_run_at"),
            "next_due": _iso(next_due_dt),
            "window": {
                "start": _iso(window_start),
                "end": now_iso,
                "basis": "last_run" if previous_last_run is not None else "interval_days",
            },
            "read_only": {
                "nodes_before": nodes_before,
                "nodes_after": nodes_after,
                "edges_before": edges_before,
                "edges_after": edges_after,
                "edge_events_before": edge_events_before,
                "edge_events_after": edge_events_after,
                "equal": True,
            },
            "stats": stats,
            "summary": {
                "weekly_new": stats["weekly_new_groups"],
                "pending_total": stats["pending_total"],
                "weekly_merged": stats["weekly_merged"],
                "rollback_pointers": rollback_pointers,
                "merged_total": stats["merged_total"],
                "superseded_total": stats["superseded_total"],
                "kept_groups_total": stats["kept_groups_total"],
            },
            "rollback_pointers": rollback_pointers,
            "groups": groups,
            "pending_group_ids": [group["group_id"] for group in pending_groups],
            "draft_file": draft_file_planned,
            "draft_group_count": len(draft.get("groups") or ()),
            "draft_groups": [
                {
                    "group_id": item.get("group_id"),
                    "title": item.get("title"),
                    "suggested_action": item.get("suggested_action"),
                    "reviewer_kind": item.get("reviewer_kind"),
                    "confidence": item.get("confidence"),
                    "reviewed_at": item.get("reviewed_at"),
                    "basis": item.get("basis"),
                }
                for item in draft.get("groups") or ()
            ],
            "notes": [
                "巡检严格只读：nodes/edges/edge_events 计数前后相等；不自动合并/替代/改标题",
                "待判读组写入 judgment-drafts（5748 受控流程草稿），执行需显式确认批",
                "无后台常驻：按 due 计算或手动触发",
            ],
        }
        files = self._write_report_files(report_dir, moment, report, draft, base)
        report_file = files["report_json"]
        # persist schedule state + audit (outside the memory DB)
        with self._lock:
            latest_state = self._load_state(report_dir)
            latest_state.update(
                {
                    "last_run_at": now_iso,
                    "last_report": report_file,
                    "last_report_md": files["report_md"],
                    "last_draft_file": files["draft_file"],
                    "next_due": _iso(next_due_dt),
                    "interval_days": interval,
                    "interval_source": schedule["interval_source"],
                    "run_count": int(latest_state.get("run_count") or 0) + 1,
                    "updated_at": now_iso,
                }
            )
            self._write_state(report_dir, latest_state)
            self._audit(
                report_dir,
                {
                    "kind": "patrol_run",
                    "at": now_iso,
                    "trigger": trigger,
                    "actor": actor,
                    "reason": reason,
                    "report_json": report_file,
                    "report_md": files["report_md"],
                    "draft_file": files["draft_file"],
                    "nodes_before": nodes_before,
                    "nodes_after": nodes_after,
                    "edges_before": edges_before,
                    "edges_after": edges_after,
                    "edge_events_before": edge_events_before,
                    "edge_events_after": edge_events_after,
                    "read_only": True,
                    "pending_total": stats["pending_total"],
                    "weekly_new_groups": stats["weekly_new_groups"],
                    "weekly_merged": stats["weekly_merged"],
                    "merged_total": stats["merged_total"],
                    "kept_groups_total": stats["kept_groups_total"],
                    "superseded_total": stats["superseded_total"],
                    "interval_days": interval,
                },
            )
        report.update(files)
        report["schedule"] = self.schedule(now=moment)
        return report

    def run_if_due(self, *, now: Any = None, actor: str = "system") -> dict[str, Any]:
        schedule = self.schedule(now=now, actor=actor)
        if not schedule["due"]:
            return {
                "ok": True,
                "status": "not_due",
                "skipped": True,
                "schedule": schedule,
                "read_only": True,
            }
        return self.run(trigger="due", now=now, actor=actor)


__all__ = ["PatrolError", "TitlePatrolService"]
