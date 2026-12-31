import sqlite3
import tempfile
import unittest
from pathlib import Path

from m1_memory_core.storage import NodePatch
from m2_memory_policy.relation_ops import RelationOpsService
from m4_channels_hosts.engine.relation_tools import RelationTools
from m4_channels_hosts.mcp import ToolError
from tests.m1_memory_core.storage_test_support import (
    MutableClock,
    context,
    make_engine,
    make_node,
    user_actor,
)


class RelationToolsTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="knowu-rel-tools-")
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.clock = MutableClock()
        self.engine = make_engine(self.root, clock=self.clock)
        self.addCleanup(self.engine.close)
        self.actor = user_actor()
        self.service = RelationOpsService(self.engine, ttl_seconds=600, clock=self.clock)
        self.tools = RelationTools(self.engine, self.service, self.actor)
        self.scene = self.engine.scenes.bind_workspace(
            "/work/rel-tools", context(self.engine, "op:scene", self.actor)
        )
        self.a = self._node("工具甲", "正文甲")
        self.b = self._node("工具乙", "正文乙")
        self.c = self._node("工具丙", "正文丙")

    def _node(self, title, body):
        return make_node(
            self.engine, title=title, body=body, scene_id=self.scene.scene_id, actor=self.actor
        )

    def _counts(self):
        conn = sqlite3.connect(str(self.engine.db_path))
        try:
            return {
                table: conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
                for table in ("nodes", "edges", "edge_events", "node_relation_ops", "edge_revocations")
            }
        finally:
            conn.close()

    def _merge_args(self, **overrides):
        args = {
            "source_node_ids": [self.a.id, self.b.id],
            "result": {"title": "工具合并结果", "content": "工具合并正文", "type": "note"},
            "basis": "工具层合并依据",
            "scene_id": self.scene.scene_id,
        }
        args.update(overrides)
        return args

    def _split_args(self, **overrides):
        args = {
            "source_node_id": self.c.id,
            "parts": [
                {"title": "工具片段一", "content": "工具片段正文一"},
                {"title": "工具片段二", "content": "工具片段正文二", "type": "part"},
            ],
            "basis": "工具层拆分依据",
            "scene_id": self.scene.scene_id,
        }
        args.update(overrides)
        return args

    def _assert_tool_error(self, expected_code, callable_, *args, **kwargs):
        with self.assertRaises(ToolError) as err:
            callable_(*args, **kwargs)
        self.assertEqual(err.exception.code, expected_code)
        return err.exception

    # ------------------------------------------------------------------ merge
    def test_merge_preview_confirm_apply_and_idempotency_shape(self):
        before = self._counts()
        error = self._assert_tool_error(
            "confirmation_required", self.tools.memory_merge, self._merge_args()
        )
        self.assertTrue(error.details.get("preview_required"))
        self.assertEqual(self._counts(), before)
        preview = self.tools.memory_merge(self._merge_args(preview=True))
        self.assertTrue(preview["ok"])
        self.assertEqual(preview["status"], "preview")
        self.assertEqual(preview["preview"]["operation"], "merge")
        self.assertEqual(preview["preview"]["source_node_ids"], [self.a.id, self.b.id])
        self.assertEqual(
            preview["preview"]["result"],
            {"title": "工具合并结果", "content": "工具合并正文", "type": "note"},
        )
        self.assertEqual(preview["preview"]["nodes_to_archive"], [self.a.id, self.b.id])
        self.assertEqual(len(preview["preview"]["edges_to_create"]), 2)
        self.assertTrue(preview["confirm_token"].startswith("rpreview:"))
        self.assertIn(".", preview["confirm_token"])
        self.assertIn("expires_at", preview)
        self.assertEqual(preview["warnings"], [])
        self.assertEqual(preview["skipped"], [])
        self.assertEqual(preview["scene_ids"], [self.scene.scene_id])
        self.assertEqual(self._counts(), before)
        token = preview["confirm_token"]

        # execution guards
        for overrides, code in [
            (dict(confirm=False, confirm_token=token, confirmed_by="user:alice"), "confirmation_required"),
            (dict(confirm=True, confirmed_by="user:alice"), "confirmation_required"),
            (dict(confirm=True, confirm_token=token), "confirmation_required"),
            (dict(confirm=True, confirm_token=token, confirmed_by="agent:bot"), "confirmation_required"),
            (dict(confirm=True, confirm_token="rpreview:bad.x", confirmed_by="user:alice"), "confirm_token_invalid"),
        ]:
            with self.subTest(code=code, overrides=list(overrides)):
                error = self._assert_tool_error(
                    code, self.tools.memory_merge, self._merge_args(**overrides)
                )
                self.assertEqual(self._counts(), before)
        # token bound to request arguments
        error = self._assert_tool_error(
            "confirm_token_invalid",
            self.tools.memory_merge,
            self._merge_args(
                confirm=True, confirm_token=token, confirmed_by="user:alice",
                result={"title": "被篡改的结果", "content": "工具合并正文"},
            ),
        )
        self.assertEqual(error.details.get("engine_code"), "E_RELATION_CONFIRM_TOKEN_INVALID")
        self.assertEqual(self._counts(), before)

        applied = self.tools.memory_merge(
            self._merge_args(confirm=True, confirm_token=token, confirmed_by="user:alice")
        )
        self.assertTrue(applied["ok"])
        self.assertEqual(applied["status"], "applied")
        self.assertTrue(applied["operation_id"].startswith("relation_op:"))
        self.assertTrue(applied["result_node_id"])
        self.assertEqual(applied["source_node_ids"], [self.a.id, self.b.id])
        self.assertEqual(applied["archived_node_ids"], [self.a.id, self.b.id])
        self.assertEqual(len(applied["supersede_edges"]), 2)
        for item in applied["supersede_edges"]:
            self.assertEqual(set(item), {"edge_id", "from", "to"})
            self.assertEqual(item["to"], applied["result_node_id"])
        self.assertTrue(applied["rollback_available"])
        self.assertEqual(applied["warnings"], [])
        self.assertEqual(applied["scene_ids"], [self.scene.scene_id])
        after = self._counts()
        self.assertEqual(after["nodes"], before["nodes"] + 1)
        self.assertEqual(after["edges"], before["edges"] + 2)
        self.assertEqual(after["node_relation_ops"], before["node_relation_ops"] + 1)
        retry = self.tools.memory_merge(
            self._merge_args(confirm=True, confirm_token=token, confirmed_by="user:alice")
        )
        self.assertEqual(retry["operation_id"], applied["operation_id"])
        self.assertEqual(retry["result_node_id"], applied["result_node_id"])
        self.assertEqual(self._counts(), after)

    def test_legacy_fields_unknown_fields_and_invalid_inputs_rejected(self):
        for args, legacy in [
            (self._merge_args(keep_card_id=self.a.id, merge_card_ids=[self.b.id]), ["keep_card_id", "merge_card_ids"]),
            (self._merge_args(token="x"), ["token"]),
            (self._split_args(source_card_id=self.c.id, source_node_id=None), ["source_card_id"]),
            (self._split_args(dry_run=True), ["dry_run"]),
        ]:
            if args.get("source_node_id") is None:
                args.pop("source_node_id", None)
            error = self._assert_tool_error(
                "invalid_argument",
                self.tools.memory_merge if "source_node_ids" in args else self.tools.memory_split,
                args,
            )
            self.assertEqual(sorted(error.details.get("legacy_fields", [])), sorted(legacy))
            self.assertIn("旧占位字段已移除", error.message)
        error = self._assert_tool_error(
            "invalid_argument", self.tools.memory_merge, self._merge_args(unexpected=1)
        )
        self.assertEqual(error.details.get("fields"), ["unexpected"])
        before = self._counts()
        for overrides in [
            dict(result={"title": "", "content": "正文"}),
            dict(result={"title": "标题", "content": ""}),
            dict(result={"title": "标" * 33, "content": "正文"}),
            dict(result={"title": "标题", "content": "正" * 501}),
            dict(result={"title": "标题", "content": "正文", "bogus": 1}),
            dict(basis=""),
            dict(source_node_ids=[self.a.id]),
            dict(source_node_ids=[self.a.id, self.a.id]),
            dict(scene_id="scene:other"),
            dict(scene_id=123),
            dict(preview="yes"),
            dict(confirm="yes"),
            dict(confirm_token=123),
        ]:
            with self.subTest(overrides=list(overrides)):
                args = self._merge_args(**overrides)
                if not any(key in overrides for key in ("preview", "confirm", "confirm_token")):
                    args["preview"] = True
                error = self._assert_tool_error(
                    "invalid_argument", self.tools.memory_merge, args
                )
                self.assertTrue(error.details)
        self.assertEqual(self._counts(), before)

    def test_preview_source_change_conflict_and_domain_error_mapping(self):
        preview = self.tools.memory_merge(self._merge_args(preview=True))
        token = preview["confirm_token"]
        self.engine.nodes.update(
            self.a.id,
            NodePatch(title="预览后改名"),
            self.a.revision,
            context(self.engine, "op:mutate-source", self.actor),
        )
        before = self._counts()
        error = self._assert_tool_error(
            "confirmation_conflict",
            self.tools.memory_merge,
            self._merge_args(confirm=True, confirm_token=token, confirmed_by="user:alice"),
        )
        self.assertEqual(error.details.get("engine_code"), "E_RELATION_CONFIRMATION_CONFLICT")
        self.assertEqual(self._counts(), before)
        # token still bound to the original args; re-preview succeeds and applies
        fresh = self.tools.memory_merge(self._merge_args(preview=True))
        applied = self.tools.memory_merge(
            self._merge_args(
                confirm=True, confirm_token=fresh["confirm_token"], confirmed_by="user:alice"
            )
        )
        self.assertEqual(applied["status"], "applied")
        # cross-scene domain error maps to invalid_argument with engine_code
        other_scene = self.engine.scenes.bind_workspace(
            "/work/rel-tools-other", context(self.engine, "op:scene-other", self.actor)
        )
        other = self._node("工具异场景", "异场景正文")
        # move the node to the other scene through raw SQL fixture (same title uniqueness irrelevant)
        conn = sqlite3.connect(str(self.engine.db_path))
        try:
            conn.execute("UPDATE nodes SET scene_id = ? WHERE id = ?", (other_scene.scene_id, other.id))
            conn.commit()
        finally:
            conn.close()
        error = self._assert_tool_error(
            "invalid_argument",
            self.tools.memory_merge,
            {
                "source_node_ids": [self.c.id, other.id],
                "result": {"title": "跨场景", "content": "跨场景正文"},
                "basis": "跨场景",
                "preview": True,
            },
        )
        self.assertEqual(error.details.get("engine_code"), "E_RELATION_SCENE_MISMATCH")
        error = self._assert_tool_error(
            "invalid_argument",
            self.tools.memory_split,
            self._split_args(
                parts=[
                    {"title": "重复题", "content": "一"},
                    {"title": "重复题", "content": "二"},
                ],
                preview=True,
            ),
        )
        self.assertEqual(error.details.get("engine_code"), "E_RELATION_DUPLICATE_RESULT")
        error = self._assert_tool_error(
            "invalid_argument",
            self.tools.memory_merge,
            {
                "source_node_ids": [self.a.id, "node:missing"],
                "result": {"title": "缺失源", "content": "缺失源正文"},
                "basis": "缺失源",
                "preview": True,
            },
        )
        self.assertEqual(error.details.get("engine_code"), "E_MERGE_SOURCE_NOT_ACTIVE")

    # ------------------------------------------------------------------ split
    def test_split_preview_confirm_apply_and_cross_tool_token_rejection(self):
        before = self._counts()
        error = self._assert_tool_error("confirmation_required", self.tools.memory_split, self._split_args())
        self.assertTrue(error.details.get("preview_required"))
        preview = self.tools.memory_split(self._split_args(preview=True))
        self.assertEqual(preview["status"], "preview")
        self.assertEqual(preview["preview"]["operation"], "split")
        self.assertEqual(preview["preview"]["source_node_id"], self.c.id)
        self.assertEqual(len(preview["preview"]["parts"]), 2)
        self.assertEqual(len(preview["preview"]["edges_to_create"]), 2)
        self.assertEqual(preview["preview"]["nodes_to_archive"], [self.c.id])
        self.assertEqual(preview["scene_ids"], [self.scene.scene_id])
        token = preview["confirm_token"]
        self.assertEqual(self._counts(), before)
        # split token cannot execute a merge
        error = self._assert_tool_error(
            "confirm_token_invalid",
            self.tools.memory_merge,
            self._merge_args(confirm=True, confirm_token=token, confirmed_by="user:alice"),
        )
        self.assertEqual(error.details.get("engine_code"), "E_RELATION_CONFIRM_TOKEN_INVALID")
        applied = self.tools.memory_split(
            self._split_args(confirm=True, confirm_token=token, confirmed_by="user:alice")
        )
        self.assertEqual(applied["status"], "applied")
        self.assertEqual(len(applied["result_node_ids"]), 2)
        self.assertEqual(len(applied["supersede_edges"]), 2)
        self.assertEqual(applied["archived_node_ids"], [self.c.id])
        self.assertEqual(applied["source_node_ids"], [self.c.id])
        self.assertTrue(applied["rollback_available"])
        after = self._counts()
        self.assertEqual(after["nodes"], before["nodes"] + 2)
        self.assertEqual(after["edges"], before["edges"] + 2)
        self.assertEqual(after["node_relation_ops"], before["node_relation_ops"] + 1)
        retry = self.tools.memory_split(
            self._split_args(confirm=True, confirm_token=token, confirmed_by="user:alice")
        )
        self.assertEqual(retry["operation_id"], applied["operation_id"])
        self.assertEqual(retry["result_node_ids"], applied["result_node_ids"])
        self.assertEqual(self._counts(), after)
        # validation errors on split inputs
        for overrides in [
            dict(parts=[{"title": "只有一个", "content": "正文"}]),
            dict(parts=[{"title": "片段一", "content": "正文"}, {"title": "片段二", "content": ""}]),
            dict(parts=[{"title": "片段一", "content": "正文", "bogus": 1}, {"title": "片段二", "content": "正文"}]),
            dict(basis=""),
        ]:
            self._assert_tool_error(
                "invalid_argument", self.tools.memory_split, self._split_args(preview=True, **overrides)
            )

    def test_service_not_wired_returns_internal_error(self):
        tools = RelationTools(self.engine, None, self.actor)
        error = self._assert_tool_error("internal_error", tools.memory_merge, self._merge_args(preview=True))
        self.assertEqual(error.details.get("capability"), "relation_ops")
        error = self._assert_tool_error("internal_error", tools.memory_split, self._split_args(preview=True))
        self.assertEqual(error.details.get("tool"), "memory_split")


if __name__ == "__main__":
    unittest.main()
