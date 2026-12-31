"""End-to-end archive tool wiring: archive_memory (archive, restorable) and restore_memory.

Legacy aliases delete_memory / restore_card remain callable (deprecated) and are
covered separately below.
"""

import json
import time
import unittest

from tests.m4.test_engine_wiring import EngineWiringTestBase

_BODY = "归档工具端到端测试的独立事实正文：这条内容足够长以通过写入质量门与简单档预览截断逻辑。"


class ArchiveToolWiringTests(EngineWiringTestBase):
    def _save_node(self, title="归档流程节点标题", content=_BODY):
        is_error, saved = self._save(title=title, content=content)
        self.assertFalse(is_error, saved)
        self.assertIn(saved["decision"], ("allowed", "allowed_with_warnings"))
        return saved["card_id"]

    def _preview(self, card_id):
        return self.rpc.call("archive_memory", {"card_id": card_id, "preview": True})

    def _execute(self, card_id, token, confirmed_by="user:alice"):
        arguments = {"card_id": card_id, "confirm": True, "confirm_token": token, "confirmed_by": confirmed_by}
        return self.rpc.call("archive_memory", arguments)

    def _bank_text(self):
        chunks = []
        for path in sorted(self.facade.engine.bank_dir.rglob("*")):
            if path.is_file() and path.suffix in (".jsonl", ".json"):
                try:
                    chunks.append(path.read_text(encoding="utf-8", errors="ignore"))
                except OSError:
                    continue
        return "\n".join(chunks)

    def test_archive_preview_confirm_archive_then_restore_is_idempotent(self):
        node_id = self._save_node()
        node_before = self.facade.engine.nodes.get(node_id)
        # 1) default call: dangerous tool refuses execution, zero state change
        is_error, denied = self.rpc.call("archive_memory", {"card_id": node_id})
        self.assertTrue(is_error, denied)
        self.assertEqual(denied["error"]["code"], "confirmation_required")
        self.assertTrue(denied["error"]["details"]["preview_required"])
        self.assertEqual(denied["error"]["details"]["tool"], "archive_memory")
        self.assertIn("归档", denied["error"]["message"])
        self.assertNotIn("delete_memory 默认拒绝", denied["error"]["message"])
        self.assertEqual(self.facade.engine.nodes.get(node_id).status, "active")
        # 2) preview: read-only, returns preview info + one-time confirm_token, no body leak
        is_error, preview = self._preview(node_id)
        self.assertFalse(is_error, preview)
        self.assertFalse(preview["archived"])
        self.assertFalse(preview["deleted"])
        self.assertTrue(preview["preview"])
        self.assertTrue(preview["requires_confirmation"])
        self.assertEqual(preview["card_id"], node_id)
        self.assertEqual(preview["status"], "preview")
        self.assertTrue(preview["preview_id"].startswith("preview:"))
        self.assertIn(".", preview["confirm_token"])
        self.assertTrue(preview["expires_at"])
        self.assertEqual(preview["targets"][0]["object_id"], node_id)
        self.assertTrue(preview["targets"][0]["eligible"])
        self.assertEqual(preview["reversible"], True)
        self.assertIn("归档", preview["message"])
        self.assertNotIn(_BODY, json.dumps(preview, ensure_ascii=False))
        after_preview = self.facade.engine.nodes.get(node_id)
        self.assertEqual(after_preview.status, "active")
        self.assertEqual(after_preview.revision, node_before.revision)
        token = preview["confirm_token"]
        raw_token = token.split(".", 1)[1]
        # 3) confirmation negatives: malformed / forged token, agent/program stand-ins, wrong target
        is_error, malformed = self._execute(node_id, "not-a-token")
        self.assertTrue(is_error, malformed)
        self.assertEqual(malformed["error"]["code"], "confirmation_required")
        is_error, forged = self._execute(node_id, "preview:" + "0" * 16 + "." + "forged-token")
        self.assertTrue(is_error, forged)
        self.assertEqual(forged["error"]["code"], "confirmation_required")
        self.assertEqual(forged["error"]["details"]["engine_code"], "E_ARCHIVE_CONFIRMATION_INVALID")
        for bad_actor in ("agent:mcp", "program:maintenance", "user:", "alice"):
            with self.subTest(confirmed_by=bad_actor):
                is_error, refused = self._execute(node_id, token, confirmed_by=bad_actor)
                self.assertTrue(is_error, refused)
                self.assertEqual(refused["error"]["code"], "forbidden")
                self.assertEqual(self.facade.engine.nodes.get(node_id).status, "active")
        is_error, missing_actor = self.rpc.call(
            "archive_memory", {"card_id": node_id, "confirm": True, "confirm_token": token}
        )
        self.assertTrue(is_error, missing_actor)
        self.assertEqual(missing_actor["error"]["code"], "forbidden")
        other_id = self._save_node(title="另一个归档目标节点", content="另一条独立事实正文：用于验证确认 token 的目标错配零变更。")
        is_error, mismatched = self._execute(other_id, token, confirmed_by="user:alice")
        self.assertTrue(is_error, mismatched)
        self.assertEqual(mismatched["error"]["code"], "confirmation_required")
        self.assertEqual(mismatched["error"]["details"]["engine_code"], "E_ARCHIVE_CONFIRMATION_INVALID")
        self.assertEqual(self.facade.engine.nodes.get(node_id).status, "active")
        self.assertEqual(self.facade.engine.nodes.get(other_id).status, "active")
        # 4) valid execution: user-confirmed one-time token archives the node (no physical delete)
        is_error, archived = self._execute(node_id, token, confirmed_by="user:alice")
        self.assertFalse(is_error, archived)
        self.assertTrue(archived["archived"])
        self.assertTrue(archived["deleted"])
        self.assertEqual(archived["status"], "archived")
        self.assertEqual(archived["card_id"], node_id)
        self.assertEqual(archived["object_kind"], "node")
        self.assertEqual(archived["object_id"], node_id)
        self.assertTrue(archived["batch_id"])
        self.assertTrue(archived["operation_id"])
        self.assertFalse(archived["idempotent"])
        self.assertEqual(archived["items"][0]["status"], "archived")
        self.assertIsInstance(archived["warnings"], list)
        self.assertNotIn(raw_token, json.dumps(archived, ensure_ascii=False))
        self.assertNotIn(_BODY, json.dumps(archived, ensure_ascii=False))
        archived_node = self.facade.engine.nodes.get(node_id)
        self.assertIsNotNone(archived_node)  # row still exists: archive is not physical delete
        self.assertEqual(archived_node.status, "archived")
        # token is single-use: replay is rejected with zero further change
        is_error, replay = self._execute(node_id, token, confirmed_by="user:alice")
        self.assertTrue(is_error, replay)
        self.assertEqual(replay["error"]["code"], "confirmation_required")
        # 5) restore_memory (controlled-write) brings the node back; repeat is idempotent
        is_error, restored = self.rpc.call("restore_memory", {"scene_id": self.scene_id, "card_id": node_id})
        self.assertFalse(is_error, restored)
        self.assertEqual(restored["card_id"], node_id)
        self.assertEqual(restored["status"], "active")
        self.assertFalse(restored["idempotent"])
        active_node = self.facade.engine.nodes.get(node_id)
        self.assertEqual(active_node.status, "active")
        revision_after_restore = active_node.revision
        is_error, restored_again = self.rpc.call("restore_memory", {"scene_id": self.scene_id, "card_id": node_id})
        self.assertFalse(is_error, restored_again)
        self.assertEqual(restored_again["status"], "active")
        self.assertTrue(restored_again["idempotent"])
        self.assertEqual(self.facade.engine.nodes.get(node_id).revision, revision_after_restore)
        # 6) audit/batch trail via existing archive paths; raw token never persisted
        bank_text = self._bank_text()
        self.assertIn("node_archive", bank_text)
        self.assertIn("node_restore", bank_text)
        self.assertIn(archived["batch_id"], bank_text)
        self.assertIn(archived["operation_id"], bank_text)
        self.assertIn("confirmation", bank_text)
        self.assertIn("token_ref", bank_text)
        self.assertIn("preview_id", bank_text)
        self.assertIn("user:alice", bank_text)
        self.assertNotIn(raw_token, bank_text)
        self.assertTrue((self.facade.engine.bank_dir / "logs" / "archive-confirmations.jsonl").is_file())

    def test_restore_memory_missing_node_and_preview_missing_node_fail_truthfully(self):
        is_error, restored = self.rpc.call("restore_memory", {"card_id": "node:does-not-exist"})
        self.assertTrue(is_error, restored)
        self.assertEqual(restored["error"]["code"], "node_not_found")
        is_error, preview = self._preview("node:does-not-exist")
        self.assertTrue(is_error, preview)
        self.assertEqual(preview["error"]["code"], "node_not_found")

    def test_tiers_stay_frozen_and_other_dangerous_tools_remain_default_denied(self):
        self.assertEqual(self.bundle.dispatcher.catalog.get("archive_memory").tier, "dangerous")
        self.assertEqual(self.bundle.dispatcher.catalog.get("restore_memory").tier, "controlled-write")
        delete_alias = self.bundle.dispatcher.catalog.get("delete_memory")
        restore_alias = self.bundle.dispatcher.catalog.get("restore_card")
        self.assertEqual(delete_alias.alias_of, "archive_memory")
        self.assertTrue(delete_alias.deprecated)
        self.assertEqual(restore_alias.alias_of, "restore_memory")
        self.assertTrue(restore_alias.deprecated)
        for name in ("clear_memory", "maintenance_apply", "memory_split"):
            with self.subTest(tool=name):
                is_error, payload = self.rpc.call(name, {})
                self.assertTrue(is_error, payload)
                self.assertEqual(payload["error"]["code"], "confirmation_required")
        # archive_memory preview is read-only and reachable without a maintenance session,
        # but execution still requires the user-confirmed archive token.
        node_id = self._save_node(title="分级门禁验证节点", content="分级门禁验证正文：预览可读、执行需用户本人确认。")
        is_error, preview = self._preview(node_id)
        self.assertFalse(is_error, preview)
        is_error, not_confirmed = self.rpc.call(
            "archive_memory", {"card_id": node_id, "confirm": True, "confirm_token": preview["confirm_token"]}
        )
        self.assertTrue(is_error, not_confirmed)
        self.assertEqual(not_confirmed["error"]["code"], "forbidden")
        self.assertEqual(self.facade.engine.nodes.get(node_id).status, "active")

    def test_legacy_delete_memory_alias_still_works_and_reports_deprecation(self):
        node_id = self._save_node(
            title="旧别名归档节点标题",
            content="旧别名兼容验证正文：delete_memory 仍可用但必须明确提示已弃用并指向 archive_memory。",
        )
        is_error, preview = self.rpc.call("delete_memory", {"card_id": node_id, "preview": True})
        self.assertFalse(is_error, preview)
        self.assertTrue(preview["preview"])
        self.assertFalse(preview["archived"])
        self.assertEqual(preview["deprecation"]["deprecated"], True)
        self.assertEqual(preview["deprecation"]["tool"], "delete_memory")
        self.assertEqual(preview["deprecation"]["replaced_by"], "archive_memory")
        self.assertIn("archive_memory", preview["deprecation"]["message"])
        self.assertIn("归档预览", preview["message"])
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
        self.assertTrue(archived["archived"])
        self.assertTrue(archived["deleted"])
        self.assertEqual(archived["status"], "archived")
        self.assertEqual(archived["deprecation"]["replaced_by"], "archive_memory")
        self.assertEqual(self.facade.engine.nodes.get(node_id).status, "archived")

    def test_legacy_restore_card_alias_still_works_and_reports_deprecation(self):
        node_id = self._save_node(
            title="旧别名恢复节点标题",
            content="旧别名恢复验证正文：restore_card 仍可用但必须明确提示已弃用并指向 restore_memory。",
        )
        is_error, preview = self._preview(node_id)
        self.assertFalse(is_error, preview)
        is_error, archived = self._execute(node_id, preview["confirm_token"], confirmed_by="user:alice")
        self.assertFalse(is_error, archived)
        self.assertEqual(self.facade.engine.nodes.get(node_id).status, "archived")
        is_error, restored = self.rpc.call("restore_card", {"card_id": node_id})
        self.assertFalse(is_error, restored)
        self.assertEqual(restored["status"], "active")
        self.assertEqual(restored["deprecation"]["deprecated"], True)
        self.assertEqual(restored["deprecation"]["tool"], "restore_card")
        self.assertEqual(restored["deprecation"]["replaced_by"], "restore_memory")
        self.assertIn("restore_memory", restored["deprecation"]["message"])
        self.assertEqual(self.facade.engine.nodes.get(node_id).status, "active")

    def test_tool_identity_metadata_matches_truthful_semantics(self):
        catalog = self.bundle.dispatcher.catalog
        archive = catalog.get("archive_memory")
        restore = catalog.get("restore_memory")
        delete_alias = catalog.get("delete_memory")
        restore_alias = catalog.get("restore_card")
        self.assertIn("归档", archive.summary)
        self.assertNotIn("删除记忆", archive.summary)
        self.assertIn("可恢复", archive.summary)
        self.assertIn("preview", archive.when_to_use)
        self.assertIn("confirm_token", archive.when_to_use)
        self.assertIn("用户本人", archive.when_to_use)
        self.assertIn("恢复", restore.summary)
        self.assertIn("已弃用", delete_alias.summary)
        self.assertIn("archive_memory", delete_alias.summary)
        self.assertIn("已弃用", restore_alias.summary)
        self.assertIn("restore_memory", restore_alias.summary)
        self.assertEqual(delete_alias.input, archive.input)
        self.assertEqual(delete_alias.output, archive.output)
        self.assertEqual(restore_alias.input, restore.input)
        self.assertEqual(restore_alias.output, restore.output)
        self.assertIn("archived", archive.output["properties"])
        self.assertEqual(archive.output["required"], ["archived", "card_id"])
        self.assertIn("deprecated", archive.output["properties"]["deleted"]["description"])
        # unknown/removed names share the same error envelope/code
        for bogus in ("delete_memory_v0", "archive_memories", "restore_cards"):
            is_error, payload = self.rpc.call(bogus, {"card_id": "x"})
            self.assertTrue(is_error, payload)
            self.assertEqual(payload["error"]["code"], "invalid_argument")
            self.assertIn("未知或当前未注册的工具", payload["error"]["message"])


class ArchiveExpiryTests(EngineWiringTestBase):
    archive_ttl_seconds = 0.05

    def test_expired_confirm_token_is_rejected_with_zero_state_change(self):
        is_error, saved = self._save(
            title="过期确认 token 节点标题",
            content="过期确认 token 验证正文：超过有效期后执行归档必须零变更。",
        )
        self.assertFalse(is_error, saved)
        node_id = saved["card_id"]
        is_error, preview = self.rpc.call("archive_memory", {"card_id": node_id, "preview": True})
        self.assertFalse(is_error, preview)
        time.sleep(0.25)
        is_error, expired = self.rpc.call(
            "archive_memory",
            {
                "card_id": node_id,
                "confirm": True,
                "confirm_token": preview["confirm_token"],
                "confirmed_by": "user:alice",
            },
        )
        self.assertTrue(is_error, expired)
        self.assertEqual(expired["error"]["code"], "confirmation_required")
        self.assertEqual(expired["error"]["details"]["engine_code"], "E_ARCHIVE_CONFIRMATION_INVALID")
        self.assertEqual(self.facade.engine.nodes.get(node_id).status, "active")


if __name__ == "__main__":
    unittest.main()
