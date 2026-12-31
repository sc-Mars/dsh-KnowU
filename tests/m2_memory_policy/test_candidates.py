"""T-1827 candidate admission tests (KU-PRD-C-5712).

Covers: pending isolation (nodes/recall/edges), state machine, confirm through
the write gate, atomic node+candidate transaction, label submit/confirm batch
limits, hot queue/expire parameters, append-only audit, reject/expire semantics
and the write-state=proposed bridge.
"""

from __future__ import annotations

import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

from m1_memory_core.storage import Actor, StorageError
from m2_memory_policy.candidates import CandidateService
from m2_memory_policy.write.errors import PolicyError

from tests.m1_memory_core.retrieval_test_support import make_stack

from .write_test_support import BankFixture, ParameterFixture, PTR, base_request, bind_scene, make_actor


def _evidence() -> list[dict]:
    return [{"kind": "citation", "source_ref": dict(PTR)}]


class CandidateServiceTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="knowu-t1827-candidates-")
        self.addCleanup(self._tmp.cleanup)
        self.fx = BankFixture(Path(self._tmp.name))
        self.addCleanup(self.fx.close)
        self.engine = self.fx.engine
        self.actor = make_actor()
        self.scene = bind_scene(self.engine, "C:/work/t1827-candidates")
        self.service = CandidateService(self.engine, self.fx.store)

    def _capture(self, title: str = "候选工作标题", body: str = "候选正文内容用于确认测试。", **kwargs):
        params = dict(
            title=title,
            body=body,
            scene_id=self.scene,
            source_kind="agent",
            source_refs=[PTR],
            evidence=_evidence(),
            actor=self.actor,
            session_id="sess-1",
        )
        params.update(kwargs)
        return self.service.capture(**params)

    def _submitted(self, title: str = "正式标题一二", body: str = "确认后的独立结论正文内容。", **kwargs):
        cap = self._capture(body=body)
        result = self.service.label_submit(
            [{"candidate_id": cap["candidate_id"], "title": title, "type": "决策"}],
            actor=self.actor,
            session_id="sess-1",
        )
        self.assertEqual(result["accepted"], 1, result)
        return cap["candidate_id"]

    # ------------------------------------------------------------------ isolation
    def test_pending_only_in_candidate_queue_not_nodes_or_edges(self) -> None:
        before_nodes = self.engine.nodes.count()
        before_edges = len(self.engine.edges.list())
        cap = self._capture()
        cid = cap["candidate_id"]
        self.assertEqual(cap["status"], "pending")
        self.assertEqual(self.engine.nodes.count(), before_nodes)
        self.assertEqual(len(self.engine.edges.list()), before_edges)
        self.assertEqual(self.engine.candidates.get(cid)["status"], "pending")
        self.assertEqual(self.engine.candidates.count_active(self.scene), 1)
        self.assertEqual(self.service.candidate_count(), 1)

        pending = self.service.label_pending(scene_id=self.scene)
        self.assertEqual(pending["pending_label_count"], 1)
        self.assertEqual(pending["queue_count"], 1)
        self.assertEqual(pending["confirmable_count"], 0)
        self.assertEqual(len(pending["items"]), 1)
        item = pending["items"][0]
        self.assertEqual(item["candidate_id"], cid)
        self.assertEqual(item["status"], "pending")
        self.assertTrue(item["body_excerpt"].startswith("候选正文内容"))
        self.assertFalse(item["ready_to_confirm"])

        submitted = self.service.label_submit(
            [{"candidate_id": cid, "title": "候选工作标题", "type": "事实"}], actor=self.actor
        )
        self.assertEqual(submitted["submitted"], 1)
        self.assertEqual(self.engine.nodes.count(), before_nodes)
        pending2 = self.service.label_pending(scene_id=self.scene)
        self.assertEqual(pending2["pending_label_count"], 0)
        self.assertEqual(pending2["confirmable_count"], 1)
        self.assertEqual(pending2["queue_count"], 1)
        self.assertTrue(pending2["items"][0]["ready_to_confirm"])

    def test_pending_not_in_retrieval_recall(self) -> None:
        stack = make_stack(self)
        pf = ParameterFixture(Path(stack.root) / "candidate-params")
        self.addCleanup(pf.store.close)
        service = CandidateService(stack.engine, pf.store)
        actor = make_actor()
        before = stack.engine.nodes.count()
        cap = service.capture(
            title="唯一召回隔离词",
            body="这段候选正文包含唯一召回隔离词，但在确认前绝不能进入正式库。",
            scene_id=stack.scene_id,
            source_kind="agent",
            source_refs=[PTR],
            evidence=_evidence(),
            actor=actor,
            session_id="sess-recall",
        )
        self.assertEqual(cap["status"], "pending")
        self.assertEqual(stack.engine.nodes.count(), before)
        result = stack.service.query(stack.scene_id, "唯一召回隔离词")
        self.assertEqual(result["matches"], [])
        self.assertTrue(result["empty"])
        # Candidate queue still exposes it (queue-only visibility).
        pending = service.label_pending(scene_id=stack.scene_id)
        self.assertEqual(pending["pending_label_count"], 1)
        self.assertEqual(pending["items"][0]["candidate_id"], cap["candidate_id"])

    def test_capture_from_write_request_writes_candidate_not_node(self) -> None:
        before_nodes = self.engine.nodes.count()
        request = base_request(scene_id=self.scene, title="proposed 写入标题", body="proposed 写入正文内容足够长。")
        cap = self.service.capture_from_write_request(
            request, actor=self.actor, session_id="sess-proposed"
        )
        self.assertEqual(cap["status"], "pending")
        self.assertEqual(self.engine.nodes.count(), before_nodes)
        self.assertEqual(self.engine.candidates.get(cap["candidate_id"])["status"], "pending")
        with self.assertRaises(PolicyError) as ctx:
            self.service.capture_from_write_request(
                {"scene_id": self.scene, "title": "无来源", "body": "无来源候选正文。"},
                actor=self.actor,
            )
        self.assertEqual(ctx.exception.code, "E_CANDIDATE_INVALID")
        self.assertEqual(ctx.exception.details.get("reason"), "source_required")
        self.assertEqual(self.engine.nodes.count(), before_nodes)

    # ------------------------------------------------------------------ state machine + gate
    def test_confirm_requires_submitted_user_confirmation_and_writes_node_then_confirms(self) -> None:
        cap = self._capture()
        cid = cap["candidate_id"]
        # pending cannot be confirmed directly (label must be submitted first)
        pending_confirm = self.service.label_confirm(
            [cid], actor=self.actor, decision="confirm", user_confirmed=True
        )
        self.assertEqual(pending_confirm["confirmed"], 0)
        self.assertEqual(pending_confirm["failed"], 1)
        self.assertEqual(pending_confirm["results"][0]["error"]["code"], "E_CANDIDATE_INVALID_TRANSITION")
        self.assertEqual(self.engine.candidates.get(cid)["status"], "pending")
        self.assertEqual(self.engine.nodes.count(), 1)  # anchor only

        submitted = self.service.label_submit(
            [{"candidate_id": cid, "title": "确认准入结论", "type": "决策"}], actor=self.actor
        )
        self.assertEqual(submitted["submitted"], 1)
        # user_confirmed missing/false is rejected without any state change
        for value in (None, False):
            with self.assertRaises(PolicyError) as ctx:
                self.service.label_confirm(
                    [cid], actor=self.actor, decision="confirm", user_confirmed=value
                )
            self.assertEqual(ctx.exception.code, "E_CANDIDATE_CONFIRMATION_REQUIRED")
        self.assertEqual(self.engine.candidates.get(cid)["status"], "submitted")
        self.assertEqual(self.engine.nodes.count(), 1)

        before_nodes = self.engine.nodes.count()
        result = self.service.label_confirm(
            [cid],
            actor=self.actor,
            decision="confirm",
            user_confirmed=True,
            session_id="sess-confirm",
            reason="用户已确认",
        )
        self.assertEqual(result["confirmed"], 1, result)
        item = result["results"][0]
        self.assertTrue(item["ok"])
        self.assertEqual(item["status"], "confirmed")
        node_id = item["node_id"]
        self.assertIsNotNone(node_id)
        self.assertEqual(self.engine.nodes.count(), before_nodes + 1)
        node = self.engine.nodes.get(node_id)
        self.assertEqual(node.title, "确认准入结论")
        self.assertEqual(node.type, "决策")
        self.assertEqual(node.source_kind, "agent")
        self.assertEqual(list(node.source_refs), [PTR])
        self.assertEqual(len(node.evidence), 1)
        self.assertEqual(node.scene_id, self.scene)
        record = self.engine.candidates.get(cid)
        self.assertEqual(record["status"], "confirmed")
        self.assertEqual(record["node_id"], node_id)
        self.assertEqual(record["confirmed_by"], self.actor.id)
        self.assertIsNotNone(record["confirmed_at"])
        events = self.service.events(cid)
        self.assertEqual([e["action"] for e in events], ["captured", "submitted", "confirmed"])
        self.assertEqual(events[-1]["actor_id"], self.actor.id)
        self.assertEqual(events[-1]["session_id"], "sess-confirm")
        self.assertEqual(events[-1]["detail"]["node_id"], node_id)
        self.assertEqual(events[-1]["detail"]["decision"], "confirm")
        self.assertEqual(events[-1]["detail"]["gate_decision"], "allowed")
        self.assertGreaterEqual(len(events[-1]["created_at"]), 20)

        # confirmed is terminal: second confirm / label_submit / reject all fail
        again = self.service.label_confirm([cid], actor=self.actor, decision="confirm", user_confirmed=True)
        self.assertEqual(again["failed"], 1)
        self.assertEqual(again["results"][0]["error"]["code"], "E_CANDIDATE_INVALID_TRANSITION")
        relabel = self.service.label_submit([{"candidate_id": cid, "title": "再改标题"}], actor=self.actor)
        self.assertEqual(relabel["failed"], 1)
        self.assertEqual(relabel["results"][0]["error"]["code"], "E_CANDIDATE_INVALID_TRANSITION")
        reject_again = self.service.label_confirm([cid], actor=self.actor, decision="reject")
        self.assertEqual(reject_again["failed"], 1)
        self.assertEqual(reject_again["results"][0]["error"]["code"], "E_CANDIDATE_INVALID_TRANSITION")
        self.assertEqual(self.engine.nodes.count(), before_nodes + 1)

    def test_confirm_gate_block_keeps_candidate_submitted_and_no_node(self) -> None:
        # Empty body is the hard quality.empty_shell gate rule.
        cap = self._capture(title="空壳候选", body="")
        cid = cap["candidate_id"]
        self.service.label_submit([{"candidate_id": cid, "title": "空壳候选"}], actor=self.actor)
        before_nodes = self.engine.nodes.count()
        before_audit = len(self.fx.service.audit_log.events())
        result = self.service.label_confirm(
            [cid], actor=self.actor, decision="confirm", user_confirmed=True
        )
        self.assertEqual(result["confirmed"], 0)
        self.assertEqual(result["failed"], 1)
        item = result["results"][0]
        self.assertFalse(item["ok"])
        self.assertEqual(item["status"], "submitted")
        self.assertEqual(item["gate_decision"], "blocked")
        self.assertEqual(item["stage_reached"], "quality_gate")
        self.assertEqual(item["error"]["code"], "E_CARD_GATE_BLOCKED")
        self.assertEqual(item["error"]["details"]["reason_code"], "empty_shell_without_source")
        self.assertEqual(self.engine.nodes.count(), before_nodes)
        record = self.engine.candidates.get(cid)
        self.assertEqual(record["status"], "submitted")
        self.assertIsNone(record["node_id"])
        audit = self.fx.service.audit_log.events()
        self.assertEqual(len(audit), before_audit + 1)
        self.assertEqual(audit[-1]["kind"], "gate_blocked")
        self.assertEqual(audit[-1]["operation_id"], item["operation_id"])
        self.assertEqual(audit[-1]["stage"], "quality_gate")
        self.assertIn("quality.empty_shell", audit[-1]["rule_ids"])

    def test_reject_and_source_missing_capture(self) -> None:
        with self.assertRaises((PolicyError, StorageError)) as ctx:
            self._capture(title="无来源候选", source_refs=[])
        self.assertEqual(getattr(ctx.exception, "code", None), "E_CANDIDATE_INVALID")
        with self.assertRaises((PolicyError, StorageError)) as ctx2:
            self._capture(title="无证据候选", evidence=[])
        self.assertEqual(getattr(ctx2.exception, "code", None), "E_CANDIDATE_INVALID")
        self.assertEqual(self.engine.candidates.count(), 0)

        # reject from pending is allowed, writes no node, keeps the row
        cap = self._capture(title="待拒绝候选", body="待拒绝候选正文内容。")
        cid = cap["candidate_id"]
        before_nodes = self.engine.nodes.count()
        rejected = self.service.label_confirm(
            [cid], actor=self.actor, decision="reject", reason="重复候选"
        )
        self.assertEqual(rejected["rejected"], 1, rejected)
        self.assertEqual(rejected["results"][0]["status"], "rejected")
        self.assertEqual(rejected["results"][0]["node_id"], None)
        record = self.engine.candidates.get(cid)
        self.assertEqual(record["status"], "rejected")
        self.assertEqual(record["reason"], "重复候选")
        self.assertIsNone(record["node_id"])
        self.assertEqual(self.engine.nodes.count(), before_nodes)
        self.assertEqual([e["action"] for e in self.service.events(cid)], ["captured", "rejected"])
        # rejected is terminal
        resubmit = self.service.label_submit([{"candidate_id": cid, "title": "再试标题"}], actor=self.actor)
        self.assertEqual(resubmit["failed"], 1)
        self.assertEqual(resubmit["results"][0]["error"]["code"], "E_CANDIDATE_INVALID_TRANSITION")
        unknown = self.service.label_confirm(["missing-cid"], actor=self.actor, decision="reject")
        self.assertEqual(unknown["failed"], 1)
        self.assertEqual(unknown["results"][0]["error"]["code"], "E_CANDIDATE_NOT_FOUND")

    def test_duplicate_confirm_is_invalid_and_not_idempotent(self) -> None:
        cid = self._submitted(title="唯一确认标题")
        first = self.service.label_confirm([cid], actor=self.actor, decision="confirm", user_confirmed=True)
        self.assertEqual(first["confirmed"], 1)
        second = self.service.label_confirm([cid], actor=self.actor, decision="confirm", user_confirmed=True)
        self.assertEqual(second["confirmed"], 0)
        self.assertEqual(second["results"][0]["error"]["code"], "E_CANDIDATE_INVALID_TRANSITION")

    def test_batch_limits_preview_and_hot_params(self) -> None:
        self.fx.set_params({"candidate.batch_submit_max": 2, "candidate.batch_confirm_max": 2})
        caps = [self._capture(title=f"批量候选{i}", body=f"批量候选正文内容第{i}条。") for i in range(3)]
        ids = [c["candidate_id"] for c in caps]
        with self.assertRaises(PolicyError) as ctx:
            self.service.label_submit(
                [{"candidate_id": i, "title": f"批量标题{i}"} for i in ids], actor=self.actor
            )
        self.assertEqual(ctx.exception.code, "E_CANDIDATE_LIMIT")
        ok = self.service.label_submit(
            [{"candidate_id": i, "title": f"批量标题{n}"} for n, i in enumerate(ids[:2])], actor=self.actor
        )
        self.assertEqual(ok["submitted"], 2)
        with self.assertRaises(PolicyError) as ctx2:
            self.service.label_confirm(ids, actor=self.actor, decision="confirm", user_confirmed=True)
        self.assertEqual(ctx2.exception.code, "E_CANDIDATE_LIMIT")

        before_nodes = self.engine.nodes.count()
        preview = self.service.preview_confirm(ids[:2], actor=self.actor)
        self.assertTrue(preview["dry_run"])
        self.assertEqual(preview["eligible"], 2)
        self.assertEqual(self.engine.nodes.count(), before_nodes)
        self.assertEqual(self.engine.candidates.count(status="submitted"), 2)

        confirmed = self.service.label_confirm(
            ids[:2], actor=self.actor, decision="confirm", user_confirmed=True
        )
        self.assertEqual(confirmed["confirmed"], 2)
        self.assertEqual(self.engine.nodes.count(), before_nodes + 2)

        # batch limits changed hot: 1 item now max
        self.fx.set_params({"candidate.batch_submit_max": 1, "candidate.batch_confirm_max": 1})
        cap3 = self._submitted_existing(ids[2])
        with self.assertRaises(PolicyError) as ctx3:
            self.service.label_confirm(
                [ids[2], "another"], actor=self.actor, decision="confirm", user_confirmed=True
            )
        self.assertEqual(ctx3.exception.code, "E_CANDIDATE_LIMIT")
        done = self.service.label_confirm([cap3], actor=self.actor, decision="confirm", user_confirmed=True)
        self.assertEqual(done["confirmed"], 1)

    def _submitted_existing(self, cid: str) -> str:
        result = self.service.label_submit([{"candidate_id": cid, "title": "第三条标题"}], actor=self.actor)
        self.assertEqual(result["submitted"], 1, result)
        return cid

    def test_queue_max_counts_only_active_and_override_hot(self) -> None:
        self.fx.set_params({"candidate.queue_max": 2})
        a = self._capture(title="队列候选一", body="队列候选正文一。")
        b = self._capture(title="队列候选二", body="队列候选正文二。")
        with self.assertRaises((PolicyError, StorageError)) as ctx:
            self._capture(title="队列候选三", body="队列候选正文三。")
        self.assertEqual(getattr(ctx.exception, "code", None), "E_CANDIDATE_LIMIT")
        # rejected/confirmed rows do not consume the active queue limit
        self.service.label_confirm([a["candidate_id"]], actor=self.actor, decision="reject")
        c = self._capture(title="队列候选三", body="队列候选正文三。")
        self.assertEqual(c["status"], "pending")
        # raising queue_max hot allows more
        self.fx.set_params({"candidate.queue_max": 10})
        d = self._capture(title="队列候选四", body="队列候选正文四。")
        self.assertEqual(d["status"], "pending")
        self.assertEqual(self.engine.candidates.count_active(self.scene), 3)

    def test_expire_warn_only_and_stale_candidate_does_not_touch_edges(self) -> None:
        # Create an unrelated related edge so we can assert candidates do not
        # cause edge forgetting while sitting in the queue.
        saved_a = self.fx.service.save(
            base_request(scene_id=self.scene, title="相关边节点一", body="相关边节点一的正文内容足够长。"),
            actor=self.actor,
        )
        saved_b = self.fx.service.save(
            base_request(scene_id=self.scene, title="相关边节点二", body="相关边节点二的正文内容足够长。"),
            actor=self.actor,
        )
        ctx = self.engine.issue_context(operation_id="op-edge-setup", actor=self.actor)
        edge = self.engine.edges.get_or_create_related(saved_a["node_id"], saved_b["node_id"], self.actor, ctx)
        self.engine.edges.append_related_delta(
            edge.id, "P", "+", 0.05, [{"kind": "observation", "note": "初始化相关边"}],
            self.actor, self.engine.edge_params,
            self.engine.issue_context(operation_id="op-edge-setup-2", actor=self.actor),
        )
        snapshot_before = self.engine.edges.get_snapshot(edge.id, self.engine.edge_params)
        events_before = len(self.engine.ledger.read_events(edge.id))
        edge_rows_before = len(self.engine.edges.list())

        cap = self._capture(title="滞留候选标题", body="滞留候选正文内容，仅作超期提示。")
        cid = cap["candidate_id"]
        future = datetime.now(timezone.utc) + timedelta(days=45)
        future_service = CandidateService(self.engine, self.fx.store, clock=lambda: future)
        self.fx.set_params({"candidate.expire_warn_days": 30})
        pending = future_service.label_pending(scene_id=self.scene)
        item = next(i for i in pending["items"] if i["candidate_id"] == cid)
        self.assertTrue(item["expire_warn"])
        self.assertTrue(item["expired"])
        self.assertGreater(item["age_days"], 30)
        self.assertEqual(pending["expired_count"], 1)
        self.assertTrue(any("warning only" in w for w in pending["warnings"]))
        # nothing deleted, status unchanged
        self.assertEqual(self.engine.candidates.get(cid)["status"], "pending")

        first = future_service.warn_expired(actor=self.actor, scene_id=self.scene)
        self.assertEqual(first["warned"], [cid])
        second = future_service.warn_expired(actor=self.actor, scene_id=self.scene)
        self.assertEqual(second["warned_count"], 0)
        record = self.engine.candidates.get(cid)
        self.assertEqual(record["status"], "pending")
        self.assertEqual([e["action"] for e in self.service.events(cid)], ["captured", "expire_warned"])
        snapshot_after = self.engine.edges.get_snapshot(edge.id, self.engine.edge_params)
        self.assertEqual((snapshot_before.u, snapshot_before.a, snapshot_before.p), (0.0, 0.0, 0.05))
        self.assertEqual((snapshot_after.u, snapshot_after.a, snapshot_after.p), (0.0, 0.0, 0.05))
        self.assertEqual(snapshot_after.weight, snapshot_before.weight)
        self.assertEqual(len(self.engine.ledger.read_events(edge.id)), events_before)
        self.assertEqual(len(self.engine.edges.list()), edge_rows_before)


if __name__ == "__main__":
    unittest.main()
