"""KU-PRD-C-6000 runtime gates: kill switch, write limits, sensitive deny, scope/confidence, settings rule version."""

from __future__ import annotations

import json
import unittest

from m4_channels_hosts.mcp import ToolError
from m4_channels_hosts.mcp import CallerContext
from m4_channels_hosts.engine.memory_tools import MemoryTools
from m2_memory_policy.write import PolicyError
from tests.m4.test_engine_wiring import EngineWiringTestBase
from tests.m4_channels_hosts.support import test_caller


class NoteTakingRuntimeTests(EngineWiringTestBase):
    def setUp(self):
        super().setUp()
        self._counter = 0

    def _set_params(self, **overrides):
        path = self.root / "parameters.json"
        document = json.loads(path.read_text(encoding="utf-8"))
        document["overrides"].update(overrides)
        path.write_text(json.dumps(document, ensure_ascii=False), encoding="utf-8")
        self.app.parameters.reload()

    def _next(self, prefix="节点"):
        self._counter += 1
        return f"{prefix}{self._counter}"

    def _save(self, *, caller=None, title=None, content=None, **extra):
        title = title or self._next("笔记标题")
        content = content or f"主动记笔记运行时测试的独立断言正文，编号 {self._counter}。"
        arguments = {
            "scene_id": self.scene_id,
            "title": title,
            "content": content,
            "source_ref": f"ref:note-runtime:{self._counter}",
        }
        arguments.update(extra)
        return self.rpc.call(
            "save_memory",
            arguments,
            caller=caller if caller is not None else self.rpc.caller,
        )

    def _assert_error(self, is_error, payload, engine_code, reason_code=None):
        self.assertTrue(is_error, payload)
        self.assertEqual(payload["error"]["code"], "invalid_argument")
        details = payload["error"]["details"]
        self.assertEqual(details["engine_code"], engine_code)
        if reason_code:
            self.assertEqual(details["reason_code"], reason_code)

    def test_enabled_false_blocks_proactive_but_explicit_user_save_works(self):
        self._set_params(**{"note_taking.enabled": False})
        is_error, blocked = self._save(title="关闭后主动写入")
        self._assert_error(is_error, blocked, "E_NOTE_TAKING_DISABLED", "note_taking_disabled")
        is_error, listed = self.rpc.call("list_memory", {"scene_id": self.scene_id})
        self.assertFalse(is_error)
        self.assertEqual(listed["total"], 0)
        is_error, explicit = self._save(title="用户明示保存", source="user_direct")
        self.assertFalse(is_error, explicit)
        self.assertTrue(explicit["card_id"])

    def test_write_limits_per_turn_and_session_and_explicit_bypass(self):
        self._set_params(
            **{"note_taking.max_writes_per_turn": 1, "note_taking.max_writes_per_session": 2}
        )
        turn1 = test_caller(self.workspace, session="note-limit", turn_id=1)
        turn2 = test_caller(self.workspace, session="note-limit", turn_id=2)
        turn3 = test_caller(self.workspace, session="note-limit", turn_id=3)
        turn4 = test_caller(self.workspace, session="note-limit", turn_id=4)

        is_error, explicit = self._save(title="显式一", source="user_direct", caller=turn1)
        self.assertFalse(is_error, explicit)
        is_error, first = self._save(title="主动一", caller=turn1)
        self.assertFalse(is_error, first)
        is_error, over_turn = self._save(title="主动二", caller=turn1)
        self._assert_error(is_error, over_turn, "E_NOTE_TAKING_RATE_LIMITED", "note_taking_rate_limited")
        self.assertEqual(over_turn["error"]["details"]["scope"], "turn")
        self.assertEqual(over_turn["error"]["details"]["limit"], 1)
        self.assertEqual(over_turn["error"]["details"]["used"], 1)
        self.assertEqual(over_turn["error"]["details"]["rule_version"], 1)

        is_error, second = self._save(title="主动三", caller=turn2)
        self.assertFalse(is_error, second)
        is_error, over_session = self._save(title="主动四", caller=turn3)
        self._assert_error(is_error, over_session, "E_NOTE_TAKING_RATE_LIMITED", "note_taking_rate_limited")
        self.assertEqual(over_session["error"]["details"]["scope"], "session")
        self.assertEqual(over_session["error"]["details"]["limit"], 2)
        self.assertEqual(over_session["error"]["details"]["used"], 2)

        # Explicit user saves bypass the proactive limits and do not consume the counters.
        is_error, explicit2 = self._save(title="显式二", source="user_direct", caller=turn4)
        self.assertFalse(is_error, explicit2)

    def test_sensitive_credentials_are_never_stored_even_for_explicit_save(self):
        is_error, blocked = self._save(
            title="凭据不应入库",
            content="我的数据库 password: SuperSecret123! 请记住这条。",
            source="user_direct",
        )
        self._assert_error(is_error, blocked, "E_NOTE_TAKING_SENSITIVE", "note_taking_sensitive_capture")
        is_error, blocked2 = self._save(
            title="令牌不应入库",
            content="配置里写了 api_key = sk-abcdefghijklmnop1234567890",
            source="agent_inferred",
        )
        self._assert_error(is_error, blocked2, "E_NOTE_TAKING_SENSITIVE", "note_taking_sensitive_capture")
        is_error, listed = self.rpc.call("list_memory", {"scene_id": self.scene_id})
        self.assertEqual(listed["total"], 0)
        is_error, ok = self._save(
            title="普通偏好",
            content="用户偏好所有回答先用一句话给结论。",
            source="user_direct",
        )
        self.assertFalse(is_error, ok)

    def test_trigger_mode_scope_and_confidence_gates(self):
        self._set_params(**{"note_taking.max_writes_per_turn": 10})
        self._set_params(**{"note_taking.trigger_mode": "explicit_only"})
        is_error, blocked = self._save(title="显式模式主动")
        self._assert_error(is_error, blocked, "E_NOTE_TAKING_TRIGGER_MODE", "note_taking_trigger_mode")
        is_error, explicit = self._save(title="显式模式明示", source="user_direct")
        self.assertFalse(is_error, explicit)

        self._set_params(
            **{
                "note_taking.trigger_mode": "implicit_and_explicit",
                "note_taking.scope": ["preferences"],
                "note_taking.min_confidence": 0.7,
            }
        )
        is_error, out_of_scope = self._save(title="范围外", note_scope="facts")
        self._assert_error(is_error, out_of_scope, "E_NOTE_TAKING_SCOPE", "note_taking_scope")
        self.assertEqual(out_of_scope["error"]["details"]["allowed"], ["preferences"])
        is_error, low = self._save(title="低置信", note_scope="preferences", confidence=0.5)
        self._assert_error(is_error, low, "E_NOTE_TAKING_LOW_CONFIDENCE", "note_taking_low_confidence")
        self.assertAlmostEqual(low["error"]["details"]["effective_min_confidence"], 0.7)
        is_error, ok = self._save(title="合格断言", note_scope="preferences", confidence=0.8)
        self.assertFalse(is_error, ok)

        self._set_params(**{"note_taking.proactivity": "low"})
        is_error, low2 = self._save(title="低档收紧", confidence=0.79)
        self._assert_error(is_error, low2, "E_NOTE_TAKING_LOW_CONFIDENCE")
        self.assertAlmostEqual(low2["error"]["details"]["effective_min_confidence"], 0.8)
        is_error, ok2 = self._save(title="低档通过", confidence=0.85)
        self.assertFalse(is_error, ok2)

    def test_require_source_false_relaxes_only_agent_writes(self):
        self._set_params(**{"note_taking.require_source": False, "note_taking.max_writes_per_turn": 10})
        is_error, ok = self.rpc.call(
            "save_memory",
            {
                "scene_id": self.scene_id,
                "title": "无来源主动断言",
                "content": "主动写入时允许省略来源的测试正文内容足够长。",
            },
            caller=self.rpc.caller,
        )
        self.assertFalse(is_error, ok)
        is_error, explicit_blocked = self.rpc.call(
            "save_memory",
            {
                "scene_id": self.scene_id,
                "title": "无来源明示断言",
                "content": "用户明示保存仍应遵守来源必填闸门的正文内容。",
                "source": "user_direct",
            },
            caller=self.rpc.caller,
        )
        self.assertTrue(is_error, explicit_blocked)
        self.assertEqual(explicit_blocked["error"]["details"]["engine_code"], "E_CARD_GATE_BLOCKED")
        self._set_params(**{"note_taking.require_source": True})
        is_error, blocked = self.rpc.call(
            "save_memory",
            {
                "scene_id": self.scene_id,
                "title": "恢复来源必填断言",
                "content": "恢复 require_source=true 后无来源主动写入应被拒绝。",
            },
            caller=self.rpc.caller,
        )
        self.assertTrue(is_error, blocked)
        self.assertEqual(blocked["error"]["details"]["engine_code"], "E_CARD_GATE_BLOCKED")

        # Engine-level WritePolicyService path uses the same truthful unsourced marker.
        self._set_params(**{"note_taking.require_source": False})
        receipt = self.facade.write_service.save(
            {
                "scene_id": self.scene_id,
                "title": "引擎直写无来源",
                "body": "引擎级主动写入在 require_source=false 时记录显式无来源标记。",
                "source_kind": "agent",
                "source_refs": [],
                "evidence": [],
            },
            actor=self.facade.actor,
        )
        self.assertNotEqual(receipt.get("decision"), "blocked", receipt)
        node = self.facade.engine.nodes.get(receipt["node_id"])
        self.assertEqual(list(node.source_refs), [{"kind": "uri", "uri": "knowu:unsourced"}])

    def test_settings_update_bumps_rule_version_and_next_instructions_change(self):
        before = self.bundle.dispatcher.instructions()
        self.assertIn("proactivity=balanced", before)
        self.assertIn("rule_version=1", before)
        receipt = self.facade.invoke(
            "settings_set", {"key": "note_taking.proactivity", "value": "high"}
        )
        self.assertTrue(receipt["ok"])
        self.assertEqual(receipt["effective_current"], "high")
        self.assertEqual(receipt["rule_version_after"], 2)
        self.assertTrue(receipt["rule_version_bumped"])
        after = self.bundle.dispatcher.instructions()
        self.assertNotEqual(before, after)
        self.assertIn("proactivity=high", after)
        self.assertIn("rule_version=2", after)

        repeat = self.facade.invoke(
            "settings_set", {"key": "note_taking.proactivity", "value": "high"}
        )
        self.assertEqual(repeat["rule_version_after"], 2)
        self.assertFalse(repeat["rule_version_bumped"])

        reset = self.facade.invoke("settings_reset", {"key": "note_taking.proactivity"})
        self.assertEqual(reset["effective_current"], "balanced")
        self.assertEqual(reset["rule_version_after"], 3)
        self.assertTrue(reset["rule_version_bumped"])
        self.assertIn("rule_version=3", self.bundle.dispatcher.instructions())

        # note_taking.enabled is switch-like: settings requires a one-time confirmation token.
        with self.assertRaises(ToolError) as ctx:
            self.facade.invoke("settings_set", {"key": "note_taking.enabled", "value": False})
        self.assertEqual(ctx.exception.code, "confirmation_required")
        token = ctx.exception.details["confirm_token"]
        confirmed = self.facade.invoke(
            "settings_confirm", {"confirm_token": token, "value": False}
        )
        self.assertEqual(confirmed["effective_current"], False)
        self.assertEqual(confirmed["rule_version_after"], 4)
        self.assertNotIn("主动记笔记", self.bundle.dispatcher.instructions())
        is_error, blocked = self._save(title="设置关闭后主动写入", caller=self.rpc.caller)
        self._assert_error(is_error, blocked, "E_NOTE_TAKING_DISABLED")

    def test_caller_context_roundtrips_optional_turn_id(self):
        caller = CallerContext(
            agent_id="a",
            session_id="s",
            workspace_roots=(str(self.workspace),),
            current_workspace=str(self.workspace),
            turn_id=9,
        )
        payload = caller.to_payload()
        self.assertEqual(payload["turn_id"], 9)
        decoded = CallerContext.decode(caller.encode())
        self.assertEqual(decoded.turn_id, 9)
        without_turn = CallerContext(
            agent_id="a",
            session_id="s",
            workspace_roots=(str(self.workspace),),
            current_workspace=str(self.workspace),
        )
        self.assertNotIn("turn_id", without_turn.to_payload())
        self.assertIsNone(CallerContext.decode(without_turn.encode()).turn_id)

    def test_corrupt_note_settings_fall_back_to_safe_prd_defaults(self):
        class BrokenParams:
            def __init__(self, inner):
                self._inner = inner

            def get(self, key):
                if key.startswith("note_taking."):
                    raise ValueError("corrupt settings")
                return self._inner.get(key)

            def get_int(self, key):
                return self._inner.get_int(key)

        tools = MemoryTools(
            self.facade.engine,
            self.facade.write_service,
            self.facade.actor,
            self.root,
            BrokenParams(self.app.parameters),
        )
        base = {
            "scene_id": self.scene_id,
            "title": "损坏设置下的主动写入",
            "content": "损坏设置时仍按 PRD 默认门禁执行，不跳过限流与置信度校验。",
            "source_ref": "ref:broken-settings:1",
            "__session_id": "broken-settings-session",
            "__turn_id": 1,
        }
        with self.assertLogs("m4_channels_hosts.engine.memory_tools", level="WARNING") as logs:
            with self.assertRaises(PolicyError) as low:
                tools.save_memory({**base, "confidence": 0.1})
        self.assertIn("safe PRD defaults", "\n".join(logs.output))
        self.assertEqual(low.exception.code, "E_NOTE_TAKING_LOW_CONFIDENCE")
        # Default per-turn limit (3) from built-in PRD defaults still applies.
        for index in range(3):
            saved = tools.save_memory({
                **base,
                "title": f"默认限流内主动写入 {index}",
                "content": f"损坏设置默认限流验证正文，条目 {index}。",
                "source_ref": f"ref:broken-settings:ok:{index}",
            })
            self.assertTrue(saved.get("node_id") or saved.get("card_id"))
        with self.assertRaises(PolicyError) as limited:
            tools.save_memory({
                **base,
                "title": "默认限流外主动写入",
                "content": "第四条主动写入应触发默认每轮 3 条上限。",
                "source_ref": "ref:broken-settings:limited",
            })
        self.assertEqual(limited.exception.code, "E_NOTE_TAKING_RATE_LIMITED")
        self.assertEqual(limited.exception.details.get("limit"), 3)
        # Sensitive content is still denied; explicit user save still works.
        with self.assertRaises(PolicyError) as sensitive:
            tools.save_memory({
                "scene_id": self.scene_id,
                "title": "凭据仍拒绝",
                "content": "password: SuperSecretBrokenSettings!",
                "source_ref": "ref:broken-settings:sensitive",
                "source": "user_direct",
            })
        self.assertEqual(sensitive.exception.code, "E_NOTE_TAKING_SENSITIVE")
        explicit = tools.save_memory({
            "scene_id": self.scene_id,
            "title": "用户明示仍可保存",
            "content": "损坏设置下用户明示保存应正常落库的独立断言。",
            "source_ref": "ref:broken-settings:explicit",
            "source": "user_direct",
        })
        self.assertTrue(explicit.get("node_id") or explicit.get("card_id"))


if __name__ == "__main__":
    unittest.main()
