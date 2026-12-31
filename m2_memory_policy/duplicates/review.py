"""Duplicate judgment drafts, controlled batch review, manifest and rollback (KU-PRD-C-5748).

Design summary
--------------
* ``judgment_draft`` is read-only: one draft group per pending same-title group with
  per-card and per-group suggestions (supersede / merge / keep / review), basis,
  reviewer_kind (llm|human|rule), confidence and reviewed_at.
* ``preview_review`` is read-only and issues a one-time confirm token.  It validates
  every action against current DB state (active / title / target / scene) and marks
  invalid or already-inactive targets as ``skipped``; ``review`` rows are never
  executed as a replacement.
* ``apply_review`` requires ``confirm=true`` + the preview token + ``confirmed_by``.
  merge goes through T-1824 ``RelationOpsService`` (new result node, sources archived,
  one old->new edge per source, no source/evidence copying); supersede creates one
  edge old->existing target + append-only op record (old stays active and is derived
  superseded); keep records an explicit keep op and changes no node.
* Every batch writes ``manifest.json`` + ``rollback.jsonl`` + ``report.json``; report
  planned/written/edges/skipped reconcile with the manifest.  Rollback never deletes
  nodes/edges and restores the pre-batch effective state.
"""

from __future__ import annotations

import copy
import hashlib
import json
import secrets
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping, Sequence

from m1_memory_core.storage import Actor, RelationRollbackOp

from ..write.audit import append_jsonl
from ..write.relation_records import RelationOpRecorder, node_snapshot
from ..write.text import body_similarity, is_anchor_id, normalize_body_exact, normalize_title

REVIEW_ACTIONS = ("supersede", "merge", "keep", "review")
REVIEWER_KINDS = ("llm", "human", "rule")


class DuplicateReviewError(Exception):
    """Structured domain error with a stable code."""

    def __init__(self, code: str, message: str, details: Mapping[str, Any] | None = None) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.details = dict(details or {})


def _canonical(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=str)


def _sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(65536), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _parse_iso(value: str) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    text = value.replace("Z", "+00:00")
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _compact_iso(moment: datetime) -> str:
    return moment.astimezone(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


class DuplicateReviewService:
    """Controlled same-title judgment and batch governance over one M1 engine."""

    def __init__(
        self,
        engine: Any,
        parameters: Any,
        *,
        relation_ops: Any | None = None,
        data_root: str | Path | None = None,
        output_dir: str | Path | None = None,
        clock: Any | None = None,
        now_fn: Any | None = None,
        ttl_seconds: float = 900.0,
    ) -> None:
        self._engine = engine
        self._parameters = parameters
        self._relation_ops = relation_ops
        self._data_root = Path(data_root) if data_root is not None else None
        if output_dir is not None:
            self._output_root = Path(output_dir)
        elif self._data_root is not None:
            self._output_root = self._data_root / "maintenance" / "batches"
        else:
            self._output_root = Path(engine.reports_dir) / "governance" / "batches"
        self._clock = clock or time.time
        self._now_fn = now_fn or (lambda: datetime.now(timezone.utc))
        self._ttl = float(ttl_seconds)
        self._records = RelationOpRecorder(engine)
        self._lock = threading.RLock()
        self._previews: dict[str, dict[str, Any]] = {}

    # ------------------------------------------------------------------ parameters
    def _int(self, key: str) -> int:
        getter = getattr(self._parameters, "get_int", None)
        if callable(getter):
            return int(getter(key))
        value = self._parameters.get(key)
        if isinstance(value, bool) or not isinstance(value, int):
            raise TypeError(f"{key} must be an integer")
        return int(value)

    def _num(self, key: str) -> float:
        value = self._parameters.get(key)
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise TypeError(f"{key} must be a number")
        return float(value)

    def _policy_params(self) -> Any:
        from ..write.params import resolve_policy_params

        return resolve_policy_params(self._parameters)

    @property
    def output_root(self) -> Path:
        return self._output_root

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

    # ------------------------------------------------------------------ reads
    def _superseded_ids(self) -> set[str]:
        return {
            edge.src_id
            for edge in self._engine.edges.list(edge_type="supersede", status="active")
        }

    def _pending_groups(self) -> list[dict[str, Any]]:
        params = self._policy_params()
        superseded = self._superseded_ids()
        buckets: dict[tuple[Any, str], list[Any]] = {}
        for node in self._engine.nodes.list(status="active", exclude_anchors=True):
            if node.id in superseded:
                continue
            if is_anchor_id(node.id):
                continue
            key = (node.scene_id, normalize_title(node.title, params))
            buckets.setdefault(key, []).append(node)
        groups: list[dict[str, Any]] = []
        for (scene_id, norm_title), nodes in buckets.items():
            if len(nodes) < 2:
                continue
            ordered = sorted(nodes, key=lambda item: (item.updated_at, item.created_at, item.id), reverse=True)
            group_id = "dupg-" + hashlib.sha256(
                f"{scene_id}\x1f{norm_title}".encode("utf-8")
            ).hexdigest()[:16]
            groups.append(
                {
                    "group_id": group_id,
                    "scene_id": scene_id,
                    "normalized_title": norm_title,
                    "title": ordered[0].title,
                    "nodes": ordered,
                    "node_ids": [node.id for node in ordered],
                }
            )
        groups.sort(key=lambda entry: entry["group_id"])
        return groups

    # ------------------------------------------------------------------ judgment draft
    def judgment_draft(
        self,
        *,
        group_ids: Sequence[str] | None = None,
        now: Any = None,
    ) -> dict[str, Any]:
        params = self._policy_params()
        moment = self._now(now)
        stamp = _compact_iso(moment)
        selected = set(group_ids) if group_ids is not None else None
        merge_threshold = float(params.body_similarity_merge_threshold)
        review_threshold = float(params.similarity_threshold)
        drafts: list[dict[str, Any]] = []
        for group in self._pending_groups():
            if selected is not None and group["group_id"] not in selected:
                continue
            nodes = group["nodes"]
            bodies = [normalize_body_exact(node.body) for node in nodes]
            pairwise: list[float] = []
            for left in range(len(bodies)):
                for right in range(left + 1, len(bodies)):
                    pairwise.append(body_similarity(bodies[left], bodies[right]))
            min_score = min(pairwise) if pairwise else 0.0
            avg_score = sum(pairwise) / len(pairwise) if pairwise else 0.0
            max_score = max(pairwise) if pairwise else 0.0
            newest = nodes[0]
            group_title = group["title"]
            similarity_block = {
                "min": round(min_score, 6),
                "avg": round(avg_score, 6),
                "max": round(max_score, 6),
                "merge_threshold": merge_threshold,
                "review_threshold": review_threshold,
            }
            if min_score >= merge_threshold:
                suggested = "merge"
                confidence = round(max(0.0, min(1.0, avg_score)), 4)
                basis = (
                    f"规则：{len(nodes)} 张同场景同标题节点正文两两相似度 "
                    f"min={min_score:.4f} avg={avg_score:.4f}≥merge 阈值 {merge_threshold:.2f}，建议合并为新结果节点"
                )
                longest = max(nodes, key=lambda item: len(item.body))
                result_content = longest.body[: params.body_max_chars]
                decisions = [
                    {
                        "card_id": newest.id,
                        "action": "merge",
                        "source_node_ids": [node.id for node in nodes],
                        "prefix": "merge",
                        "title": group_title,
                        "result": {"title": group_title, "content": result_content},
                        "basis": basis,
                        "reviewer_kind": "rule",
                        "reviewer": "rule:duplicate-draft",
                        "confidence": confidence,
                        "reviewed_at": stamp,
                    }
                ]
                card_drafts = [
                    {
                        "card_id": node.id,
                        "title": node.title,
                        "suggested_action": "merge",
                        "role": "newest" if node.id == newest.id else "old",
                        "basis": basis,
                        "reviewer_kind": "rule",
                        "confidence": confidence,
                        "reviewed_at": stamp,
                    }
                    for node in nodes
                ]
            elif avg_score < review_threshold:
                suggested = "supersede"
                confidence = round(min(0.95, 0.5 + (1.0 - avg_score) * 0.4), 4)
                basis = (
                    f"规则：{len(nodes)} 张同标题节点正文差异明显 avg={avg_score:.4f}<review 阈值 {review_threshold:.2f}，"
                    f"按更新时间较新的《{newest.title}》保留，其余建议 supersede 到最新卡片（须显式确认）"
                )
                decisions = []
                for node in nodes:
                    if node.id == newest.id:
                        decisions.append(
                            {
                                "card_id": node.id,
                                "action": "keep",
                                "title": group_title,
                                "basis": basis + "；最新卡片保留",
                                "reviewer_kind": "rule",
                                "reviewer": "rule:duplicate-draft",
                                "confidence": confidence,
                                "reviewed_at": stamp,
                            }
                        )
                    else:
                        decisions.append(
                            {
                                "card_id": node.id,
                                "action": "supersede",
                                "target_node_id": newest.id,
                                "title": group_title,
                                "basis": basis,
                                "reviewer_kind": "rule",
                                "reviewer": "rule:duplicate-draft",
                                "confidence": confidence,
                                "reviewed_at": stamp,
                            }
                        )
                card_drafts = [
                    {
                        "card_id": node.id,
                        "title": node.title,
                        "suggested_action": "keep" if node.id == newest.id else "supersede",
                        "target_node_id": None if node.id == newest.id else newest.id,
                        "basis": basis,
                        "reviewer_kind": "rule",
                        "confidence": confidence,
                        "reviewed_at": stamp,
                    }
                    for node in nodes
                ]
            else:
                suggested = "review"
                confidence = round(min(1.0, avg_score), 4)
                basis = (
                    f"规则：{len(nodes)} 张同标题节点正文相似度 avg={avg_score:.4f} 介于 review 阈值 {review_threshold:.2f} "
                    f"与 merge 阈值 {merge_threshold:.2f} 之间，建议人工/LLM 判读（review 不自动替代）"
                )
                decisions = [
                    {
                        "card_id": node.id,
                        "action": "review",
                        "title": group_title,
                        "basis": basis,
                        "reviewer_kind": "rule",
                        "reviewer": "rule:duplicate-draft",
                        "confidence": confidence,
                        "reviewed_at": stamp,
                    }
                    for node in nodes
                ]
                card_drafts = [
                    {
                        "card_id": node.id,
                        "title": node.title,
                        "suggested_action": "review",
                        "basis": basis,
                        "reviewer_kind": "rule",
                        "confidence": confidence,
                        "reviewed_at": stamp,
                    }
                    for node in nodes
                ]
            drafts.append(
                {
                    "group_id": group["group_id"],
                    "scene_id": group["scene_id"],
                    "title": group_title,
                    "mode": "pending_review",
                    "node_ids": list(group["node_ids"]),
                    "suggested_action": suggested,
                    "basis": basis,
                    "reviewer_kind": "rule",
                    "reviewer": "rule:duplicate-draft",
                    "confidence": confidence,
                    "reviewed_at": stamp,
                    "similarity": similarity_block,
                    "cards": card_drafts,
                    "decisions": decisions,
                }
            )
        return {
            "ok": True,
            "read_only": True,
            "generated_at": stamp,
            "reviewer_kind": "rule",
            "group_count": len(drafts),
            "card_count": sum(len(group["node_ids"]) for group in drafts),
            "groups": drafts,
        }

    # ------------------------------------------------------------------ judgment normalization
    def _load_judgment(self, params: Mapping[str, Any], now: str) -> dict[str, Any]:
        raw = params.get("judgment")
        if raw is None:
            raw = params.get("judgment_data")
        ref = params.get("judgment_file") or params.get("judgment_draft_file")
        if raw is None and isinstance(ref, str) and ref.strip():
            path = Path(ref)
            if not path.is_absolute():
                base = self._data_root or self.output_root
                candidates = [Path(ref), base / ref]
                path = next((candidate for candidate in candidates if candidate.exists()), candidates[0])
            if not path.exists():
                raise DuplicateReviewError("E_JUDGMENT_INVALID", f"judgment_file 不存在：{ref}", {"path": str(path)})
            try:
                raw = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError) as exc:
                raise DuplicateReviewError("E_JUDGMENT_INVALID", f"judgment_file 无法解析：{exc}", {"path": str(path)}) from exc
        if raw is None:
            raise DuplicateReviewError("E_JUDGMENT_REQUIRED", "duplicate_review 需要显式 judgment/judgment_file；可先取 judgment_draft")
        if isinstance(raw, (str, Path)):
            path = Path(raw)
            if not path.exists():
                raise DuplicateReviewError("E_JUDGMENT_INVALID", f"judgment 路径不存在：{raw}")
            raw = json.loads(path.read_text(encoding="utf-8"))
        return self._normalize_judgment(raw, now=now)

    def _normalize_judgment(self, raw: Any, *, now: str) -> dict[str, Any]:
        if isinstance(raw, list):
            raw = {"groups": [{"group_id": "adhoc", "decisions": raw}]}
        if not isinstance(raw, Mapping) or not isinstance(raw.get("groups"), list):
            if isinstance(raw, Mapping) and isinstance(raw.get("decisions"), list):
                raw = {"groups": [{"group_id": "adhoc", "title": raw.get("title"), "decisions": raw["decisions"]}]}
            else:
                raise DuplicateReviewError("E_JUDGMENT_INVALID", "judgment 必须是 {groups:[{decisions:[...]}]} 结构")
        groups_out: list[dict[str, Any]] = []
        for group_index, group in enumerate(raw["groups"]):
            if not isinstance(group, Mapping):
                raise DuplicateReviewError("E_JUDGMENT_INVALID", f"groups[{group_index}] 必须是对象")
            decisions = group.get("decisions")
            if decisions is None and group.get("action"):
                decisions = [group]
            if decisions is None:
                decisions = []
            if not isinstance(decisions, list):
                raise DuplicateReviewError(
                    "E_JUDGMENT_INVALID",
                    f"groups[{group_index}].decisions 必须是数组",
                )
            normalized_decisions = [
                self._normalize_decision(
                    decision,
                    group=group,
                    group_id=str(group.get("group_id") or f"group-{group_index}"),
                    now=now,
                    index=index,
                )
                for index, decision in enumerate(decisions)
            ]
            groups_out.append(
                {
                    "group_id": str(group.get("group_id") or f"group-{group_index}"),
                    "scene_id": group.get("scene_id"),
                    "title": group.get("title"),
                    "decisions": normalized_decisions,
                }
            )
        return {"groups": groups_out}

    def _normalize_decision(
        self,
        decision: Any,
        *,
        group: Mapping[str, Any],
        group_id: str,
        now: str,
        index: int,
    ) -> dict[str, Any]:
        if not isinstance(decision, Mapping):
            raise DuplicateReviewError("E_JUDGMENT_INVALID", "decision 必须是对象")
        action = decision.get("action")
        if action not in REVIEW_ACTIONS:
            raise DuplicateReviewError(
                "E_JUDGMENT_INVALID",
                f"action 必须是 supersede/merge/keep/review：{action}",
                {"action": action, "group_id": group_id, "index": index},
            )
        card_id = decision.get("card_id") or decision.get("node_id")
        if not isinstance(card_id, str) or not card_id.strip():
            raise DuplicateReviewError("E_JUDGMENT_INVALID", "decision 缺少 card_id", {"group_id": group_id, "index": index})
        basis = decision.get("basis") or decision.get("reason")
        reviewer_kind = decision.get("reviewer_kind")
        confidence = decision.get("confidence")
        missing: list[str] = []
        if not isinstance(basis, str) or not basis.strip():
            missing.append("basis")
        if reviewer_kind not in REVIEWER_KINDS:
            missing.append("reviewer_kind")
        if isinstance(confidence, bool) or not isinstance(confidence, (int, float)) or not (0.0 <= float(confidence) <= 1.0):
            missing.append("confidence")
        if missing:
            raise DuplicateReviewError(
                "E_RELATION_REVIEW_FIELDS_REQUIRED",
                "judgment 行缺少必填字段（basis / reviewer_kind(llm|human|rule) / confidence∈[0,1]）",
                {"missing": missing, "action": action, "card_id": card_id, "group_id": group_id},
            )
        if len(str(basis)) > 500:
            raise DuplicateReviewError(
                "E_JUDGMENT_INVALID",
                "basis 长度必须 <= 500",
                {"field": "basis", "group_id": group_id, "card_id": card_id},
            )
        reviewer = decision.get("reviewer")
        if not isinstance(reviewer, str) or not reviewer.strip():
            reviewer = f"{reviewer_kind}:judgment"
        reviewed_at = decision.get("reviewed_at") or decision.get("time") or now
        if not isinstance(reviewed_at, str) or not reviewed_at.strip():
            reviewed_at = now
        expected_title = decision.get("title") if isinstance(decision.get("title"), str) else group.get("title")
        item: dict[str, Any] = {
            "card_id": card_id,
            "action": action,
            "group_id": group_id,
            "scene_id": group.get("scene_id"),
            "title": expected_title,
            "basis": str(basis).strip(),
            "reviewer_kind": reviewer_kind,
            "reviewer": reviewer.strip(),
            "confidence": float(confidence),
            "reviewed_at": str(reviewed_at),
        }
        if action == "supersede":
            target = decision.get("target_node_id") or decision.get("keep_id") or decision.get("target_card_id")
            if not isinstance(target, str) or not target.strip():
                raise DuplicateReviewError(
                    "E_JUDGMENT_INVALID",
                    "supersede 需要 target_node_id（或 keep_id）",
                    {"group_id": group_id, "card_id": card_id},
                )
            item["target_node_id"] = target
            if isinstance(decision.get("target_title"), str):
                item["target_title"] = decision.get("target_title")
        elif action == "merge":
            source_ids = decision.get("source_node_ids")
            if (
                not isinstance(source_ids, (list, tuple))
                or not all(isinstance(value, str) and value.strip() for value in source_ids)
                or not (2 <= len(source_ids) <= 10)
                or len(set(source_ids)) != len(source_ids)
            ):
                raise DuplicateReviewError(
                    "E_JUDGMENT_INVALID",
                    "merge 需要 2..10 个去重的 source_node_ids（T-1824 merge 语义）",
                    {"group_id": group_id, "card_id": card_id},
                )
            result = decision.get("result")
            if not isinstance(result, Mapping):
                result = {
                    "title": decision.get("result_title") or expected_title,
                    "content": decision.get("result_content") or decision.get("content"),
                }
                if decision.get("result_type"):
                    result["type"] = decision.get("result_type")
            if not isinstance(result, Mapping) or not isinstance(result.get("title"), str) or not isinstance(result.get("content"), str):
                raise DuplicateReviewError(
                    "E_JUDGMENT_INVALID",
                    "merge 需要 result{title,content}",
                    {"group_id": group_id, "card_id": card_id},
                )
            item["source_node_ids"] = list(source_ids)
            item["result"] = {
                key: value
                for key, value in {
                    "title": result.get("title"),
                    "content": result.get("content"),
                    "type": result.get("type"),
                }.items()
                if value is not None
            }
        return item

    # ------------------------------------------------------------------ sampling
    def _group_action(self, group: Mapping[str, Any]) -> str:
        actions = [decision.get("action") for decision in group.get("decisions") or ()]
        if "merge" in actions:
            return "merge"
        if "supersede" in actions:
            return "supersede"
        if actions and all(action == "keep" for action in actions):
            return "keep"
        if "review" in actions:
            return "review"
        if "keep" in actions:
            return "keep"
        return "review"

    def _evaluate_sampling(self, judgment: Mapping[str, Any], params: Mapping[str, Any], now: str) -> dict[str, Any]:
        sample_groups = self._int("dup_check.review_sample_groups")
        threshold = self._num("dup_check.review_agreement_threshold")
        groups = list(judgment.get("groups") or ())
        sample_n = min(max(0, sample_groups), len(groups))
        result: dict[str, Any] = {
            "performed": False,
            "sample_groups": sample_n,
            "configured_sample_groups": sample_groups,
            "agreement_threshold": threshold,
            "agreement": None,
            "passed": True,
            "stop_rejudgment": False,
            "samples": [],
            "reason": None,
        }
        if sample_n == 0:
            result["reason"] = "sample_groups_zero_or_no_groups"
            return result
        reviews = params.get("human_reviews")
        if reviews is None:
            ref = params.get("human_review_file")
            if isinstance(ref, str) and ref.strip():
                path = Path(ref)
                if path.exists():
                    try:
                        reviews = json.loads(path.read_text(encoding="utf-8"))
                    except (OSError, ValueError):
                        reviews = None
        if reviews is None:
            result["reason"] = "no_human_reviews_provided"
            result["samples_required"] = sample_n
            return result
        if isinstance(reviews, Mapping):
            reviews = [{"group_id": key, **value} if isinstance(value, Mapping) else {"group_id": key, "action": value} for key, value in reviews.items()]
        if not isinstance(reviews, list):
            raise DuplicateReviewError("E_REVIEW_SAMPLE_INVALID", "human_reviews 必须是数组")
        by_group: dict[str, dict[str, Any]] = {}
        for entry in reviews:
            if not isinstance(entry, Mapping):
                raise DuplicateReviewError("E_REVIEW_SAMPLE_INVALID", "human_reviews 行必须是对象")
            group_id = entry.get("group_id")
            action = entry.get("action")
            reviewer = entry.get("reviewer")
            reviewed_at = entry.get("reviewed_at") or entry.get("time")
            if not isinstance(group_id, str) or not group_id.strip() or action not in REVIEW_ACTIONS:
                raise DuplicateReviewError("E_REVIEW_SAMPLE_INVALID", "human_reviews 需要 group_id + action∈四类")
            if not isinstance(reviewer, str) or not reviewer.strip() or not isinstance(reviewed_at, str) or not reviewed_at.strip():
                raise DuplicateReviewError("E_REVIEW_SAMPLE_INVALID", "人工复核必须留痕 reviewer 与 reviewed_at")
            by_group[group_id] = {
                "group_id": group_id,
                "action": action,
                "reviewer": reviewer.strip(),
                "reviewed_at": reviewed_at.strip(),
            }
        sampled_groups = sorted(groups, key=lambda entry: str(entry.get("group_id")))[:sample_n]
        samples: list[dict[str, Any]] = []
        agree = 0
        for group in sampled_groups:
            group_id = str(group.get("group_id"))
            judgment_action = self._group_action(group)
            review = by_group.get(group_id)
            agreed = bool(review and review["action"] == judgment_action)
            if agreed:
                agree += 1
            samples.append(
                {
                    "group_id": group_id,
                    "judgment_action": judgment_action,
                    "human_action": review["action"] if review else None,
                    "agreed": agreed,
                    "reviewer": review["reviewer"] if review else None,
                    "reviewed_at": review["reviewed_at"] if review else None,
                }
            )
        agreement = agree / sample_n if sample_n else 1.0
        passed = agreement >= threshold
        result.update(
            {
                "performed": True,
                "agreement": round(agreement, 6),
                "passed": passed,
                "stop_rejudgment": not passed,
                "samples": samples,
                "agreed": agree,
                "reviewed_at": now,
                "reason": None if passed else "low_review_agreement",
            }
        )
        audit_path = self._output_root / "review-samples.jsonl"
        try:
            append_jsonl(
                audit_path,
                {
                    "at": now,
                    "sample_groups": sample_n,
                    "agreement": round(agreement, 6),
                    "threshold": threshold,
                    "passed": passed,
                    "stop_rejudgment": not passed,
                    "samples": samples,
                },
            )
        except OSError:
            pass
        return result

    # ------------------------------------------------------------------ validation / plan
    def _active_node(self, node_id: str) -> tuple[Any | None, str | None]:
        node = self._engine.nodes.get(node_id)
        if node is None:
            return None, "node_missing"
        if node.status != "active":
            return node, "node_archived"
        effective = self._engine.nodes.effective_status(node_id)
        if effective != "active":
            return node, "node_not_active"
        return node, None

    def _validate_item(
        self,
        decision: Mapping[str, Any],
        *,
        claimed_sources: set[str] | None = None,
        planned_mutated: set[str] | None = None,
    ) -> dict[str, Any]:
        """Validate one decision against current state; returns {ok, reason, ...}."""

        claimed = claimed_sources if claimed_sources is not None else set()
        mutated = planned_mutated if planned_mutated is not None else set()
        action = decision["action"]
        if action == "review":
            return {"ok": False, "reason": "review", "detail": "review 未判读不执行；不默认 supersede"}
        card_id = decision["card_id"]
        expected_title = decision.get("title")
        node, error = self._active_node(card_id)
        if error:
            return {"ok": False, "reason": error, "detail": f"节点 {card_id} 当前不满足 active 条件", "node_id": card_id}
        if expected_title is not None and node.title != expected_title:
            return {
                "ok": False,
                "reason": "title_changed",
                "detail": f"节点标题《{node.title}》与判读标题《{expected_title}》不一致",
                "node_id": card_id,
            }
        if action == "keep":
            if card_id in claimed:
                return {"ok": False, "reason": "duplicate_card_decision", "detail": "同一节点在本批已被其他动作占用", "node_id": card_id}
            snap = node_snapshot(node)
            return {"ok": True, "reason": None, "item": {"card_id": card_id, "action": "keep", "node": node, "before": snap}}
        if action == "supersede":
            target_id = decision["target_node_id"]
            if target_id == card_id:
                return {"ok": False, "reason": "self_target", "detail": "supersede 目标不能是自身", "node_id": card_id}
            if card_id in claimed:
                return {"ok": False, "reason": "duplicate_card_decision", "detail": "同一节点在本批已被其他动作占用", "node_id": card_id}
            if card_id in mutated:
                return {"ok": False, "reason": "source_mutated_in_batch", "detail": "源节点在本批前序动作中将变非 active", "node_id": card_id}
            if target_id in mutated:
                return {"ok": False, "reason": "target_mutated_in_batch", "detail": "目标节点在本批前序动作中将变非 active", "node_id": target_id}
            target, target_error = self._active_node(target_id)
            if target_error:
                reason = "target_missing" if target_error == "node_missing" else (
                    "target_archived" if target_error == "node_archived" else "target_not_active"
                )
                return {"ok": False, "reason": reason, "detail": f"目标节点 {target_id} 不可用（{target_error}）", "node_id": target_id}
            if target.scene_id != node.scene_id:
                return {"ok": False, "reason": "scene_mismatch", "detail": "源/目标不同 scene，不允许替代", "node_id": target_id}
            target_title = decision.get("target_title") or expected_title
            if target_title is not None and target.title != target_title:
                return {
                    "ok": False,
                    "reason": "target_title_mismatch",
                    "detail": f"目标节点标题《{target.title}》与判读标题《{target_title}》不一致",
                    "node_id": target_id,
                }
            if self._engine.edges.list(edge_type="supersede", src_id=card_id):
                return {"ok": False, "reason": "source_has_supersede_edge", "detail": "源节点已有替代出边", "node_id": card_id}
            existing = self._engine.edges.list(edge_type="supersede", src_id=card_id, dst_id=target_id)
            if existing:
                return {"ok": False, "reason": "already_superseded", "detail": "源→目标替代边已存在", "node_id": card_id}
            return {
                "ok": True,
                "reason": None,
                "item": {
                    "card_id": card_id,
                    "action": "supersede",
                    "source": node,
                    "target": target,
                    "target_node_id": target_id,
                    "before": {"nodes": {card_id: node_snapshot(node), target_id: node_snapshot(target)}},
                },
            }
        if action == "merge":
            source_ids = list(decision.get("source_node_ids") or ())
            if not source_ids:
                return {"ok": False, "reason": "merge_sources_missing", "detail": "merge 缺少 source_node_ids"}
            if any(source_id in claimed for source_id in source_ids):
                return {"ok": False, "reason": "duplicate_card_decision", "detail": "部分源节点在本批已被其他动作占用", "node_id": card_id}
            if any(source_id in mutated for source_id in source_ids):
                return {"ok": False, "reason": "source_mutated_in_batch", "detail": "源节点在本批前序动作中将变非 active"}
            if len(set(source_ids)) != len(source_ids):
                return {"ok": False, "reason": "duplicate_source", "detail": "merge 源节点重复"}
            if len(source_ids) < 2:
                return {"ok": False, "reason": "merge_requires_two_sources", "detail": "merge 需要至少 2 个 active 旧节点"}
            if self._relation_ops is None:
                return {"ok": False, "reason": "relation_ops_unavailable", "detail": "RelationOpsService 未装配"}
            params = self._policy_params()
            nodes: list[Any] = []
            scene_ids: set[Any] = set()
            for source_id in source_ids:
                source, source_error = self._active_node(source_id)
                if source_error:
                    reason = "node_archived" if source_error == "node_archived" else (
                        "node_not_active" if source_error == "node_not_active" else "target_missing"
                    )
                    return {"ok": False, "reason": reason, "detail": f"merge 源节点 {source_id} 不可用（{source_error}）", "node_id": source_id}
                if expected_title is not None and source.title != expected_title:
                    return {
                        "ok": False,
                        "reason": "title_changed",
                        "detail": f"merge 源节点标题《{source.title}》与判读标题《{expected_title}》不一致",
                        "node_id": source_id,
                    }
                scene_ids.add(source.scene_id)
                nodes.append(source)
            if len(scene_ids) != 1:
                return {"ok": False, "reason": "scene_mismatch", "detail": "merge 源节点必须同 scene"}
            result = decision.get("result") or {}
            title = result.get("title")
            content = result.get("content")
            if not isinstance(title, str) or not title.strip() or len(title) > params.title_max_chars:
                return {"ok": False, "reason": "result_title_invalid", "detail": f"merge 结果标题必须是 1..{params.title_max_chars} 字"}
            if not isinstance(content, str) or not content.strip() or len(content) > params.body_max_chars:
                return {"ok": False, "reason": "result_content_invalid", "detail": f"merge 结果正文必须是 1..{params.body_max_chars} 字"}
            return {
                "ok": True,
                "reason": None,
                "item": {
                    "card_id": card_id,
                    "action": "merge",
                    "source_node_ids": source_ids,
                    "nodes": nodes,
                    "result": dict(result),
                    "scene_id": nodes[0].scene_id,
                    "before": {"nodes": {source.id: node_snapshot(source) for source in nodes}},
                },
            }
        return {"ok": False, "reason": "unsupported_action", "detail": str(action)}

    # ------------------------------------------------------------------ preview
    def _binding_digest(
        self,
        *,
        judgment_sha: str,
        batch_id: str,
        planned_items: Sequence[Mapping[str, Any]],
        reviews: Sequence[Mapping[str, Any]],
        sampling: Mapping[str, Any],
        batch_cap: int,
    ) -> str:
        signature = {
            "op": "duplicate_review",
            "judgment_sha256": judgment_sha,
            "batch_id": batch_id,
            "batch_cap": batch_cap,
            "items": [
                {key: item.get(key) for key in ("card_id", "action", "target_node_id", "source_node_ids", "result", "group_id")}
                for item in planned_items
            ],
            "reviews": [
                {key: item.get(key) for key in ("card_id", "action", "group_id", "title")}
                for item in reviews
            ],
            "sampling": {
                "performed": sampling.get("performed"),
                "agreement": sampling.get("agreement"),
                "threshold": sampling.get("agreement_threshold"),
                "samples": [
                    {"group_id": sample.get("group_id"), "human_action": sample.get("human_action")}
                    for sample in sampling.get("samples") or ()
                ],
            },
        }
        return _sha256_text(_canonical(signature))

    def _new_batch_id(self, moment: datetime) -> str:
        suffix = secrets.token_hex(4)
        return f"dup-batch-{moment.strftime('%Y%m%dT%H%M%SZ')}-{suffix}"

    def preview_review(self, params: Mapping[str, Any] | None = None) -> dict[str, Any]:
        params = dict(params or {})
        moment = self._now()
        now = _compact_iso(moment)
        if not any(params.get(key) is not None for key in ("judgment", "judgment_data", "judgment_file", "judgment_draft_file")):
            draft = self.judgment_draft(now=moment)
            return {
                "ok": True,
                "status": "draft",
                "op": "duplicate_review",
                "read_only": True,
                "requires_judgment": True,
                "judgment_draft": draft,
                "planned": 0,
                "written": 0,
                "edges": 0,
                "plan": [],
                "skipped": [],
                "review": [],
                "batch_cap": self._int("maintenance.batch_max_nodes"),
                "sample_groups": self._int("dup_check.review_sample_groups"),
                "confirm_token": None,
                "warnings": ["judgment 未提供：返回只读规则草稿；补齐 basis/判读者/置信度并以 judgment 传入后才能取执行 token"],
            }
        judgment = self._load_judgment(params, now)
        judgment_sha = _sha256_text(_canonical(judgment))
        sampling = self._evaluate_sampling(judgment, params, now)
        if sampling.get("performed") and not sampling.get("passed"):
            return {
                "ok": False,
                "status": "stopped",
                "op": "duplicate_review",
                "reason_code": "low_review_agreement",
                "stop_rejudgment": True,
                "message": (
                    f"抽样人工复核一致率 {sampling.get('agreement')} 低于阈值 {sampling.get('agreement_threshold')}；"
                    "停止本批，请重新判读后再提交"
                ),
                "sampling": sampling,
                "judgment_sha256": judgment_sha,
                "confirm_token": None,
            }
        batch_cap = self._int("maintenance.batch_max_nodes")
        batch_id = self._new_batch_id(moment)
        plan: list[dict[str, Any]] = []
        skipped: list[dict[str, Any]] = []
        reviews: list[dict[str, Any]] = []
        claimed_sources: set[str] = set()
        planned_mutated: set[str] = set()
        planned_nodes = 0
        planned_edges = 0
        for group in judgment["groups"]:
            for decision in group["decisions"]:
                summary = {
                    "card_id": decision["card_id"],
                    "action": decision["action"],
                    "group_id": decision["group_id"],
                    "title": decision.get("title"),
                    "basis": decision["basis"],
                    "reviewer_kind": decision["reviewer_kind"],
                    "reviewer": decision["reviewer"],
                    "confidence": decision["confidence"],
                    "reviewed_at": decision["reviewed_at"],
                }
                if decision["action"] == "review":
                    reviews.append(dict(decision))
                    skipped.append(
                        {
                            **summary,
                            "reason": "review",
                            "detail": "review 未判读不执行；不默认 supersede（仅记录 review 行）",
                        }
                    )
                    continue
                outcome = self._validate_item(
                    decision, claimed_sources=claimed_sources, planned_mutated=planned_mutated
                )
                if not outcome["ok"]:
                    skipped.append({**summary, "reason": outcome.get("reason"), "detail": outcome.get("detail")})
                    continue
                item = outcome["item"]
                if item["action"] == "supersede":
                    cost = 2
                elif item["action"] == "merge":
                    cost = len(item["source_node_ids"])
                else:
                    cost = 1
                if planned_nodes + cost > batch_cap:
                    skipped.append(
                        {
                            **summary,
                            "reason": "batch_limit_exceeded",
                            "detail": f"本批节点预算 {batch_cap} 已用 {planned_nodes}，需要 {cost}",
                        }
                    )
                    continue
                planned_nodes += cost
                if item["action"] == "supersede":
                    planned_edges += 1
                    claimed_sources.add(item["card_id"])
                    planned_mutated.add(item["card_id"])
                elif item["action"] == "merge":
                    planned_edges += len(item["source_node_ids"])
                    claimed_sources.update(item["source_node_ids"])
                    planned_mutated.update(item["source_node_ids"])
                else:
                    claimed_sources.add(item["card_id"])
                plan.append(
                    {
                        **decision,
                        "cost_nodes": cost,
                        "scene_id": decision.get("scene_id") if decision.get("scene_id") is not None else (
                            item["source"].scene_id if item["action"] == "supersede" else (
                                item.get("scene_id") if item["action"] == "merge" else item["node"].scene_id
                            )
                        ),
                        "item_kind": item["action"],
                    }
                )
        binding = self._binding_digest(
            judgment_sha=judgment_sha,
            batch_id=batch_id,
            planned_items=plan,
            reviews=reviews,
            sampling=sampling,
            batch_cap=batch_cap,
        )
        preview_id = f"preview:dupreview:{secrets.token_hex(8)}"
        raw_token = secrets.token_urlsafe(24)
        expires_epoch = self._clock() + self._ttl
        expires_at = _compact_iso(datetime.fromtimestamp(expires_epoch, timezone.utc))
        entry = {
            "preview_id": preview_id,
            "raw_hash": _sha256_text(raw_token),
            "binding_digest": binding,
            "expires_epoch": expires_epoch,
            "created_at": now,
            "params_digest": self._params_digest(params),
            "judgment_sha256": judgment_sha,
            "judgment": judgment,
            "batch_id": batch_id,
            "batch_cap": batch_cap,
            "plan": plan,
            "reviews": reviews,
            "skipped": skipped,
            "sampling": sampling,
            "planned_nodes": planned_nodes,
            "planned_edges": planned_edges,
            "applied": None,
        }
        with self._lock:
            if len(self._previews) > 256:
                self._prune_previews()
            self._previews[preview_id] = entry
        return {
            "ok": True,
            "status": "preview",
            "op": "duplicate_review",
            "batch_id": batch_id,
            "batch_cap": batch_cap,
            "planned": len(plan),
            "planned_nodes": planned_nodes,
            "planned_edges": planned_edges,
            "plan": copy.deepcopy(plan),
            "reviews": copy.deepcopy(reviews),
            "skipped": copy.deepcopy(skipped),
            "review_count": len(reviews),
            "skipped_count": len(skipped),
            "judgment_sha256": judgment_sha,
            "sampling": sampling,
            "confirm_token": f"{preview_id}.{raw_token}",
            "expires_at": expires_at,
            "summary": (
                f"planned={len(plan)} (nodes={planned_nodes}, edges={planned_edges}) "
                f"reviews={len(reviews)} skipped={len(skipped)} cap={batch_cap}"
            ),
            "preview": {
                "operation": "duplicate_review",
                "batch_id": batch_id,
                "items": copy.deepcopy(plan),
                "skipped": copy.deepcopy(skipped),
                "sampling": sampling,
            },
        }

    def _prune_previews(self) -> None:
        now = self._clock()
        for key in [key for key, value in self._previews.items() if value["expires_epoch"] < now]:
            self._previews.pop(key, None)
        if len(self._previews) > 256:
            oldest = sorted(self._previews, key=lambda key: self._previews[key]["created_at"])[: len(self._previews) - 256]
            for key in oldest:
                self._previews.pop(key, None)

    def _params_digest(self, params: Mapping[str, Any]) -> str:
        relevant = {
            key: params.get(key)
            for key in (
                "judgment",
                "judgment_data",
                "judgment_file",
                "judgment_draft_file",
                "human_review_file",
                "strict_title",
            )
        }
        relevant["human_reviews"] = params.get("human_reviews")
        return _sha256_text(_canonical(relevant))

    def _parse_token(self, token: Any) -> tuple[str, str]:
        if not isinstance(token, str) or not token.strip() or "." not in token:
            raise DuplicateReviewError("E_RELATION_CONFIRM_TOKEN_INVALID", "confirm_token 缺失或格式无效；零状态变更")
        preview_id, _, raw = token.partition(".")
        if not preview_id or not raw:
            raise DuplicateReviewError("E_RELATION_CONFIRM_TOKEN_INVALID", "confirm_token 缺失或格式无效；零状态变更")
        return preview_id, raw

    # ------------------------------------------------------------------ apply
    def apply_review(
        self,
        params: Mapping[str, Any] | None = None,
        *,
        confirm: Any = False,
        confirm_token: Any = None,
        confirmed_by: Any = None,
        actor: Actor | None = None,
    ) -> dict[str, Any]:
        params = dict(params or {})
        if confirm is not True:
            raise DuplicateReviewError(
                "E_RELATION_CONFIRMATION_REQUIRED",
                "duplicate_review 必须显式确认：confirm=true + preview 签发的一次性 confirm_token",
                {"preview_required": True},
            )
        if not isinstance(confirm_token, str) or not confirm_token.strip():
            raise DuplicateReviewError(
                "E_RELATION_CONFIRMATION_REQUIRED",
                "duplicate_review 需要 preview 返回的 confirm_token",
                {"preview_required": True},
            )
        if (
            not isinstance(confirmed_by, str)
            or not confirmed_by.startswith("user:")
            or len(confirmed_by.strip()) <= len("user:")
        ):
            raise DuplicateReviewError(
                "E_RELATION_CONFIRMATION_REQUIRED",
                "duplicate_review 需要 confirmed_by=user:<id>（显式确认）",
                {"field": "confirmed_by"},
            )
        preview_id, raw = self._parse_token(confirm_token)
        with self._lock:
            entry = self._previews.get(preview_id)
            if entry is None:
                raise DuplicateReviewError("E_RELATION_CONFIRM_TOKEN_INVALID", "confirm_token 无效（preview 不存在）；零状态变更")
            if _sha256_text(raw) != entry["raw_hash"]:
                raise DuplicateReviewError("E_RELATION_CONFIRM_TOKEN_INVALID", "confirm_token 与预览不匹配；零状态变更")
            if entry.get("applied") is not None:
                if self._params_digest(params) != entry["params_digest"]:
                    raise DuplicateReviewError("E_RELATION_CONFIRM_TOKEN_INVALID", "confirm_token 已用于其他参数")
                replay = copy.deepcopy(entry["applied"])
                replay["idempotent_replay"] = True
                return replay
            if entry["expires_epoch"] < self._clock():
                raise DuplicateReviewError("E_RELATION_CONFIRM_TOKEN_INVALID", "confirm_token 已过期；请重新 preview")
            if self._params_digest(params) != entry["params_digest"]:
                raise DuplicateReviewError("E_RELATION_CONFIRM_TOKEN_INVALID", "confirm_token 绑定的参数与本次请求不一致")
        judgment = entry["judgment"]
        judgment_sha = entry["judgment_sha256"]
        sampling = entry["sampling"]
        if sampling.get("performed") and not sampling.get("passed"):
            return {
                "ok": False,
                "status": "stopped",
                "op": "duplicate_review",
                "reason_code": "low_review_agreement",
                "stop_rejudgment": True,
                "sampling": sampling,
            }
        binding = self._binding_digest(
            judgment_sha=judgment_sha,
            batch_id=entry["batch_id"],
            planned_items=entry["plan"],
            reviews=entry["reviews"],
            sampling=sampling,
            batch_cap=entry["batch_cap"],
        )
        if binding != entry["binding_digest"]:
            raise DuplicateReviewError("E_RELATION_CONFIRM_TOKEN_INVALID", "confirm_token 绑定内容不一致")
        batch_id = entry["batch_id"]
        batch_dir = self._output_root / batch_id
        batch_dir.mkdir(parents=True, exist_ok=True)
        manifest_path = batch_dir / "manifest.json"
        rollback_path = batch_dir / "rollback.jsonl"
        manifest_ref = str(manifest_path)
        user_actor = Actor("user", confirmed_by.strip())
        moment = self._now()
        now = _compact_iso(moment)
        written = 0
        edges_created = 0
        written_items: list[dict[str, Any]] = []
        skipped: list[dict[str, Any]] = [dict(item) for item in entry["skipped"]]
        rollback_rows: list[dict[str, Any]] = []
        review_rows: list[dict[str, Any]] = []
        claimed_sources: set[str] = set()
        mutated: set[str] = set()
        # review rows: append-only review records (never executed as replacement)
        for decision in entry["reviews"]:
            operation_id = self._engine.id_factory.new("op")
            node = self._engine.nodes.get(decision["card_id"])
            before = {"nodes": {decision["card_id"]: node_snapshot(node)}} if node is not None else {"nodes": {}}
            op_id = self._records.record(
                action="review",
                actor_id=decision.get("reviewer") or confirmed_by.strip(),
                source_node_ids=[decision["card_id"]],
                target_node_ids=[],
                before_snapshot=before,
                after_snapshot={"reviewed": True, "action": "review"},
                operation_id=operation_id,
                evidence=[{"kind": "event", "event_id": f"duplicate_review:{batch_id}:review:{decision['card_id']}"}],
                basis=decision["basis"],
                reviewer_kind=decision["reviewer_kind"],
                reviewer=decision.get("reviewer"),
                confidence=float(decision["confidence"]),
                batch_id=batch_id,
                manifest_ref=manifest_ref,
                metadata={
                    "group_id": decision["group_id"],
                    "reviewed_at": decision["reviewed_at"],
                    "judgment_sha256": judgment_sha,
                    "op": "duplicate_review",
                    "executed": False,
                },
                actor=user_actor,
            )
            row = {
                "kind": "review",
                "action": "review",
                "op_id": op_id,
                "card_id": decision["card_id"],
                "group_id": decision["group_id"],
                "basis": decision["basis"],
                "reviewer_kind": decision["reviewer_kind"],
                "reviewer": decision.get("reviewer"),
                "confidence": decision["confidence"],
                "reviewed_at": decision["reviewed_at"],
            }
            review_rows.append(row)
        for planned in entry["plan"]:
            summary = {
                "card_id": planned["card_id"],
                "action": planned["action"],
                "group_id": planned["group_id"],
                "title": planned.get("title"),
                "basis": planned["basis"],
                "reviewer_kind": planned["reviewer_kind"],
                "reviewer": planned["reviewer"],
                "confidence": planned["confidence"],
                "reviewed_at": planned["reviewed_at"],
            }
            outcome = self._validate_item(planned, claimed_sources=claimed_sources, planned_mutated=mutated)
            if not outcome["ok"]:
                skipped.append(
                    {
                        **summary,
                        "reason": outcome.get("reason"),
                        "detail": outcome.get("detail"),
                        "stage": "apply",
                    }
                )
                continue
            item = outcome["item"]
            if item["action"] == "keep":
                operation_id = self._engine.id_factory.new("op")
                snap = node_snapshot(item["node"])
                op_id = self._records.record(
                    action="keep",
                    actor_id=planned.get("reviewer") or confirmed_by.strip(),
                    source_node_ids=[item["card_id"]],
                    target_node_ids=[item["card_id"]],
                    before_snapshot={"nodes": {item["card_id"]: snap}, "edges": []},
                    after_snapshot={"nodes": {item["card_id"]: snap}, "edges": [], "kept": True},
                    operation_id=operation_id,
                    evidence=[{"kind": "event", "event_id": f"duplicate_review:{batch_id}:keep:{item['card_id']}"}],
                    basis=planned["basis"],
                    reviewer_kind=planned["reviewer_kind"],
                    reviewer=planned.get("reviewer"),
                    confidence=float(planned["confidence"]),
                    batch_id=batch_id,
                    manifest_ref=manifest_ref,
                    metadata={
                        "group_id": planned["group_id"],
                        "reviewed_at": planned["reviewed_at"],
                        "judgment_sha256": judgment_sha,
                        "op": "duplicate_review",
                        "chosen_action": "keep",
                    },
                    actor=user_actor,
                )
                claimed_sources.add(item["card_id"])
                written += 1
                written_items.append({**summary, "status": "written", "op_id": op_id, "nodes_changed": 0, "edges": 0})
                rollback_rows.append(
                    {
                        "kind": "noop",
                        "action": "keep",
                        "op_id": op_id,
                        "card_id": item["card_id"],
                        "group_id": planned["group_id"],
                        "batch_id": batch_id,
                        "reason": "keep 仅写入显式保留记录，无节点/边需要恢复",
                    }
                )
                continue
            if item["action"] == "supersede":
                source = item["source"]
                target = item["target"]
                target_id = item["target_node_id"]
                edge_candidate: dict[str, Any] = {}
                before_snapshot = {
                    "nodes": {
                        source.id: node_snapshot(source),
                        target_id: node_snapshot(target),
                    },
                    "edges": [],
                }
                try:
                    ctx = self._engine.issue_context(
                        operation_id=self._engine.id_factory.new("op"), actor=user_actor
                    )
                    edge = self._engine.edges.create_supersede(
                        source.id,
                        target_id,
                        [{"kind": "event", "event_id": f"duplicate_review:{batch_id}:supersede:{source.id}:{target_id}"}],
                        user_actor,
                        ctx,
                    )
                    edge_candidate["edge_id"] = edge.id
                    after_snapshot = {
                        "nodes": {target_id: node_snapshot(target)},
                        "edges": [
                            {
                                "edge_id": edge.id,
                                "src_id": source.id,
                                "dst_id": target_id,
                                "type": "supersede",
                                "state": "active",
                            }
                        ],
                    }
                    op_id = self._records.record(
                        action="supersede",
                        actor_id=planned.get("reviewer") or confirmed_by.strip(),
                        source_node_ids=[source.id],
                        target_node_ids=[target_id],
                        before_snapshot=before_snapshot,
                        after_snapshot=after_snapshot,
                        operation_id=self._engine.id_factory.new("op"),
                        evidence=[{"kind": "event", "event_id": f"duplicate_review:{batch_id}:op:{source.id}:{target_id}"}],
                        basis=planned["basis"],
                        reviewer_kind=planned["reviewer_kind"],
                        reviewer=planned.get("reviewer"),
                        confidence=float(planned["confidence"]),
                        batch_id=batch_id,
                        manifest_ref=manifest_ref,
                        metadata={
                            "group_id": planned["group_id"],
                            "reviewed_at": planned["reviewed_at"],
                            "judgment_sha256": judgment_sha,
                            "op": "duplicate_review",
                            "chosen_action": "supersede",
                            "target_existing": True,
                        },
                        actor=user_actor,
                    )
                except Exception as exc:  # noqa: BLE001 - batch keeps going with a truthful skip report
                    code = getattr(exc, "code", None) or type(exc).__name__
                    skipped.append(
                        {
                            **summary,
                            "reason": "write_failed",
                            "detail": str(getattr(exc, "message", None) or exc),
                            "engine_code": str(code),
                            "stage": "apply",
                            "edge_created": bool(edge_candidate.get("edge_id")),
                        }
                    )
                    continue
                claimed_sources.add(source.id)
                mutated.add(source.id)
                written += 1
                edges_created += 1
                written_items.append(
                    {
                        **summary,
                        "status": "written",
                        "op_id": op_id,
                        "nodes_changed": 0,
                        "edges": 1,
                        "edge_ids": [edge_candidate["edge_id"]],
                        "src_id": source.id,
                        "dst_id": target_id,
                    }
                )
                rollback_rows.append(
                    {
                        "kind": "relation_op",
                        "action": "supersede",
                        "target_existing": True,
                        "op_id": op_id,
                        "batch_id": batch_id,
                        "edge_ids": [edge_candidate["edge_id"]],
                        "src_id": source.id,
                        "dst_id": target_id,
                        "group_id": planned["group_id"],
                        "before": before_snapshot,
                        "after": after_snapshot,
                    }
                )
                continue
            if item["action"] == "merge":
                source_ids = list(item["source_node_ids"])
                result = dict(item["result"])
                basis = planned["basis"]
                try:
                    if self._relation_ops is None:
                        raise DuplicateReviewError("E_RELATION_OPS_UNAVAILABLE", "RelationOpsService 未装配")
                    preview = self._relation_ops.preview_merge(
                        source_ids,
                        result,
                        basis,
                        actor=user_actor,
                        scene_id=item.get("scene_id"),
                    )
                    applied = self._relation_ops.apply_merge(
                        source_ids,
                        result,
                        basis,
                        confirm_token=preview["confirm_token"],
                        confirm=True,
                        confirmed_by=confirmed_by.strip(),
                        actor=user_actor,
                        scene_id=item.get("scene_id"),
                        batch_id=batch_id,
                        manifest_ref=manifest_ref,
                    )
                except Exception as exc:  # noqa: BLE001
                    code = getattr(exc, "code", None) or type(exc).__name__
                    skipped.append(
                        {
                            **summary,
                            "reason": "merge_failed",
                            "detail": str(getattr(exc, "message", None) or exc),
                            "engine_code": str(code),
                            "stage": "apply",
                        }
                    )
                    continue
                op_id = applied["operation_id"]
                edge_ids = [edge["edge_id"] for edge in applied.get("supersede_edges") or ()]
                record = self._engine.relation_ops.get(op_id)
                claimed_sources.update(source_ids)
                mutated.update(source_ids)
                written += 1
                edges_created += len(edge_ids)
                written_items.append(
                    {
                        **summary,
                        "status": "written",
                        "op_id": op_id,
                        "result_node_id": applied.get("result_node_id"),
                        "nodes_changed": len(source_ids) + 1,
                        "edges": len(edge_ids),
                        "edge_ids": edge_ids,
                        "archived_node_ids": list(applied.get("archived_node_ids") or ()),
                    }
                )
                rollback_rows.append(
                    {
                        "kind": "relation_op",
                        "action": "merge",
                        "op_id": op_id,
                        "batch_id": batch_id,
                        "source_node_ids": source_ids,
                        "result_node_id": applied.get("result_node_id"),
                        "edge_ids": edge_ids,
                        "group_id": planned["group_id"],
                        "before_snapshot": copy.deepcopy(record.before_snapshot) if record is not None else item.get("before"),
                        "after_snapshot": copy.deepcopy(record.after_snapshot) if record is not None else {},
                    }
                )
                continue
        # write rollback jsonl + manifest + report
        with open(rollback_path, "w", encoding="utf-8", newline="\n") as handle:
            for row in rollback_rows:
                handle.write(json.dumps(row, ensure_ascii=False, separators=(",", ":")) + "\n")
        rollback_sha = _sha256_file(rollback_path)
        manifest = {
            "manifest_version": 1,
            "op": "duplicate_review",
            "batch_id": batch_id,
            "created_at": now,
            "confirmed_by": confirmed_by.strip(),
            "judgment_sha256": judgment_sha,
            "basis_summary": "同标题判读批（basis/判读者/置信度/时间逐条记录）",
            "batch_cap": entry["batch_cap"],
            "sampling": sampling,
            "planned": len(entry["plan"]),
            "written": written,
            "edges": edges_created,
            "skipped": skipped,
            "skipped_count": len(skipped),
            "items": written_items,
            "reviews": review_rows,
            "review_count": len(review_rows),
            "rollback_file": str(rollback_path),
            "rollback_sha256": rollback_sha,
            "rollback_rows": len(rollback_rows),
        }
        manifest_path.write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
        report = {
            "ok": True,
            "status": "applied",
            "op": "duplicate_review",
            "batch_id": batch_id,
            "manifest_file": str(manifest_path),
            "manifest_ref": str(manifest_path),
            "rollback_file": str(rollback_path),
            "rollback_sha256": rollback_sha,
            "rollback_rows": len(rollback_rows),
            "planned": len(entry["plan"]),
            "written": written,
            "edges": edges_created,
            "skipped": skipped,
            "skipped_count": len(skipped),
            "skipped_exec": [item for item in skipped if item.get("stage") == "apply"],
            "kept": sum(1 for item in written_items if item["action"] == "keep"),
            "superseded": sum(1 for item in written_items if item["action"] == "supersede"),
            "merged": sum(1 for item in written_items if item["action"] == "merge"),
            "review_count": len(review_rows),
            "reviews": review_rows,
            "remaining": max(0, len(entry["plan"]) - written),
            "sampling": sampling,
            "judgment_sha256": judgment_sha,
            "batch_cap": entry["batch_cap"],
            "items": written_items,
            "reconciliation": {
                "planned_matches_manifest": len(entry["plan"]) == manifest["planned"],
                "written_matches_manifest": written == manifest["written"],
                "edges_matches_manifest": edges_created == manifest["edges"],
                "skipped_matches_manifest": len(skipped) == manifest["skipped_count"],
                "rollback_sha256": rollback_sha,
            },
            "idempotent_replay": False,
        }
        (batch_dir / "report.json").write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
        with self._lock:
            entry["applied"] = copy.deepcopy(report)
        return report

    # ------------------------------------------------------------------ rollback
    def _load_batch_manifest(self, *, rollback_file: Any = None, manifest_file: Any = None, batch_id: Any = None) -> tuple[Path, dict[str, Any], list[dict[str, Any]]]:
        manifest_path: Path | None = None
        rollback_path: Path | None = None
        if isinstance(manifest_file, str) and manifest_file.strip():
            manifest_path = Path(manifest_file)
        if isinstance(rollback_file, str) and rollback_file.strip():
            candidate = Path(rollback_file)
            if candidate.suffix.lower() == ".json" and candidate.name != "rollback.jsonl":
                manifest_path = candidate
            else:
                rollback_path = candidate
        if manifest_path is None and rollback_path is not None:
            sibling = rollback_path.with_name("manifest.json")
            if sibling.exists():
                manifest_path = sibling
        if manifest_path is None and isinstance(batch_id, str) and batch_id.strip():
            manifest_path = self._output_root / batch_id.strip() / "manifest.json"
        if manifest_path is None and rollback_path is None:
            raise DuplicateReviewError("E_ROLLBACK_FILE_REQUIRED", "需要 rollback_file / manifest_file / batch_id")
        manifest: dict[str, Any] = {}
        if manifest_path is not None and manifest_path.exists():
            try:
                manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
            except (OSError, ValueError) as exc:
                raise DuplicateReviewError("E_ROLLBACK_FILE_INVALID", f"manifest 无法解析：{exc}") from exc
            declared = manifest.get("rollback_file")
            if rollback_path is None and isinstance(declared, str) and declared.strip():
                rollback_path = Path(declared)
                if not rollback_path.is_absolute():
                    rollback_path = manifest_path.parent / rollback_path
        if rollback_path is None:
            raise DuplicateReviewError("E_ROLLBACK_FILE_INVALID", "找不到 rollback.jsonl 指针")
        if not rollback_path.exists():
            raise DuplicateReviewError("E_ROLLBACK_FILE_INVALID", f"rollback 文件不存在：{rollback_path}")
        rows: list[dict[str, Any]] = []
        with open(rollback_path, "r", encoding="utf-8") as handle:
            for line_number, line in enumerate(handle, start=1):
                if not line.strip():
                    continue
                try:
                    row = json.loads(line)
                except ValueError as exc:
                    raise DuplicateReviewError("E_ROLLBACK_FILE_INVALID", f"rollback 第 {line_number} 行 JSON 非法") from exc
                if not isinstance(row, dict):
                    raise DuplicateReviewError("E_ROLLBACK_FILE_INVALID", f"rollback 第 {line_number} 行必须是对象")
                rows.append(row)
        if manifest and manifest.get("rollback_sha256"):
            actual = _sha256_file(rollback_path)
            if actual != manifest["rollback_sha256"]:
                raise DuplicateReviewError("E_ROLLBACK_FILE_INVALID", "rollback.jsonl 的 sha256 与 manifest 不一致")
        return manifest_path or rollback_path, manifest, rows

    def rollback(
        self,
        rollback_file: Any = None,
        *,
        manifest_file: Any = None,
        batch_id: Any = None,
        apply_changes: Any = False,
        confirmed_by: Any = None,
        reason: Any = None,
    ) -> dict[str, Any]:
        manifest_path, manifest, rows = self._load_batch_manifest(
            rollback_file=rollback_file, manifest_file=manifest_file, batch_id=batch_id
        )
        batch_id_value = manifest.get("batch_id") or (
            manifest_path.parent.name if manifest_path.name == "manifest.json" else None
        )
        dry_run = apply_changes is not True
        operator = confirmed_by if isinstance(confirmed_by, str) and confirmed_by.strip() else "user:maintenance"
        if not operator.startswith("user:"):
            operator = f"user:{operator}"
        actor = Actor("user", operator)
        now_moment = self._now()
        now = _compact_iso(now_moment)
        planned_rows: list[dict[str, Any]] = []
        for row in rows:
            if row.get("kind") == "noop":
                planned_rows.append({"action": row.get("action"), "op_id": row.get("op_id"), "status": "noop", "reason": row.get("reason")})
            elif row.get("kind") == "review":
                planned_rows.append({"action": "review", "op_id": row.get("op_id"), "status": "noop", "reason": "review 记录只追加，无需回滚"})
            else:
                planned_rows.append(
                    {
                        "action": row.get("action"),
                        "op_id": row.get("op_id"),
                        "target_existing": bool(row.get("target_existing")),
                        "edge_ids": list(row.get("edge_ids") or ()),
                        "status": "planned",
                    }
                )
        if dry_run:
            return {
                "ok": True,
                "status": "dry_run",
                "op": "duplicate_review",
                "apply_changes": False,
                "dry_run": True,
                "batch_id": batch_id_value,
                "manifest_file": str(manifest_path),
                "rows_total": len(rows),
                "planned": planned_rows,
                "planned_count": sum(1 for item in planned_rows if item["status"] == "planned"),
                "note": "apply_changes=false：仅预览回滚计划，零状态变更",
            }
        results: list[dict[str, Any]] = []
        rolled_back = 0
        already = 0
        failed = 0
        for row, planned_row in zip(rows, planned_rows):
            if planned_row["status"] == "noop":
                results.append(planned_row)
                continue
            op_id = row.get("op_id")
            try:
                if not isinstance(op_id, str) or not op_id.strip():
                    raise DuplicateReviewError("E_ROLLBACK_FILE_INVALID", "rollback 行缺少 op_id")
                existing_rollback = self._engine.relation_ops.list(action="rollback", rollback_of_op_id=op_id)
                if existing_rollback:
                    already += 1
                    results.append({"action": row.get("action"), "op_id": op_id, "status": "already_rolled_back"})
                    continue
                original = self._engine.relation_ops.get(op_id)
                if original is None:
                    raise DuplicateReviewError("E_RELATION_OP_NOT_FOUND", f"关系操作记录不存在：{op_id}", {"op_id": op_id})
                if row.get("action") == "supersede" and row.get("target_existing"):
                    rollback_op_id = self._engine.id_factory.new("relation_op")
                    operation_id = self._engine.id_factory.new("op")
                    rollback_op_id = self._records.record(
                        action="rollback",
                        actor_id=operator,
                        source_node_ids=list(original.target_node_ids),
                        target_node_ids=list(original.source_node_ids),
                        before_snapshot={
                            "nodes": row.get("before"),
                            "edges": list(original.after_snapshot.get("edges") or ()),
                        },
                        after_snapshot={
                            "nodes": {},
                            "edges": list(row.get("after", {}).get("edges") or original.after_snapshot.get("edges") or ()),
                            "rollback_of": op_id,
                        },
                        operation_id=operation_id,
                        evidence=[{"kind": "event", "event_id": f"duplicate_review_rollback:{batch_id_value}:{op_id}"}],
                        basis=(str(reason).strip()[:500] if isinstance(reason, str) and reason.strip() else f"rollback duplicate_review batch:{batch_id_value}"),
                        reviewer_kind="human",
                        reviewer=operator,
                        batch_id=batch_id_value,
                        manifest_ref=str(manifest_path),
                        metadata={
                            "tool": "maintenance_rollback",
                            "rollback_action": "supersede",
                            "target_existing": True,
                            "batch_id": batch_id_value,
                        },
                        rollback_of_op_id=op_id,
                        actor=actor,
                        op_id=rollback_op_id,
                    )
                    edge_results = []
                    for edge_id in row.get("edge_ids") or ():
                        ctx = self._engine.issue_context(
                            operation_id=self._engine.id_factory.new("op"), actor=actor
                        )
                        self._engine.edges.revoke_edge(
                            edge_id,
                            created_by_op_id=op_id,
                            rollback_op_id=rollback_op_id,
                            evidence=[{"kind": "event", "event_id": f"duplicate_review_rollback:{batch_id_value}:{edge_id}"}],
                            ctx=ctx,
                        )
                        edge_results.append(edge_id)
                    rolled_back += 1
                    results.append(
                        {
                            "action": "supersede",
                            "op_id": op_id,
                            "status": "rolled_back",
                            "rollback_op_id": rollback_op_id,
                            "revoked_edge_ids": edge_results,
                        }
                    )
                else:
                    rollback_op_id = self._engine.id_factory.new("relation_op")
                    operation_id = self._engine.id_factory.new("op")
                    self._engine.submit(
                        RelationRollbackOp(
                            op_id=rollback_op_id,
                            rollback_of_op_id=op_id,
                            basis=(str(reason).strip()[:500] if isinstance(reason, str) and reason.strip() else f"rollback duplicate_review batch:{batch_id_value}"),
                            invoked_by=operator,
                            metadata={
                                "tool": "maintenance_rollback",
                                "batch_id": batch_id_value,
                                "confirmed_by": operator,
                            },
                            batch_id=batch_id_value,
                            manifest_ref=str(manifest_path),
                        ),
                        self._engine.issue_context(operation_id=operation_id, actor=actor),
                    )
                    rolled_back += 1
                    results.append(
                        {
                            "action": row.get("action"),
                            "op_id": op_id,
                            "status": "rolled_back",
                            "rollback_op_id": rollback_op_id,
                        }
                    )
            except Exception as exc:  # noqa: BLE001
                failed += 1
                results.append(
                    {
                        "action": row.get("action"),
                        "op_id": op_id,
                        "status": "failed",
                        "error_code": getattr(exc, "code", None) or type(exc).__name__,
                        "message": str(getattr(exc, "message", None) or exc),
                    }
                )
        report = {
            "ok": failed == 0,
            "status": "applied" if failed == 0 else ("partial" if rolled_back else "failed"),
            "op": "duplicate_review",
            "apply_changes": True,
            "dry_run": False,
            "batch_id": batch_id_value,
            "manifest_file": str(manifest_path),
            "rolled_back_at": now,
            "confirmed_by": operator,
            "rows_total": len(rows),
            "rolled_back": rolled_back,
            "already_rolled_back": already,
            "failed": failed,
            "results": results,
            "reason": reason,
        }
        try:
            report_path = manifest_path.parent / f"rollback-report-{now_moment.strftime('%Y%m%dT%H%M%S')}.json"
            report_path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
            report["report_file"] = str(report_path)
        except OSError:
            pass
        return report

    # ------------------------------------------------------------------ read-only scan
    def scan_duplicates(self, params: Mapping[str, Any] | None = None) -> dict[str, Any]:
        """Read-only duplicate scan shared by maintenance_preview(op='duplicates')."""

        params = dict(params or {})
        draft = self.judgment_draft(now=self._now())
        limit = params.get("limit")
        groups = draft["groups"]
        if isinstance(limit, int) and not isinstance(limit, bool) and limit >= 0:
            groups = groups[:limit]
        return {
            "ok": True,
            "read_only": True,
            "op": "duplicates",
            "generated_at": draft["generated_at"],
            "groups": groups,
            "group_count": len(groups),
            "card_count": sum(len(group["node_ids"]) for group in groups),
            "pending_total": draft["group_count"],
            "note": "duplicates op 仅只读扫描；执行需以 judgment 走 duplicate_review 显式确认批",
        }
