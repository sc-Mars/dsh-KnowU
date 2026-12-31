"""v5.1 T-1832 seed gathering: parallel routes, isolation, dedupe, limits (5698)."""

from __future__ import annotations

import json
import tempfile
import threading
import time
import unittest
from pathlib import Path

from m1_memory_core.retrieval.seeds import (
    ROUTE_THREAD_PREFIX,
    ROUTE_WORKER_LIMIT,
    SeedCollector,
    SeedHit,
    SeedRouteUnavailable,
    SeedSettings,
    gather_seeds,
    outstanding_route_workers,
    seed_settings_from_parameters,
)
from m2_memory_policy.parameters import ParameterStore
from tests.m1_memory_core import retrieval_test_support as support


def route_threads() -> list[str]:
    return [
        thread.name
        for thread in threading.enumerate()
        if thread.name.startswith(ROUTE_THREAD_PREFIX)
    ]


def wait_route_workers_gone(timeout: float = 3.0) -> list[str]:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if not route_threads() and outstanding_route_workers() == 0:
            return []
        time.sleep(0.01)
    return route_threads()


def settings(**overrides) -> SeedSettings:
    values = {
        "keyword_enabled": True,
        "semantic_enabled": True,
        "keyword_timeout_ms": 1000,
        "semantic_timeout_ms": 2000,
        "candidate_top_k": 30,
    }
    values.update(overrides)
    return SeedSettings(**values)


class SeedSettingsTests(unittest.TestCase):
    def test_defaults_and_overrides_come_from_parameter_store(self) -> None:
        store = ParameterStore()
        loaded = seed_settings_from_parameters(store)
        self.assertTrue(loaded.keyword_enabled)
        self.assertTrue(loaded.semantic_enabled)
        self.assertEqual(loaded.keyword_timeout_ms, 1000)
        self.assertEqual(loaded.semantic_timeout_ms, 2000)
        self.assertEqual(loaded.candidate_top_k, 30)
        store.close()

        root = Path(tempfile.mkdtemp(prefix="knowu-seed-params-"))
        self.addCleanup(lambda: __import__("shutil").rmtree(root, True))
        path = root / "overrides.json"
        path.write_text(
            json.dumps(
                {
                    "schema_version": 1,
                    "overrides": {
                        "search.keyword.enabled": False,
                        "search.semantic.enabled": False,
                        "search.keyword.timeout_ms": 111,
                        "search.semantic.query_timeout_ms": 222,
                        "search.candidate.top_k": 7,
                        "search.result.top_k": 5,
                    },
                }
            ),
            encoding="utf-8",
        )
        store2 = ParameterStore(path)
        try:
            changed = seed_settings_from_parameters(store2)
        finally:
            store2.close()
        self.assertFalse(changed.keyword_enabled)
        self.assertFalse(changed.semantic_enabled)
        self.assertEqual(changed.keyword_timeout_ms, 111)
        self.assertEqual(changed.semantic_timeout_ms, 222)
        self.assertEqual(changed.candidate_top_k, 7)

    def test_invalid_settings_are_rejected(self) -> None:
        with self.assertRaises(ValueError):
            settings(candidate_top_k=0)
        with self.assertRaises(ValueError):
            settings(keyword_timeout_ms=0)
        with self.assertRaises(ValueError):
            settings(keyword_enabled="yes")  # type: ignore[arg-type]


class SeedGatherTests(unittest.TestCase):
    def tearDown(self) -> None:
        # Every test releases its gates; make sure no daemon worker survives.
        leftover = wait_route_workers_gone()
        self.assertEqual(leftover, [], f"seed worker threads leaked: {leftover}")

    def test_parallel_routes_are_concurrent_and_dedupe_keep_all_sources(self) -> None:
        def slow(value):
            def callback(_query):
                time.sleep(0.15)
                return value

            return callback

        keyword = slow(
            [SeedHit("a", 2.0, ("title",)), SeedHit("b", 1.0, ("body",))]
        )
        semantic = slow([SeedHit("a", 0.8), SeedHit("c", 0.7)])
        alias = slow(
            [SeedHit("a", 0.0, ("title",)), SeedHit("c", 0.0, ("title",))]
        )
        started = time.monotonic()
        result = gather_seeds(
            "q", settings=settings(), keyword=keyword, semantic=semantic, alias=alias
        )
        elapsed = time.monotonic() - started
        # Serial would take >= 0.45s; parallel waits for the slowest route only.
        self.assertLess(elapsed, 0.40, f"routes did not run in parallel: {elapsed}")

        self.assertEqual([item["node_id"] for item in result["seeds"]], ["a", "c", "b"])
        seeds = {item["node_id"]: item for item in result["seeds"]}
        self.assertEqual(seeds["a"]["sources"], ["keyword", "semantic", "alias"])
        self.assertEqual(seeds["a"]["fields"], ["title"])
        self.assertEqual(
            seeds["a"]["route_scores"],
            {"keyword": 1.0, "semantic": 0.8, "alias": 1.0},
        )
        self.assertAlmostEqual(seeds["a"]["score"], 1.0)
        self.assertEqual(seeds["c"]["sources"], ["semantic", "alias"])
        self.assertEqual(seeds["b"]["sources"], ["keyword"])
        self.assertEqual(seeds["b"]["fields"], ["body"])
        self.assertAlmostEqual(seeds["b"]["score"], 0.5)
        self.assertEqual(result["seed_scores"]["b"], 0.5)
        self.assertFalse(result["degraded"])
        self.assertEqual(result["degraded_routes"], [])
        self.assertEqual(result["total_candidates_before_truncate"], 3)
        for name in ("keyword", "semantic", "alias"):
            self.assertEqual(result["routes"][name]["status"], "ok")
            self.assertFalse(result["routes"][name]["degraded"])

    def test_single_route_timeout_is_degraded_empty_and_does_not_block_others(self) -> None:
        gate = threading.Event()
        self.addCleanup(gate.set)

        def blocked(_query):
            gate.wait(5.0)
            return [SeedHit("late", 1.0)]

        quick = lambda _q: [SeedHit("sem", 0.9)]  # noqa: E731
        alias = lambda _q: [SeedHit("alias", 0.0, ("title",))]  # noqa: E731
        started = time.monotonic()
        result = gather_seeds(
            "q",
            settings=settings(keyword_timeout_ms=40, semantic_timeout_ms=1000),
            keyword=blocked,
            semantic=quick,
            alias=alias,
        )
        elapsed = time.monotonic() - started
        self.assertLess(elapsed, 0.5, "timeout must not wait for the slow route")
        self.assertEqual(result["routes"]["keyword"]["status"], "timeout")
        self.assertTrue(result["routes"]["keyword"]["degraded"])
        self.assertEqual(result["routes"]["keyword"]["count"], 0)
        self.assertEqual(result["routes"]["semantic"]["status"], "ok")
        self.assertEqual(result["routes"]["alias"]["status"], "ok")
        self.assertTrue(result["degraded"])
        self.assertEqual(result["degraded_routes"], ["keyword"])
        self.assertEqual(
            {item["node_id"] for item in result["seeds"]}, {"sem", "alias"}
        )
        self.assertNotIn("late", result["seed_scores"])
        gate.set()
        self.assertEqual(wait_route_workers_gone(), [])

    def test_route_exception_and_unavailable_are_isolated(self) -> None:
        def boom(_query):
            raise RuntimeError("semantic index exploded")

        def unavailable(_query):
            raise SeedRouteUnavailable("embedding_not_ready")

        result = gather_seeds(
            "q",
            settings=settings(),
            keyword=lambda _q: [SeedHit("k", 1.0, ("title",))],
            semantic=boom,
            alias=unavailable,
        )
        self.assertEqual([item["node_id"] for item in result["seeds"]], ["k"])
        self.assertEqual(result["routes"]["keyword"]["status"], "ok")
        self.assertEqual(result["routes"]["semantic"]["status"], "error")
        self.assertIn("RuntimeError", result["routes"]["semantic"]["error"])
        self.assertEqual(result["routes"]["alias"]["status"], "unavailable")
        self.assertEqual(result["routes"]["alias"]["error"], "embedding_not_ready")
        self.assertEqual(result["degraded_routes"], ["semantic", "alias"])
        self.assertTrue(result["degraded"])

    def test_missing_callback_unavailable_but_disabled_routes_are_not_degraded(self) -> None:
        result = gather_seeds(
            "q",
            settings=settings(keyword_enabled=True, semantic_enabled=True),
            keyword=lambda _q: [SeedHit("k", 1.0)],
        )
        self.assertEqual(result["routes"]["semantic"]["status"], "unavailable")
        self.assertTrue(result["routes"]["semantic"]["degraded"])
        self.assertTrue(result["routes"]["alias"]["degraded"])
        self.assertEqual(result["degraded_routes"], ["semantic", "alias"])

        called: list[str] = []

        def should_not_run(name):
            def callback(_query):
                called.append(name)
                return [SeedHit("x", 1.0)]

            return callback

        stopped = gather_seeds(
            "q",
            settings=settings(keyword_enabled=False, semantic_enabled=False),
            keyword=should_not_run("keyword"),
            semantic=should_not_run("semantic"),
            alias=should_not_run("alias"),
        )
        self.assertEqual(called, [])
        self.assertEqual(stopped["seeds"], [])
        self.assertEqual(stopped["degraded_routes"], [])
        self.assertFalse(stopped["degraded"])
        for name in ("keyword", "semantic", "alias"):
            self.assertEqual(stopped["routes"][name]["status"], "disabled")
            self.assertFalse(stopped["routes"][name]["enabled"])

    def test_keyword_and_alias_hit_same_node_keeps_single_seed_with_both_sources(self) -> None:
        result = gather_seeds(
            "q",
            settings=settings(semantic_enabled=False),
            keyword=lambda _q: [
                SeedHit("n1", 5.0, ("title", "body")),
                SeedHit("n2", 3.0, ("body",)),
            ],
            alias=lambda _q: [SeedHit("n1", 0.0, ("title",))],
        )
        self.assertEqual(len(result["seeds"]), 2)
        first = result["seeds"][0]
        self.assertEqual(first["node_id"], "n1")
        self.assertEqual(first["sources"], ["keyword", "alias"])
        self.assertEqual(first["fields"], ["title", "body"])
        self.assertEqual(first["route_scores"], {"keyword": 1.0, "alias": 1.0})
        self.assertEqual(result["seed_scores"]["n2"], 3.0 / 5.0)
        self.assertEqual(result["routes"]["keyword"]["count"], 2)
        self.assertEqual(result["routes"]["alias"]["count"], 1)
        self.assertEqual(result["degraded_routes"], [])

    def test_top_k_truncates_routes_and_final_seeds(self) -> None:
        hits = [SeedHit(f"n{i}", float(10 - i), ("title",)) for i in range(6)]

        small = gather_seeds(
            "q",
            settings=settings(candidate_top_k=2, semantic_enabled=False, keyword_enabled=True),
            keyword=lambda _q: hits,
        )
        self.assertEqual([item["node_id"] for item in small["seeds"]], ["n0", "n1"])
        self.assertTrue(small["truncated"])
        self.assertTrue(small["routes"]["keyword"]["truncated"])
        self.assertEqual(small["routes"]["keyword"]["count"], 2)
        # Per-route top_k already cut the keyword route to 2 of its 6 hits, so
        # the merged pool before the final top_k cut has 2 distinct nodes.
        self.assertEqual(small["total_candidates_before_truncate"], 2)

        larger = gather_seeds(
            "q",
            settings=settings(candidate_top_k=4, semantic_enabled=False, keyword_enabled=True),
            keyword=lambda _q: hits,
        )
        self.assertEqual(len(larger["seeds"]), 4)
        self.assertEqual(larger["total_candidates_before_truncate"], 4)
        self.assertTrue(larger["truncated"])

        same = gather_seeds(
            "q",
            settings=settings(candidate_top_k=6, semantic_enabled=False, keyword_enabled=True),
            keyword=lambda _q: hits,
        )
        self.assertEqual(len(same["seeds"]), 6)
        self.assertFalse(same["truncated"])
        self.assertFalse(same["routes"]["keyword"]["truncated"])

    def test_timeout_setting_changes_the_trigger_point(self) -> None:
        gate = threading.Event()
        self.addCleanup(gate.set)

        def callback(_query):
            gate.wait(0.5)
            return [SeedHit("slow", 1.0)]

        timed_out = gather_seeds(
            "q",
            settings=settings(
                keyword_timeout_ms=30,
                semantic_enabled=False,
                candidate_top_k=5,
            ),
            keyword=callback,
        )
        self.assertEqual(timed_out["routes"]["keyword"]["status"], "timeout")
        self.assertEqual(timed_out["seeds"], [])

        gate.clear()
        ok = gather_seeds(
            "q",
            settings=settings(
                keyword_timeout_ms=1000,
                semantic_enabled=False,
                candidate_top_k=5,
            ),
            keyword=callback,
        )
        self.assertEqual(ok["routes"]["keyword"]["status"], "ok")
        self.assertEqual([item["node_id"] for item in ok["seeds"]], ["slow"])
        gate.set()
        self.assertEqual(wait_route_workers_gone(), [])

    def test_workers_are_bounded_per_call_and_globally(self) -> None:
        gate = threading.Event()
        self.addCleanup(gate.set)

        def blocked(_query):
            gate.wait(5.0)
            return [SeedHit("late", 1.0)]

        def quick_timeout():
            return gather_seeds(
                "q",
                settings=settings(keyword_timeout_ms=25, semantic_timeout_ms=25),
                keyword=blocked,
                semantic=blocked,
                alias=blocked,
            )

        first = quick_timeout()
        for name in ("keyword", "semantic", "alias"):
            self.assertEqual(first["routes"][name]["status"], "timeout")
        # Exactly one daemon worker per active route for the first call.
        self.assertEqual(outstanding_route_workers(), 3)
        self.assertLessEqual(len(route_threads()), 3)
        for _thread in threading.enumerate():
            if _thread.name.startswith(ROUTE_THREAD_PREFIX):
                self.assertTrue(_thread.daemon)

        # Fill the global safety cap: 12 outstanding workers total.
        calls = [first]
        while outstanding_route_workers() + 3 <= ROUTE_WORKER_LIMIT:
            calls.append(quick_timeout())
        self.assertEqual(outstanding_route_workers(), ROUTE_WORKER_LIMIT)
        saturated = quick_timeout()
        for name in ("keyword", "semantic", "alias"):
            result = saturated["routes"][name]
            self.assertEqual(result["status"], "unavailable")
            self.assertEqual(result["error"], "route_worker_limit")
            self.assertTrue(result["degraded"])
        self.assertTrue(saturated["degraded"])
        self.assertEqual(outstanding_route_workers(), ROUTE_WORKER_LIMIT)
        self.assertLessEqual(len(route_threads()), ROUTE_WORKER_LIMIT)

        gate.set()
        self.assertEqual(wait_route_workers_gone(), [])
        self.assertEqual(outstanding_route_workers(), 0)
        self.assertEqual(route_threads(), [])

    def test_normalization_accepts_mappings_objects_and_tuples(self) -> None:
        class Hit:
            def __init__(self, node_id, raw_score, hit_sources):
                self.node_id = node_id
                self.raw_score = raw_score
                self.hit_sources = hit_sources

        result = gather_seeds(
            "q",
            settings=settings(semantic_enabled=False),
            keyword=lambda _q: [
                {"node_id": "m", "raw_score": 2.0, "hit_sources": ["title"]},
                ("t", 1.0, ["body"]),
                Hit("o", 0.5, ("reference_text",)),
                None,
                {"node_id": "", "score": 1.0},
                {"node_id": "neg", "score": -1.0},
            ],
            alias=lambda _q: [("m", 0.0, ("title",)), ("bad", float("nan"))],
        )
        by_id = {item["node_id"]: item for item in result["seeds"]}
        self.assertEqual(set(by_id), {"m", "t", "o"})
        self.assertEqual(by_id["m"]["sources"], ["keyword", "alias"])
        self.assertEqual(by_id["t"]["score"], 0.5)
        self.assertEqual(by_id["o"]["fields"], ["reference_text"])
        self.assertNotIn("neg", by_id)
        self.assertNotIn("bad", by_id)


class SeedCollectorTests(unittest.TestCase):
    def test_collector_uses_existing_keyword_alias_and_degrades_without_model(self) -> None:
        stack = support.make_stack(self, overrides={"search.semantic.enabled": True})
        support.make_node(
            stack.engine,
            title="Alpha Note",
            body="alpha body text",
            node_id="n-alpha",
            scene_id=stack.scene_id,
        )
        support.make_node(
            stack.engine,
            title="Gamma-2",
            body="unrelated words",
            node_id="n-gamma",
            scene_id=stack.scene_id,
        )
        # The normal retrieval path rebuilds the derived FTS cache.
        stack.service.query(stack.scene_id, "alpha")
        collector = SeedCollector(stack.engine, stack.settings, embedder=None)

        alpha = collector.gather("alpha")
        self.assertEqual(
            [(item["node_id"], item["sources"]) for item in alpha["seeds"]],
            [("n-alpha", ["keyword"])],
        )
        self.assertEqual(alpha["seeds"][0]["fields"], ["title", "body"])
        self.assertEqual(alpha["routes"]["keyword"]["status"], "ok")
        self.assertEqual(alpha["routes"]["alias"]["status"], "ok")
        self.assertEqual(alpha["routes"]["semantic"]["status"], "unavailable")
        self.assertEqual(alpha["degraded_routes"], ["semantic"])

        alias_only = collector.gather("gamma2")
        self.assertEqual(
            [(item["node_id"], item["sources"]) for item in alias_only["seeds"]],
            [("n-gamma", ["alias"])],
        )
        self.assertEqual(alias_only["seeds"][0]["fields"], ["title"])


if __name__ == "__main__":
    unittest.main()
