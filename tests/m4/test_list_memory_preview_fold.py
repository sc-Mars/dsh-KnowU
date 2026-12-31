"""E04-C3: list_memory default preview folding by chat.list.preview_items."""

from __future__ import annotations

import unittest

from m4_channels_hosts.mcp import ToolCatalog
from tests.m4.test_engine_wiring import EngineWiringTestBase

_NAMES = ("甲", "乙", "丙", "丁", "戊")


class _ListMemoryPreviewBase(EngineWiringTestBase):
    def _seed(self, count=5):
        ids = []
        for name in _NAMES[:count]:
            body = (
                f"预览折叠测试正文{name}："
                + "这是一段用于验证缺省列表只返回短摘要的长正文内容，不应在默认预览中整段下发。" * 5
            )
            is_error, saved = self._save(
                title=f"预览折叠节点{name}", content=body, source="user_direct"
            )
            self.assertFalse(is_error, saved)
            ids.append(saved["card_id"])
        return ids

    def _list(self, **arguments):
        payload = {"scene_id": self.scene_id}
        payload.update(arguments)
        return self.rpc.call("list_memory", payload)


class ListMemoryPreviewFoldTests(_ListMemoryPreviewBase):
    overrides = {"chat.list.preview_items": 2}

    def test_default_limit_is_preview_items_and_items_are_compact_previews(self):
        ids = self._seed(5)
        is_error, page0 = self._list()
        self.assertFalse(is_error, page0)
        self.assertEqual([item["card_id"] for item in page0["items"]], ids[:2])
        self.assertEqual(page0["total"], 5)
        self.assertEqual(page0["remaining"], 3)
        self.assertTrue(page0["has_more"])
        self.assertEqual(page0["page"], {"limit": 2, "offset": 0})
        for item in page0["items"]:
            node = self.facade.engine.nodes.get(item["card_id"])
            self.assertIsNotNone(node)
            self.assertEqual(item["node_id"], item["card_id"])
            self.assertEqual(item["status"], "active")
            self.assertTrue(item["title"])
            # default preview is a short excerpt, never the whole long body
            self.assertLess(len(item["content"]), len(node.body))
            self.assertIn("…", item["content"])
            self.assertEqual(item["content"], item["content"].strip())
        # details are still reachable by id (full body, not truncated)
        is_error, detail = self.rpc.call("read_memory", {"scene_id": self.scene_id, "card_id": ids[0]})
        self.assertFalse(is_error, detail)
        self.assertEqual(detail["content"], self.facade.engine.nodes.get(ids[0]).body)
        # next pages use the same folded limit and report remaining/has_more
        is_error, page1 = self._list(offset=2)
        self.assertFalse(is_error, page1)
        self.assertEqual([item["card_id"] for item in page1["items"]], ids[2:4])
        self.assertEqual((page1["total"], page1["remaining"], page1["has_more"]), (5, 1, True))
        self.assertEqual(page1["page"], {"limit": 2, "offset": 2})
        is_error, page2 = self._list(offset=4)
        self.assertFalse(is_error, page2)
        self.assertEqual([item["card_id"] for item in page2["items"]], ids[4:5])
        self.assertEqual((page2["total"], page2["remaining"], page2["has_more"]), (5, 0, False))
        self.assertEqual(page2["page"], {"limit": 2, "offset": 4})

    def test_explicit_limit_keeps_legacy_pagination_and_full_content(self):
        ids = self._seed(5)
        is_error, explicit = self._list(limit=4)
        self.assertFalse(is_error, explicit)
        self.assertEqual(len(explicit["items"]), 4)
        self.assertEqual(explicit["page"], {"limit": 4, "offset": 0})
        self.assertEqual((explicit["total"], explicit["remaining"], explicit["has_more"]), (5, 1, True))
        for item in explicit["items"]:
            node = self.facade.engine.nodes.get(item["card_id"])
            self.assertEqual(item["content"], node.body)
        is_error, paged = self._list(limit=1, offset=2)
        self.assertFalse(is_error, paged)
        self.assertEqual([item["card_id"] for item in paged["items"]], ids[2:3])
        self.assertEqual(paged["page"], {"limit": 1, "offset": 2})
        self.assertEqual((paged["total"], paged["remaining"], paged["has_more"]), (5, 2, True))
        is_error, all_items = self._list(limit=5)
        self.assertFalse(is_error, all_items)
        self.assertEqual(len(all_items["items"]), 5)
        self.assertEqual((all_items["remaining"], all_items["has_more"]), (0, False))

    def test_invalid_explicit_limit_is_rejected_by_schema(self):
        for bad in (0, 201, "2", True):
            with self.subTest(limit=bad):
                is_error, payload = self._list(limit=bad)
                self.assertTrue(is_error, payload)
                self.assertEqual(payload["error"]["code"], "invalid_argument")


class ListMemoryPreviewItemsOverrideTests(_ListMemoryPreviewBase):
    overrides = {"chat.list.preview_items": 3}

    def test_preview_items_override_changes_default_limit_and_schema_default(self):
        self._seed(5)
        is_error, listed = self._list()
        self.assertFalse(is_error, listed)
        self.assertEqual(len(listed["items"]), 3)
        self.assertEqual(listed["page"], {"limit": 3, "offset": 0})
        self.assertEqual((listed["total"], listed["remaining"], listed["has_more"]), (5, 2, True))
        is_error, explicit = self._list(limit=4)
        self.assertFalse(is_error, explicit)
        self.assertEqual((len(explicit["items"]), explicit["page"]["limit"]), (4, 4))
        self.assertEqual((explicit["remaining"], explicit["has_more"]), (1, True))
        meta = ToolCatalog.load(self.app.parameters).get("list_memory")
        self.assertIsNotNone(meta)
        self.assertEqual(meta.input["properties"]["limit"]["default"], 3)


if __name__ == "__main__":
    unittest.main()
