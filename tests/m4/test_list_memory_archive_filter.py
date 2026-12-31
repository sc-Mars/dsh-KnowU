"""D-1684-02 (E08-C5): list_memory default view excludes archived nodes."""

import unittest

from tests.m4.test_engine_wiring import EngineWiringTestBase


class ListMemoryArchiveFilterTests(EngineWiringTestBase):
    overrides = {"retrieval.writeback_terms_enabled": False}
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
        return archived

    def _list(self, **arguments):
        payload = {"scene_id": self.scene_id}
        payload.update(arguments)
        return self.rpc.call("list_memory", payload)

    @staticmethod
    def _ids(payload):
        return [item["card_id"] for item in payload["items"]]

    def test_default_excludes_archived_and_explicit_status_is_preserved(self):
        first = self._save_node(
            "列表视图有效节点甲", "列表视图有效节点甲的独立正文：缺省列表应包含未归档节点。"
        )
        second = self._save_node(
            "列表视图有效节点乙", "列表视图有效节点乙的独立正文：缺省列表应包含未归档节点。"
        )
        archived = self._save_node(
            "列表视图归档节点丙", "列表视图归档节点丙的独立正文：缺省列表不得包含已归档节点。"
        )
        self._archive_node(archived)
        # default view: only non-archived nodes, total and pagination computed after exclusion
        is_error, default_view = self._list()
        self.assertFalse(is_error, default_view)
        self.assertEqual(set(self._ids(default_view)), {first, second})
        self.assertNotIn(archived, self._ids(default_view))
        self.assertEqual(default_view["total"], 2)
        self.assertTrue(all(item["status"] != "archived" for item in default_view["items"]))
        # explicit status=archived is the only way to list archived nodes
        is_error, archived_view = self._list(status="archived")
        self.assertFalse(is_error, archived_view)
        self.assertEqual(self._ids(archived_view), [archived])
        self.assertEqual(archived_view["total"], 1)
        self.assertEqual(archived_view["items"][0]["status"], "archived")
        # explicit status=active keeps the contract filtering
        is_error, active_view = self._list(status="active")
        self.assertFalse(is_error, active_view)
        self.assertEqual(set(self._ids(active_view)), {first, second})
        self.assertEqual(active_view["total"], 2)
        self.assertNotIn(archived, self._ids(active_view))
        # other explicit statuses are honoured (empty here) and invalid ones rejected by schema
        is_error, superseded_view = self._list(status="superseded")
        self.assertFalse(is_error, superseded_view)
        self.assertEqual(superseded_view["items"], [])
        self.assertEqual(superseded_view["total"], 0)
        is_error, invalid = self._list(status="bogus")
        self.assertTrue(is_error, invalid)
        self.assertEqual(invalid["error"]["code"], "invalid_argument")
        # default pagination: archived node must not consume a page slot
        is_error, page0 = self._list(limit=1, offset=0)
        self.assertFalse(is_error, page0)
        self.assertEqual(len(page0["items"]), 1)
        self.assertEqual(page0["total"], 2)
        self.assertNotEqual(page0["items"][0]["card_id"], archived)
        is_error, page1 = self._list(limit=1, offset=1)
        self.assertFalse(is_error, page1)
        self.assertEqual(len(page1["items"]), 1)
        self.assertEqual(page1["total"], 2)
        self.assertNotIn(archived, self._ids(page1))
        self.assertEqual(
            {page0["items"][0]["card_id"], page1["items"][0]["card_id"]}, {first, second}
        )
        # archived view pages over archived nodes only
        is_error, archived_page = self._list(status="archived", limit=1, offset=0)
        self.assertFalse(is_error, archived_page)
        self.assertEqual(self._ids(archived_page), [archived])
        self.assertEqual(archived_page["total"], 1)

    def test_query_read_status_scenes_and_restore_consistency(self):
        target = self._save_node(
            "归档检索唯一词",
            "归档检索唯一词 zqarcuniq 的正文内容：用于验证缺省视图、检索、详情、统计与恢复一致。",
        )
        other = self._save_node(
            "保持活跃的对照节点", "保持活跃的对照节点正文：用于验证默认统计只计 active 节点。"
        )
        # before archive: query/read/default list/status counts all see the node
        is_error, hit_before = self.rpc.call(
            "query_memory", {"scene_id": self.scene_id, "query": "zqarcuniq"}
        )
        self.assertFalse(is_error, hit_before)
        self.assertIn(target, [m["card_id"] for m in hit_before["matches"]])
        is_error, default_before = self._list()
        self.assertFalse(is_error, default_before)
        self.assertIn(target, self._ids(default_before))
        # archive it
        self._archive_node(target)
        # default list excludes archived; explicit archived shows it
        is_error, default_after = self._list()
        self.assertFalse(is_error, default_after)
        self.assertEqual(self._ids(default_after), [other])
        self.assertEqual(default_after["total"], 1)
        is_error, archived_view = self._list(status="archived")
        self.assertFalse(is_error, archived_view)
        self.assertEqual(self._ids(archived_view), [target])
        # query_memory does not recall archived nodes
        is_error, hit_after = self.rpc.call(
            "query_memory", {"scene_id": self.scene_id, "query": "zqarcuniq"}
        )
        self.assertFalse(is_error, hit_after)
        self.assertTrue(hit_after["empty"])
        self.assertEqual(hit_after["message_code"], "no_matching_memory")
        self.assertEqual(hit_after["matches"], [])
        # read_memory details for an archived node are hidden
        is_error, detail_archived = self.rpc.call("read_memory", {"card_id": target})
        self.assertTrue(is_error, detail_archived)
        self.assertEqual(detail_archived["error"]["code"], "node_not_found")
        # memory_status and list_scenes count only active nodes
        is_error, status = self.rpc.call("memory_status", {"scene_id": self.scene_id})
        self.assertFalse(is_error, status)
        self.assertEqual(status["card_count"], 1)
        is_error, scenes = self.rpc.call("list_scenes", {})
        self.assertFalse(is_error, scenes)
        project = next(item for item in scenes["projects"] if item["project_id"] == self.scene_id)
        self.assertEqual(project["card_count"], 1)
        # restore brings it back into default list, query and details
        is_error, restored = self.rpc.call("restore_card", {"card_id": target})
        self.assertFalse(is_error, restored)
        self.assertEqual(restored["status"], "active")
        is_error, default_restored = self._list()
        self.assertFalse(is_error, default_restored)
        self.assertEqual(set(self._ids(default_restored)), {target, other})
        self.assertEqual(default_restored["total"], 2)
        is_error, archived_after_restore = self._list(status="archived")
        self.assertFalse(is_error, archived_after_restore)
        self.assertEqual(archived_after_restore["items"], [])
        self.assertEqual(archived_after_restore["total"], 0)
        is_error, hit_restored = self.rpc.call(
            "query_memory", {"scene_id": self.scene_id, "query": "zqarcuniq"}
        )
        self.assertFalse(is_error, hit_restored)
        self.assertIn(target, [m["card_id"] for m in hit_restored["matches"]])
        is_error, detail_restored = self.rpc.call("read_memory", {"card_id": target})
        self.assertFalse(is_error, detail_restored)
        self.assertIn("zqarcuniq", detail_restored["content"])
        is_error, status_restored = self.rpc.call("memory_status", {"scene_id": self.scene_id})
        self.assertFalse(is_error, status_restored)
        self.assertEqual(status_restored["card_count"], 2)


if __name__ == "__main__":
    unittest.main()
