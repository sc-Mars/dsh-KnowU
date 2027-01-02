"""T-1862 rework: real thread/process atomic same-round P dedupe tests.

These tests use real OS threads and independent OS processes opening the same
isolated temporary bank.  They exercise natural concurrency (no sleeps or
fault injection between the dedupe check and the ledger append), plus an
injected storage failure to prove rollback + retry produces exactly one delta.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest import mock

from m1_memory_core.storage import MemoryEngine
from m2_memory_policy.write import WritePolicyService

from .write_test_support import BankFixture, base_request, bind_scene, make_actor

REPO_ROOT = Path(__file__).resolve().parents[2]


_PROCESS_WORKER_SOURCE = r'''
import json
import os
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

cfg = json.loads(Path(sys.argv[1]).read_text(encoding="utf-8"))
sys.path.insert(0, cfg["repo_root"])

from m2_memory_policy.write import WritePolicyService
from m1_memory_core.storage import (
    BankSettings,
    MemoryEngine,
    NodeLimits,
    StorageLimits,
)
from m2_memory_policy.parameters import ParameterStore
from m2_memory_policy.write import resolve_policy_params
from tests.m2_memory_policy.write_test_support import make_actor

root = Path(cfg["root"])
tag = cfg["tag"]
barrier_dir = Path(cfg["barrier_dir"])
nprocs = int(cfg["nprocs"])
threads = int(cfg["threads"])
rounds = cfg["rounds"]
actor = make_actor()
store = ParameterStore(root / "parameters.json")
params = resolve_policy_params(store)
settings = BankSettings(root / "data", "main.knowu.db", "banks/{bank_id}")
limits = StorageLimits(
    busy_timeout_ms=store.get_int("storage.busy_timeout_ms"),
    write_queue_max=store.get_int("storage.write_queue_max"),
    tx_batch_max=store.get_int("storage.tx_batch_max"),
    wal_autocheckpoint_pages=store.get_int("storage.wal_autocheckpoint_pages"),
    log_segment_max_bytes=store.get_int("storage.log.segment_max_bytes"),
    rebuild_batch_events=store.get_int("storage.snapshot.rebuild_batch_events"),
    replay_tolerance=store.get("edge.snapshot.replay_tolerance"),
)
node_limits = NodeLimits(
    title_max_chars=params.title_max_chars,
    body_max_chars=params.body_max_chars,
    reference_text_max_chars=params.reference_text_max_chars,
    scope_max_chars=store.get_int("node.scope.max_chars"),
)
engine = MemoryEngine(
    bank_id=cfg["bank_id"],
    settings=settings,
    storage_limits=limits,
    node_limits=node_limits,
    edge_params=params.edge_compose_params(),
)
pid = os.getpid()
summary = {"pid": pid, "tag": tag, "rounds": []}

try:
    for rnd in rounds:
        name = rnd["name"]
        marker = barrier_dir / f"{name}.{tag}.ready"
        marker.write_text("1", encoding="utf-8")
        deadline = time.time() + 60
        while len(list(barrier_dir.glob(f"{name}.*.ready"))) < nprocs:
            if time.time() > deadline:
                raise TimeoutError(f"cross-process barrier timeout: {name}")
            time.sleep(0.001)
        local_barrier = threading.Barrier(threads)

        def call(index):
            service = WritePolicyService(engine, store)
            local_barrier.wait(timeout=30)
            pair = (
                (rnd["a"], rnd["b"]) if index % 2 == 0 else (rnd["b"], rnd["a"])
            )
            try:
                result = service.apply_retrieval_p_links(
                    rnd["qid"],
                    [pair],
                    actor=actor,
                    source="co_retrieval",
                    query_round_id=rnd["round_id"],
                )
                return {"ok": True, "result": result}
            except BaseException as exc:  # noqa: BLE001 - reported to parent
                return {
                    "ok": False,
                    "error": f"{type(exc).__name__}: {exc}",
                    "code": getattr(exc, "code", None),
                    "pid": os.getpid(),
                }

        with ThreadPoolExecutor(max_workers=threads) as pool:
            outcomes = list(pool.map(call, range(threads)))
        summary["rounds"].append({"name": name, "outcomes": outcomes})
finally:
    try:
        engine.close()
        store.close()
    except Exception:
        pass

print(json.dumps(summary, ensure_ascii=False))
'''


class RoundDedupeAtomicTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="knowu-round-atomic-")
        self.addCleanup(self._tmp.cleanup)
        self.fx = BankFixture(Path(self._tmp.name))
        self.addCleanup(self.fx.close)
        self.engine = self.fx.engine
        self.service = self.fx.service
        self.actor = make_actor()
        self.scene = bind_scene(self.engine, "C:/work/round-atomic")

    # ------------------------------------------------------------------ helpers
    def _save(self, title: str) -> str:
        receipt = self.service.save(
            base_request(
                scene_id=self.scene,
                title=title,
                body=f"这是{title}的独立正文内容。",
            ),
            actor=self.actor,
        )
        return receipt["node_id"]

    def _edge(self, a: str, b: str):
        return self.engine.edges.get_related_between(a, b)

    def _snapshot(self, a: str, b: str):
        edge = self._edge(a, b)
        self.assertIsNotNone(edge)
        return self.engine.edges.get_snapshot(edge.id, self.engine.edge_params)

    def _p(self, a: str, b: str) -> float:
        return self._snapshot(a, b).p

    def _p_events(self, a: str, b: str):
        edge = self._edge(a, b)
        self.assertIsNotNone(edge)
        return [
            event
            for event in self.engine.ledger.read_events(edge.id, view="all")
            if event.kind == "related_delta" and event.actor_kind == "P"
        ]

    def _ledger_events(self, a: str, b: str):
        edge = self._edge(a, b)
        self.assertIsNotNone(edge)
        return self.engine.ledger.read_events(edge.id, view="all")

    def _round_p_events(self, a: str, b: str, query_id: str, round_id: str):
        matched = []
        for event in self._p_events(a, b):
            observations = [
                item
                for item in event.evidence
                if isinstance(item, dict) and item.get("kind") == "observation"
            ]
            if any(
                item.get("query_id") == query_id.strip()
                and item.get("query_round_id") == round_id
                for item in observations
            ):
                matched.append(event)
        return matched

    def _race_threads(
        self,
        n_threads: int,
        query_id: str,
        round_id: str,
        a: str,
        b: str,
    ):
        barrier = threading.Barrier(n_threads)

        def call(index: int):
            # Fresh service per thread => no shared in-memory dedupe cache.
            service = WritePolicyService(self.engine, self.fx.store)
            pair = (a, b) if index % 2 == 0 else (b, a)
            barrier.wait(timeout=30)
            try:
                result = service.apply_retrieval_p_links(
                    query_id,
                    [pair],
                    actor=self.actor,
                    source="co_retrieval",
                    query_round_id=round_id,
                )
                return {"ok": True, "result": result}
            except BaseException as exc:  # noqa: BLE001 - asserted below
                return {
                    "ok": False,
                    "error": f"{type(exc).__name__}: {exc}",
                    "code": getattr(exc, "code", None),
                }

        with ThreadPoolExecutor(max_workers=n_threads) as pool:
            return list(pool.map(call, range(n_threads)))

    def _assert_outcomes(
        self,
        outcomes,
        *,
        expected_winners: int,
        expected_deduped: int,
        expect_created: bool,
    ) -> None:
        errors = [
            outcome
            for outcome in outcomes
            if not outcome["ok"]
            or outcome.get("code") == "E_CHANNEL_CAP_EXCEEDED"
        ]
        self.assertEqual(errors, [])
        winners = [
            outcome["result"]
            for outcome in outcomes
            if outcome["ok"]
            and outcome["result"]["links_created"]
            + outcome["result"]["links_strengthened"]
            == 1
        ]
        deduped = [
            outcome["result"]
            for outcome in outcomes
            if outcome["ok"] and outcome["result"]["deduped"] == 1
        ]
        noops = [
            outcome["result"]
            for outcome in outcomes
            if outcome["ok"] and outcome["result"]["noops"] == 1
        ]
        self.assertEqual(len(winners), expected_winners)
        self.assertEqual(len(deduped), expected_deduped)
        self.assertEqual(len(noops), len(outcomes) - expected_winners - expected_deduped)
        for result in winners:
            self.assertEqual(result["deduped"], 0)
            self.assertEqual(result["links_created"], 1 if expect_created else 0)
            self.assertEqual(result["links_strengthened"], 0 if expect_created else 1)
        for result in deduped:
            self.assertEqual(result["links_created"], 0)
            self.assertEqual(result["links_strengthened"], 0)
            self.assertEqual(result["noops"], 0)

    # ------------------------------------------------------------------ threads
    def test_real_threads_existing_edge_same_round_multiple_rounds(self):
        n_threads = 8
        rounds = 8
        total_winners = 0
        total_deduped = 0
        total_round_events = 0
        for index in range(rounds):
            a = self._save(f"线程既有边甲{index}")
            b = self._save(f"线程既有边乙{index}")
            query_id = f"q-thread-existing-{index}"
            base_round = f"{query_id}:base"
            race_round = f"{query_id}:full"
            base = WritePolicyService(self.engine, self.fx.store).apply_retrieval_p_links(
                query_id,
                [(a, b)],
                actor=self.actor,
                source="co_retrieval",
                query_round_id=base_round,
                operation_id=f"op:thread-base-{index}",
            )
            self.assertEqual(base["links_created"], 1)
            self.assertAlmostEqual(self._p(a, b), 0.05, places=9)

            outcomes = self._race_threads(n_threads, query_id, race_round, a, b)
            self._assert_outcomes(
                outcomes,
                expected_winners=1,
                expected_deduped=n_threads - 1,
                expect_created=False,
            )
            self.assertAlmostEqual(self._p(a, b), 0.10, places=9)
            snapshot = self._snapshot(a, b)
            self.assertEqual(snapshot.u, 0.0)
            self.assertEqual(snapshot.a, 0.0)
            self.assertEqual(len(self.engine.edges.list(edge_type="related")), index + 1)
            p_events = self._p_events(a, b)
            self.assertEqual(len(p_events), 2)
            round_events = self._round_p_events(a, b, query_id, race_round)
            self.assertEqual(len(round_events), 1)
            self.assertEqual(round_events[0].magnitude, 0.05)
            ledger = self._ledger_events(a, b)
            self.assertEqual(len(ledger), 3)  # edge_created + base + race
            self.assertEqual(sum(1 for event in ledger if event.kind == "edge_created"), 1)
            self.assertEqual(
                sum(1 for event in ledger if event.kind == "related_delta"), 2
            )
            total_winners += 1
            total_deduped += n_threads - 1
            total_round_events += len(round_events)
        self.assertEqual(total_winners, rounds)
        self.assertEqual(total_deduped, rounds * (n_threads - 1))
        self.assertEqual(total_round_events, rounds)

    def test_real_threads_new_edge_same_round_multiple_rounds(self):
        n_threads = 8
        rounds = 8
        total_created = 0
        total_deduped = 0
        total_round_events = 0
        for index in range(rounds):
            a = self._save(f"线程新建边甲{index}")
            b = self._save(f"线程新建边乙{index}")
            query_id = f"q-thread-new-{index}"
            race_round = f"{query_id}:full"
            outcomes = self._race_threads(n_threads, query_id, race_round, a, b)
            self._assert_outcomes(
                outcomes,
                expected_winners=1,
                expected_deduped=n_threads - 1,
                expect_created=True,
            )
            self.assertAlmostEqual(self._p(a, b), 0.05, places=9)
            snapshot = self._snapshot(a, b)
            self.assertEqual(snapshot.u, 0.0)
            self.assertEqual(snapshot.a, 0.0)
            self.assertEqual(len(self.engine.edges.list(edge_type="related")), index + 1)
            p_events = self._p_events(a, b)
            self.assertEqual(len(p_events), 1)
            round_events = self._round_p_events(a, b, query_id, race_round)
            self.assertEqual(len(round_events), 1)
            self.assertEqual(round_events[0].magnitude, 0.05)
            ledger = self._ledger_events(a, b)
            self.assertEqual(len(ledger), 2)  # edge_created + race
            self.assertEqual(sum(1 for event in ledger if event.kind == "edge_created"), 1)
            self.assertEqual(
                sum(1 for event in ledger if event.kind == "related_delta"), 1
            )
            total_created += 1
            total_deduped += n_threads - 1
            total_round_events += len(round_events)
        self.assertEqual(total_created, rounds)
        self.assertEqual(total_deduped, rounds * (n_threads - 1))
        self.assertEqual(total_round_events, rounds)

    def test_real_threads_same_round_at_cap_boundary_no_exception_or_overwrite(self):
        a = self._save("线程封顶边界甲")
        b = self._save("线程封顶边界乙")
        query_id = "q-thread-cap"
        # Five prior rounds bring P to 0.25; the sixth concurrent round should
        # append exactly one 0.05 delta to 0.30 and dedupe the other 7 callers.
        for index in range(5):
            result = WritePolicyService(self.engine, self.fx.store).apply_retrieval_p_links(
                query_id,
                [(a, b)],
                actor=self.actor,
                source="co_retrieval",
                query_round_id=f"{query_id}:r{index}",
                operation_id=f"op:thread-cap-base-{index}",
            )
            self.assertEqual(result["links_created"] + result["links_strengthened"], 1)
        self.assertAlmostEqual(self._p(a, b), 0.25, places=9)
        race_round = f"{query_id}:r5"
        outcomes = self._race_threads(8, query_id, race_round, a, b)
        self._assert_outcomes(
            outcomes,
            expected_winners=1,
            expected_deduped=7,
            expect_created=False,
        )
        self.assertAlmostEqual(self._p(a, b), 0.30, places=9)
        p_events = self._p_events(a, b)
        self.assertEqual(len(p_events), 6)
        self.assertEqual(len(self._round_p_events(a, b, query_id, race_round)), 1)
        self.assertEqual(len(self._ledger_events(a, b)), 7)
        snapshot = self._snapshot(a, b)
        self.assertEqual(snapshot.u, 0.0)
        self.assertEqual(snapshot.a, 0.0)

        # Fresh service / empty cache replay of the same round stays deduped.
        replay = WritePolicyService(self.engine, self.fx.store).apply_retrieval_p_links(
            query_id,
            [(b, a)],
            actor=self.actor,
            source="co_retrieval",
            query_round_id=race_round,
        )
        self.assertEqual(replay["deduped"], 1)
        self.assertEqual(replay["links_created"] + replay["links_strengthened"], 0)
        self.assertAlmostEqual(self._p(a, b), 0.30, places=9)
        self.assertEqual(len(self._p_events(a, b)), 6)

    # ------------------------------------------------------------------ processes
    def _run_process_race(self, rounds, *, nprocs: int, threads: int):
        workdir = Path(self._tmp.name)
        worker_path = workdir / "round_dedupe_atomic_worker.py"
        worker_path.write_text(_PROCESS_WORKER_SOURCE, encoding="utf-8")
        barrier_dir = workdir / "barriers"
        barrier_dir.mkdir(exist_ok=True)
        processes = []
        for proc_index in range(nprocs):
            tag = f"p{proc_index}"
            cfg_path = workdir / f"worker-{tag}.json"
            cfg = {
                "repo_root": str(REPO_ROOT),
                "root": str(workdir),
                "bank_id": self.fx.bank_id,
                "tag": tag,
                "nprocs": nprocs,
                "threads": threads,
                "rounds": rounds,
                "barrier_dir": str(barrier_dir),
            }
            cfg_path.write_text(json.dumps(cfg), encoding="utf-8")
            env = os.environ.copy()
            env["PYTHONUTF8"] = "1"
            env["PYTHONIOENCODING"] = "utf-8"
            proc = subprocess.Popen(
                [sys.executable, str(worker_path), str(cfg_path)],
                cwd=str(REPO_ROOT),
                env=env,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                encoding="utf-8",
                errors="replace",
            )
            processes.append((tag, proc))
        summaries = []
        try:
            for tag, proc in processes:
                stdout, stderr = proc.communicate(timeout=180)
                if proc.returncode != 0:
                    self.fail(
                        f"worker {tag} exited {proc.returncode}: stderr={stderr!r} stdout={stdout!r}"
                    )
                lines = [line for line in stdout.splitlines() if line.strip()]
                self.assertTrue(lines, f"worker {tag} produced no JSON output: {stderr!r}")
                summaries.append(json.loads(lines[-1]))
        finally:
            for _tag, proc in processes:
                if proc.poll() is None:
                    proc.kill()
                    proc.communicate()
        return summaries

    def test_real_processes_existing_and_new_edges_multi_rounds(self):
        rounds_config = []
        expectations = {}
        for index in range(6):
            mode = "existing" if index < 3 else "new"
            a = self._save(f"进程{mode}甲{index}")
            b = self._save(f"进程{mode}乙{index}")
            query_id = f"q-process-{mode}-{index}"
            race_round = f"{query_id}:full"
            if mode == "existing":
                base = WritePolicyService(self.engine, self.fx.store).apply_retrieval_p_links(
                    query_id,
                    [(a, b)],
                    actor=self.actor,
                    source="co_retrieval",
                    query_round_id=f"{query_id}:base",
                    operation_id=f"op:process-base-{index}",
                )
                self.assertEqual(base["links_created"], 1)
                expected_p = 0.10
                expected_p_events = 2
                expected_ledger_rows = 3
            else:
                expected_p = 0.05
                expected_p_events = 1
                expected_ledger_rows = 2
            rounds_config.append(
                {
                    "name": f"round-{index}",
                    "qid": query_id,
                    "round_id": race_round,
                    "a": a,
                    "b": b,
                }
            )
            expectations[f"round-{index}"] = {
                "a": a,
                "b": b,
                "qid": query_id,
                "round_id": race_round,
                "mode": mode,
                "p": expected_p,
                "p_events": expected_p_events,
                "ledger_rows": expected_ledger_rows,
            }

        # Close the parent engine before children open the same bank.
        self.fx.close()
        summaries = self._run_process_race(rounds_config, nprocs=2, threads=4)
        self.assertEqual({summary["tag"] for summary in summaries}, {"p0", "p1"})
        self.assertEqual(len({summary["pid"] for summary in summaries}), 2)

        by_round = {}
        for summary in summaries:
            for round_result in summary["rounds"]:
                by_round.setdefault(round_result["name"], []).extend(
                    round_result["outcomes"]
                )
        self.assertEqual(set(by_round), set(expectations))
        for name, expected in expectations.items():
            outcomes = by_round[name]
            self.assertEqual(len(outcomes), 8)
            self._assert_outcomes(
                outcomes,
                expected_winners=1,
                expected_deduped=7,
                expect_created=expected["mode"] == "new",
            )

        # Reopen in the parent (fresh engine + caches) and verify durable state.
        reopened = BankFixture(Path(self._tmp.name))
        self.addCleanup(reopened.close)
        self.fx = reopened
        self.engine = reopened.engine
        self.service = reopened.service
        self.assertEqual(
            len(self.engine.edges.list(edge_type="related")), len(expectations)
        )
        for name, expected in expectations.items():
            a, b = expected["a"], expected["b"]
            self.assertAlmostEqual(self._p(a, b), expected["p"], places=9)
            snapshot = self._snapshot(a, b)
            self.assertEqual(snapshot.u, 0.0)
            self.assertEqual(snapshot.a, 0.0)
            self.assertEqual(len(self._p_events(a, b)), expected["p_events"])
            self.assertEqual(len(self._ledger_events(a, b)), expected["ledger_rows"])
            self.assertEqual(
                len(self._round_p_events(a, b, expected["qid"], expected["round_id"])),
                1,
            )
            replay = WritePolicyService(
                self.engine, self.fx.store
            ).apply_retrieval_p_links(
                expected["qid"],
                [(b, a)],
                actor=self.actor,
                source="co_retrieval",
                query_round_id=expected["round_id"],
            )
            self.assertEqual(replay["deduped"], 1)
            self.assertEqual(replay["links_created"] + replay["links_strengthened"], 0)
            self.assertAlmostEqual(self._p(a, b), expected["p"], places=9)
            self.assertEqual(len(self._p_events(a, b)), expected["p_events"])
            self.assertEqual(len(self._ledger_events(a, b)), expected["ledger_rows"])

    # ------------------------------------------------------------------ rollback/retry
    def test_storage_failure_rolls_back_existing_edge_delta_and_retry_is_exactly_once(self):
        a = self._save("回滚既有边甲")
        b = self._save("回滚既有边乙")
        query_id = "q-rollback-existing"
        first = self.service.apply_retrieval_p_links(
            query_id,
            [(a, b)],
            actor=self.actor,
            source="co_retrieval",
            query_round_id=f"{query_id}:base",
            operation_id="op:rollback-base",
        )
        self.assertEqual(first["links_created"], 1)
        self.assertAlmostEqual(self._p(a, b), 0.05, places=9)
        self.assertEqual(len(self._p_events(a, b)), 1)

        import m1_memory_core.storage.write_p_links as p_link_writer

        original = p_link_writer._append_related_delta
        calls = {"count": 0}

        def flaky(*args, **kwargs):
            calls["count"] += 1
            if calls["count"] == 1:
                raise RuntimeError("injected atomic P append failure")
            return original(*args, **kwargs)

        race_round = f"{query_id}:full"
        with mock.patch.object(
            p_link_writer, "_append_related_delta", side_effect=flaky
        ):
            with self.assertRaises(RuntimeError):
                self.service.apply_retrieval_p_links(
                    query_id,
                    [(a, b)],
                    actor=self.actor,
                    source="co_retrieval",
                    query_round_id=race_round,
                    operation_id="op:rollback-fail",
                )
        # Cache not poisoned, ledger/snapshot unchanged after rollback.
        self.assertEqual(
            self.service._p_rounds.get((query_id, race_round), set()), set()
        )
        self.assertAlmostEqual(self._p(a, b), 0.05, places=9)
        self.assertEqual(len(self._p_events(a, b)), 1)
        self.assertEqual(len(self._round_p_events(a, b, query_id, race_round)), 0)

        retried = WritePolicyService(self.engine, self.fx.store).apply_retrieval_p_links(
            query_id,
            [(b, a)],
            actor=self.actor,
            source="co_retrieval",
            query_round_id=race_round,
            operation_id="op:rollback-retry",
        )
        self.assertEqual(retried["links_strengthened"], 1)
        self.assertEqual(retried["deduped"], 0)
        self.assertAlmostEqual(self._p(a, b), 0.10, places=9)
        self.assertEqual(len(self._p_events(a, b)), 2)
        self.assertEqual(len(self._round_p_events(a, b, query_id, race_round)), 1)
        replay = WritePolicyService(self.engine, self.fx.store).apply_retrieval_p_links(
            query_id,
            [(a, b)],
            actor=self.actor,
            source="co_retrieval",
            query_round_id=race_round,
            operation_id="op:rollback-replay",
        )
        self.assertEqual(replay["deduped"], 1)
        self.assertAlmostEqual(self._p(a, b), 0.10, places=9)
        self.assertEqual(len(self._p_events(a, b)), 2)

    def test_storage_failure_rolls_back_new_edge_and_retry_is_exactly_once(self):
        a = self._save("回滚新边甲")
        b = self._save("回滚新边乙")
        query_id = "q-rollback-new"
        race_round = f"{query_id}:full"

        import m1_memory_core.storage.write_p_links as p_link_writer

        original = p_link_writer._append_related_delta
        calls = {"count": 0}

        def flaky(*args, **kwargs):
            calls["count"] += 1
            if calls["count"] == 1:
                raise RuntimeError("injected atomic new-edge append failure")
            return original(*args, **kwargs)

        with mock.patch.object(
            p_link_writer, "_append_related_delta", side_effect=flaky
        ):
            with self.assertRaises(RuntimeError):
                self.service.apply_retrieval_p_links(
                    query_id,
                    [(a, b)],
                    actor=self.actor,
                    source="co_retrieval",
                    query_round_id=race_round,
                    operation_id="op:rollback-new-fail",
                )
        # Both the related edge creation and the P append roll back together.
        self.assertIsNone(self._edge(a, b))
        self.assertEqual(self.engine.edges.list(edge_type="related"), ())
        self.assertEqual(self.engine.ledger.read_events(view="all"), ())
        self.assertEqual(
            self.service._p_rounds.get((query_id, race_round), set()), set()
        )

        retried = WritePolicyService(self.engine, self.fx.store).apply_retrieval_p_links(
            query_id,
            [(b, a)],
            actor=self.actor,
            source="co_retrieval",
            query_round_id=race_round,
            operation_id="op:rollback-new-retry",
        )
        self.assertEqual(retried["links_created"], 1)
        self.assertEqual(retried["deduped"], 0)
        self.assertAlmostEqual(self._p(a, b), 0.05, places=9)
        self.assertEqual(len(self._p_events(a, b)), 1)
        self.assertEqual(len(self._round_p_events(a, b, query_id, race_round)), 1)
        self.assertEqual(len(self._ledger_events(a, b)), 2)
        self.assertEqual(len(self.engine.edges.list(edge_type="related")), 1)
        replay = WritePolicyService(self.engine, self.fx.store).apply_retrieval_p_links(
            query_id,
            [(a, b)],
            actor=self.actor,
            source="co_retrieval",
            query_round_id=race_round,
            operation_id="op:rollback-new-replay",
        )
        self.assertEqual(replay["deduped"], 1)
        self.assertAlmostEqual(self._p(a, b), 0.05, places=9)
        self.assertEqual(len(self._p_events(a, b)), 1)
        self.assertEqual(len(self._ledger_events(a, b)), 2)


if __name__ == "__main__":
    unittest.main()
