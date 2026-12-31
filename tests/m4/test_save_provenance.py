"""O-02: save_memory provenance expressions and injection gating."""

from __future__ import annotations

import unittest

from composition import build_injection_service
from m2_memory_policy.parameters import load_registry_document
from tests.m4.test_engine_wiring import EngineWiringTestBase

_SEED = "溯源门控"
_CONFIRM_EVIDENCE = [{"kind": "event", "event_id": "user_confirmed:prov-test-1"}]


class SaveProvenanceTests(EngineWiringTestBase):
    # Explicit two-category policy: proves the default allow-list (user_direct /
    # user_confirmed) is not widened to make agent_inferred injectable.
    overrides = {"inject.source_allow": ["user_direct", "user_confirmed"]}

    def _save_source(self, name, *, source=None, **extra):
        body = f"{_SEED}{name}独立事实正文：用于验证来源分类、默认注入门控与主动查询可见性。"
        arguments = {"title": f"{_SEED}{name}", "content": body}
        if source is not None:
            arguments["source"] = source
        arguments.update(extra)
        return self._save(**arguments)

    def _match_by_id(self, hit):
        return {item["card_id"]: item for item in hit["matches"]}

    def test_three_sources_map_to_source_kind_and_category(self):
        saved_ids = {}
        expected = (
            ("甲", "user_direct", "user", "user_direct", {}),
            ("乙", "user_confirmed", "user_confirmed", "user_confirmed", {"evidence": _CONFIRM_EVIDENCE}),
            ("丙", "agent_inferred", "agent", "agent_inferred", {}),
        )
        for name, source, source_kind, category, extra in expected:
            with self.subTest(source=source):
                is_error, saved = self._save_source(name, source=source, **extra)
                self.assertFalse(is_error, saved)
                self.assertEqual(saved.get("source"), source)
                node = self.facade.engine.nodes.get(saved["card_id"])
                self.assertIsNotNone(node)
                self.assertEqual(node.source_kind, source_kind)
                saved_ids[name] = saved["card_id"]
        is_error, hit = self._query(_SEED)
        self.assertFalse(is_error, hit)
        matched = self._match_by_id(hit)
        for name, _source, _kind, category, _extra in expected:
            self.assertEqual(matched[saved_ids[name]]["source_category"], category)
        # agent_inferred remains visible to active queries and full-tier drill-down
        is_error, detail = self.rpc.call("read_memory", {"card_id": saved_ids["丙"]})
        self.assertFalse(is_error, detail)
        self.assertEqual(detail["source_category"], "agent_inferred")
        self.assertIn(_SEED, detail["content"])

    def test_default_injection_includes_only_user_sources(self):
        defaults = {
            spec["key"]: spec["default"] for spec in load_registry_document()["keys"]
        }
        self.assertEqual(defaults["inject.source_allow"], ["user_direct", "user_confirmed"])
        self.assertEqual(
            self.app.parameters.get("inject.source_allow"),
            ["user_direct", "user_confirmed"],
        )
        saved_ids = {}
        for name, source, extra in (
            ("甲", "user_direct", {}),
            ("乙", "user_confirmed", {"evidence": _CONFIRM_EVIDENCE}),
            ("丙", "agent_inferred", {}),
        ):
            is_error, saved = self._save_source(name, source=source, **extra)
            self.assertFalse(is_error, saved)
            saved_ids[name] = saved["card_id"]
        bundle = build_injection_service(self.app, self.facade)
        result = bundle.service.inject(session_id="prov-inject", scene_id=self.scene_id, seed=_SEED)
        self.assertFalse(result.empty, result)
        entries = {entry.title: entry for entry in result.block.entries}
        self.assertIn(f"{_SEED}甲", entries)
        self.assertIn(f"{_SEED}乙", entries)
        self.assertNotIn(f"{_SEED}丙", entries)
        self.assertEqual(entries[f"{_SEED}甲"].source_category, "user_direct")
        self.assertEqual(entries[f"{_SEED}乙"].source_category, "user_confirmed")
        # active query still sees agent_inferred (not auto-injected, never blocked)
        is_error, hit = self._query(_SEED)
        self.assertFalse(is_error, hit)
        matched = self._match_by_id(hit)
        self.assertEqual(matched[saved_ids["丙"]]["source_category"], "agent_inferred")
        self.assertEqual(matched[saved_ids["甲"]]["source_category"], "user_direct")
        self.assertEqual(matched[saved_ids["乙"]]["source_category"], "user_confirmed")

    def test_user_confirmed_without_confirmation_evidence_is_rejected(self):
        before = len(self.facade.engine.nodes.list(status="active", exclude_anchors=True))
        cases = (
            {"source_ref": "ref:forged-confirm"},
            {
                "source_ref": "ref:forged-confirm",
                "evidence": [{"kind": "event", "event_id": "user_confirmed:"}],
            },
            {
                "source_ref": "ref:forged-confirm",
                "evidence": [{"kind": "citation", "source_ref": {"kind": "uri", "uri": "ref:forged"}}],
            },
        )
        for extra in cases:
            with self.subTest(extra=extra):
                is_error, denied = self.rpc.call(
                    "save_memory",
                    {
                        "scene_id": self.scene_id,
                        "title": "伪造确认来源标题",
                        "content": "伪造确认来源正文：缺少用户确认事件证据时不得记为用户确认，应由服务端拒绝且零状态变更。",
                        "source": "user_confirmed",
                        **extra,
                    },
                )
                self.assertTrue(is_error, denied)
                self.assertEqual(denied["error"]["code"], "invalid_argument")
                self.assertEqual(
                    denied["error"]["details"]["required_event_prefix"], "user_confirmed:"
                )
        after = len(self.facade.engine.nodes.list(status="active", exclude_anchors=True))
        self.assertEqual(after, before)
        # missing source_ref/evidence for a user_direct declaration is rejected by the write gate
        is_error, no_evidence = self.rpc.call(
            "save_memory",
            {
                "scene_id": self.scene_id,
                "title": "无来源用户声明",
                "content": "无来源引用的用户直接声明正文：写入闸门应按来源必填规则拒绝，不得落库。",
                "source": "user_direct",
            },
        )
        self.assertTrue(is_error, no_evidence)
        self.assertEqual(no_evidence["error"]["code"], "invalid_argument")
        self.assertEqual(no_evidence["error"]["details"]["engine_code"], "E_CARD_GATE_BLOCKED")
        # unknown source values are rejected by the frozen enum
        is_error, invalid = self._save_source("丁", source="user")
        self.assertTrue(is_error, invalid)
        self.assertEqual(invalid["error"]["code"], "invalid_argument")
        after_all = len(self.facade.engine.nodes.list(status="active", exclude_anchors=True))
        self.assertEqual(after_all, before)

    def test_legacy_calls_remain_compatible(self):
        is_error, legacy = self._save()
        self.assertFalse(is_error, legacy)
        self.assertEqual(legacy["source"], "model_save")
        self.assertEqual(self.facade.engine.nodes.get(legacy["card_id"]).source_kind, "agent")
        is_error, hit = self._query("集成测试")
        self.assertFalse(is_error, hit)
        matched = self._match_by_id(hit)
        self.assertEqual(matched[legacy["card_id"]]["source_category"], "agent_inferred")
        is_error, captured = self._save(
            title="采集兼容节点标题",
            content="采集来源兼容正文：hook_capture 旧值仍保持原 source_kind 映射与来源回显。",
            source="hook_capture",
        )
        self.assertFalse(is_error, captured)
        self.assertEqual(captured["source"], "hook_capture")
        self.assertEqual(
            self.facade.engine.nodes.get(captured["card_id"]).source_kind, "hook_capture"
        )

    def test_user_confirmed_event_overrides_agent_source_category(self):
        evidence = [{"kind": "event", "event_id": "user_confirmed:override-1"}]
        is_error, saved = self._save_source("戊", source="agent_inferred", evidence=evidence)
        self.assertFalse(is_error, saved)
        node = self.facade.engine.nodes.get(saved["card_id"])
        self.assertEqual(node.source_kind, "agent")
        self.assertEqual(list(node.evidence), evidence)
        is_error, hit = self._query(_SEED)
        self.assertFalse(is_error, hit)
        matched = self._match_by_id(hit)
        self.assertEqual(matched[saved["card_id"]]["source_category"], "user_confirmed")


if __name__ == "__main__":
    unittest.main()
