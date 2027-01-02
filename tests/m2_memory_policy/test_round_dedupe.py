"""F2/M-160 persistent same-round P dedupe: exact structured round identity."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from unittest import mock

from m1_memory_core.storage import MemoryEngine
from m2_memory_policy.write import (
    EDGE_VALIDATION_CODE,
    PolicyError,
    WritePolicyService,
)

from .write_test_support import BankFixture, base_request, bind_scene, make_actor


class RoundDedupeTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="knowu-round-dedupe-")
        self.addCleanup(self._tmp.cleanup)
        self.fx = BankFixture(Path(self._tmp.name))
        self.addCleanup(self.fx.close)
        self.engine = self.fx.engine
        self.service = self.fx.service
        self.actor = make_actor()
        self.scene = bind_scene(self.engine, "C:/work/round-dedupe")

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

    def _p_events(self, a: str, b: str, view: str = "all"):
        edge = self._edge(a, b)
        self.assertIsNotNone(edge)
        return [
            event
            for event in self.engine.ledger.read_events(edge.id, view=view)
            if event.kind == "related_delta" and event.actor_kind == "P"
        ]

    def _observation(self, event):
        return next(
            item for item in event.evidence if item.get("kind") == "observation"
        )

    def _append_manual_p(self, a: str, b: str, evidence):
        ctx = self.engine.issue_context(
            operation_id=self.engine.id_factory.new("op"), actor=self.actor
        )
        edge = self.engine.edges.get_or_create_related(a, b, self.actor, ctx)
        append_ctx = self.engine.issue_context(
            operation_id=self.engine.id_factory.new("op"), actor=self.actor
        )
        self.engine.edges.append_related_delta(
            edge.id,
            "P",
            "+",
            0.05,
            evidence,
            self.actor,
            self.engine.edge_params,
            append_ctx,
        )
        return edge

    def _restart_engine(self):
        """Close the engine and open a brand-new one over the same bank files."""

        old = self.engine
        old.close()
        new_engine = MemoryEngine(
            bank_id=old._bank_id,
            settings=old._settings,
            storage_limits=old._storage_limits,
            node_limits=old._node_limits,
            edge_params=old._edge_params,
        )
        self.engine = new_engine
        self.fx.engine = new_engine
        self.service = WritePolicyService(new_engine, self.fx.store)
        self.fx.service = self.service
        return new_engine

    # ------------------------------------------------------------------ tests
    def test_same_round_dedupe_survives_new_instance_cache_clear_and_restart(self):
        a = self._save("持久去重节点甲")
        b = self._save("持久去重节点乙")
        qid, round_id = "q-diag", "q-diag:full"
        first = self.service.apply_retrieval_p_links(
            qid,
            [(a, b)],
            actor=self.actor,
            source="co_retrieval",
            query_round_id=round_id,
            operation_id="op:diag-1",
        )
        self.assertEqual(first["links_created"], 1)
        self.assertEqual(first["deduped"], 0)
        self.assertAlmostEqual(self._p(a, b), 0.05, places=9)
        observation = self._observation(self._p_events(a, b)[0])
        self.assertEqual(observation["source"], "co_retrieval")
        self.assertEqual(observation["query_id"], qid)
        self.assertEqual(observation["query_round_id"], round_id)
        self.assertEqual(
            observation["note"],
            f"retrieval_full_tier_p_link; 共检索/同上下文共现; query_round_id={round_id}",
        )

        # New WritePolicyService instance over the same bank (fresh in-memory cache).
        fresh = WritePolicyService(self.engine, self.fx.store)
        replay = fresh.apply_retrieval_p_links(
            qid,
            [(b, a)],
            actor=self.actor,
            source="co_retrieval",
            query_round_id=round_id,
            operation_id="op:diag-2",
        )
        self.assertEqual(replay["deduped"], 1)
        self.assertEqual(replay["links_created"], 0)
        self.assertEqual(replay["links_strengthened"], 0)
        self.assertAlmostEqual(self._p(a, b), 0.05, places=9)

        # Force-clear the accelerator cache and replay.
        fresh._p_rounds.clear()
        replay2 = fresh.apply_retrieval_p_links(
            qid,
            [(a, b)],
            actor=self.actor,
            source="co_retrieval",
            query_round_id=round_id,
            operation_id="op:diag-3",
        )
        self.assertEqual(replay2["deduped"], 1)
        self.assertEqual(replay2["links_strengthened"], 0)
        self.assertAlmostEqual(self._p(a, b), 0.05, places=9)

        # A different round is a different logical round: allowed to add once.
        next_round = fresh.apply_retrieval_p_links(
            qid,
            [(a, b)],
            actor=self.actor,
            source="co_retrieval",
            query_round_id="q-diag:full2",
            operation_id="op:diag-4",
        )
        self.assertEqual(next_round["links_strengthened"], 1)
        self.assertEqual(next_round["deduped"], 0)
        self.assertAlmostEqual(self._p(a, b), 0.10, places=9)

        # Fresh engine + service (simulated process restart) must still dedupe.
        self._restart_engine()
        self.assertEqual(self.service._p_rounds, {})
        restarted = self.service.apply_retrieval_p_links(
            qid,
            [(a, b)],
            actor=self.actor,
            source="co_retrieval",
            query_round_id=round_id,
            operation_id="op:diag-5",
        )
        self.assertEqual(restarted["deduped"], 1)
        self.assertEqual(restarted["links_created"], 0)
        self.assertEqual(restarted["links_strengthened"], 0)
        self.assertAlmostEqual(self._p(a, b), 0.10, places=9)
        restarted_round2 = self.service.apply_retrieval_p_links(
            qid,
            [(a, b)],
            actor=self.actor,
            source="co_retrieval",
            query_round_id="q-diag:full2",
            operation_id="op:diag-6",
        )
        self.assertEqual(restarted_round2["deduped"], 1)
        self.assertAlmostEqual(self._p(a, b), 0.10, places=9)

        # One related edge only; one P delta per logical round; U/A untouched.
        self.assertEqual(len(self.engine.edges.list(edge_type="related")), 1)
        events = self._p_events(a, b)
        self.assertEqual(len(events), 2)
        per_round: dict[str, int] = {}
        for event in events:
            key = self._observation(event).get("query_round_id")
            per_round[key] = per_round.get(key, 0) + 1
        self.assertEqual(per_round, {round_id: 1, "q-diag:full2": 1})
        snapshot = self._snapshot(a, b)
        self.assertEqual(snapshot.u, 0.0)
        self.assertEqual(snapshot.a, 0.0)

    def test_round_id_prefix_conflicts_and_different_query_ids_are_independent(self):
        # qid:full vs qid:full2, both orders.
        for first_round, second_round in (
            ("qid_x:full", "qid_x:full2"),
            ("qid_x:full2", "qid_x:full"),
        ):
            a = self._save(f"前缀节点甲-{first_round}")
            b = self._save(f"前缀节点乙-{first_round}")
            first = self.service.apply_retrieval_p_links(
                "q-prefix",
                [(a, b)],
                actor=self.actor,
                source="co_retrieval",
                query_round_id=first_round,
            )
            second = self.service.apply_retrieval_p_links(
                "q-prefix",
                [(a, b)],
                actor=self.actor,
                source="co_retrieval",
                query_round_id=second_round,
            )
            self.assertEqual(first["links_created"], 1)
            self.assertEqual(second["deduped"], 0)
            self.assertEqual(second["links_strengthened"], 1)
            self.assertAlmostEqual(self._p(a, b), 0.10, places=9)
            self.assertEqual(len(self._p_events(a, b)), 2)
            replay = self.service.apply_retrieval_p_links(
                "q-prefix",
                [(a, b)],
                actor=self.actor,
                source="co_retrieval",
                query_round_id=first_round,
            )
            self.assertEqual(replay["deduped"], 1)
            self.assertAlmostEqual(self._p(a, b), 0.10, places=9)

        # round-1 vs round-11.
        c = self._save("round前缀甲")
        d = self._save("round前缀乙")
        for round_id in ("round-1", "round-11"):
            result = self.service.apply_retrieval_p_links(
                "q-round-prefix",
                [(c, d)],
                actor=self.actor,
                source="co_retrieval",
                query_round_id=round_id,
            )
            self.assertEqual(
                result["links_created"] + result["links_strengthened"], 1
            )
        self.assertAlmostEqual(self._p(c, d), 0.10, places=9)
        self.assertEqual(len(self._p_events(c, d)), 2)

        # Concept promotion rounds that are strict prefixes of each other:
        # "op-A:promote" vs "op-A:promote:promote".
        e = self._save("概念前缀源甲")
        f = self._save("概念前缀源乙")
        for op_id in ("op-A", "op-A:promote"):
            result = self.service.apply_retrieval_p_links(
                f"concept_promote:{op_id}",
                [(e, f)],
                actor=self.actor,
                source="concept_promotion",
                query_round_id=f"{op_id}:promote",
            )
            self.assertEqual(
                result["links_created"] + result["links_strengthened"], 1
            )
        concept_rounds = {
            self._observation(event)["query_round_id"]
            for event in self._p_events(e, f)
        }
        self.assertEqual(
            concept_rounds, {"op-A:promote", "op-A:promote:promote"}
        )
        self.assertAlmostEqual(self._p(e, f), 0.10, places=9)

        # Same round, different query_id is independent.
        g = self._save("同轮异qid甲")
        h = self._save("同轮异qid乙")
        one = self.service.apply_retrieval_p_links(
            "q-one",
            [(g, h)],
            actor=self.actor,
            source="co_retrieval",
            query_round_id="round-same",
        )
        two = self.service.apply_retrieval_p_links(
            "q-two",
            [(g, h)],
            actor=self.actor,
            source="co_retrieval",
            query_round_id="round-same",
        )
        self.assertEqual(one["links_created"], 1)
        self.assertEqual(two["deduped"], 0)
        self.assertEqual(two["links_strengthened"], 1)
        self.assertAlmostEqual(self._p(g, h), 0.10, places=9)
        replay_one = self.service.apply_retrieval_p_links(
            "q-one",
            [(g, h)],
            actor=self.actor,
            source="co_retrieval",
            query_round_id="round-same",
        )
        self.assertEqual(replay_one["deduped"], 1)
        self.assertAlmostEqual(self._p(g, h), 0.10, places=9)
        self.assertEqual(len(self._p_events(g, h)), 2)

    def test_round_id_validation_rejects_with_zero_writes(self):
        a = self._save("校验节点甲")
        b = self._save("校验节点乙")
        invalid = [
            "",
            " ",
            " r ",
            "r;1",
            "r=1",
            "r\n1",
            "r\t1",
            "x" * 129,
            123,
            1.5,
            True,
            ["round-1"],
            {"round": "1"},
        ]
        for bad in invalid:
            with self.subTest(query_round_id=bad):
                with self.assertRaises(PolicyError) as ctx:
                    self.service.apply_retrieval_p_links(
                        "q-invalid",
                        [(a, b)],
                        actor=self.actor,
                        query_round_id=bad,
                    )
                self.assertEqual(ctx.exception.code, EDGE_VALIDATION_CODE)
                self.assertEqual(ctx.exception.details["field"], "query_round_id")
                self.assertEqual(
                    ctx.exception.details["allowed_pattern"],
                    "^[A-Za-z0-9_.:-]{1,128}$",
                )
                self.assertIsNone(self._edge(a, b))
                self.assertEqual(self.engine.edges.list(), ())
                self.assertEqual(self.engine.ledger.read_events(view="all"), ())

        valid = [
            "round-1",
            "qid_" + "a" * 32 + ":full",
            "cpo_1:promote",
            "A.b_c:d-9",
            "x" * 128,
        ]
        for good in valid:
            with self.subTest(valid_query_round_id=good):
                result = self.service.apply_retrieval_p_links(
                    "q-valid",
                    [(a, b)],
                    actor=self.actor,
                    source="co_retrieval",
                    query_round_id=good,
                )
                self.assertEqual(
                    result["links_created"] + result["links_strengthened"], 1
                )
                observation = self._observation(self._p_events(a, b)[-1])
                self.assertEqual(observation["query_round_id"], good)
        self.assertAlmostEqual(self._p(a, b), 0.25, places=9)
        self.assertEqual(len(self._p_events(a, b)), 5)

        # query_round_id=None keeps legacy behavior: never deduped by round.
        none_round = self.service.apply_retrieval_p_links(
            "q-none",
            [(a, b)],
            actor=self.actor,
            source="co_retrieval",
        )
        self.assertEqual(none_round["links_strengthened"], 1)
        self.assertEqual(none_round["deduped"], 0)
        self.assertAlmostEqual(self._p(a, b), 0.30, places=9)
        none_observation = self._observation(self._p_events(a, b)[-1])
        self.assertNotIn("query_round_id", none_observation)
        at_cap = self.service.apply_retrieval_p_links(
            "q-none",
            [(a, b)],
            actor=self.actor,
            source="co_retrieval",
        )
        self.assertEqual(at_cap["noops"], 1)
        self.assertEqual(at_cap["deduped"], 0)

    def test_legacy_note_exact_token_fallback_and_structured_fields_win(self):
        a = self._save("旧格式节点甲")
        b = self._save("旧格式节点乙")
        self._append_manual_p(
            a,
            b,
            [
                {"kind": "event", "event_id": "q-legacy"},
                {
                    "kind": "observation",
                    "note": "retrieval_full_tier_p_link; 共检索/同上下文共现; query_round_id=round-1",
                },
            ],
        )
        self.assertAlmostEqual(self._p(a, b), 0.05, places=9)
        # Legacy note-only event: exact round token dedupes.
        same = self.service.apply_retrieval_p_links(
            "q-legacy",
            [(a, b)],
            actor=self.actor,
            source="co_retrieval",
            query_round_id="round-1",
        )
        self.assertEqual(same["deduped"], 1)
        self.assertEqual(same["links_strengthened"], 0)
        self.assertAlmostEqual(self._p(a, b), 0.05, places=9)

        # Prefix / substring-like rounds are not the same round.
        for round_id in ("round-11", "round", "round-1:"):
            result = self.service.apply_retrieval_p_links(
                "q-legacy",
                [(a, b)],
                actor=self.actor,
                source="co_retrieval",
                query_round_id=round_id,
            )
            self.assertEqual(result["deduped"], 0, round_id)
            self.assertEqual(result["links_strengthened"], 1, round_id)
        self.assertAlmostEqual(self._p(a, b), 0.20, places=9)

        # Different query_id with the same round token in a legacy note does not dedupe.
        other_q = self.service.apply_retrieval_p_links(
            "q-other",
            [(a, b)],
            actor=self.actor,
            source="co_retrieval",
            query_round_id="round-1",
        )
        self.assertEqual(other_q["deduped"], 0)
        self.assertEqual(other_q["links_strengthened"], 1)
        self.assertAlmostEqual(self._p(a, b), 0.25, places=9)

        # The original legacy round still dedupes after all those rounds.
        again = self.service.apply_retrieval_p_links(
            "q-legacy",
            [(a, b)],
            actor=self.actor,
            source="co_retrieval",
            query_round_id="round-1",
        )
        self.assertEqual(again["deduped"], 1)
        self.assertAlmostEqual(self._p(a, b), 0.25, places=9)

        # New-format observation: structured fields decide; a matching note token
        # cannot override a mismatched structured query_id.
        c = self._save("新格式节点甲")
        d = self._save("新格式节点乙")
        self._append_manual_p(
            c,
            d,
            [
                {"kind": "event", "event_id": "q-mismatch"},
                {
                    "kind": "observation",
                    "note": "retrieval_full_tier_p_link; 共检索/同上下文共现; query_round_id=round-x",
                    "source": "co_retrieval",
                    "query_id": "q-different",
                    "query_round_id": "round-x",
                },
            ],
        )
        mismatch = self.service.apply_retrieval_p_links(
            "q-mismatch",
            [(c, d)],
            actor=self.actor,
            source="co_retrieval",
            query_round_id="round-x",
        )
        self.assertEqual(mismatch["deduped"], 0)
        self.assertEqual(mismatch["links_strengthened"], 1)
        self.assertAlmostEqual(self._p(c, d), 0.10, places=9)

        # Structured match dedupes even when the note carries no round token.
        e = self._save("结构化节点甲")
        f = self._save("结构化节点乙")
        self._append_manual_p(
            e,
            f,
            [
                {"kind": "event", "event_id": "q-structured"},
                {
                    "kind": "observation",
                    "note": "retrieval_full_tier_p_link; 共检索/同上下文共现",
                    "source": "co_retrieval",
                    "query_id": "q-structured",
                    "query_round_id": "round-structured",
                },
            ],
        )
        structured = self.service.apply_retrieval_p_links(
            "q-structured",
            [(e, f)],
            actor=self.actor,
            source="co_retrieval",
            query_round_id="round-structured",
        )
        self.assertEqual(structured["deduped"], 1)
        self.assertEqual(structured["links_strengthened"], 0)
        self.assertAlmostEqual(self._p(e, f), 0.05, places=9)

    def test_existing_branch_dedupes_from_ledger_before_channel_step_or_append(self):
        a = self._save("回查节点甲")
        b = self._save("回查节点乙")
        qid, round_id = "q-existing", "q-existing:full"
        first = self.service.apply_retrieval_p_links(
            qid,
            [(a, b)],
            actor=self.actor,
            source="co_retrieval",
            query_round_id=round_id,
        )
        self.assertEqual(first["links_created"], 1)
        self.service._p_rounds.clear()
        with mock.patch(
            "m2_memory_policy.write.service.channel_step",
            side_effect=AssertionError(
                "channel_step must not run for a recorded round"
            ),
        ), mock.patch.object(
            self.engine.edges,
            "append_related_delta",
            side_effect=AssertionError(
                "append_related_delta must not run for a recorded round"
            ),
        ):
            replay = self.service.apply_retrieval_p_links(
                qid,
                [(a, b)],
                actor=self.actor,
                source="co_retrieval",
                query_round_id=round_id,
            )
        self.assertEqual(replay["deduped"], 1)
        self.assertEqual(replay["links_created"], 0)
        self.assertEqual(replay["links_strengthened"], 0)
        self.assertAlmostEqual(self._p(a, b), 0.05, places=9)
        self.assertEqual(len(self._p_events(a, b)), 1)

    def test_failed_p_write_does_not_poison_round_cache(self):
        a = self._save("失败缓存节点甲")
        b = self._save("失败缓存节点乙")
        original = self.engine.edges.apply_retrieval_p_link
        calls = {"count": 0}

        def flaky(*args, **kwargs):
            calls["count"] += 1
            if calls["count"] == 1:
                raise RuntimeError("injected P append failure")
            return original(*args, **kwargs)

        with mock.patch.object(
            self.engine.edges, "apply_retrieval_p_link", side_effect=flaky
        ):
            with self.assertRaises(RuntimeError):
                self.service.apply_retrieval_p_links(
                    "q-fail",
                    [(a, b)],
                    actor=self.actor,
                    source="co_retrieval",
                    query_round_id="r-fail",
                    operation_id="op:fail-1",
                )
            self.assertEqual(
                self.service._p_rounds.get(("q-fail", "r-fail"), set()), set()
            )
            self.assertEqual(
                [
                    event
                    for event in self.engine.ledger.read_events(view="all")
                    if event.kind == "related_delta"
                ],
                [],
            )
            retried = self.service.apply_retrieval_p_links(
                "q-fail",
                [(a, b)],
                actor=self.actor,
                source="co_retrieval",
                query_round_id="r-fail",
                operation_id="op:fail-2",
            )
            self.assertEqual(retried["deduped"], 0)
            self.assertEqual(
                retried["links_created"] + retried["links_strengthened"], 1
            )
            self.assertAlmostEqual(self._p(a, b), 0.05, places=9)
            self.assertEqual(len(self._p_events(a, b)), 1)
            replay = self.service.apply_retrieval_p_links(
                "q-fail",
                [(a, b)],
                actor=self.actor,
                source="co_retrieval",
                query_round_id="r-fail",
                operation_id="op:fail-3",
            )
            self.assertEqual(replay["deduped"], 1)
            self.assertAlmostEqual(self._p(a, b), 0.05, places=9)

    def test_multi_pair_partial_failure_retry_completes_each_pair_exactly_once(self):
        a = self._save("部分失败中心")
        b = self._save("部分失败乙")
        c = self._save("部分失败丙")
        d = self._save("部分失败丁")
        original = self.engine.edges.apply_retrieval_p_link
        calls = {"count": 0}

        def flaky(*args, **kwargs):
            calls["count"] += 1
            if calls["count"] == 2:
                raise RuntimeError("injected second-pair P append failure")
            return original(*args, **kwargs)

        pairs = [(a, b), (a, c), (a, d)]
        with mock.patch.object(
            self.engine.edges, "apply_retrieval_p_link", side_effect=flaky
        ):
            with self.assertRaises(RuntimeError):
                self.service.apply_retrieval_p_links(
                    "q-partial",
                    pairs,
                    actor=self.actor,
                    source="co_retrieval",
                    query_round_id="r-partial",
                )
            self.assertEqual(
                self.service._p_rounds.get(("q-partial", "r-partial"), set()),
                {tuple(sorted(pairs[0]))},
            )
            retried = self.service.apply_retrieval_p_links(
                "q-partial",
                pairs,
                actor=self.actor,
                source="co_retrieval",
                query_round_id="r-partial",
            )
        self.assertEqual(retried["deduped"], 1)
        self.assertEqual(
            retried["links_created"] + retried["links_strengthened"], 2
        )
        self.assertEqual(retried["noops"], 0)
        for other in (b, c, d):
            self.assertAlmostEqual(self._p(a, other), 0.05, places=9)
            self.assertEqual(len(self._p_events(a, other)), 1)

    def test_same_pair_cumulative_cap_noop_is_cached_and_u_a_unchanged(self):
        a = self._save("封顶缓存节点甲")
        b = self._save("封顶缓存节点乙")
        canonical = (a, b) if a < b else (b, a)
        for index in range(6):
            result = self.service.apply_retrieval_p_links(
                "q-cap",
                [(a, b)],
                actor=self.actor,
                source="co_retrieval",
                query_round_id=f"r-cap-{index}",
                operation_id=f"op:cap-{index}",
            )
            self.assertEqual(
                result["links_created"] + result["links_strengthened"], 1
            )
        self.assertAlmostEqual(self._p(a, b), 0.30, places=9)
        self.assertEqual(len(self._p_events(a, b)), 6)

        at_cap = self.service.apply_retrieval_p_links(
            "q-cap",
            [(a, b)],
            actor=self.actor,
            source="co_retrieval",
            query_round_id="r-cap-6",
            operation_id="op:cap-6",
        )
        self.assertEqual(at_cap["noops"], 1)
        self.assertEqual(
            at_cap["links_created"] + at_cap["links_strengthened"], 0
        )
        self.assertIn(
            canonical, self.service._p_rounds[("q-cap", "r-cap-6")]
        )
        self.assertAlmostEqual(self._p(a, b), 0.30, places=9)
        replay = self.service.apply_retrieval_p_links(
            "q-cap",
            [(a, b)],
            actor=self.actor,
            source="co_retrieval",
            query_round_id="r-cap-6",
            operation_id="op:cap-7",
        )
        self.assertEqual(replay["deduped"], 1)
        self.assertEqual(replay["noops"], 0)
        self.assertAlmostEqual(self._p(a, b), 0.30, places=9)
        snapshot = self._snapshot(a, b)
        self.assertEqual(snapshot.u, 0.0)
        self.assertEqual(snapshot.a, 0.0)
        self.assertEqual(len(self._p_events(a, b)), 6)
        self.assertEqual(len(self.engine.edges.list(edge_type="related")), 1)


if __name__ == "__main__":
    unittest.main()
