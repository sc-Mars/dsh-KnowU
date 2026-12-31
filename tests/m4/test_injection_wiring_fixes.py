"""D-01/D-04/D-05/D-06 regression tests (real M1 temp bank)."""

import unittest

from composition import build_injection_service
from m1_memory_core.storage import normalize_workspace_path
from tests.m4.test_engine_wiring import EngineWiringTestBase


class InjectionWiringFixTests(EngineWiringTestBase):
    def _save_node(self, title, content):
        is_error, saved = self._save(title=title, content=content)
        self.assertFalse(is_error, saved)
        self.assertIn(saved["decision"], ("allowed", "allowed_with_warnings"))
        return saved["card_id"]

    def _archive_node(self, node_id):
        is_error, preview = self.rpc.call("delete_memory", {"card_id": node_id, "preview": True})
        self.assertFalse(is_error, preview)
        is_error, archived = self.rpc.call(
            "delete_memory",
            {
                "card_id": node_id,
                "confirm": True,
                "confirm_token": preview["confirm_token"],
                "confirmed_by": "user:alice",
            },
        )
        self.assertFalse(is_error, archived)
        self.assertEqual(archived["status"], "archived")

    # ------------------------------------------------------------------ D-01
    def test_piggyback_feedback_receipt_reports_remaining_pending_count(self):
        ids = [
            self._save_node("捎带反馈节点甲", "独立事实正文甲：用于验证捎带反馈后的剩余待反馈计数。"),
            self._save_node("捎带反馈节点乙", "独立事实正文乙：用于验证捎带反馈后的剩余待反馈计数。"),
            self._save_node("捎带反馈节点丙", "独立事实正文丙：用于验证捎带反馈后的剩余待反馈计数。"),
        ]
        is_error, hit = self.rpc.call(
            "query_memory", {"scene_id": self.scene_id, "query": "独立事实"}
        )
        self.assertFalse(is_error, hit)
        query_id = hit["query_id"]
        matched = {match["card_id"] for match in hit["matches"]}
        self.assertTrue(set(ids).issubset(matched), matched)
        # drill all three nodes -> pending feedback count 3
        for index, node_id in enumerate(ids, start=1):
            is_error, detail = self.rpc.call(
                "read_memory", {"scene_id": self.scene_id, "card_id": node_id, "query_id": query_id}
            )
            self.assertFalse(is_error, detail)
            self.assertEqual(detail["pending_feedback"]["count"], index)
        # piggyback feedback for one node -> remaining pending is derived as 2 (not a missing field -> 0)
        is_error, second = self.rpc.call(
            "query_memory",
            {
                "scene_id": self.scene_id,
                "query": "独立事实",
                "feedback": {
                    "query_id": query_id,
                    "used": [ids[0]],
                    "effect": "helped",
                    "evidence": "用户明确采纳该条",
                },
            },
        )
        self.assertFalse(is_error, second)
        receipt = second["feedback_receipt"]
        self.assertTrue(receipt["applied"], receipt)
        self.assertIsNone(receipt["error_code"])
        self.assertEqual(receipt["recorded"]["used"], 1)
        self.assertEqual(receipt["pending_feedback"]["count"], 2)
        # second piggyback for another node -> remaining pending 1
        is_error, third = self.rpc.call(
            "query_memory",
            {
                "scene_id": self.scene_id,
                "query": "独立事实",
                "feedback": {
                    "query_id": query_id,
                    "used": [ids[1]],
                    "effect": "referenced",
                    "evidence": "间接参考了该条",
                },
            },
        )
        self.assertFalse(is_error, third)
        self.assertTrue(third["feedback_receipt"]["applied"], third)
        self.assertEqual(third["feedback_receipt"]["pending_feedback"]["count"], 1)
        # read_memory pending view stays consistent with the piggyback result
        is_error, remaining = self.rpc.call(
            "read_memory", {"scene_id": self.scene_id, "card_id": ids[2], "query_id": query_id}
        )
        self.assertFalse(is_error, remaining)
        self.assertEqual(remaining["pending_feedback"]["count"], 1)

    # ------------------------------------------------------------------ D-04 / D-05 / D-06
    def test_injection_ports_identity_path_anchor_stats_and_memory_status_fields(self):
        bundle = build_injection_service(self.app, self.facade)
        scene_record = self.facade.engine.scenes.get(self.scene_id)
        self.assertIsNotNone(scene_record)
        normalized_workspace = normalize_workspace_path(str(self.workspace))
        self.assertEqual(scene_record.workspace_path, normalized_workspace)
        # D-04 / INJ-08: identity binding is the canonical workspace path, never the anchor id
        bind_key = bundle.storage.scene_bind_key(self.scene_id)
        self.assertEqual(bind_key, normalized_workspace)
        self.assertNotEqual(bind_key, scene_record.scene_anchor_id)
        self.assertFalse(str(bind_key).startswith("anchor:v1:"))
        self.assertNotIn("\n", bind_key)
        self.assertNotIn("\r", bind_key)
        # D-05 / INJ-09: active_node_ids includes the active scene anchor
        anchor_id = scene_record.scene_anchor_id
        self.assertIn(anchor_id, list(bundle.storage.active_node_ids()))
        # D-06 / INJ-09: memory_status additive counts with identity (fresh scene: 1 anchor, 0 knowledge)
        is_error, status0 = self.rpc.call("memory_status", {"scene_id": self.scene_id})
        self.assertFalse(is_error, status0)
        self.assertEqual(
            (status0["knowledge_nodes"], status0["anchor_nodes"], status0["active_total"]),
            (0, 1, 1),
        )
        self.assertEqual(status0["card_count"], 0)
        self.assertEqual(status0["knowledge_nodes"] + status0["anchor_nodes"], status0["active_total"])
        stats0 = bundle.service.status_stats().to_dict()
        self.assertEqual(
            (stats0["knowledge_nodes"], stats0["anchor_nodes"], stats0["active_total"]), (0, 1, 1)
        )
        # add 2 knowledge nodes: 2 + 1 == 3; injection status port and memory_status agree
        first = self._save_node("注入身份行节点甲", "独立事实正文甲：用于验证注入统计与身份行。")
        second = self._save_node("注入身份行节点乙", "独立事实正文乙：用于验证注入统计与身份行。")
        is_error, status2 = self.rpc.call("memory_status", {"scene_id": self.scene_id})
        self.assertFalse(is_error, status2)
        self.assertEqual(
            (status2["knowledge_nodes"], status2["anchor_nodes"], status2["active_total"]),
            (2, 1, 3),
        )
        self.assertEqual(status2["card_count"], 2)
        self.assertEqual(status2["knowledge_nodes"] + status2["anchor_nodes"], status2["active_total"])
        stats2 = bundle.service.status_stats().to_dict()
        self.assertEqual(
            (stats2["knowledge_nodes"], stats2["anchor_nodes"], stats2["active_total"]), (2, 1, 3)
        )
        self.assertEqual(stats2["knowledge_nodes"] + stats2["anchor_nodes"], stats2["active_total"])
        # identity line uses the normalized workspace path and stays a single line
        result = bundle.service.inject(
            session_id="t1772-identity", scene_id=self.scene_id, seed="注入身份行", turn=1
        )
        self.assertEqual(result.identity_line, f"当前定位：{normalized_workspace}")
        self.assertNotIn("\n", result.identity_line)
        self.assertNotIn("\r", result.identity_line)
        self.assertNotIn("anchor:v1:", result.identity_line)
        self.assertFalse(result.empty)
        self.assertTrue(result.items)
        # archive one knowledge node -> active base counts exclude archived; anchor still counted
        self._archive_node(first)
        is_error, status_arch = self.rpc.call("memory_status", {"scene_id": self.scene_id})
        self.assertFalse(is_error, status_arch)
        self.assertEqual(
            (status_arch["knowledge_nodes"], status_arch["anchor_nodes"], status_arch["active_total"]),
            (1, 1, 2),
        )
        stats_arch = bundle.service.status_stats().to_dict()
        self.assertEqual(
            (stats_arch["knowledge_nodes"], stats_arch["anchor_nodes"], stats_arch["active_total"]),
            (1, 1, 2),
        )
        active_ids_arch = list(bundle.storage.active_node_ids())
        self.assertIn(anchor_id, active_ids_arch)
        self.assertIn(second, active_ids_arch)
        self.assertNotIn(first, active_ids_arch)
        # restore brings the knowledge node back into active counts for both views
        is_error, restored = self.rpc.call("restore_card", {"card_id": first})
        self.assertFalse(is_error, restored)
        is_error, status_restored = self.rpc.call("memory_status", {"scene_id": self.scene_id})
        self.assertFalse(is_error, status_restored)
        self.assertEqual(
            (
                status_restored["knowledge_nodes"],
                status_restored["anchor_nodes"],
                status_restored["active_total"],
            ),
            (2, 1, 3),
        )
        stats_restored = bundle.service.status_stats().to_dict()
        self.assertEqual(
            (
                stats_restored["knowledge_nodes"],
                stats_restored["anchor_nodes"],
                stats_restored["active_total"],
            ),
            (2, 1, 3),
        )


if __name__ == "__main__":
    unittest.main()
