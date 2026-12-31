"""KU-PRD-C-6004: content tag `type` tool contract, list filtering and type counts."""

from __future__ import annotations

import json
import unittest
from pathlib import Path

from m1_memory_core.storage import NodeCreate
from m2_memory_policy.parameters import ParameterStore
from m4_channels_hosts.mcp import ToolCatalog
from tests.m4.test_engine_wiring import EngineWiringTestBase
from tests.m4_channels_hosts.support import write_parameters

ROOT = Path(__file__).resolve().parents[2]


class MemoryTypeTagTests(EngineWiringTestBase):
    def _save_typed(self, title, content, tag=None, **extra):
        # Seeding test fixtures models explicit user-provided memories, which are
        # not subject to proactive note_taking.* write limits (KU-PRD-C-6000).
        arguments = {"title": title, "content": content, "source": "user_direct"}
        if tag is not None:
            arguments["type"] = tag
        arguments.update(extra)
        return self._save(**arguments)

    def _saved_id(self, title, content, tag=None):
        is_error, saved = self._save_typed(title, content, tag)
        self.assertFalse(is_error, saved)
        return saved["card_id"]

    def _list(self, **arguments):
        payload = {"scene_id": self.scene_id}
        payload.update(arguments)
        return self.rpc.call("list_memory", payload)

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
        return archived

    def test_tools_list_and_ct1_schema_expose_optional_free_string_type(self):
        full_params = ParameterStore(write_parameters(self.root / "unwired-tools", {"mcp.tools.unwired.enabled": True}))
        full_catalog = ToolCatalog.load(full_params)
        tools = {
            meta.name: {
                "description": meta.description,
                "inputSchema": dict(meta.input),
                "outputSchema": dict(meta.output),
            }
            for meta in (full_catalog.get(name) for name in full_catalog.names())
            if meta is not None
        }
        for name in ("save_memory", "update_memory", "list_memory"):
            prop = tools[name]["inputSchema"]["properties"]["type"]
            self.assertEqual(prop["type"], "string", name)
            self.assertNotIn("enum", prop, name)
            self.assertNotIn("type", tools[name]["inputSchema"].get("required", []), name)
            self.assertNotIn("六类", prop["description"], name)
            self.assertIn("可选内容标签", prop["description"], name)
        label_type = tools["label_submit"]["inputSchema"]["properties"]["items"]["items"]["properties"]["type"]
        self.assertEqual(label_type["type"], "string")
        self.assertNotIn("enum", label_type)
        self.assertNotIn("六类", label_type["description"])
        # frozen CT-1 snapshot must not reintroduce the old fixed six-class enum
        ct1 = json.loads((ROOT / "spec/ct01_engine_mcp_tools.json").read_text(encoding="utf-8"))
        frozen = {tool["name"]: tool for tool in ct1["tools"]}
        for name in ("save_memory", "update_memory", "list_memory"):
            frozen_prop = frozen[name]["input"]["properties"]["type"]
            self.assertEqual(frozen_prop["type"], "string")
            self.assertNotIn("enum", frozen_prop)
        for name in ("save_memory", "update_memory", "list_memory", "memory_status", "label_submit"):
            self.assertNotIn("六类", tools[name]["description"], name)
        status_schema = tools["memory_status"]["outputSchema"]["properties"]["type_counts"]
        self.assertEqual(status_schema["type"], "object")
        self.assertEqual(status_schema["additionalProperties"], {"type": "integer"})
        list_schema = tools["list_memory"]["outputSchema"]
        self.assertIn("counts_by_type", list_schema["properties"])
        self.assertIn("counts_by_type", list_schema["required"])
        self.assertIn("type", list_schema["properties"]["items"]["items"]["properties"])
        self.assertIn("可选内容标签", tools["save_memory"]["description"])

    def test_custom_and_legacy_types_roundtrip_and_filter_exactly(self):
        custom = self._saved_id(
            "类型标签灵感节点",
            "内容标签自定义值测试：灵感类节点的独立正文，用于验证自定义标签可保存、可筛选、可计入分面。",
            "灵感",
        )
        legacy = self._saved_id(
            "类型标签旧类节点",
            "内容标签旧六类值测试：偏好类节点的独立正文，旧六类字符串应继续作为普通标签兼容读写。",
            "偏好",
        )
        plain = self._saved_id(
            "类型标签为空节点",
            "内容标签为空测试：未设置 type 的节点是正常状态，应归入未分类分面并可按空值筛选。",
        )
        self.assertEqual(self.facade.engine.nodes.get(custom).type, "灵感")
        self.assertEqual(self.facade.engine.nodes.get(legacy).type, "偏好")
        self.assertIsNone(self.facade.engine.nodes.get(plain).type)

        is_error, custom_view = self._list(type="灵感")
        self.assertFalse(is_error, custom_view)
        self.assertEqual([item["card_id"] for item in custom_view["items"]], [custom])
        self.assertEqual(custom_view["items"][0]["type"], "灵感")
        self.assertEqual(custom_view["total"], 1)
        self.assertEqual(custom_view["counts_by_type"], {"偏好": 1, "未分类": 1, "灵感": 1})

        is_error, legacy_view = self._list(type="偏好")
        self.assertFalse(is_error, legacy_view)
        self.assertEqual([item["card_id"] for item in legacy_view["items"]], [legacy])
        self.assertEqual(legacy_view["items"][0]["type"], "偏好")

        # unknown type returns an empty page (not an error) while facet counts stay scoped
        is_error, unknown = self._list(type="不存在的标签")
        self.assertFalse(is_error, unknown)
        self.assertEqual(unknown["items"], [])
        self.assertEqual(unknown["total"], 0)
        self.assertEqual(unknown["remaining"], 0)
        self.assertFalse(unknown["has_more"])
        self.assertEqual(unknown["counts_by_type"], {"偏好": 1, "未分类": 1, "灵感": 1})

        # empty string and the legacy sentinel both select uncategorized nodes
        for sentinel in ("", "未分类"):
            with self.subTest(sentinel=sentinel):
                is_error, uncategorized = self._list(type=sentinel)
                self.assertFalse(is_error, uncategorized)
                self.assertEqual([item["card_id"] for item in uncategorized["items"]], [plain])
                self.assertIsNone(uncategorized["items"][0]["type"])
                self.assertEqual(uncategorized["total"], 1)

        # update_memory can set a custom tag or clear it back to uncategorized
        node = self.facade.engine.nodes.get(plain)
        is_error, updated = self.rpc.call(
            "update_memory",
            {
                "scene_id": self.scene_id,
                "card_id": plain,
                "content": node.body,
                "type": "领域/自定义",
            },
        )
        self.assertFalse(is_error, updated)
        self.assertEqual(self.facade.engine.nodes.get(plain).type, "领域/自定义")
        is_error, relabeled = self._list(type="领域/自定义")
        self.assertFalse(is_error, relabeled)
        self.assertEqual([item["card_id"] for item in relabeled["items"]], [plain])
        self.assertEqual(
            relabeled["counts_by_type"], {"偏好": 1, "灵感": 1, "领域/自定义": 1}
        )

        is_error, cleared = self.rpc.call(
            "update_memory",
            {"scene_id": self.scene_id, "card_id": plain, "content": node.body, "type": ""},
        )
        self.assertFalse(is_error, cleared)
        self.assertIsNone(self.facade.engine.nodes.get(plain).type)
        is_error, uncategorized_again = self._list(type="未分类")
        self.assertFalse(is_error, uncategorized_again)
        self.assertEqual([item["card_id"] for item in uncategorized_again["items"]], [plain])

    def test_type_filter_composes_with_status_pagination_and_counts_scope(self):
        ids = []
        for index, tag in enumerate(("标签甲", "标签甲", "标签甲", "标签乙", None)):
            ids.append(
                self._saved_id(
                    f"类型筛选组合节点{index}",
                    f"类型筛选组合测试正文{index}：用于验证 type 与 status、分页组合以及 counts_by_type 的同一作用域口径。",
                    tag,
                )
            )
        a_ids = ids[:3]

        is_error, paged = self._list(type="标签甲", limit=1, offset=1)
        self.assertFalse(is_error, paged)
        self.assertEqual(paged["total"], 3)
        self.assertEqual(len(paged["items"]), 1)
        self.assertEqual(paged["remaining"], 1)
        self.assertTrue(paged["has_more"])
        self.assertEqual(paged["page"], {"limit": 1, "offset": 1})
        self.assertEqual(paged["items"][0]["card_id"], a_ids[1])
        # counts are computed on the pre-type-filter scope and ignore pagination
        self.assertEqual(paged["counts_by_type"], {"标签乙": 1, "未分类": 1, "标签甲": 3})

        is_error, status_scoped = self._list(type="标签甲", status="active", limit=2)
        self.assertFalse(is_error, status_scoped)
        self.assertEqual(status_scoped["total"], 3)
        self.assertEqual(len(status_scoped["items"]), 2)
        self.assertEqual(status_scoped["counts_by_type"], {"标签乙": 1, "未分类": 1, "标签甲": 3})

        # archive one 标签甲 node: default scope drops it from both list and counts
        self._archive_node(a_ids[0])
        is_error, after_archive = self._list(type="标签甲")
        self.assertFalse(is_error, after_archive)
        self.assertEqual(after_archive["total"], 2)
        self.assertEqual(after_archive["counts_by_type"], {"标签乙": 1, "未分类": 1, "标签甲": 2})

        is_error, archived_view = self._list(type="标签甲", status="archived")
        self.assertFalse(is_error, archived_view)
        self.assertEqual([item["card_id"] for item in archived_view["items"]], [a_ids[0]])
        self.assertEqual(archived_view["counts_by_type"], {"标签甲": 1})

        # memory_status.type_counts counts active knowledge nodes only (no anchor), dynamic keys
        is_error, status = self.rpc.call("memory_status", {"scene_id": self.scene_id})
        self.assertFalse(is_error, status)
        self.assertEqual(status["card_count"], 4)
        self.assertEqual(status["type_counts"], {"标签乙": 1, "未分类": 1, "标签甲": 2})
        self.assertEqual(sum(status["type_counts"].values()), status["card_count"])

    def test_type_tag_does_not_affect_retrieval_score(self):
        # Insert two nodes whose text differs only by the content tag (write gate bypassed on purpose).
        body = "类型评分探针正文：唯一检索词 zztypeweightprobe 只用于验证内容标签不参与关键词或语义打分。"
        title = "类型评分探针节点"
        inserted = []
        for tag in ("甲类", "乙类"):
            ctx = self.facade.engine.issue_context(
                operation_id=self.facade.engine.id_factory.new("op"), actor=self.facade.actor
            )
            node = self.facade.engine.nodes.insert(
                NodeCreate(
                    title=title,
                    body=body,
                    source_kind="agent",
                    source_refs=[{"kind": "uri", "uri": "ref:type-score"}],
                    evidence=[
                        {
                            "kind": "citation",
                            "source_ref": {"kind": "uri", "uri": "ref:type-score"},
                        }
                    ],
                    scene_id=self.scene_id,
                    type=tag,
                ),
                ctx,
            )
            inserted.append(node.id)
        is_error, hit = self.rpc.call(
            "query_memory", {"scene_id": self.scene_id, "query": "zztypeweightprobe"}
        )
        self.assertFalse(is_error, hit)
        by_id = {match["node_id"]: match for match in hit["matches"]}
        self.assertEqual(set(by_id), set(inserted))
        first = by_id[inserted[0]]
        second = by_id[inserted[1]]
        self.assertEqual(first["score"], second["score"])
        self.assertEqual(first["hit_channels"], second["hit_channels"])
        self.assertEqual(first["hit_sources"], second["hit_sources"])


if __name__ == "__main__":
    unittest.main()
