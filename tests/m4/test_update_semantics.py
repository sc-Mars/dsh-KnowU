"""KU-PRD-C-6002: update_memory is in-place revision; supersede is a separate path."""

from __future__ import annotations

import json
import unittest

from tests.m4.test_engine_wiring import EngineWiringTestBase


class UpdateSemanticsTests(EngineWiringTestBase):
    def _save_node(self, title, body, **extra):
        is_error, saved = self._save(title=title, content=body, **extra)
        self.assertFalse(is_error, saved)
        return saved

    def _update(self, node_id, content, **extra):
        arguments = {
            "scene_id": self.scene_id,
            "card_id": node_id,
            "content": content,
        }
        arguments.update(extra)
        return self.rpc.call("update_memory", arguments)

    def _node_update_entries(self, node_id):
        return [
            entry
            for entry in self.facade.engine.store_log.read_all()
            if entry.event_type == "node_update" and entry.object_id == node_id
        ]

    def test_update_is_in_place_revision_without_new_node_edge_or_old_body(self):
        old_body = (
            "原地修订旧正文 zzupdateoldprobe：这是一条即将被编辑性更新的旧断言内容，"
            "用于验证更新后旧正文不再被检索命中、也不会以副本形式保留在节点表。"
        )
        new_body = (
            "原地修订新正文 zzupdatenewprobe：这是同一节点修订后的当前断言内容，"
            "用于验证修订后仅命中新正文且检索索引同步重建。"
        )
        saved = self._save_node("原地修订语义节点", old_body, type="偏好")
        node_id = saved["card_id"]
        self.assertEqual(saved["revision"], 1)
        before = self.facade.engine.nodes.get(node_id)
        self.assertEqual(before.revision, 1)
        node_count = len(self.facade.engine.nodes.list())
        edge_count = len(self.facade.engine.edges.list())

        is_error, updated = self._update(
            node_id,
            new_body,
            title="原地修订语义节点改",
            type="规范",
            expected_revision=1,
        )
        self.assertFalse(is_error, updated)
        self.assertIn(updated["decision"], ("allowed", "allowed_with_warnings"))
        self.assertEqual(updated["card_id"], node_id)
        self.assertEqual(updated["node_id"], node_id)
        self.assertEqual(updated["revision"], 2)
        self.assertTrue(updated["changed"])
        self.assertEqual(updated["status"], "active")

        after = self.facade.engine.nodes.get(node_id)
        self.assertEqual(after.id, node_id)
        self.assertEqual(after.revision, 2)
        self.assertEqual(after.title, "原地修订语义节点改")
        self.assertEqual(after.body, new_body)
        self.assertEqual(after.type, "规范")
        self.assertEqual(after.status, "active")
        # in place: no new node, no supersede edge (no edge at all), no archive
        self.assertEqual(len(self.facade.engine.nodes.list()), node_count)
        self.assertEqual(len(self.facade.engine.edges.list()), edge_count)
        self.assertEqual(self.facade.engine.edges.list(edge_type="supersede"), ())
        self.assertEqual(self.facade.engine.nodes.effective_status(node_id), "active")

        # retrieval follows the new body only (FTS/derived index rebuilt on next query)
        is_error, old_hit = self.rpc.call(
            "query_memory", {"scene_id": self.scene_id, "query": "zzupdateoldprobe"}
        )
        self.assertFalse(is_error, old_hit)
        self.assertTrue(old_hit["empty"])
        self.assertEqual(old_hit["matches"], [])
        is_error, new_hit = self.rpc.call(
            "query_memory",
            {
                "scene_id": self.scene_id,
                "query": "zzupdatenewprobe",
                "include_content": True,
            },
        )
        self.assertFalse(is_error, new_hit)
        self.assertEqual([m["node_id"] for m in new_hit["matches"]], [node_id])
        self.assertEqual(new_hit["matches"][0]["content"], new_body)
        self.assertNotIn(old_body, json.dumps(new_hit, ensure_ascii=False))
        is_error, detail = self.rpc.call("read_memory", {"card_id": node_id})
        self.assertFalse(is_error, detail)
        self.assertEqual(detail["content"], new_body)
        self.assertEqual(detail["revision"], 2)

        # default audit: op id/actor/at/before-after sha256/revision, no old body
        entries = self._node_update_entries(node_id)
        self.assertEqual(len(entries), 1)
        entry = entries[0]
        self.assertTrue(entry.op_id)
        self.assertEqual(entry.actor_id, self.facade.actor.id)
        self.assertTrue(entry.at)
        self.assertEqual(entry.before["version"], 1)
        self.assertEqual(entry.after["version"], 2)
        extra = entry.extra
        self.assertEqual(extra["revision_before"], 1)
        self.assertEqual(extra["revision_after"], 2)
        self.assertEqual(extra["before_sha256"], entry.before["hash"])
        self.assertEqual(extra["after_sha256"], entry.after["hash"])
        self.assertNotEqual(extra["before_sha256"], extra["after_sha256"])
        self.assertEqual(len(extra["before_sha256"]), 64)
        self.assertRegex(extra["before_sha256"], r"^[0-9a-f]{64}$")
        self.assertRegex(extra["after_sha256"], r"^[0-9a-f]{64}$")
        self.assertEqual(set(extra["changed_fields"]), {"body", "title", "type"})
        self.assertNotIn("previous_body", extra)
        serialized = json.dumps(entry.to_dict(), ensure_ascii=False)
        self.assertNotIn(old_body, serialized)
        self.assertNotIn("zzupdateoldprobe", serialized)

    def test_expected_revision_conflict_rejects_without_overwrite(self):
        body = "乐观并发原始正文 zzrevbase：用于验证 expected_revision 不一致时不覆盖节点内容。"
        saved = self._save_node("乐观并发语义节点", body)
        node_id = saved["card_id"]
        is_error, conflict = self._update(
            node_id, "不应写入的正文 zzbadwrite。", expected_revision=99
        )
        self.assertTrue(is_error, conflict)
        self.assertEqual(conflict["error"]["code"], "invalid_argument")
        details = conflict["error"]["details"]
        self.assertEqual(details["engine_code"], "E_NODE_REVISION_CONFLICT")
        self.assertEqual(details["expected_revision"], 99)
        self.assertEqual(details["actual_revision"], 1)
        self.assertEqual(self.facade.engine.nodes.get(node_id).body, body)
        self.assertEqual(self.facade.engine.nodes.get(node_id).revision, 1)

        is_error, updated = self._update(
            node_id, "第二版正文 zzrevsecond。", expected_revision=1
        )
        self.assertFalse(is_error, updated)
        self.assertEqual(updated["revision"], 2)
        # stale expected_revision still rejected; node stays at revision 2
        is_error, stale = self._update(
            node_id, "第三版冲突正文 zzrevthird。", expected_revision=1
        )
        self.assertTrue(is_error, stale)
        self.assertEqual(stale["error"]["code"], "invalid_argument")
        self.assertEqual(stale["error"]["details"]["engine_code"], "E_NODE_REVISION_CONFLICT")
        self.assertEqual(stale["error"]["details"]["actual_revision"], 2)
        current = self.facade.engine.nodes.get(node_id)
        self.assertEqual(current.body, "第二版正文 zzrevsecond。")
        self.assertEqual(current.revision, 2)
        # schema rejects non-positive expected_revision before touching storage
        is_error, invalid = self._update(node_id, "非法参数正文。", expected_revision=0)
        self.assertTrue(is_error, invalid)
        self.assertEqual(invalid["error"]["code"], "invalid_argument")
        self.assertEqual(self.facade.engine.nodes.get(node_id).revision, 2)

    def test_idempotent_repeat_does_not_bump_revision_or_append_audit(self):
        body_a = "幂等重试旧正文 zzidempa：用于验证相同修订重复提交不会重复增加 revision。"
        body_b = "幂等重试新正文 zzidempb：同一请求重复提交应保持 revision=2 且不追加审计记录。"
        saved = self._save_node("幂等修订语义节点", body_a)
        node_id = saved["card_id"]
        is_error, first = self._update(node_id, body_b, expected_revision=1)
        self.assertFalse(is_error, first)
        self.assertEqual(first["revision"], 2)
        self.assertTrue(first["changed"])
        after_first = self.facade.engine.nodes.get(node_id)
        self.assertEqual(after_first.revision, 2)
        self.assertEqual(len(self._node_update_entries(node_id)), 1)

        is_error, repeat = self._update(node_id, body_b)
        self.assertFalse(is_error, repeat)
        self.assertEqual(repeat["revision"], 2)
        self.assertFalse(repeat["changed"])
        after_repeat = self.facade.engine.nodes.get(node_id)
        self.assertEqual(after_repeat.revision, 2)
        self.assertEqual(after_repeat.updated_at, after_first.updated_at)
        self.assertEqual(after_repeat.body, body_b)

        is_error, repeat_with_revision = self._update(
            node_id, body_b, expected_revision=2
        )
        self.assertFalse(is_error, repeat_with_revision)
        self.assertEqual(repeat_with_revision["revision"], 2)
        self.assertFalse(repeat_with_revision["changed"])
        self.assertEqual(self.facade.engine.nodes.get(node_id).revision, 2)
        self.assertEqual(len(self._node_update_entries(node_id)), 1)

    def test_supersede_path_creates_new_node_and_edge_and_default_query_excludes_old(self):
        old_body = (
            "替代路径旧结论 zzsupersedeoldprobe：旧结论已被否定但旧正文与来源证据仍须可回溯，不得物理删除。"
        )
        new_body = (
            "替代路径新结论 zzsupersedenewprobe：纠正后的新结论写入新节点，旧→新替代边连接供历史追溯。"
        )
        old = self._save_node("替代语义旧节点", old_body, type="决策")
        old_id = old["card_id"]
        is_error, new = self._save(
            title="替代语义旧节点",
            content=new_body,
            type="决策",
            duplicate_decision={
                "action": "supersede",
                "candidate_card_id": old_id,
                "reason": "旧结论过时",
                "evidence": [{"kind": "event", "event_id": "supersede:test:1"}],
            },
        )
        self.assertFalse(is_error, new)
        new_id = new["card_id"]
        self.assertNotEqual(new_id, old_id)
        edge_entries = self.facade.engine.edges.list(edge_type="supersede", status="active")
        self.assertEqual(len(edge_entries), 1)
        self.assertEqual(edge_entries[0].src_id, old_id)
        self.assertEqual(edge_entries[0].dst_id, new_id)
        old_node = self.facade.engine.nodes.get(old_id)
        self.assertIsNotNone(old_node)
        self.assertEqual(old_node.body, old_body)
        self.assertEqual(old_node.revision, 1)
        self.assertEqual(self.facade.engine.nodes.effective_status(old_id), "superseded")
        self.assertEqual(self.facade.engine.nodes.effective_status(new_id), "active")
        # old body remains traceable by id, not deleted or rewritten
        is_error, detail = self.rpc.call("read_memory", {"card_id": old_id})
        self.assertFalse(is_error, detail)
        self.assertEqual(detail["content"], old_body)

        # default keyword query excludes the superseded old node; opt-in includes it
        is_error, default_old = self.rpc.call(
            "query_memory", {"scene_id": self.scene_id, "query": "zzsupersedeoldprobe"}
        )
        self.assertFalse(is_error, default_old)
        self.assertTrue(default_old["empty"])
        self.assertNotIn(old_id, [m["node_id"] for m in default_old["matches"]])
        is_error, with_old = self.rpc.call(
            "query_memory",
            {
                "scene_id": self.scene_id,
                "query": "zzsupersedeoldprobe",
                "include_superseded": True,
            },
        )
        self.assertFalse(is_error, with_old)
        self.assertIn(old_id, [m["node_id"] for m in with_old["matches"]])
        is_error, new_hit = self.rpc.call(
            "query_memory", {"scene_id": self.scene_id, "query": "zzsupersedenewprobe"}
        )
        self.assertFalse(is_error, new_hit)
        self.assertIn(new_id, [m["node_id"] for m in new_hit["matches"]])

        # update_memory is not a disguised supersede path: explicitly rejected, zero edge writes
        is_error, rejected = self._update(
            new_id,
            new_body,
            duplicate_decision={
                "action": "supersede",
                "candidate_card_id": old_id,
                "reason": "不得经 update 建立替代边",
            },
        )
        self.assertTrue(is_error, rejected)
        self.assertEqual(rejected["error"]["code"], "invalid_argument")
        self.assertEqual(rejected["error"]["details"]["engine_code"], "E_WRITE_REQUEST_INVALID")
        self.assertEqual(rejected["error"]["details"]["suggested_tool"], "save_memory")
        self.assertEqual(len(self.facade.engine.edges.list(edge_type="supersede", status="active")), 1)
        self.assertEqual(self.facade.engine.nodes.get(new_id).revision, 1)

    def test_update_rejects_merge_keep_supersede_decisions_with_invalid_argument(self):
        body_a = "RPC 三选一标题A的独立断言正文内容：不允许被 update 误合并或改题。"
        body_b = "RPC 三选一标题B的独立断言正文内容：update 必须原样保留。"
        body_b_new = "RPC 三选一标题B的改写正文内容：本次更新必须整体拒绝。"
        a = self._save_node("RPC 三选一标题A", body_a)
        b = self._save_node("RPC 三选一标题B", body_b)
        a_id = a["card_id"]
        b_id = b["card_id"]
        decisions_path = self.facade.engine.logs_dir / "duplicate-decisions.jsonl"

        def snapshot():
            return (
                tuple(
                    (node.id, node.title, node.body, node.status, node.revision)
                    for node in sorted(
                        self.facade.engine.nodes.list(), key=lambda item: item.id
                    )
                ),
                len(self.facade.engine.edges.list()),
                len(self.facade.engine.ledger.read_events()),
                len(self.facade.engine.relation_ops.list()),
                len(list(self.facade.engine.store_log.read_all())),
                decisions_path.read_text(encoding="utf-8")
                if decisions_path.exists()
                else None,
            )

        before = snapshot()
        for action, extra in (
            ("merge", {}),
            ("keep", {}),
            ("supersede", {"evidence": [{"kind": "event", "event_id": "rev:test"}]}),
        ):
            decision = {
                "action": action,
                "candidate_card_id": a_id,
                "reason": "update 不接受 duplicate_decision",
            }
            decision.update(extra)
            with self.subTest(action=action):
                is_error, rejected = self._update(
                    b_id,
                    body_b_new,
                    title="RPC 三选一标题A",
                    duplicate_decision=decision,
                )
                self.assertTrue(is_error, rejected)
                self.assertEqual(rejected["error"]["code"], "invalid_argument")
                details = rejected["error"]["details"]
                self.assertEqual(details["engine_code"], "E_WRITE_REQUEST_INVALID")
                self.assertEqual(details["field"], "duplicate_decision")
                self.assertEqual(details["action"], action)
                self.assertEqual(details["suggested_tool"], "save_memory")
                self.assertEqual(details["reason"], "update_is_in_place_revision_only")
                self.assertEqual(snapshot(), before)

        node_b = self.facade.engine.nodes.get(b_id)
        self.assertEqual(node_b.title, "RPC 三选一标题B")
        self.assertEqual(node_b.body, body_b)
        self.assertEqual(node_b.revision, 1)
        self.assertEqual(
            [node.id for node in self.facade.engine.nodes.list() if node.title == "RPC 三选一标题A"],
            [a_id],
        )
        self.assertEqual(self.facade.engine.relation_ops.list(), ())
        self.assertFalse(decisions_path.exists())


class UpdateSemanticsKeepPreviousBodyTests(EngineWiringTestBase):
    overrides = {"update.keep_previous_body": True}

    def test_previous_body_is_audit_only_and_never_searchable(self):
        old_body = (
            "保留旧正文开启旧内容 zzkeepoldprobe：开启参数后旧正文只写入只追加审计日志，"
            "不进入节点表当前字段，也不参与检索或注入。"
        )
        new_body = (
            "保留旧正文开启新内容 zzkeepnewprobe：节点当前正文始终为新内容，"
            "旧正文仅审计可读且不可检索。"
        )
        is_error, saved = self._save(title="保留旧正文语义节点", content=old_body)
        self.assertFalse(is_error, saved)
        node_id = saved["card_id"]
        node_count = len(self.facade.engine.nodes.list())
        edge_count = len(self.facade.engine.edges.list())
        is_error, updated = self.rpc.call(
            "update_memory",
            {
                "scene_id": self.scene_id,
                "card_id": node_id,
                "content": new_body,
                "expected_revision": 1,
            },
        )
        self.assertFalse(is_error, updated)
        self.assertEqual(updated["revision"], 2)
        self.assertEqual(len(self.facade.engine.nodes.list()), node_count)
        self.assertEqual(len(self.facade.engine.edges.list()), edge_count)
        node = self.facade.engine.nodes.get(node_id)
        self.assertEqual(node.body, new_body)
        self.assertEqual(node.revision, 2)

        entries = [
            entry
            for entry in self.facade.engine.store_log.read_all()
            if entry.event_type == "node_update" and entry.object_id == node_id
        ]
        self.assertEqual(len(entries), 1)
        extra = entries[0].extra
        self.assertEqual(extra["previous_body"], old_body)
        self.assertEqual(extra["previous_body_scope"], "audit_only")
        self.assertRegex(extra["before_sha256"], r"^[0-9a-f]{64}$")
        self.assertRegex(extra["after_sha256"], r"^[0-9a-f]{64}$")
        self.assertNotEqual(extra["before_sha256"], extra["after_sha256"])

        # old body is not searchable or returned anywhere through retrieval/drill-down
        is_error, old_hit = self.rpc.call(
            "query_memory", {"scene_id": self.scene_id, "query": "zzkeepoldprobe"}
        )
        self.assertFalse(is_error, old_hit)
        self.assertTrue(old_hit["empty"])
        self.assertEqual(old_hit["matches"], [])
        is_error, new_hit = self.rpc.call(
            "query_memory",
            {
                "scene_id": self.scene_id,
                "query": "zzkeepnewprobe",
                "include_content": True,
            },
        )
        self.assertFalse(is_error, new_hit)
        self.assertEqual(new_hit["matches"][0]["content"], new_body)
        self.assertNotIn(old_body, json.dumps(new_hit, ensure_ascii=False))
        is_error, detail = self.rpc.call("read_memory", {"card_id": node_id})
        self.assertFalse(is_error, detail)
        self.assertEqual(detail["content"], new_body)
        self.assertNotIn(old_body, json.dumps(detail, ensure_ascii=False))


if __name__ == "__main__":
    unittest.main()
