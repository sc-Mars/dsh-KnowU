"""Derived upper-level summaries over explicit structural parent/child edges (5740).

The summary is a *view*, never a second source of truth:

* membership comes exclusively from active ``structural`` edges whose direction
  is lower/child -> upper/parent (``src_id`` is a child of ``dst_id``);
* no hierarchy node type, table or edge type is created and no member node is
  modified;
* every item carries verbatim member conclusions and member ids, so the
  rendered text can be checked line by line against the member nodes;
* trimming uses only the registered ``inject.hierarchy.*`` parameters
  (``enabled``/``max_items``/``max_members``/``max_levels``).  There is no
  hard-coded token or character budget.
"""

from __future__ import annotations

import math
from typing import Any, Iterable, Mapping, Sequence

from m2_memory_policy.parameters import ParameterStore


class HierarchySummaryService:
    """Read-only hierarchy summary/trimming service (M3)."""

    def __init__(self, engine: Any, *, parameters: Any | None = None) -> None:
        self._engine = engine
        self._parameters = parameters

    # ------------------------------------------------------------- parameters
    def _params(self) -> Any:
        if self._parameters is None:
            self._parameters = ParameterStore()
        return self._parameters

    def _limits(self) -> dict[str, Any]:
        store = self._params()
        return {
            "enabled": bool(store.get_bool("inject.hierarchy.enabled")),
            "max_items": int(store.get_int("inject.hierarchy.max_items")),
            "max_members": int(store.get_int("inject.hierarchy.max_members")),
            "max_levels": int(store.get_int("inject.hierarchy.max_levels")),
        }

    @staticmethod
    def _positive_int(name: str, value: Any) -> int:
        if isinstance(value, bool) or not isinstance(value, int) or value < 1:
            raise ValueError(f"{name} must be an integer >= 1")
        return value

    # ------------------------------------------------------------- raw membership (structural only)
    def structural_children(self) -> dict[str, list[str]]:
        """Return ``{parent_id: [child_id, ...]}`` from active structural edges."""

        children: dict[str, list[str]] = {}
        for edge in self._engine.edges.list(edge_type="structural", status="active"):
            children.setdefault(edge.dst_id, []).append(edge.src_id)
        for values in children.values():
            values.sort()
        return children

    def collect_members(
        self,
        parent_id: str,
        *,
        max_levels: int,
    ) -> tuple[list[dict[str, Any]], bool]:
        """Collect descendants within ``max_levels`` structural hops.

        Returns ``(members, levels_truncated)``.  Only stored-active and
        effective-active member nodes are included; missing nodes are skipped.
        """

        children = self.structural_children()
        collected: list[dict[str, Any]] = []
        frontier: list[tuple[str, tuple[str, ...], int]] = [(parent_id, (parent_id,), 0)]
        seen_paths: set[tuple[str, ...]] = set()
        levels_truncated = False
        while frontier:
            current, path, depth = frontier.pop(0)
            if depth >= max_levels:
                if children.get(current):
                    levels_truncated = True
                continue
            for child in children.get(current, ()):  # deterministic order
                if child in path:
                    continue  # defensive cycle guard
                child_path = path + (child,)
                if child_path in seen_paths:
                    continue
                seen_paths.add(child_path)
                record = self._engine.nodes.get(child)
                if record is None or record.status != "active":
                    continue
                if self._effective_active(child) is False:
                    continue
                if record.body.strip():
                    conclusion = record.body
                else:
                    conclusion = record.title
                collected.append(
                    {
                        "node_id": child,
                        "title": record.title,
                        "conclusion": conclusion,
                        "depth": depth + 1,
                        "parent_id": current,
                        "path_node_ids": list(child_path),
                        "updated_at": record.updated_at,
                    }
                )
                frontier.append((child, child_path, depth + 1))
        return collected, levels_truncated

    def _effective_active(self, node_id: str) -> bool:
        method = getattr(self._engine.nodes, "effective_status", None)
        if not callable(method):
            return True
        try:
            return method(node_id) == "active"
        except Exception:  # noqa: BLE001 - derived status failure must not break the view
            return True

    # ------------------------------------------------------------- building
    def summary_for(
        self,
        parent_id: str,
        *,
        priorities: Mapping[str, float] | None = None,
        max_items: int | None = None,
        max_members: int | None = None,
        max_levels: int | None = None,
        enabled: bool | None = None,
    ) -> dict[str, Any]:
        """Build one derived summary; parameter keys are read unless overridden."""

        base: dict[str, Any] = {
            "enabled": False,
            "degraded": False,
            "error": None,
            "parent_id": parent_id,
            "parent_title": None,
            "items": [],
            "members": [],
            "member_ids": [],
            "content": "",
            "levels": 0,
            "limits": {},
            "truncated": {"items": False, "members": False, "levels": False},
            "structural_member_total": 0,
        }
        try:
            limits = self._limits()
            if max_items is not None:
                limits["max_items"] = self._positive_int("max_items", max_items)
            if max_members is not None:
                limits["max_members"] = self._positive_int("max_members", max_members)
            if max_levels is not None:
                limits["max_levels"] = self._positive_int("max_levels", max_levels)
            if enabled is not None:
                limits["enabled"] = bool(enabled)
            base["limits"] = {
                "max_items": limits["max_items"],
                "max_members": limits["max_members"],
                "max_levels": limits["max_levels"],
            }
            if not limits["enabled"]:
                base["enabled"] = False
                return base
            base["enabled"] = True
            parent = self._engine.nodes.get(parent_id)
            base["parent_title"] = parent.title if parent is not None else None
            collected, levels_truncated = self.collect_members(
                parent_id, max_levels=limits["max_levels"]
            )
            base["structural_member_total"] = len(collected)
            priority_map: dict[str, float] = {}
            if priorities is not None:
                if not isinstance(priorities, Mapping):
                    raise ValueError("priorities must be a mapping of node_id to number")
                for key, value in priorities.items():
                    if (
                        isinstance(value, bool)
                        or not isinstance(value, (int, float))
                        or not math.isfinite(float(value))
                    ):
                        raise ValueError("priorities values must be finite numbers")
                    priority_map[str(key)] = float(value)
            ordered = sorted(
                collected,
                key=lambda member: (
                    -priority_map.get(member["node_id"], 0.0),
                    member["depth"],
                    member["node_id"],
                ),
            )
            members_truncated = len(ordered) > limits["max_members"]
            selected = ordered[: limits["max_members"]]
            # Group selected members by depth level (one summary item per level).
            level_groups: dict[int, list[dict[str, Any]]] = {}
            for member in selected:
                level_groups.setdefault(member["depth"], []).append(member)
            ordered_levels = sorted(level_groups)
            items_truncated = len(ordered_levels) > limits["max_items"]
            kept_levels = ordered_levels[: limits["max_items"]]
            items: list[dict[str, Any]] = []
            for level in kept_levels:
                group = level_groups[level]
                items.append(self._make_item(level, group))
            referenced = [member for item in items for member in item["members"]]
            base["items"] = items
            base["members"] = referenced
            base["member_ids"] = [member["node_id"] for member in referenced]
            base["levels"] = max((item["level"] for item in items), default=0)
            base["content"] = self._render_content(
                parent_id, base["parent_title"], items
            )
            base["truncated"] = {
                "items": bool(items_truncated),
                "members": bool(members_truncated),
                "levels": bool(levels_truncated),
            }
            return base
        except Exception as exc:  # noqa: BLE001 - injection helpers degrade silently
            base["enabled"] = False
            base["degraded"] = True
            base["error"] = {
                "code": getattr(exc, "code", None) or type(exc).__name__,
                "message": str(exc)[:400],
            }
            return base

    @staticmethod
    def _make_item(level: int, members: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
        copied = [dict(member) for member in members]
        parts = [
            f"[{member['node_id']}] {member['title']}：{member['conclusion']}"
            for member in copied
        ]
        return {
            "item_id": f"level:{level}",
            "level": level,
            "member_ids": [member["node_id"] for member in copied],
            "members": copied,
            "content": f"层级 {level}：" + "；".join(parts),
        }

    @staticmethod
    def _render_content(
        parent_id: str, parent_title: str | None, items: Sequence[Mapping[str, Any]]
    ) -> str:
        if not items:
            return ""
        lines = [f"层级摘要[{parent_id}] {parent_title or ''}".rstrip()]
        for item in items:
            lines.append(str(item["content"]))
        return "\n".join(lines)

    # ------------------------------------------------------------- trimming
    def trim_summary(
        self,
        summary: Mapping[str, Any],
        *,
        max_items: int | None = None,
        max_members: int | None = None,
        max_levels: int | None = None,
    ) -> dict[str, Any]:
        """Re-trim an existing summary without touching storage (pure view operation)."""

        base = dict(summary)
        limits = dict(summary.get("limits") or {})
        new_items = self._positive_int(
            "max_items", max_items if max_items is not None else limits.get("max_items")
        )
        new_members = self._positive_int(
            "max_members",
            max_members if max_members is not None else limits.get("max_members"),
        )
        new_levels = self._positive_int(
            "max_levels",
            max_levels if max_levels is not None else limits.get("max_levels"),
        )
        old_trunc = dict(summary.get("truncated") or {})
        items = list(summary.get("items") or [])
        allowed_items = [item for item in items if int(item.get("level", 0)) <= new_levels]
        levels_dropped = len(allowed_items) != len(items)
        items_dropped = len(allowed_items) > new_items
        chosen = allowed_items[:new_items]
        remaining = new_members
        rebuilt: list[dict[str, Any]] = []
        members_dropped = False
        for item in chosen:
            kept: list[dict[str, Any]] = []
            for member in item.get("members") or []:
                if remaining <= 0:
                    members_dropped = True
                    continue
                kept.append(dict(member))
                remaining -= 1
            if len(kept) != len(item.get("members") or []):
                members_dropped = True
            if kept:
                rebuilt.append(self._make_item(int(item["level"]), kept))
        referenced = [member for item in rebuilt for member in item["members"]]
        base["items"] = rebuilt
        base["members"] = referenced
        base["member_ids"] = [member["node_id"] for member in referenced]
        base["levels"] = max((item["level"] for item in rebuilt), default=0)
        base["content"] = self._render_content(
            str(summary.get("parent_id", "")), summary.get("parent_title"), rebuilt
        )
        base["limits"] = {
            "max_items": new_items,
            "max_members": new_members,
            "max_levels": new_levels,
        }
        base["truncated"] = {
            "items": bool(old_trunc.get("items")) or items_dropped,
            "members": bool(old_trunc.get("members")) or members_dropped,
            "levels": bool(old_trunc.get("levels")) or levels_dropped,
        }
        base["enabled"] = bool(summary.get("enabled", False)) and bool(rebuilt or items)
        return base

    # ------------------------------------------------------------- injection candidate view
    def summaries_for(
        self,
        parent_ids: Iterable[str],
        *,
        priorities: Mapping[str, float] | None = None,
        max_items: int | None = None,
        max_members: int | None = None,
        max_levels: int | None = None,
        enabled: bool | None = None,
    ) -> dict[str, Any]:
        """Build summaries for several candidate parent nodes (order-preserving)."""

        response: dict[str, Any] = {
            "enabled": False,
            "degraded": False,
            "error": None,
            "summaries": [],
            "count": 0,
        }
        try:
            limits = self._limits()
            if enabled is not None:
                limits["enabled"] = bool(enabled)
            if not limits["enabled"]:
                response["enabled"] = False
                return response
            response["enabled"] = True
            seen: set[str] = set()
            summaries: list[dict[str, Any]] = []
            for parent_id in parent_ids:
                if not isinstance(parent_id, str) or not parent_id or parent_id in seen:
                    continue
                seen.add(parent_id)
                summary = self.summary_for(
                    parent_id,
                    priorities=priorities,
                    max_items=max_items if max_items is not None else limits["max_items"],
                    max_members=max_members if max_members is not None else limits["max_members"],
                    max_levels=max_levels if max_levels is not None else limits["max_levels"],
                    enabled=True,
                )
                if summary.get("degraded"):
                    response["degraded"] = True
                    if response["error"] is None:
                        response["error"] = summary.get("error")
                    continue
                if summary.get("items"):
                    summaries.append(summary)
            response["summaries"] = summaries
            response["count"] = len(summaries)
            return response
        except Exception as exc:  # noqa: BLE001 - injection candidates degrade silently
            response["enabled"] = False
            response["degraded"] = True
            response["error"] = {
                "code": getattr(exc, "code", None) or type(exc).__name__,
                "message": str(exc)[:400],
            }
            response["summaries"] = []
            response["count"] = 0
            return response

    def build_injection_summaries(
        self, parent_ids: Iterable[str], **kwargs: Any
    ) -> dict[str, Any]:
        """Alias with an explicit name for T-1834/T-1831 wiring."""

        return self.summaries_for(parent_ids, **kwargs)
