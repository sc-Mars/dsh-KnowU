"""T-1827 consolidation pipeline tests (KU-PRD-C-5713).

Covers: trigger -> sourced nodes + P/A channel edges, P<=0.3, no fabricated U,
raw fragment never becomes body, queue persistence across restart, exit drain,
idempotent rerun (nodes/edges/P not duplicated), hot batch/extract/timeout
parameters, failure retry, stale running recovery and disabled/empty guards.
"""

from __future__ import annotations

import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from time import monotonic, sleep

from m1_memory_core.storage import Actor, ConsolidationCompleteOp
from m2_memory_policy.consolidation import (
    ConsolidationService,
    StructuredConclusionExtractor,
)
from m2_memory_policy.write.errors import PolicyError

from .write_test_support import BankFixture, bind_scene, base_request, make_actor


TWO_CONCLUSIONS = (
    "普通对话片段，不应成为节点。\n"
    "结论：发布前必须跑定向测试｜发布前必须运行定向测试并记录真实退出码。\n"
    "结论：候选未确认不得入库｜候选只能在 label_confirm(user_confirmed=true) 后进入正式节点表。"
)


def _turns(text: str, turn_id: int = 1) -> list[dict]:
    return [{"turn_id": turn_id, "text": text}]


class FixedExtractor:
    def __init__(self, items: list[dict]) -> None:
        self.items = items
        self.calls = 0

    def extract(self, turns, *, max_extract, scene_id=None, session_id=None):
        self.calls += 1
        return [dict(item) for item in self.items]


class FlakyExtractor:
    def __init__(self, fail_times: int = 1) -> None:
        self.fail_times = fail_times
        self.calls = 0

    def extract(self, turns, *, max_extract, scene_id=None, session_id=None):
        self.calls += 1
        if self.calls <= self.fail_times:
            raise RuntimeError("temporary extractor outage")
        return [
            {
                "title": "重试成功结论",
                "body": "重试后成功写出的独立结论正文内容足够长。",
                "turn_index": 0,
                "fragment": "第一轮原始片段文本内容足够长。",
            }
        ]


class AlwaysFailExtractor:
    def extract(self, turns, *, max_extract, scene_id=None, session_id=None):
        raise RuntimeError("permanent extractor failure")


class SlowExtractor:
    def extract(self, turns, *, max_extract, scene_id=None, session_id=None):
        sleep(0.6)
        return []


class ConsolidationServiceTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="knowu-t1827-consolidation-")
        self.addCleanup(self._tmp.cleanup)
        self.fx = BankFixture(Path(self._tmp.name))
        self.addCleanup(self.fx.close)
        self.engine = self.fx.engine
        self.actor = make_actor()
        self.scene = bind_scene(self.engine, "C:/work/t1827-consolidation")
        self.service = ConsolidationService(self.engine, self.fx.store)

    def _consolidate(self, service=None, **kwargs):
        params = dict(
            turns=_turns(TWO_CONCLUSIONS),
            session_id="sess-1",
            scene_id=self.scene,
            actor=self.actor,
        )
        params.update(kwargs)
        return (service or self.service).consolidate(**params)

    # ------------------------------------------------------------------ happy path
    def test_trigger_creates_sourced_nodes_and_p_channel_only(self) -> None:
        anchor_nodes = self.engine.nodes.count()
        result = self._consolidate(session_end=False)
        self.assertTrue(result["triggered"])
        self.assertEqual(result["status"], "done")
        self.assertFalse(result["deduplicated"])
        self.assertEqual(result["created"], 2)
        self.assertEqual(result["merged"], 0)
        self.assertEqual(result["pending"], 0)
        self.assertIsNotNone(result["job_id"])
        job = self.service.get_job(result["job_id"])
        self.assertEqual(job["status"], "done")
        self.assertEqual(job["attempts"], 1)
        self.assertIsNotNone(job["result"])
        self.assertEqual(job["result"]["extracted"], 2)
        self.assertEqual(job["result"]["created"], 2)
        self.assertEqual(job["result"]["edges_applied"], 1)
        self.assertEqual(job["result"]["channels"]["P"], 1)
        self.assertEqual(job["result"]["channels"]["U"], 0)
        self.assertEqual(job["result"]["channels"]["A"], 0)

        nodes = [n for n in self.engine.nodes.list(status="active", exclude_anchors=True)]
        self.assertEqual(len(nodes), 2)
        self.assertEqual(self.engine.nodes.count(), anchor_nodes + 2)
        for node in nodes:
            self.assertEqual(node.source_kind, "consolidation")
            self.assertEqual(len(node.source_refs), 1)
            ref = node.source_refs[0]
            self.assertEqual(ref["kind"], "pointer")
            self.assertEqual(ref["host"], "knowu")
            self.assertEqual(ref["session"], "sess-1")
            self.assertEqual(ref["turn"], "1")
            self.assertGreater(ref["offset"]["end"], ref["offset"]["start"])
            self.assertEqual(len(ref["sha256"]), 64)
            self.assertEqual(len(node.evidence), 1)
            self.assertEqual(node.evidence[0]["kind"], "citation")
            self.assertNotIn("结论：", node.body)
            self.assertNotIn("普通对话片段", node.body)
            self.assertIsNotNone(node.reference_text)
            self.assertNotEqual(node.reference_text, node.body)
            self.assertIn(node.title, ("发布前必须跑定向测试", "候选未确认不得入库"))
        titles = {n.title: n for n in nodes}
        self.assertEqual(
            titles["发布前必须跑定向测试"].body,
            "发布前必须运行定向测试并记录真实退出码。",
        )
        self.assertIn("结论：发布前必须跑定向测试", titles["发布前必须跑定向测试"].reference_text)

        edges = self.engine.edges.list(edge_type="related")
        self.assertEqual(len(edges), 1)
        snapshot = self.engine.edges.get_snapshot(edges[0].id, self.engine.edge_params)
        self.assertEqual((snapshot.u, snapshot.a, snapshot.p), (0.0, 0.0, 0.05))
        self.assertLessEqual(snapshot.p, 0.3)
        self.assertGreater(snapshot.weight, 0.0)
        events = self.engine.ledger.read_events(edges[0].id)
        deltas = [e for e in events if e.kind == "related_delta"]
        self.assertEqual(len(deltas), 1)
        self.assertEqual(deltas[0].actor_kind, "P")
        self.assertEqual(deltas[0].direction, "+")
        self.assertTrue(any("signal_id" in item for item in deltas[0].evidence))
        self.assertFalse(any(e.actor_kind == "U" for e in events))

    def test_plain_fragments_never_become_node_body(self) -> None:
        before = self.engine.nodes.count()
        result = self._consolidate(turns=_turns("这只是一段普通对话原文，没有形成独立结论。"))
        self.assertTrue(result["triggered"])
        self.assertEqual(result["status"], "done")
        self.assertEqual(result["created"], 0)
        self.assertEqual(self.engine.nodes.count(), before)
        self.assertEqual(self.engine.edges.list(edge_type="related"), ())
        self.assertEqual(result["result"]["extracted"], 0)

    def test_structured_conclusions_extractor_contract(self) -> None:
        extractor = StructuredConclusionExtractor()
        items = extractor.extract(
            [
                {
                    "turn_id": 3,
                    "text": "原文片段",
                    "conclusions": [
                        {"title": "结构化标题", "body": "结构化给出的独立结论正文内容足够长。", "quote": "原文片段"}
                    ],
                }
            ],
            max_extract=5,
            scene_id="s",
            session_id="sess",
        )
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]["title"], "结构化标题")
        self.assertEqual(items[0]["body"], "结构化给出的独立结论正文内容足够长。")
        self.assertEqual(items[0]["fragment"], "原文片段")
        self.assertEqual(items[0]["turn_id"], 3)

    # ------------------------------------------------------------------ idempotency
    def test_same_batch_window_dedupe_and_rerun_idempotent(self) -> None:
        first = self._consolidate()
        self.assertEqual(first["created"], 2)
        nodes_after = self.engine.nodes.count()
        edges_after = self.engine.edges.list(edge_type="related")
        self.assertEqual(len(edges_after), 1)
        edge_id = edges_after[0].id
        snapshot_before = self.engine.edges.get_snapshot(edge_id, self.engine.edge_params)
        events_before = len(self.engine.ledger.read_events(edge_id))
        jobs_before = self.engine.consolidation_jobs.count()
        self.assertEqual(jobs_before, 1)

        # same batch inside the dedupe window -> same job, no new work
        second = self._consolidate()
        self.assertTrue(second["deduplicated"])
        self.assertEqual(second["job_id"], first["job_id"])
        self.assertEqual(second["created"], 0)
        self.assertEqual(self.engine.consolidation_jobs.count(), 1)
        self.assertEqual(self.engine.nodes.count(), nodes_after)
        self.assertEqual(len(self.engine.edges.list(edge_type="related")), 1)

        # explicit rerun of the done job -> nodes reused, edge/P not accumulated
        rerun = self.service.rerun(first["job_id"])
        self.assertEqual(rerun["status"], "done")
        self.assertEqual(rerun["created"], 0)
        self.assertEqual(rerun["merged"], 2)
        self.assertEqual(self.engine.nodes.count(), nodes_after)
        self.assertEqual(len(self.engine.edges.list(edge_type="related")), 1)
        snapshot_after = self.engine.edges.get_snapshot(edge_id, self.engine.edge_params)
        self.assertEqual(
            (snapshot_after.u, snapshot_after.a, snapshot_after.p),
            (snapshot_before.u, snapshot_before.a, snapshot_before.p),
        )
        self.assertEqual(len(self.engine.ledger.read_events(edge_id)), events_before)
        self.assertEqual(self.service.get_job(first["job_id"])["result"]["merged"], 2)

        # outside the dedupe window a new job is created, but node gate + edge
        # signal id still prevent any duplicate node / edge accumulation
        future = datetime.now(timezone.utc) + timedelta(hours=2)
        later = ConsolidationService(self.engine, self.fx.store, clock=lambda: future)
        third = self._consolidate(service=later)
        self.assertFalse(third["deduplicated"])
        self.assertNotEqual(third["job_id"], first["job_id"])
        self.assertEqual(third["created"], 0)
        self.assertEqual(third["merged"], 2)
        self.assertEqual(self.engine.consolidation_jobs.count(), 2)
        self.assertEqual(self.engine.nodes.count(), nodes_after)
        self.assertEqual(len(self.engine.edges.list(edge_type="related")), 1)
        snapshot_third = self.engine.edges.get_snapshot(edge_id, self.engine.edge_params)
        self.assertEqual(
            (snapshot_third.u, snapshot_third.a, snapshot_third.p),
            (snapshot_before.u, snapshot_before.a, snapshot_before.p),
        )
        self.assertEqual(len(self.engine.ledger.read_events(edge_id)), events_before)

    # ------------------------------------------------------------------ params
    def test_max_extract_batch_size_and_timeout_params(self) -> None:
        self.fx.set_params({"consolidate.max_extract": 1})
        limited = self._consolidate()
        self.assertEqual(limited["status"], "done")
        self.assertEqual(limited["created"], 1)
        self.assertEqual(limited["result"]["extracted"], 1)
        self.assertEqual(limited["result"]["edges_applied"], 0)

        # batch_size limits how many queued jobs one run_pending call processes
        self.fx.set_params({"consolidate.batch_size": 1})
        job1 = self.service.enqueue(
            turns=_turns("结论：批大小任务一｜批大小任务一的独立结论正文内容。"),
            session_id="sess-batch-1",
            scene_id=self.scene,
            actor=self.actor,
        )
        job2 = self.service.enqueue(
            turns=_turns("结论：批大小任务二｜批大小任务二的独立结论正文内容。"),
            session_id="sess-batch-2",
            scene_id=self.scene,
            actor=self.actor,
        )
        self.assertEqual(self.service.pending_count(), 2)
        first_run = self.service.run_pending()
        self.assertEqual(first_run["processed"], 1)
        self.assertEqual(first_run["done"], 1)
        self.assertEqual(first_run["pending"], 1)
        self.assertEqual(first_run["batch_size"], 1)
        second_run = self.service.run_pending()
        self.assertEqual(second_run["processed"], 1)
        self.assertEqual(second_run["pending"], 0)
        self.assertEqual(self.service.get_job(job1["job_id"])["status"], "done")
        self.assertEqual(self.service.get_job(job2["job_id"])["status"], "done")

        # timeout_ms is enforced as a hard wall-clock budget
        self.fx.set_params({"consolidate.timeout_ms": 100})
        slow_service = ConsolidationService(self.engine, self.fx.store, extractor=SlowExtractor())
        before_nodes = self.engine.nodes.count()
        started = monotonic()
        timed = self._consolidate(
            service=slow_service, turns=_turns("结论：超时任务｜超时任务的独立结论正文内容。"), session_id="sess-slow"
        )
        elapsed = monotonic() - started
        self.assertLess(elapsed, 0.55)
        self.assertEqual(timed["status"], "failed")
        self.assertEqual(timed["created"], 0)
        self.assertIn("consolidation_timeout", str(timed["error"]))
        self.assertEqual(timed["pending"], 0)
        failed_job = self.service.get_job(timed["job_id"])
        self.assertEqual(failed_job["status"], "failed")
        self.assertEqual(failed_job["attempts"], 1)
        self.assertEqual(failed_job["error"], "consolidation_timeout")
        self.assertEqual(self.engine.nodes.count(), before_nodes)

        # max_concurrency is restart-reloadable; after restart 2 due jobs run
        self.fx.param_fixture.restart({"consolidate.max_concurrency": 2, "consolidate.timeout_ms": 30000})
        parallel = ConsolidationService(self.engine, self.fx.param_fixture.store)
        self.assertEqual(parallel.load_settings().max_concurrency, 2)
        for index in range(2):
            parallel.enqueue(
                turns=_turns(f"结论：并发任务{index}｜并发任务{index}的独立结论正文内容。"),
                session_id=f"sess-par-{index}",
                scene_id=self.scene,
                actor=self.actor,
            )
        concurrent = parallel.run_pending()
        self.assertEqual(concurrent["processed"], 2)
        self.assertEqual(concurrent["done"], 2)
        self.assertEqual(concurrent["max_concurrency"], 2)
        self.assertEqual(concurrent["pending"], 0)

    # ------------------------------------------------------------------ persistence / exit
    def test_exit_drain_and_restart_persistence(self) -> None:
        root = Path(self._tmp.name) / "restart"
        fx1 = BankFixture(root)
        scene = bind_scene(fx1.engine, "C:/work/t1827-restart")
        actor = make_actor()
        fx1.set_params({"consolidate.batch_size": 1})
        service1 = ConsolidationService(fx1.engine, fx1.store)
        ids = []
        for index in range(2):
            receipt = service1.enqueue(
                turns=_turns(f"结论：重启任务{index}｜重启任务{index}的独立结论正文内容。"),
                session_id=f"sess-restart-{index}",
                scene_id=scene,
                actor=actor,
            )
            ids.append(receipt["job_id"])
            self.assertEqual(receipt["status"], "pending")
        self.assertEqual(service1.pending_count(), 2)
        fx1.close()

        # restart: the same DB still holds both pending jobs
        fx2 = BankFixture(root)
        self.addCleanup(fx2.close)
        fx2.set_params({"consolidate.batch_size": 1})
        persisted = fx2.engine.consolidation_jobs.list()
        self.assertEqual({job["job_id"] for job in persisted}, set(ids))
        self.assertTrue(all(job["status"] == "pending" for job in persisted))
        service2 = ConsolidationService(fx2.engine, fx2.store)
        self.assertEqual(service2.load_settings().batch_size, 1)
        drained = service2.on_exit()
        self.assertTrue(drained["ran"])
        self.assertTrue(drained["on_exit_enabled"])
        self.assertEqual(drained["processed"], 1)
        self.assertEqual(drained["pending"], 1)
        statuses = {job["job_id"]: job["status"] for job in fx2.engine.consolidation_jobs.list()}
        self.assertEqual(sorted(statuses.values()), ["done", "pending"])
        nodes_after_first_exit = fx2.engine.nodes.count()
        self.assertEqual(nodes_after_first_exit, 2)  # anchor + one conclusion node

        # on_exit_enabled=false keeps the remaining job pending in DB (never lost)
        fx2.set_params({"consolidate.batch_size": 1, "consolidate.on_exit_enabled": False})
        service3 = ConsolidationService(fx2.engine, fx2.store)
        skipped = service3.on_exit()
        self.assertFalse(skipped["ran"])
        self.assertEqual(skipped["reason"], "on_exit_disabled")
        self.assertEqual(skipped["pending"], 1)
        pending_left = [job for job in fx2.engine.consolidation_jobs.list() if job["status"] == "pending"]
        self.assertEqual(len(pending_left), 1)
        self.assertEqual(fx2.engine.nodes.count(), nodes_after_first_exit)

        # enable again on exit -> remaining job drains, nothing lost
        fx2.set_params({"consolidate.batch_size": 1, "consolidate.on_exit_enabled": True})
        service4 = ConsolidationService(fx2.engine, fx2.store)
        drained2 = service4.on_exit()
        self.assertTrue(drained2["ran"])
        self.assertEqual(drained2["processed"], 1)
        self.assertEqual(drained2["pending"], 0)
        self.assertEqual(fx2.engine.nodes.count(), 3)
        self.assertEqual(
            [job["status"] for job in fx2.engine.consolidation_jobs.list()],
            ["done", "done"],
        )
        # done job result persisted across restart
        self.assertEqual(fx2.engine.consolidation_jobs.get(ids[0])["result"]["created"], 1)

    def test_stale_running_job_requeued_and_processed(self) -> None:
        receipt = self.service.enqueue(
            turns=_turns("结论：恢复任务｜崩溃恢复后的独立结论正文内容足够长。"),
            session_id="sess-stale",
            scene_id=self.scene,
            actor=self.actor,
        )
        job_id = receipt["job_id"]
        claim = self.engine.submit(
            ConsolidationCompleteOp(job_id, "running", expected_from=("pending",)),
            self.engine.issue_context(operation_id="op-claim", actor=self.actor),
        ).first
        self.assertTrue(claim["updated"])
        self.assertEqual(claim["job"]["status"], "running")
        self.assertEqual(claim["job"]["attempts"], 1)
        requeued = self.service.recover_stale_running(stale_after_ms=0)
        self.assertEqual(requeued, 1)
        self.assertEqual(self.service.get_job(job_id)["status"], "pending")
        run = self.service.run_pending()
        self.assertEqual(run["done"], 1)
        job = self.service.get_job(job_id)
        self.assertEqual(job["status"], "done")
        self.assertEqual(job["attempts"], 2)
        self.assertEqual(job["result"]["created"], 1)

    def test_dedupe_window_param_controls_job_bucket(self) -> None:
        base = datetime(2027, 1, 1, 0, 0, 0, tzinfo=timezone.utc)
        self.fx.set_params({"consolidate.dedupe_window_seconds": 60})
        turns = _turns("结论：去重窗口任务｜去重窗口任务的独立结论正文内容足够长。")
        at_base = ConsolidationService(self.engine, self.fx.store, clock=lambda: base)
        at_30s = ConsolidationService(
            self.engine, self.fx.store, clock=lambda: base + timedelta(seconds=30)
        )
        at_61s = ConsolidationService(
            self.engine, self.fx.store, clock=lambda: base + timedelta(seconds=61)
        )
        first = at_base.enqueue(
            turns=turns, session_id="sess-window", scene_id=self.scene, actor=self.actor
        )
        inside = at_30s.enqueue(
            turns=turns, session_id="sess-window", scene_id=self.scene, actor=self.actor
        )
        self.assertTrue(inside["deduplicated"])
        self.assertEqual(inside["job_id"], first["job_id"])
        outside = at_61s.enqueue(
            turns=turns, session_id="sess-window", scene_id=self.scene, actor=self.actor
        )
        self.assertFalse(outside["deduplicated"])
        self.assertNotEqual(outside["job_id"], first["job_id"])
        self.assertEqual(self.engine.consolidation_jobs.count(), 2)

        # Widening the window to 3600 merges buckets that were distinct at 60s:
        # +61s and +121s are in the same hour bucket even though 60s apart.
        self.fx.set_params({"consolidate.dedupe_window_seconds": 3600})
        wide_a = ConsolidationService(
            self.engine, self.fx.store, clock=lambda: base + timedelta(seconds=61)
        )
        wide_b = ConsolidationService(
            self.engine, self.fx.store, clock=lambda: base + timedelta(seconds=121)
        )
        wide_first = wide_a.enqueue(
            turns=turns, session_id="sess-window", scene_id=self.scene, actor=self.actor
        )
        self.assertFalse(wide_first["deduplicated"])
        wide_second = wide_b.enqueue(
            turns=turns, session_id="sess-window", scene_id=self.scene, actor=self.actor
        )
        self.assertTrue(wide_second["deduplicated"])
        self.assertEqual(wide_second["job_id"], wide_first["job_id"])
        self.assertEqual(self.engine.consolidation_jobs.count(), 3)

    # ------------------------------------------------------------------ channels
    def test_channels_p_capped_at_0_3_a_requires_evidence_u_never_fabricated(self) -> None:
        existing = self.fx.service.save(
            base_request(scene_id=self.scene, title="既有结论节点", body="既有结论节点的正文内容足够长。"),
            actor=self.actor,
        )
        existing_id = existing["node_id"]
        self.fx.set_params({"edge.channel_step.p": 0.2})
        turn = {"turn_id": 1, "text": "原始片段，这是一段包含结论的原始片段文本。"}
        fragment = "原始片段，这是一段包含结论的原始片段文本。"

        def item(title: str, body: str, links: list[dict]) -> dict:
            return {"title": title, "body": body, "turn_index": 0, "fragment": fragment, "links": links}

        p_extractor = FixedExtractor(
            [item("P通道结论", "P通道结论的独立正文内容足够长。", [{"target_node_id": existing_id, "channel": "P"}])]
        )
        p_service = ConsolidationService(self.engine, self.fx.store, extractor=p_extractor)
        first = self._consolidate(service=p_service, turns=[turn], session_id="sess-p-1")
        self.assertEqual(first["status"], "done")
        self.assertEqual(first["created"], 1)
        self.assertEqual(first["result"]["channels"]["P"], 1)
        new_node_id = first["result"]["node_ids"][0]
        edge = self.engine.edges.get_related_between(existing_id, new_node_id)
        self.assertIsNotNone(edge)
        snapshot = self.engine.edges.get_snapshot(edge.id, self.engine.edge_params)
        self.assertAlmostEqual(snapshot.p, 0.2, places=9)
        self.assertEqual(snapshot.u, 0.0)
        self.assertEqual(snapshot.a, 0.0)

        second = self._consolidate(service=p_service, turns=[turn], session_id="sess-p-2")
        self.assertEqual(second["created"], 0)
        self.assertEqual(second["merged"], 1)
        self.assertEqual(second["result"]["channels"]["P"], 1)
        snapshot = self.engine.edges.get_snapshot(edge.id, self.engine.edge_params)
        self.assertAlmostEqual(snapshot.p, 0.3, places=9)
        self.assertLessEqual(snapshot.p, 0.3)

        third = self._consolidate(service=p_service, turns=[turn], session_id="sess-p-3")
        snapshot = self.engine.edges.get_snapshot(edge.id, self.engine.edge_params)
        self.assertAlmostEqual(snapshot.p, 0.3, places=9)
        self.assertEqual(third["result"]["channels"]["P"], 0)
        self.assertGreaterEqual(third["result"]["edges_skipped"], 1)
        self.assertTrue(any(w.get("reason") == "channel_cap_reached" for w in third["result"]["warnings"]))

        # A requires explicit evidence and is applied with evidence + signal id
        a_extractor = FixedExtractor(
            [
                item(
                    "A通道结论",
                    "A通道结论的独立正文内容足够长。",
                    [
                        {
                            "target_node_id": existing_id,
                            "channel": "A",
                            "evidence": [{"kind": "observation", "note": "用户明确采纳该结论"}],
                        }
                    ],
                )
            ]
        )
        a_service = ConsolidationService(self.engine, self.fx.store, extractor=a_extractor)
        a_result = self._consolidate(service=a_service, turns=[turn], session_id="sess-a-1")
        self.assertEqual(a_result["result"]["channels"]["A"], 1)
        a_edge = self.engine.edges.get_related_between(existing_id, a_result["result"]["node_ids"][0])
        a_snapshot = self.engine.edges.get_snapshot(a_edge.id, self.engine.edge_params)
        self.assertAlmostEqual(a_snapshot.a, 0.2, places=9)
        a_deltas = [
            e for e in self.engine.ledger.read_events(a_edge.id) if e.kind == "related_delta" and e.actor_kind == "A"
        ]
        self.assertEqual(len(a_deltas), 1)
        self.assertTrue(any(ev.get("note") == "用户明确采纳该结论" for ev in a_deltas[0].evidence))
        self.assertTrue(any("signal_id" in ev for ev in a_deltas[0].evidence))

        # A without any evidence is skipped, never fabricated
        no_evidence_service = ConsolidationService(
            self.engine,
            self.fx.store,
            extractor=FixedExtractor(
                [item("无证据A结论", "无证据A结论的独立正文内容足够长。", [{"target_node_id": existing_id, "channel": "A"}])]
            ),
        )
        no_ev = self._consolidate(service=no_evidence_service, turns=[turn], session_id="sess-a-2")
        self.assertEqual(no_ev["result"]["channels"]["A"], 0)
        self.assertTrue(
            any(w.get("reason") == "a_channel_requires_explicit_evidence" for w in no_ev["result"]["warnings"])
        )

        # v5.1 closeout: non-mapping evidence items must never be silently dropped
        # while the marker alone lets A pass (A+ requires valid explicit evidence).
        for index, bad_evidence in enumerate((["junk", 42], [{"kind": "observation", "note": "ok"}, "junk"])):
            bad_service = ConsolidationService(
                self.engine,
                self.fx.store,
                extractor=FixedExtractor(
                    [
                        item(
                            f"非对象证据A结论{index}",
                            f"非对象证据A结论{index}的独立正文内容足够长。",
                            [
                                {
                                    "target_node_id": existing_id,
                                    "channel": "A",
                                    "evidence": bad_evidence,
                                }
                            ],
                        )
                    ]
                ),
            )
            bad_result = self._consolidate(
                service=bad_service, turns=[turn], session_id=f"sess-a-bad-{index}"
            )
            self.assertEqual(bad_result["result"]["channels"]["A"], 0)
            self.assertTrue(
                any(
                    w.get("reason") in ("a_channel_requires_explicit_evidence", "invalid_evidence")
                    for w in bad_result["result"]["warnings"]
                )
            )

        # U is never fabricated by consolidation
        u_service = ConsolidationService(
            self.engine,
            self.fx.store,
            extractor=FixedExtractor(
                [item("尝试U结论", "尝试U结论的独立正文内容足够长。", [{"target_node_id": existing_id, "channel": "U"}])]
            ),
        )
        u_result = self._consolidate(service=u_service, turns=[turn], session_id="sess-u-1")
        self.assertEqual(u_result["result"]["channels"]["U"], 0)
        self.assertTrue(
            any(w.get("reason") == "u_channel_not_allowed_for_consolidation" for w in u_result["result"]["warnings"])
        )
        all_events = self.engine.ledger.read_events()
        self.assertFalse(any(e.actor_kind == "U" for e in all_events))
        for related in self.engine.edges.list(edge_type="related"):
            snap = self.engine.edges.get_snapshot(related.id, self.engine.edge_params)
            self.assertEqual(snap.u, 0.0)
            self.assertLessEqual(snap.p, 0.3)

    # ------------------------------------------------------------------ failures
    def test_failure_retry_and_failed_job_persistence(self) -> None:
        flaky = FlakyExtractor(fail_times=1)
        service = ConsolidationService(self.engine, self.fx.store, extractor=flaky)
        before_nodes = self.engine.nodes.count()
        result = self._consolidate(
            service=service,
            turns=_turns("第一轮原始片段文本内容足够长。"),
            session_id="sess-retry",
        )
        self.assertEqual(result["status"], "done")
        self.assertEqual(result["created"], 1)
        job = self.service.get_job(result["job_id"])
        self.assertEqual(job["status"], "done")
        self.assertEqual(job["attempts"], 2)
        self.assertEqual(flaky.calls, 2)
        self.assertEqual(self.engine.nodes.count(), before_nodes + 1)
        self.assertEqual(self.engine.consolidation_jobs.count(), 1)

        # permanent failure: exactly max_attempts, job row retained as failed
        always = ConsolidationService(self.engine, self.fx.store, extractor=AlwaysFailExtractor())
        before_nodes = self.engine.nodes.count()
        failed = self._consolidate(
            service=always, turns=_turns("永远失败的原始片段文本内容。"), session_id="sess-fail"
        )
        self.assertEqual(failed["status"], "failed")
        self.assertEqual(failed["created"], 0)
        failed_job = self.service.get_job(failed["job_id"])
        self.assertEqual(failed_job["status"], "failed")
        self.assertEqual(failed_job["attempts"], 3)
        self.assertIn("RuntimeError", str(failed_job["error"]))
        self.assertEqual(self.engine.nodes.count(), before_nodes)
        self.assertEqual(self.engine.consolidation_jobs.count(), 2)
        self.assertEqual(self.service.stats()["failed"], 1)

    # ------------------------------------------------------------------ guards
    def test_disabled_and_empty_turns_never_enqueue(self) -> None:
        self.fx.set_params({"consolidate.enabled": False})
        disabled = self._consolidate()
        self.assertFalse(disabled["triggered"])
        self.assertEqual(disabled["status"], "disabled")
        self.assertEqual(disabled["error_code"], "E_CONSOLIDATION_DISABLED")
        self.assertIsNone(disabled["job_id"])
        self.assertEqual(self.engine.consolidation_jobs.count(), 0)
        with self.assertRaises(PolicyError) as ctx:
            self.service.enqueue(
                turns=_turns(TWO_CONCLUSIONS), session_id="sess-disabled", scene_id=self.scene, actor=self.actor
            )
        self.assertEqual(ctx.exception.code, "E_CONSOLIDATION_DISABLED")
        disabled_run = self.service.run_pending()
        self.assertTrue(disabled_run["disabled"])
        self.assertEqual(disabled_run["processed"], 0)
        self.assertEqual(self.engine.consolidation_jobs.count(), 0)

        self.fx.set_params({"consolidate.enabled": True})
        empty = self._consolidate(turns=[])
        self.assertFalse(empty["triggered"])
        self.assertIsNone(empty["job_id"])
        self.assertEqual(empty["status"], "skipped")
        self.assertEqual(empty["reason"], "empty_turns")
        self.assertEqual(empty["created"], 0)
        self.assertEqual(empty["merged"], 0)
        self.assertEqual(self.engine.consolidation_jobs.count(), 0)
        empty_enqueue = self.service.enqueue(
            turns=[], session_id="sess-empty", scene_id=self.scene, actor=self.actor
        )
        self.assertFalse(empty_enqueue["triggered"])
        self.assertIsNone(empty_enqueue["job_id"])
        self.assertEqual(self.engine.consolidation_jobs.count(), 0)


if __name__ == "__main__":
    unittest.main()
