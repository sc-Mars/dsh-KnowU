"""Tests for structural-only hierarchy summaries and parameter trimming (5740)."""

from __future__ import annotations

import copy
import json
import sqlite3
import tempfile
import unittest
from pathlib import Path

from m2_memory_policy.parameters import ParameterStore
from m3_data_governance.hierarchy import HierarchySummaryService
from tests.m1_memory_core.storage_test_support import (
    MutableClock,
    context,
    make_engine,
    make_node,
    observation_evidence,
    user_actor,
)


class HierarchySummaryTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="knowu-hierarchy-")
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.clock = MutableClock()
        self.engine = make_engine(self.root / "bank", clock=self.clock)
        self.addCleanup(self.engine.close)
        self.overrides = self.root / "parameters.json"
        self.overrides.write_text(
            json.dumps({"schema_version": 1, "overrides": {}}), encoding="utf-8"
        )
        self.store = ParameterStore(self.overrides)
        self.actor = user_actor()

        def node(identifier, title, body):
            return make_node(
                self.engine, title=title, body=body, node_id=identifier, actor=self.actor
            )

        self.parent = node("p-root", "项目总览", "项目总览结论")
        self.c1 = node("c-1", "子项一", "子项一结论")
        self.c2 = node("c-2", "子项二", "子项二结论")
        self.c3 = node("c-3", "子项三", "子项三结论")
        self.g1 = node("g-1", "孙项一", "孙项一结论")
        self.gg = node("gg-1", "曾孙项", "曾孙项结论")
        self.unrelated = node("u-1", "无关节点", "无关正文")
        self.related_only = node("r-1", "相关节点", "相关正文")
        self.structural = []
        for index, (child, parent) in enumerate(
            [
                (self.c1, self.parent),
                (self.c2, self.parent),
                (self.c3, self.parent),
                (self.g1, self.c1),
                (self.gg, self.g1),
            ]
        ):
            edge = self.engine.edges.create_structural(
                child.id, parent.id, observation_evidence(f"成员关系{index}"),
                self.actor, context(self.engine, f"op:mem:{index}", self.actor),
            )
            self.structural.append(edge)
        self.related_edge = self.engine.edges.get_or_create_related(
            self.parent.id, self.related_only.id, self.actor,
            context(self.engine, "op:related", self.actor),
        )

    def set_params(self, **values):
        self.overrides.write_text(
            json.dumps({"schema_version": 1, "overrides": values}), encoding="utf-8"
        )
        diagnostics = self.store.reload()
        self.assertFalse([item for item in diagnostics if item.severity == "error"])

    def service(self):
        return HierarchySummaryService(self.engine, parameters=self.store)

    def test_summary_members_come_only_from_structural_edges_and_are_traceable(self):
        summary = self.service().summary_for(self.parent.id)
        self.assertTrue(summary["enabled"])
        self.assertFalse(summary["degraded"])
        expected_ids = {
            self.c1.id, self.c2.id, self.c3.id, self.g1.id, self.gg.id
        }
        self.assertEqual(set(summary["member_ids"]), expected_ids)
        self.assertEqual(len(summary["member_ids"]), len(set(summary["member_ids"])))
        all_members = {member["node_id"]: member for member in summary["members"]}
        self.assertEqual(set(all_members), expected_ids)
        self.assertNotIn(self.unrelated.id, all_members)
        self.assertNotIn(self.related_only.id, all_members)
        self.assertEqual([item["level"] for item in summary["items"]], [1, 2, 3])
        self.assertEqual(summary["levels"], 3)
        self.assertEqual(summary["parent_id"], self.parent.id)
        self.assertEqual(summary["parent_title"], "项目总览")
        self.assertEqual(summary["limits"], {"max_items": 5, "max_members": 20, "max_levels": 3})
        self.assertEqual(summary["structural_member_total"], 5)
        cited = []
        for item in summary["items"]:
            self.assertEqual(item["member_ids"], [m["node_id"] for m in item["members"]])
            for member in item["members"]:
                cited.append(member["node_id"])
                record = self.engine.nodes.get(member["node_id"])
                # Conclusion is verbatim member content, traceable by member id.
                self.assertEqual(member["conclusion"], record.body)
                self.assertEqual(member["title"], record.title)
                self.assertIn(f"[{member['node_id']}] {record.title}：{record.body}", item["content"])
                self.assertIn(member["node_id"], summary["content"])
                self.assertIn(record.body, summary["content"])
                # The member path follows explicit structural edges only.
                self.assertGreaterEqual(member["depth"], 1)
        self.assertEqual(set(cited), expected_ids)
        self.assertEqual(summary["members"][0]["node_id"], "c-1")
        self.assertEqual([member["node_id"] for member in summary["items"][0]["members"]], ["c-1", "c-2", "c-3"])
        self.assertEqual([member["node_id"] for member in summary["items"][1]["members"]], ["g-1"])
        self.assertEqual([member["node_id"] for member in summary["items"][2]["members"]], ["gg-1"])
        # Summary derivation writes nothing and never replaces atomic nodes.
        before = self._counts()
        repeated = self.service().summary_for(self.parent.id)
        self.assertEqual(summary, repeated)
        self.assertEqual(before, self._counts())

    def _counts(self):
        conn = sqlite3.connect(str(self.engine.db_path))
        try:
            return {
                table: conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
                for table in ("nodes", "edges", "edge_events", "edge_snapshot")
            }
        finally:
            conn.close()

    def test_parameters_trim_members_items_and_levels(self):
        service = self.service()
        self.set_params(
            **{"inject.hierarchy.max_items": 5, "inject.hierarchy.max_members": 2, "inject.hierarchy.max_levels": 3}
        )
        capped_members = service.summary_for(self.parent.id)
        self.assertEqual(capped_members["member_ids"], ["c-1", "c-2"])
        self.assertEqual(capped_members["structural_member_total"], 5)
        self.assertTrue(capped_members["truncated"]["members"])
        self.assertFalse(capped_members["truncated"]["levels"])

        self.set_params(
            **{"inject.hierarchy.max_items": 5, "inject.hierarchy.max_members": 20, "inject.hierarchy.max_levels": 1}
        )
        capped_levels = service.summary_for(self.parent.id)
        self.assertEqual(set(capped_levels["member_ids"]), {"c-1", "c-2", "c-3"})
        self.assertEqual([item["level"] for item in capped_levels["items"]], [1])
        self.assertEqual(capped_levels["levels"], 1)
        self.assertTrue(capped_levels["truncated"]["levels"])
        self.assertNotIn("g-1", capped_levels["member_ids"])

        self.set_params(
            **{"inject.hierarchy.max_items": 1, "inject.hierarchy.max_members": 4, "inject.hierarchy.max_levels": 3}
        )
        capped_items = service.summary_for(self.parent.id)
        self.assertEqual(len(capped_items["items"]), 1)
        self.assertEqual([item["level"] for item in capped_items["items"]], [1])
        self.assertEqual(capped_items["member_ids"], ["c-1", "c-2", "c-3"])
        self.assertTrue(capped_items["truncated"]["items"])
        self.assertLessEqual(len(capped_items["items"]), 1)
        self.assertLessEqual(len(capped_items["member_ids"]), 4)
        self.assertLessEqual(capped_items["levels"], 3)

        self.set_params(
            **{"inject.hierarchy.max_items": 2, "inject.hierarchy.max_members": 3, "inject.hierarchy.max_levels": 1}
        )
        combined = service.summary_for(self.parent.id)
        self.assertLessEqual(len(combined["items"]), 2)
        self.assertLessEqual(len(combined["member_ids"]), 3)
        self.assertLessEqual(combined["levels"], 1)
        self.assertEqual(combined["limits"], {"max_items": 2, "max_members": 3, "max_levels": 1})
        self.assertEqual(combined["member_ids"], ["c-1", "c-2", "c-3"])

    def test_priority_ordering_is_deterministic(self):
        self.set_params(**{"inject.hierarchy.max_members": 2})
        service = self.service()
        first = service.summary_for(
            self.parent.id, priorities={self.c1.id: 5.0, self.c3.id: 10.0}
        )
        self.assertEqual(first["member_ids"], ["c-3", "c-1"])
        again = service.summary_for(
            self.parent.id, priorities={self.c1.id: 5.0, self.c3.id: 10.0}
        )
        self.assertEqual(first["content"], again["content"])
        self.assertEqual(first["member_ids"], again["member_ids"])
        # Without priorities ordering is depth then node id (fixed and testable).
        default = service.summary_for(self.parent.id)
        self.assertEqual(default["member_ids"], ["c-1", "c-2"])

    def test_trim_summary_api_is_pure_and_respects_all_limits(self):
        service = self.service()
        original = service.summary_for(self.parent.id)
        snapshot = copy.deepcopy(original)
        trimmed = service.trim_summary(
            original, max_items=2, max_members=3, max_levels=1
        )
        self.assertEqual(original, snapshot)
        self.assertLessEqual(len(trimmed["items"]), 2)
        self.assertLessEqual(len(trimmed["member_ids"]), 3)
        self.assertLessEqual(trimmed["levels"], 1)
        self.assertEqual(trimmed["member_ids"], ["c-1", "c-2", "c-3"])
        self.assertEqual(trimmed["limits"], {"max_items": 2, "max_members": 3, "max_levels": 1})
        self.assertTrue(trimmed["truncated"]["levels"])
        # Deeper members are dropped by max_levels (reported under "levels");
        # the remaining three level-1 members fit within max_members=3.
        self.assertFalse(trimmed["truncated"]["members"])
        self.assertEqual(trimmed["content"], service.summary_for(
            self.parent.id,
            max_items=2,
            max_members=3,
            max_levels=1,
        )["content"])
        deeper = service.trim_summary(original, max_items=1, max_members=4, max_levels=3)
        self.assertEqual(len(deeper["items"]), 1)
        self.assertEqual(deeper["member_ids"], ["c-1", "c-2", "c-3"])
        self.assertTrue(deeper["truncated"]["items"])

    def test_disabled_hierarchy_returns_no_summary(self):
        self.set_params(**{"inject.hierarchy.enabled": False})
        service = self.service()
        before = self._counts()
        summary = service.summary_for(self.parent.id)
        self.assertFalse(summary["enabled"])
        self.assertEqual(summary["items"], [])
        self.assertEqual(summary["members"], [])
        self.assertEqual(summary["member_ids"], [])
        self.assertEqual(summary["content"], "")
        injected = service.build_injection_summaries([self.parent.id, self.c1.id])
        self.assertFalse(injected["enabled"])
        self.assertEqual(injected["summaries"], [])
        self.assertEqual(injected["count"], 0)
        self.assertEqual(before, self._counts())

    def test_injection_candidates_are_capped_and_ordered(self):
        self.set_params(
            **{"inject.hierarchy.max_items": 2, "inject.hierarchy.max_members": 2, "inject.hierarchy.max_levels": 2}
        )
        service = self.service()
        injected = service.build_injection_summaries(
            [self.parent.id, self.parent.id, self.unrelated.id, "missing-node"]
        )
        self.assertTrue(injected["enabled"])
        self.assertFalse(injected["degraded"])
        self.assertEqual(injected["count"], 1)
        summary = injected["summaries"][0]
        self.assertEqual(summary["parent_id"], self.parent.id)
        self.assertLessEqual(len(summary["items"]), 2)
        self.assertLessEqual(len(summary["member_ids"]), 2)
        self.assertLessEqual(summary["levels"], 2)
        self.assertEqual(summary["member_ids"], ["c-1", "c-2"])
        # No hierarchy table or node type is created anywhere.
        conn = sqlite3.connect(str(self.engine.db_path))
        try:
            names = {
                row[0]
                for row in conn.execute("SELECT name FROM sqlite_master WHERE type IN ('table','view')")
            }
            edge_types = {row[0] for row in conn.execute("SELECT DISTINCT type FROM edges")}
            node_types = {row[0] for row in conn.execute("SELECT DISTINCT type FROM nodes")}
        finally:
            conn.close()
        self.assertNotIn("hierarchy_nodes", names)
        self.assertNotIn("hierarchy_members", names)
        self.assertEqual(edge_types, {"structural", "related"})
        self.assertEqual(node_types, {None})

    def test_summary_module_has_no_hierarchy_writes(self):
        source = Path("m3_data_governance/hierarchy/summary_service.py").read_text(encoding="utf-8")
        self.assertNotIn("INSERT INTO", source)
        self.assertNotIn("UPDATE ", source)
        self.assertNotIn("DELETE FROM", source)
        self.assertNotIn("hierarchy_nodes", source)
        self.assertNotIn("hierarchy_members", source)
        self.assertNotIn("create_related", source)

    def test_parameter_failure_degrades_without_raising(self):
        class BrokenParams:
            def get_bool(self, key):
                raise RuntimeError("parameter backend unavailable")

            def get_int(self, key):
                raise RuntimeError("parameter backend unavailable")

        service = HierarchySummaryService(self.engine, parameters=BrokenParams())
        summary = service.summary_for(self.parent.id)
        self.assertTrue(summary["degraded"])
        self.assertFalse(summary["enabled"])
        self.assertEqual(summary["items"], [])
        self.assertEqual(summary["error"]["code"], "RuntimeError")
        injected = service.summaries_for([self.parent.id])
        self.assertTrue(injected["degraded"])
        self.assertFalse(injected["enabled"])
        self.assertEqual(injected["summaries"], [])


if __name__ == "__main__":
    unittest.main()
