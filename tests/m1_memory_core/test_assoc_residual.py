"""v5.1.2 E1 (T-1860): assoc.residual additive contract and query pass-through.

``residual`` is numeric only when the final result is L0 produced by B, and is
then exactly that run's ``run_damping`` last-round ``max_delta``.  Every
A/seed/disabled/not-converged/timeout/degraded path (including B that ran and
then fell through to A) reports ``None``; a B mid-flight value must never be
presented as the final residual.
"""

from __future__ import annotations

import unittest
from dataclasses import replace

from m1_memory_core.retrieval.assoc import (
    Adjacency,
    Arc,
    AssocConfig,
    RelatedExpansionAdapter,
    build_adjacency,
    config_from_parameters,
    run_assoc_cascade,
    run_damping,
)
from m1_memory_core.retrieval.service import RetrievalService
from m4_channels_hosts.engine.retrieval_view import RetrievalView
from m2_memory_policy.parameters import ParameterStore
from tests.m1_memory_core import retrieval_test_support as support
from tests.m1_memory_core.storage_test_support import (
    context,
    observation_evidence,
    user_actor,
)


def default_config() -> AssocConfig:
    store = ParameterStore()
    try:
        return config_from_parameters(store)
    finally:
        store.close()


def two_cycle_graph() -> dict:
    return {
        "s": [("a", 1.0, "related")],
        "a": [("s", 1.0, "related")],
    }


CYCLE_ADJ = {
    "s": [("a", 1.0, "related"), ("b", 1.0, "related")],
    "a": [("s", 1.0, "related"), ("c", 0.8, "related")],
    "b": [("s", 1.0, "related")],
    "c": [("a", 0.8, "related")],
}

TWO_CYCLES = {
    "s": [("a", 1.0, "related"), ("c", 1.0, "related")],
    "a": [("b", 0.9, "related"), ("s", 1.0, "related")],
    "b": [("s", 0.7, "related"), ("a", 0.9, "related")],
    "c": [("d", 0.8, "related"), ("s", 1.0, "related")],
    "d": [("c", 0.8, "related"), ("e", 0.6, "related")],
    "e": [("d", 0.6, "related"), ("b", 0.4, "related")],
}


def ring_graph(n: int) -> dict:
    graph: dict = {}
    for index in range(n):
        a, b = f"n{index:03d}", f"n{(index + 1) % n:03d}"
        graph.setdefault(a, []).append((b, 1.0, "related"))
        graph.setdefault(b, []).append((a, 1.0, "related"))
    return graph


class ScriptedClock:
    """Deterministic monotonic clock: pops scripted values, then default."""

    def __init__(self, values=(), default: float = 0.0) -> None:
        self.values = list(values)
        self.default = float(default)
        self.calls: list[float] = []

    def __call__(self) -> float:
        value = self.values.pop(0) if self.values else self.default
        self.calls.append(value)
        return value


class ResidualNumericTests(unittest.TestCase):
    """A4: only final L0/method=B carries a numeric residual."""

    def test_l0_b_residual_equals_run_damping_last_max_delta(self) -> None:
        config = default_config()
        self.assertEqual(config.max_iters, 64)
        fixtures = {
            "2cycle": (two_cycle_graph(), "s"),
            "ring8": (ring_graph(8), "n000"),
            "CYCLE_ADJ": (CYCLE_ADJ, "s"),
            "TWO_CYCLES": (TWO_CYCLES, "s"),
        }
        for name, (graph, seed) in fixtures.items():
            with self.subTest(graph=name):
                direct = run_damping(
                    {seed: 1.0}, graph, config
                )
                self.assertTrue(direct["converged"], name)
                self.assertEqual(direct["stop_reason"], "converged", name)
                result = run_assoc_cascade({seed: 1.0}, graph, config)
                assoc = result["assoc"]
                self.assertEqual(result["degraded_level"], "L0", name)
                self.assertEqual(assoc["method"], "B", name)
                self.assertEqual(assoc["reason"], "b_converged", name)
                self.assertEqual(assoc["iterations"], direct["iterations"], name)
                self.assertIsInstance(assoc["residual"], float, name)
                # Same run, same last-round max_delta (not an approximation).
                self.assertEqual(assoc["residual"], direct["max_delta"], name)
                self.assertLess(assoc["residual"], config.epsilon, name)

    def test_forced_B_that_converges_reports_residual(self) -> None:
        config = default_config()
        graph = two_cycle_graph()
        direct = run_damping({"s": 1.0}, graph, config)
        result = run_assoc_cascade({"s": 1.0}, graph, config, mode="B")
        self.assertEqual(result["degraded_level"], "L0")
        self.assertEqual(result["assoc"]["method"], "B")
        self.assertEqual(result["assoc"]["residual"], direct["max_delta"])
        self.assertIsInstance(result["assoc"]["residual"], float)

    def test_all_non_l0_b_paths_report_null_residual(self) -> None:
        config = default_config()
        graph = CYCLE_ADJ
        cases: list[tuple[str, dict, dict]] = []

        # Forced A / A-shrink / seeds-only, disabled, no seeds, no graph.
        cases.append((
            "forced_L1",
            run_assoc_cascade({"s": 1.0}, graph, config, mode="L1"),
            {"level": "L1", "method": "A"},
        ))
        cases.append((
            "forced_L2",
            run_assoc_cascade({"s": 1.0}, graph, config, mode="L2"),
            {"level": "L2", "method": "A-shrink"},
        ))
        cases.append((
            "forced_L3",
            run_assoc_cascade({"s": 1.0}, graph, config, mode="L3"),
            {"level": "L3", "method": "seed-only"},
        ))
        cases.append((
            "forced_seed",
            run_assoc_cascade({"s": 1.0}, graph, config, mode="seed"),
            {"level": "L3", "method": "seed-only"},
        ))
        cases.append((
            "disabled",
            run_assoc_cascade(
                {"s": 1.0}, graph, replace(config, related_enabled=False)
            ),
            {"level": "L0", "method": "disabled"},
        ))
        cases.append((
            "no_seeds",
            run_assoc_cascade(
                {}, graph, config,
                adjacency_factory=lambda: (_ for _ in ()).throw(
                    AssertionError("graph must not be built for no seeds")
                ),
            ),
            {"level": "L3", "method": "seed-only"},
        ))
        cases.append((
            "no_adjacency",
            run_assoc_cascade({"s": 1.0}, None, config),
            {"level": "L3", "method": "seed-only"},
        ))
        # B ran but did not converge within an explicit small cap -> A (L1).
        cases.append((
            "b_not_converged",
            run_assoc_cascade(
                {"s": 1.0}, graph, replace(config, max_iters=2)
            ),
            {"level": "L1", "method": "A"},
        ))
        # B refused over max_nodes -> A (L1).
        large_nodes = ("s", "a") + tuple(f"n{i:03d}" for i in range(100))
        refused_adjacency = Adjacency(
            neighbors={
                "s": (Arc("a", 0.5, "related", "related"),),
                "a": (Arc("s", 0.5, "related", "related"),),
            },
            nodes=large_nodes,
            edge_count=2,
        )
        refused = run_assoc_cascade(
            {"s": 1.0}, refused_adjacency, replace(config, max_nodes=100)
        )
        cases.append((
            "b_refused_max_nodes",
            refused,
            {"level": "L1", "method": "A"},
        ))
        # B timed out after 20 rounds -> fresh A slice -> L1/method A.
        # Cascade with an adjacency sentinel: 1 started_at, 1 total check,
        # 1 b_start, 1 B now, 20 iteration checks at 0.0, then 0.2 -> timeout.
        timeout_clock = ScriptedClock([0.0] * 24 + [0.2] * 6, default=0.2)
        b_timeout = run_assoc_cascade(
            {"s": 1.0}, graph, config, clock=timeout_clock
        )
        self.assertEqual(b_timeout["assoc"]["reason"], "b_timeout")
        self.assertEqual(b_timeout["assoc"]["budgets"]["b_used_ms"], 200.0)
        cases.append((
            "b_timeout_then_a",
            b_timeout,
            {"level": "L1", "method": "A", "reason": "b_timeout"},
        ))
        # Graph build failure -> L3 seeds only.
        cases.append((
            "graph_build_failure",
            run_assoc_cascade(
                {"s": 1.0}, None, config,
                adjacency_factory=lambda: (_ for _ in ()).throw(
                    RuntimeError("edges unavailable")
                ),
            ),
            {"level": "L3", "method": "seed-only"},
        ))
        # Total budget already exhausted after reading started_at -> L3.
        exhausted = ScriptedClock([0.0, 0.31], default=0.31)
        budget_exhausted = run_assoc_cascade(
            {"s": 1.0}, graph, config, clock=exhausted
        )
        self.assertEqual(budget_exhausted["assoc"]["reason"], "budget_exhausted")
        cases.append((
            "budget_exhausted_before_b",
            budget_exhausted,
            {"level": "L3", "method": "seed-only"},
        ))

        for name, result, expected in cases:
            with self.subTest(case=name):
                assoc = result["assoc"]
                self.assertEqual(
                    result["degraded_level"], expected["level"], name
                )
                self.assertEqual(assoc["method"], expected["method"], name)
                if "reason" in expected:
                    self.assertEqual(assoc["reason"], expected["reason"], name)
                self.assertIn("residual", assoc, name)
                self.assertIsNone(assoc["residual"], name)

    def test_residual_key_is_present_with_same_schema_for_all_levels(self) -> None:
        config = default_config()
        results = {
            "L0": run_assoc_cascade(
                {"s": 1.0}, CYCLE_ADJ, config
            ),
            "L1": run_assoc_cascade(
                {"s": 1.0}, CYCLE_ADJ, config, mode="L1"
            ),
            "L2": run_assoc_cascade(
                {"s": 1.0}, CYCLE_ADJ, config, mode="L2"
            ),
            "L3": run_assoc_cascade(
                {"s": 1.0}, CYCLE_ADJ, config, mode="L3"
            ),
        }
        reference_keys = set(results["L0"]["assoc"])
        for level, result in results.items():
            self.assertEqual(set(result["assoc"]), reference_keys, level)
            self.assertIn("residual", result["assoc"], level)
        self.assertIsInstance(results["L0"]["assoc"]["residual"], float)
        for level in ("L1", "L2", "L3"):
            self.assertIsNone(results[level]["assoc"]["residual"], level)

    def test_adapter_emergency_fallbacks_report_null_residual(self) -> None:
        class BrokenParameters:
            def get(self, key):
                raise RuntimeError("parameters unavailable")

        adapter = RelatedExpansionAdapter(object(), parameters=BrokenParameters())
        result = adapter.propagate(
            query="x",
            seeds={"s": 1.0},
            graph_nodes=[],
            anchor_exclusion_enabled=True,
            query_id="qid-broken",
        )
        self.assertEqual(result["degraded_level"], "L3")
        self.assertEqual(result["assoc"]["method"], "seed-only")
        self.assertIn("residual", result["assoc"])
        self.assertIsNone(result["assoc"]["residual"])


class QueryResidualTests(unittest.TestCase):
    """A4: query_memory's retrieval.assoc carries the same residual contract."""

    def _make_query_fixture(self, *, max_iters=None, related_enabled=None, clock=None):
        overrides = {"search.semantic.enabled": False}
        stack = support.make_stack(self, overrides=overrides)
        engine = stack.engine
        actor = user_actor()
        scene_id = stack.scene_id

        seed = support.make_node(
            engine,
            title="Seed",
            body="RESIDKW seed body",
            node_id="seed-node",
            scene_id=scene_id,
        )
        related = support.make_node(
            engine,
            title="Related",
            body="related body",
            node_id="related-node",
            scene_id=scene_id,
        )

        def ctx(tag):
            return context(engine, f"op:e1-residual:{tag}", actor)

        edge = engine.edges.get_or_create_related(
            seed.id, related.id, actor, ctx("rel")
        )
        engine.edges.append_related_delta(
            edge.id,
            "U",
            "+",
            0.6,
            observation_evidence("rel-u"),
            actor,
            engine.edge_params,
            ctx("rel-u"),
        )
        config = default_config()
        changes = {}
        if max_iters is not None:
            changes["max_iters"] = max_iters
        if related_enabled is not None:
            changes["related_enabled"] = related_enabled
        if changes:
            config = replace(config, **changes)
        port = RelatedExpansionAdapter(engine, config=config, clock=clock)
        service = RetrievalService(
            engine,
            stack.settings,
            clock=stack.clock,
            related_port=port,
        )
        return stack, engine, service, seed, related

    def test_query_assoc_residual_equals_actual_run_damping_max_delta(self) -> None:
        stack, engine, service, seed, related = self._make_query_fixture()
        result = service.query(stack.scene_id, "RESIDKW")
        retrieval = result["retrieval"]
        self.assertEqual(retrieval["degraded_level"], "L0")
        assoc = retrieval["assoc"]
        self.assertEqual(assoc["level"], "L0")
        self.assertEqual(assoc["method"], "B")
        self.assertEqual(assoc["reason"], "b_converged")
        self.assertTrue(assoc["converged"])
        self.assertEqual(assoc["stop_reason"], "converged")
        self.assertGreater(assoc["iterations"], 0)
        self.assertLessEqual(assoc["iterations"], 64)
        self.assertIsInstance(assoc["residual"], float)
        self.assertLess(assoc["residual"], 1e-4)
        self.assertIsInstance(result["retrieval"]["assoc"], dict)

        # Re-run the actual B on the same graph/seeds/config the query used.
        config = AssocConfig(**assoc["config"])
        edges = list(
            engine.edges.list(edge_type="related", status="active")
        ) + list(
            engine.edges.list(edge_type="structural", status="active")
        )
        weights = {
            edge.id: engine.edges.get_snapshot(edge.id).weight for edge in edges
        }
        adjacency = build_adjacency(edges, config, related_weights=weights)
        expected = run_damping(assoc["seeds"], adjacency, config)
        self.assertTrue(expected["converged"])
        self.assertEqual(expected["iterations"], assoc["iterations"])
        self.assertEqual(assoc["residual"], expected["max_delta"])
        # The related candidate actually travelled through the graph.
        self.assertIn(related.id, assoc["energies"])

    def test_query_l1_after_b_not_converged_has_null_residual(self) -> None:
        stack, _engine, service, _seed, _related = self._make_query_fixture(
            max_iters=2
        )
        result = service.query(stack.scene_id, "RESIDKW")
        retrieval = result["retrieval"]
        assoc = retrieval["assoc"]
        self.assertEqual(retrieval["degraded_level"], "L1")
        self.assertEqual(assoc["level"], "L1")
        self.assertEqual(assoc["method"], "A")
        self.assertEqual(assoc["reason"], "b_not_converged")
        self.assertIn("residual", assoc)
        self.assertIsNone(assoc["residual"])

    def test_query_b_timeout_then_a_has_null_residual(self) -> None:
        # With an adjacency_factory the cascade spends 2 extra clock ticks
        # (build start/end) before B: 26 zeros then 0.2 -> B timeout at the
        # 21st check after 20 iterations, then A runs in its fresh slice.
        clock = ScriptedClock([0.0] * 26 + [0.2] * 8, default=0.2)
        stack, _engine, service, _seed, _related = self._make_query_fixture(
            clock=clock
        )
        result = service.query(stack.scene_id, "RESIDKW")
        retrieval = result["retrieval"]
        assoc = retrieval["assoc"]
        self.assertEqual(retrieval["degraded_level"], "L1")
        self.assertEqual(assoc["level"], "L1")
        self.assertEqual(assoc["method"], "A")
        self.assertEqual(assoc["reason"], "b_timeout")
        self.assertEqual(assoc["budgets"]["b_used_ms"], 200.0)
        self.assertIn("residual", assoc)
        self.assertIsNone(assoc["residual"])

    def test_query_disabled_has_null_residual(self) -> None:
        stack, _engine, service, _seed, _related = self._make_query_fixture(
            related_enabled=False
        )
        result = service.query(stack.scene_id, "RESIDKW")
        retrieval = result["retrieval"]
        assoc = retrieval["assoc"]
        self.assertEqual(assoc["method"], "disabled")
        self.assertIn("residual", assoc)
        self.assertIsNone(assoc["residual"])

    def test_query_without_seeds_never_reports_a_numeric_residual(self) -> None:
        stack, _engine, service, _seed, _related = self._make_query_fixture()
        result = service.query(stack.scene_id, "NOKEYWORDMATCHESANYTHING")
        retrieval = result["retrieval"]
        # No seed candidates => the related port is not called at all; the
        # retrieval envelope must not fabricate a residual.
        assoc = retrieval.get("assoc")
        self.assertTrue(assoc is None or assoc.get("residual") is None)

    def test_retrieval_view_query_preserves_assoc_residual(self) -> None:
        # query_memory is served through RetrievalView(RetrievalService); the
        # additive residual field must survive that public envelope unchanged.
        stack, engine, service, _seed, _related = self._make_query_fixture()
        view = RetrievalView(engine, service)
        envelope = view.query(
            {"scene_id": stack.scene_id, "query": "RESIDKW", "top_k": 5}
        )
        raw = service.query(stack.scene_id, "RESIDKW", top_k=5)
        assoc = envelope["retrieval"]["assoc"]
        self.assertEqual(assoc["method"], "B")
        self.assertIsInstance(assoc["residual"], float)
        self.assertLess(assoc["residual"], 1e-4)
        self.assertEqual(assoc["residual"], raw["retrieval"]["assoc"]["residual"])
        self.assertEqual(assoc["converged"], raw["retrieval"]["assoc"]["converged"])
        self.assertEqual(
            assoc["stop_reason"], raw["retrieval"]["assoc"]["stop_reason"]
        )
        self.assertEqual(assoc["iterations"], raw["retrieval"]["assoc"]["iterations"])

        stack_l1, engine_l1, service_l1, _s, _r = self._make_query_fixture(
            max_iters=2
        )
        view_l1 = RetrievalView(engine_l1, service_l1)
        envelope_l1 = view_l1.query(
            {"scene_id": stack_l1.scene_id, "query": "RESIDKW", "top_k": 5}
        )
        assoc_l1 = envelope_l1["retrieval"]["assoc"]
        self.assertEqual(assoc_l1["method"], "A")
        self.assertIn("residual", assoc_l1)
        self.assertIsNone(assoc_l1["residual"])


if __name__ == "__main__":
    unittest.main()
