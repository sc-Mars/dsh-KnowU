import json
import tempfile
import unittest
from pathlib import Path

from m2_memory_policy.injection import (
    InjectionError,
    InjectionService,
    compute_status_stats,
    render_injection_text,
)
from m2_memory_policy.parameters import ParameterStore


def make_candidates(count, category="user_direct", base=1000):
    return [
        {
            "id": f"node:{index:04d}",
            "title": f"候选标题{index}",
            "source_category": category,
            "score": base - index,
        }
        for index in range(1, count + 1)
    ]


class FakeClock:
    def __init__(self, now=1000.0):
        self.now = now
        self.calls = 0

    def __call__(self):
        self.calls += 1
        return self.now

    def advance(self, seconds):
        self.now += seconds


class FakeRetrieval:
    def __init__(self, candidates=None, error=None):
        self.candidates = list(candidates or [])
        self.error = error
        self.calls = []

    def retrieve_candidates(self, *, scene_id, query):
        self.calls.append((scene_id, query))
        if self.error is not None:
            raise self.error
        return list(self.candidates)


class FakeStorage:
    def __init__(self, bindings=None, active_ids=None):
        self.bindings = dict(bindings or {})
        self._active_ids = list(active_ids or [])

    def scene_bind_key(self, scene_id):
        return self.bindings.get(scene_id)

    def active_node_ids(self):
        return list(self._active_ids)


class ServiceTestBase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="knowu-injection-service-")
        self.addCleanup(self._tmp.cleanup)
        self.tmp_path = Path(self._tmp.name)
        self.overrides_path = self.tmp_path / "parameters.json"

    def write_overrides(self, overrides):
        self.overrides_path.write_text(
            json.dumps({"schema_version": 1, "overrides": overrides}, ensure_ascii=False),
            encoding="utf-8",
        )

    def make_store(self, overrides=None):
        self.write_overrides(overrides or {})
        store = ParameterStore(self.overrides_path)
        self.addCleanup(store.close)
        return store

    def make_service(self, overrides=None, **kwargs):
        store = self.make_store(overrides)
        return InjectionService(parameters=store, **kwargs), store


class RetrievalAndStoragePortTests(ServiceTestBase):
    def test_service_calls_injected_retrieval_and_storage_ports(self):
        retrieval = FakeRetrieval(make_candidates(3))
        storage = FakeStorage(
            bindings={"scene-a": "C:/work/proj"},
            active_ids=["node:a", "node:b", "anchor:v1:scene:x"],
        )
        service, _ = self.make_service(retrieval=retrieval, storage=storage)
        result = service.inject(
            session_id="s1", scene_id="scene-a", seed="下一步：验证注入", turn=1
        )
        self.assertEqual(retrieval.calls, [("scene-a", "下一步：验证注入")])
        self.assertEqual(len(result.items), 3)
        self.assertEqual(result.identity_line, "当前定位：C:/work/proj")
        self.assertTrue(result.block.rcpt)
        stats = service.status_stats()
        self.assertEqual(
            stats.to_dict(),
            {"knowledge_nodes": 2, "anchor_nodes": 1, "active_total": 3},
        )
        service.inject(
            session_id="s2",
            scene_id="scene-a",
            candidates=make_candidates(1),
            seed="ignored",
            turn=1,
        )
        self.assertEqual(len(retrieval.calls), 1)

    def test_missing_ports_raise_structured_errors(self):
        service, _ = self.make_service()
        with self.assertRaises(InjectionError) as caught:
            service.inject(session_id="s", scene_id="scene-a")
        self.assertEqual(caught.exception.code, "retrieval_port_required")
        with self.assertRaises(InjectionError) as caught_status:
            service.status_stats()
        self.assertEqual(caught_status.exception.code, "storage_port_required")

    def test_auto_inject_without_candidates_fails_silently(self):
        errors = []
        service, _ = self.make_service(on_failure=errors.append)
        outcome = service.auto_inject(session_id="s", scene_id="scene-a")
        self.assertIsNone(outcome)
        self.assertEqual(service.failure_count, 1)
        self.assertEqual(len(errors), 1)
        self.assertIsInstance(errors[0], InjectionError)

    def test_empty_candidates_are_auto_silent_not_failure(self):
        service, _ = self.make_service()
        result = service.auto_inject(
            session_id="s", scene_id="scene-a", candidates=[], turn=1
        )
        self.assertIsNotNone(result)
        self.assertTrue(result.empty)
        self.assertIsNone(result.block)
        self.assertEqual(render_injection_text(result), "")
        self.assertEqual(service.failure_count, 0)


class SessionDedupeAndWindowTests(ServiceTestBase):
    def test_injected_and_drilled_sets_accumulate_within_session(self):
        service, _ = self.make_service()
        first = service.inject(
            session_id="s1", scene_id="scene-a", candidates=make_candidates(3), turn=1
        )
        self.assertEqual([entry.id for entry in first.items], ["0001", "0002", "0003"])
        self.assertEqual(service.drill("s1", first.block.rcpt, "0001"), "node:0001")
        self.assertIsNone(service.drill("s1", "rcpt:missing", "0001"))
        second = service.inject(
            session_id="s1", scene_id="scene-a", candidates=make_candidates(4), turn=2
        )
        self.assertEqual([entry.id for entry in second.items], ["0004"])
        self.assertEqual(second.stats.deduped, 3)

    def test_drilled_only_node_is_excluded(self):
        service, _ = self.make_service()
        service.mark_drilled("s-drill", ["node:0001"], turn=1)
        result = service.inject(
            session_id="s-drill", scene_id="scene-a", candidates=make_candidates(2), turn=1
        )
        self.assertEqual([entry.id for entry in result.items], ["0002"])
        self.assertEqual(result.stats.deduped, 1)

    def test_turns_window_scope_expires_seen_records(self):
        service, _ = self.make_service(
            {"inject.dedupe.window_scope": "turns", "inject.dedupe.window_turns": 2}
        )
        first = service.inject(
            session_id="w", scene_id="scene-a", candidates=make_candidates(1), turn=1
        )
        self.assertEqual(len(first.items), 1)
        second = service.inject(
            session_id="w", scene_id="scene-a", candidates=make_candidates(1), turn=2
        )
        self.assertTrue(second.empty)
        self.assertEqual(second.suppressed_reason, "all_deduped")
        third = service.inject(
            session_id="w", scene_id="scene-a", candidates=make_candidates(1), turn=3
        )
        self.assertEqual(len(third.items), 1)

    def test_lru_capacity_evicts_oldest_seen_node(self):
        service, _ = self.make_service({"inject.dedupe.max_seen_ids": 2})
        service.inject(session_id="lru", scene_id="scene-a", candidates=make_candidates(1), turn=1)
        service.inject(
            session_id="lru",
            scene_id="scene-a",
            candidates=[{"id": "node:0002", "title": "候选标题2", "source_category": "user_direct", "score": 1}],
            turn=2,
        )
        service.inject(
            session_id="lru",
            scene_id="scene-a",
            candidates=[{"id": "node:0003", "title": "候选标题3", "source_category": "user_direct", "score": 1}],
            turn=3,
        )
        fourth = service.inject(
            session_id="lru", scene_id="scene-a", candidates=make_candidates(3), turn=4
        )
        self.assertEqual([entry.id for entry in fourth.items], ["0001"])
        self.assertEqual(fourth.stats.deduped, 2)

    def test_visible_off_does_not_mark_candidates_as_injected(self):
        service, store = self.make_service({"inject.visible_enabled": False})
        hidden = service.inject(
            session_id="off", scene_id="scene-a", candidates=make_candidates(2), turn=1
        )
        self.assertTrue(hidden.empty)
        self.assertIsNone(hidden.block)
        self.assertEqual(hidden.suppressed_reason, "visible_off")
        self.write_overrides({"inject.visible_enabled": True})
        store.reload()
        shown = service.inject(
            session_id="off", scene_id="scene-a", candidates=make_candidates(2), turn=2
        )
        self.assertEqual([entry.id for entry in shown.items], ["0001", "0002"])


class ExposureAndSummaryTests(ServiceTestBase):
    def test_exposure_binds_opaque_rcpt_and_short_ids_until_window_expiry(self):
        clock = FakeClock(1000.0)
        tokens = iter(["rcpt_opaque_one", "rcpt_opaque_two"])
        service, _ = self.make_service(clock=clock, rcpt_factory=lambda: next(tokens))
        result = service.inject(
            session_id="s",
            scene_id="scene-a",
            candidates=make_candidates(2),
            seed="包含明文查询",
            turn=1,
        )
        rcpt = result.block.rcpt
        self.assertEqual(rcpt, "rcpt_opaque_one")
        self.assertNotIn("包含明文查询", rcpt)
        record = service.exposure.resolve(rcpt)
        self.assertIsNotNone(record)
        self.assertEqual(record.scene_id, "scene-a")
        self.assertEqual(record.node_ids, ("node:0001", "node:0002"))
        self.assertEqual(record.expires_at - record.issued_at, 86400)
        self.assertEqual(service.resolve_short_id(rcpt, "0002"), "node:0002")
        self.assertIsNone(service.resolve_short_id(rcpt, "missing"))
        clock.advance(86400)
        self.assertIsNotNone(service.exposure.resolve(rcpt))
        clock.advance(1)
        self.assertIsNone(service.exposure.resolve(rcpt))
        self.assertIsNone(service.resolve_short_id(rcpt, "0002"))
        second = service.inject(
            session_id="s2", scene_id="scene-b", candidates=make_candidates(1), turn=1
        )
        self.assertEqual(second.block.rcpt, "rcpt_opaque_two")

    def test_default_rcpt_is_opaque_and_does_not_leak_body_or_title(self):
        service, _ = self.make_service()
        marker = "正文秘密XYZ"
        candidate = {
            "id": "node:1",
            "title": "标题秘密ABC",
            "source_category": "user_direct",
            "body": marker,
        }
        result = service.inject(
            session_id="s", scene_id="scene-a", candidates=[candidate], turn=1
        )
        rcpt = result.block.rcpt
        self.assertTrue(rcpt.startswith("rcpt_"))
        self.assertGreater(len(rcpt), 10)
        self.assertNotIn(marker, rcpt)
        self.assertNotIn("标题秘密ABC", rcpt)
        self.assertNotIn(marker, json.dumps(result.to_dict(), ensure_ascii=False))

    def test_no_block_outcomes_do_not_issue_or_bind_rcpt(self):
        calls = []
        service, store = self.make_service(
            rcpt_factory=lambda: calls.append("issued") or f"rcpt_token_{len(calls)}"
        )
        empty = service.inject(session_id="n1", scene_id="scene-a", candidates=[], turn=1)
        self.assertIsNone(empty.block)
        self.assertEqual(calls, [])
        filtered = service.inject(
            session_id="n2",
            scene_id="scene-a",
            candidates=make_candidates(2, "agent_inferred"),
            turn=1,
        )
        self.assertIsNone(filtered.block)
        self.assertEqual(calls, [])
        self.write_overrides({"inject.visible_enabled": False})
        store.reload()
        hidden = service.inject(
            session_id="n3", scene_id="scene-a", candidates=make_candidates(2), turn=1
        )
        self.assertIsNone(hidden.block)
        self.assertEqual(calls, [])
        self.write_overrides({"inject.visible_enabled": True})
        store.reload()
        shown = service.inject(
            session_id="n4", scene_id="scene-a", candidates=make_candidates(1), turn=1
        )
        self.assertEqual(calls, ["issued"])
        self.assertEqual(shown.block.rcpt, "rcpt_token_1")
        self.assertIsNotNone(service.exposure.resolve("rcpt_token_1"))

    def test_cumulative_summary_and_finish_session_switches(self):
        service, store = self.make_service()
        first = service.inject(
            session_id="sum", scene_id="scene-a", candidates=make_candidates(1), turn=1
        )
        self.assertEqual(len(first.items), 1)
        self.assertIsNone(service.finish_session("sum"))
        self.write_overrides({"inject.visible_enabled": False})
        store.reload()
        hidden = service.inject(
            session_id="sum", scene_id="scene-a", candidates=make_candidates(3), turn=2
        )
        self.assertFalse(hidden.enabled)
        self.assertEqual(hidden.items, ())
        self.assertIsNone(hidden.block)
        self.assertIsNone(hidden.identity_line)
        self.assertTrue(hidden.empty)
        self.assertEqual(hidden.suppressed_reason, "visible_off")
        self.assertEqual(hidden.stats.injected, 0)
        self.assertEqual(hidden.stats.deduped, 1)
        expected = "记忆注入统计：注入标题 1 条｜来源门控跳过 0 条｜去重跳过 1 条"
        self.assertEqual(hidden.session_summary, expected)
        self.assertEqual(service.finish_session("sum"), expected)
        self.assertEqual(render_injection_text(hidden), "")
        self.assertEqual(render_injection_text(hidden, session_end=True), expected)
        self.write_overrides({"inject.visible_enabled": False, "inject.session_summary.enabled": False})
        store.reload()
        silent = service.inject(
            session_id="sum", scene_id="scene-a", candidates=make_candidates(1), turn=3
        )
        self.assertIsNone(silent.session_summary)
        self.assertIsNone(service.finish_session("sum"))
        self.assertEqual(render_injection_text(silent, session_end=True), "")

    def test_cumulative_source_skipped_counts_across_calls(self):
        service, _ = self.make_service({"inject.visible_enabled": False})
        candidates = make_candidates(2, "agent_inferred") + make_candidates(1)
        result = service.inject(
            session_id="src", scene_id="scene-a", candidates=candidates, turn=1
        )
        self.assertEqual(result.stats.source_filtered, 2)
        self.assertEqual(result.stats.deduped, 0)
        self.assertEqual(
            result.session_summary,
            "记忆注入统计：注入标题 0 条｜来源门控跳过 2 条｜去重跳过 0 条",
        )

    def test_hot_reload_changes_next_injection_result(self):
        service, store = self.make_service()
        first = service.inject(
            session_id="h1", scene_id="scene-a", candidates=make_candidates(30), turn=1
        )
        self.assertEqual(len(first.items), 20)
        self.write_overrides({"inject.max_titles": 5})
        store.reload()
        second = service.inject(
            session_id="h2", scene_id="scene-a", candidates=make_candidates(30), turn=1
        )
        self.assertEqual(len(second.items), 5)
        self.write_overrides({"inject.max_titles": 5, "inject.source_allow": ["agent_inferred"]})
        store.reload()
        third = service.inject(
            session_id="h3",
            scene_id="scene-a",
            candidates=make_candidates(2, "agent_inferred") + make_candidates(2, "user_direct"),
            turn=1,
        )
        self.assertEqual(len(third.items), 2)
        self.assertTrue(all(item.source_category == "agent_inferred" for item in third.items))
        self.assertEqual(third.stats.source_filtered, 2)


class FailureAndStatsTests(ServiceTestBase):
    def test_auto_inject_swallows_engine_errors_with_observability(self):
        errors = []
        calls = []
        clock = FakeClock()
        service, _ = self.make_service(
            retrieval=FakeRetrieval(error=RuntimeError("boom")),
            on_failure=errors.append,
            clock=clock,
            rcpt_factory=lambda: calls.append("issued") or "never",
        )
        outcome = service.auto_inject(
            session_id="s", scene_id="scene-a", seed="q", turn=1
        )
        self.assertIsNone(outcome)
        self.assertEqual(service.failure_count, 1)
        self.assertEqual(len(errors), 1)
        self.assertIsInstance(errors[0], RuntimeError)
        self.assertEqual(calls, [])
        service.auto_inject(session_id="s", scene_id="scene-a", seed="q", turn=1)
        self.assertEqual(service.failure_count, 2)
        working, _ = self.make_service(retrieval=FakeRetrieval(make_candidates(1)))
        result = working.auto_inject(session_id="ok", scene_id="scene-a", seed="q")
        self.assertIsNotNone(result)
        self.assertEqual(len(result.items), 1)
        self.assertEqual(working.failure_count, 0)

    def test_status_stats_from_storage_port_and_with_status_stats(self):
        storage = FakeStorage(active_ids=["node:a", "anchor:v1:scene:x", "node:b"])
        service, _ = self.make_service(storage=storage)
        stats = service.status_stats()
        self.assertEqual(stats.knowledge_nodes + stats.anchor_nodes, stats.active_total)
        self.assertEqual(
            stats.to_dict(),
            {"knowledge_nodes": 2, "anchor_nodes": 1, "active_total": 3},
        )
        rows = [
            {"id": "node:a", "status": "active"},
            {"id": "node:b", "status": "active"},
            {"id": "anchor:v1:scene:x", "status": "active"},
            {"id": "anchor:v1:global:y", "status": "archived"},
        ]
        self.assertEqual(compute_status_stats(rows).to_dict(), stats.to_dict())


if __name__ == "__main__":
    unittest.main()
