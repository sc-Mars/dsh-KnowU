"""v5.1 T-1832 related expansion: B damping, A chain, L0-L3, budgets (5699/5700/5764/5765)."""

from __future__ import annotations

import dataclasses
import random
import sqlite3
import tempfile
import time
import unittest
from dataclasses import replace
from pathlib import Path

from m1_memory_core.retrieval.assoc import (
    ALGORITHM_VERSION,
    Adjacency,
    Arc,
    AssocConfig,
    INFERENCE_NOTICE,
    RelatedExpansionAdapter,
    build_adjacency,
    config_from_parameters,
    damp_expand,
    related_expand,
    run_assoc_cascade,
    run_chain_a,
    run_damping,
)
from m1_memory_core.retrieval.expansion import RelatedExpansionPort
from m2_memory_policy.parameters import ParameterStore
from tests.m1_memory_core import retrieval_test_support as support
from tests.m1_memory_core.storage_test_support import (
    context,
    observation_evidence,
    user_actor,
)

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


def default_config() -> AssocConfig:
    store = ParameterStore()
    try:
        return config_from_parameters(store)
    finally:
        store.close()


def convergent_config(**overrides) -> AssocConfig:
    values = {"max_iters": 200}
    values.update(overrides)
    return replace(default_config(), **values)


class ScriptedClock:
    """Deterministic monotonic clock: pops scripted values, then keeps default."""

    def __init__(self, values=(), default: float = 0.0) -> None:
        self.values = list(values)
        self.default = float(default)
        self.calls: list[float] = []

    def __call__(self) -> float:
        value = self.values.pop(0) if self.values else self.default
        self.calls.append(value)
        return value


class StepClock:
    def __init__(self, step: float, start: float = 0.0) -> None:
        self.now = start
        self.step = step

    def __call__(self) -> float:
        value = self.now
        self.now += self.step
        return value


def star_adjacency(leaves: int) -> dict:
    graph = {"s": []}
    for index in range(leaves):
        leaf = f"leaf-{index:02d}"
        graph["s"].append((leaf, 1.0, "related"))
        graph[leaf] = [("s", 1.0, "related")]
    return graph


def two_cycle_graph() -> dict:
    return {
        "s": [("a", 1.0, "related")],
        "a": [("s", 1.0, "related")],
    }


def cycle_graph(n: int) -> dict:
    graph: dict = {}
    for index in range(n):
        current = f"n{index:03d}"
        following = f"n{(index + 1) % n:03d}"
        graph.setdefault(current, []).append((following, 1.0, "related"))
        graph.setdefault(following, []).append((current, 1.0, "related"))
    return graph


def chain_graph(n: int) -> dict:
    graph = {
        f"c{index:03d}": (
            [(f"c{index + 1:03d}", 1.0, "related")] if index + 1 < n else []
        )
        for index in range(n)
    }
    for index in range(1, n):
        graph[f"c{index:03d}"] = list(graph[f"c{index:03d}"]) + [
            (f"c{index - 1:03d}", 1.0, "related")
        ]
    return graph


def acyclic_chain_graph(n: int) -> dict:
    return {
        f"d{index:03d}": (
            [(f"d{index + 1:03d}", 1.0, "related")] if index + 1 < n else []
        )
        for index in range(n)
    }


def random_graph(n: int, degree: int, seed: int) -> dict:
    rng = random.Random(seed)
    graph = {f"n{index:04d}": {} for index in range(n)}
    for index in range(n):
        for _ in range(degree):
            other = rng.randrange(n)
            if other == index:
                continue
            weight = round(0.3 + 0.7 * rng.random(), 4)
            a, b = f"n{index:04d}", f"n{other:04d}"
            graph[a][b] = max(weight, graph[a].get(b, 0.0))
            graph[b][a] = max(weight, graph[b].get(a, 0.0))
    return {
        node: [(dst, weight, "related") for dst, weight in nbrs.items()]
        for node, nbrs in graph.items()
        if nbrs
    }


def schema_signature(candidate: dict) -> dict:
    return {key: type(value).__name__ for key, value in candidate.items()}


class ConfigTests(unittest.TestCase):
    def test_registry_values_are_loaded_and_overrides_are_hot_read(self) -> None:
        config = default_config()
        self.assertTrue(config.related_enabled)
        self.assertAlmostEqual(config.restart_alpha, 0.15)
        # Factory default fixed at 64 by P0-1 (registry); no test override.
        self.assertEqual(config.max_iters, 64)
        self.assertAlmostEqual(config.epsilon, 1e-4)
        self.assertEqual(config.fanout, 50)
        self.assertAlmostEqual(config.assoc_lambda, 0.35)
        self.assertAlmostEqual(config.assoc_mu, 0.05)
        self.assertAlmostEqual(config.diversity_weight, 0.2)
        self.assertAlmostEqual(config.validity_weight, 0.2)
        self.assertEqual(config.max_nodes, 20000)
        self.assertEqual(config.assoc_budget_ms, 300)
        self.assertEqual(config.damping_budget_ms, 200)
        self.assertEqual(config.a_budget_ms, 100)
        self.assertAlmostEqual(config.candidate_threshold, 0.05)
        self.assertEqual(config.candidate_cap, 100)
        self.assertAlmostEqual(config.edge_floor, 0.0)
        self.assertTrue(config.explore_enabled)
        self.assertAlmostEqual(config.explore_quota_ratio, 0.15)
        self.assertEqual(config.explore_budget_ms, 30)
        self.assertAlmostEqual(config.structural_up_weight, 0.8)
        self.assertAlmostEqual(config.structural_down_weight, 0.3)

        root = Path(tempfile.mkdtemp(prefix="knowu-assoc-params-"))
        self.addCleanup(lambda: __import__("shutil").rmtree(root, True))
        path = root / "overrides.json"
        overrides = {
            "search.related.enabled": False,
            "search.related.restart_alpha": 0.30,
            "search.related.max_iters": 7,
            "search.related.epsilon": 0.01,
            "search.related.fanout": 12,
            "search.related.lambda": 0.5,
            "search.related.mu": 0.10,
            "search.related.diversity_weight": 0.30,
            "search.related.validity_weight": 0.40,
            "search.related.max_nodes": 500,
            "search.assoc.budget_ms": 250,
            "search.assoc.damping_budget_ms": 180,
            "search.assoc.a_budget_ms": 60,
            "search.candidate.threshold": 0.20,
            "search.candidate.cap": 20,
            "edge.edge_floor": 0.10,
            "search.explore.enabled": False,
            "search.explore.quota_ratio": 0.20,
            "search.explore.budget_ms": 10,
            "edge.structural.up_weight": 0.60,
            "edge.structural.down_weight": 0.20,
        }

        def write(values):
            path.write_text(
                '{"schema_version": 1, "overrides": '
                + __import__("json").dumps(values)
                + "}",
                encoding="utf-8",
            )

        write(overrides)
        store = ParameterStore(path)
        try:
            changed = config_from_parameters(store)
            self.assertFalse(changed.related_enabled)
            self.assertAlmostEqual(changed.restart_alpha, 0.30)
            self.assertEqual(changed.max_iters, 7)
            self.assertAlmostEqual(changed.epsilon, 0.01)
            self.assertEqual(changed.fanout, 12)
            self.assertAlmostEqual(changed.assoc_lambda, 0.5)
            self.assertAlmostEqual(changed.assoc_mu, 0.10)
            self.assertAlmostEqual(changed.diversity_weight, 0.30)
            self.assertAlmostEqual(changed.validity_weight, 0.40)
            self.assertEqual(changed.max_nodes, 500)
            self.assertEqual(changed.assoc_budget_ms, 250)
            self.assertEqual(changed.damping_budget_ms, 180)
            self.assertEqual(changed.a_budget_ms, 60)
            self.assertAlmostEqual(changed.candidate_threshold, 0.20)
            self.assertEqual(changed.candidate_cap, 20)
            self.assertAlmostEqual(changed.edge_floor, 0.10)
            self.assertFalse(changed.explore_enabled)
            self.assertAlmostEqual(changed.explore_quota_ratio, 0.20)
            self.assertEqual(changed.explore_budget_ms, 10)
            self.assertAlmostEqual(changed.structural_up_weight, 0.60)
            self.assertAlmostEqual(changed.structural_down_weight, 0.20)

            # Hot read: rewriting the override file and reloading changes the
            # config returned by the same helper without restarting anything.
            overrides["search.related.restart_alpha"] = 0.25
            overrides["search.related.enabled"] = True
            write(overrides)
            store.reload()
            hot = config_from_parameters(store)
            self.assertAlmostEqual(hot.restart_alpha, 0.25)
            self.assertTrue(hot.related_enabled)
        finally:
            store.close()

    def test_config_has_no_algorithm_defaults_and_rejects_out_of_range(self) -> None:
        fields = dataclasses.fields(AssocConfig)
        self.assertTrue(fields)
        for field in fields:
            self.assertIs(field.default, dataclasses.MISSING)
            self.assertIs(field.default_factory, dataclasses.MISSING)
        with self.assertRaises(TypeError):
            AssocConfig()  # type: ignore[call-arg]
        base = default_config()
        with self.assertRaises(ValueError):
            replace(base, restart_alpha=0.99)
        with self.assertRaises(ValueError):
            replace(base, fanout=9)
        with self.assertRaises(ValueError):
            replace(base, candidate_cap=10)
        with self.assertRaises(ValueError):
            replace(base, explore_quota_ratio=0.5)
        with self.assertRaises(ValueError):
            replace(base, epsilon=0.0)


class DefaultConvergenceTests(unittest.TestCase):
    """v5.1.2 E1: factory defaults converge real-clock; no test-only overrides."""

    def test_default_config_converges_on_cyclic_and_slow_mixing_graphs_real_clock(self) -> None:
        config = default_config()
        self.assertEqual(config.max_iters, 64)
        self.assertAlmostEqual(config.restart_alpha, 0.15)
        self.assertAlmostEqual(config.assoc_mu, 0.05)
        self.assertAlmostEqual(config.epsilon, 1e-4)
        fixtures = {
            "2cycle": (two_cycle_graph(), "s"),
            "ring4": (cycle_graph(4), "n000"),
            "ring8": (cycle_graph(8), "n000"),
            "ring32": (cycle_graph(32), "n000"),
            "ring64": (cycle_graph(64), "n000"),
            "ring256": (cycle_graph(256), "n000"),
            "ring1024": (cycle_graph(1024), "n000"),
            "ring4096": (cycle_graph(4096), "n000"),
            "star20": (star_adjacency(20), "s"),
            "star100": (star_adjacency(100), "s"),
            "chain64": (chain_graph(64), "c000"),
            "CYCLE_ADJ": (CYCLE_ADJ, "s"),
            "TWO_CYCLES": (TWO_CYCLES, "s"),
        }
        for name, (graph, seed) in fixtures.items():
            with self.subTest(graph=name):
                started = time.perf_counter()
                result = run_assoc_cascade(
                    {seed: 1.0}, graph, config, mode="auto"
                )
                wall_ms = (time.perf_counter() - started) * 1000.0
                assoc = result["assoc"]
                self.assertFalse(result["degraded"], name)
                self.assertEqual(result["degraded_level"], "L0", name)
                self.assertEqual(assoc["method"], "B", name)
                self.assertEqual(assoc["reason"], "b_converged", name)
                self.assertEqual(assoc["stop_reason"], "converged", name)
                self.assertTrue(assoc["converged"], name)
                self.assertFalse(assoc["timed_out"], name)
                self.assertGreater(assoc["iterations"], 0, name)
                self.assertLessEqual(assoc["iterations"], 64, name)
                self.assertIsInstance(assoc["residual"], float, name)
                self.assertLess(assoc["residual"], config.epsilon, name)
                budgets = assoc["budgets"]
                self.assertLess(budgets["b_used_ms"], 200.0, name)
                self.assertLessEqual(
                    budgets["b_used_ms"],
                    budgets["b_allocated_ms"] + 1e-6,
                    name,
                )
                self.assertEqual(budgets["a_used_ms"], 0.0, name)
                total_used = (
                    budgets.get("graph_build_ms", 0.0)
                    + budgets.get("b_used_ms", 0.0)
                    + budgets.get("a_used_ms", 0.0)
                    + budgets.get("a2_used_ms", 0.0)
                    + budgets.get("explore_used_ms", 0.0)
                )
                self.assertLess(total_used, 300.0, name)
                self.assertLess(wall_ms, 300.0, name)

    def test_fast_converging_graphs_match_pre_change_default(self) -> None:
        # Pre-change registry default was 20; it is only used here as the
        # recorded baseline for fast-converging fixtures, never to converge
        # the cyclic/slow fixtures above.
        current = default_config()
        self.assertEqual(current.max_iters, 64)
        previous = replace(current, max_iters=20)
        fixtures = {
            "random64_deg4": (random_graph(64, 4, 11), "n0000", 13),
            "random256_deg6": (random_graph(256, 6, 12), "n0000", 10),
            "random1024_deg6": (random_graph(1024, 6, 13), "n0000", 9),
            "acyclic_chain8": (acyclic_chain_graph(8), "d000", 9),
        }
        for name, (graph, seed, expected_iterations) in fixtures.items():
            with self.subTest(graph=name):
                started = time.perf_counter()
                new = run_assoc_cascade({seed: 1.0}, graph, current)
                elapsed_ms = (time.perf_counter() - started) * 1000.0
                old = run_assoc_cascade({seed: 1.0}, graph, previous)
                self.assertEqual(new["degraded_level"], "L0", name)
                self.assertEqual(new["assoc"]["method"], "B", name)
                self.assertEqual(new["assoc"]["reason"], "b_converged", name)
                self.assertEqual(
                    new["assoc"]["iterations"], expected_iterations, name
                )
                self.assertEqual(
                    new["assoc"]["iterations"], old["assoc"]["iterations"], name
                )
                self.assertEqual(
                    new["assoc"]["stop_reason"], old["assoc"]["stop_reason"], name
                )
                self.assertEqual(
                    set(new["assoc"]["energies"]),
                    set(old["assoc"]["energies"]),
                    name,
                )
                for node_id, energy in old["assoc"]["energies"].items():
                    self.assertAlmostEqual(
                        new["assoc"]["energies"][node_id],
                        energy,
                        delta=1e-12,
                        msg=f"{name}:{node_id}",
                    )
                self.assertEqual(
                    [item["node_id"] for item in new["candidates"]],
                    [item["node_id"] for item in old["candidates"]],
                    name,
                )
                # Meaningful candidate order/related-score comparison on the
                # same fixture with a lower (non-default) threshold; both
                # sides share the override so only max_iters differs.
                low_current = replace(
                    current, candidate_threshold=0.001, explore_enabled=False
                )
                low_previous = replace(
                    previous, candidate_threshold=0.001, explore_enabled=False
                )
                new_low = run_assoc_cascade({seed: 1.0}, graph, low_current)
                old_low = run_assoc_cascade({seed: 1.0}, graph, low_previous)
                self.assertTrue(old_low["candidates"], name)
                self.assertEqual(
                    [item["node_id"] for item in new_low["candidates"]],
                    [item["node_id"] for item in old_low["candidates"]],
                    name,
                )
                for new_item, old_item in zip(
                    new_low["candidates"], old_low["candidates"]
                ):
                    self.assertAlmostEqual(
                        new_item["energy"], old_item["energy"], delta=1e-12, msg=name
                    )
                    self.assertAlmostEqual(
                        new_item["score"], old_item["score"], delta=1e-12, msg=name
                    )
                # residual is exactly the run_damping max_delta for this run.
                direct = run_damping(
                    {seed: 1.0}, graph, current,
                    deadline=time.perf_counter() + 100.0,
                )
                self.assertEqual(new["assoc"]["residual"], direct["max_delta"], name)
                self.assertLess(new["assoc"]["residual"], current.epsilon, name)
                self.assertLess(elapsed_ms, 300.0, name)

    def test_factory_default_max_iters_is_fixed_64_and_formula_is_unchanged(self) -> None:
        config = default_config()
        self.assertEqual(config.max_iters, 64)
        self.assertAlmostEqual(config.restart_alpha, 0.15)
        self.assertAlmostEqual(config.assoc_mu, 0.05)
        self.assertAlmostEqual(config.epsilon, 1e-4)
        beta = (1.0 - config.restart_alpha) * (1.0 - config.assoc_mu)
        self.assertAlmostEqual(beta, 0.8075)
        self.assertEqual(config.damping_budget_ms, 200)
        self.assertEqual(config.assoc_budget_ms, 300)
        self.assertEqual(config.a_budget_ms, 100)

        # Changing alpha/mu/epsilon without touching max_iters keeps the
        # factory cap at 64: the default is fixed, never derived at runtime.
        root = Path(tempfile.mkdtemp(prefix="knowu-assoc-fixed64-"))
        self.addCleanup(lambda: __import__("shutil").rmtree(root, True))
        path = root / "overrides.json"
        path.write_text(
            '{"schema_version": 1, "overrides": {'
            '"search.related.restart_alpha": 0.30, '
            '"search.related.mu": 0.10, '
            '"search.related.epsilon": 0.00000001}}',
            encoding="utf-8",
        )
        store = ParameterStore(path)
        try:
            changed = config_from_parameters(store)
            self.assertAlmostEqual(changed.restart_alpha, 0.30)
            self.assertAlmostEqual(changed.assoc_mu, 0.10)
            self.assertAlmostEqual(changed.epsilon, 1e-8)
            self.assertEqual(changed.max_iters, 64)
        finally:
            store.close()

        # Formula unchanged: on the 2cycle graph each B round's max_delta
        # contracts by exactly beta=(1-alpha)(1-mu)=0.8075 (iteration probe
        # only; epsilon is tiny so the run stops at the explicit cap).
        residuals = []
        for cap in (1, 2, 3):
            probe = replace(config, max_iters=cap, epsilon=1e-12)
            residuals.append(
                run_damping({"s": 1.0}, two_cycle_graph(), probe)["max_delta"]
            )
        self.assertAlmostEqual(residuals[0], 0.85, places=12)
        self.assertAlmostEqual(residuals[1] / residuals[0], beta, places=12)
        self.assertAlmostEqual(residuals[2] / residuals[1], beta, places=12)


class DampingTests(unittest.TestCase):
    def test_cycles_and_multiple_cycles_terminate_with_finite_nonnegative_energies(self) -> None:
        config = convergent_config()
        for graph in (CYCLE_ADJ, TWO_CYCLES):
            result = run_damping({"s": 1.0}, graph, config)
            self.assertTrue(result["converged"])
            self.assertFalse(result["timed_out"])
            self.assertEqual(result["stop_reason"], "converged")
            self.assertLessEqual(result["iterations"], config.max_iters)
            self.assertTrue(result["energies"])
            for energy in result["energies"].values():
                self.assertIsInstance(energy, float)
                self.assertTrue(__import__("math").isfinite(energy))
                self.assertGreaterEqual(energy, 0.0)
            self.assertLessEqual(sum(result["energies"].values()), 1.0 + 1e-9)
            self.assertGreaterEqual(result["seed_share"], 0.0)
            self.assertLessEqual(result["seed_share"], 1.0)
            self.assertEqual(
                [item["node_id"] for item in result["ranking"]][0], "s"
            )

    def test_iteration_cap_reports_not_converged_without_error(self) -> None:
        config = replace(
            default_config(), max_iters=2, epsilon=1e-12
        )
        result = run_damping({"s": 1.0}, CYCLE_ADJ, config)
        self.assertFalse(result["converged"])
        self.assertFalse(result["timed_out"])
        self.assertEqual(result["iterations"], 2)
        self.assertEqual(result["stop_reason"], "max_iters")

    def test_restart_alpha_increases_seed_self_share(self) -> None:
        low = run_damping(
            {"s": 1.0}, CYCLE_ADJ, convergent_config(restart_alpha=0.15)
        )
        high = run_damping(
            {"s": 1.0}, CYCLE_ADJ, convergent_config(restart_alpha=0.35)
        )
        self.assertTrue(low["converged"])
        self.assertTrue(high["converged"])
        self.assertGreater(high["seed_share"], low["seed_share"] + 1e-4)
        self.assertTrue(all(value >= 0.0 for value in high["energies"].values()))

    def test_supersede_edges_do_not_transmit_energy(self) -> None:
        edges = [
            {"id": "e1", "type": "related", "src_id": "s", "dst_id": "a"},
            {"id": "e2", "type": "structural", "src_id": "a", "dst_id": "b"},
            {"id": "e3", "type": "supersede", "src_id": "s", "dst_id": "x"},
            {"id": "e4", "type": "supersede", "src_id": "a", "dst_id": "y"},
        ]
        config = default_config()
        with_supersede = build_adjacency(
            edges, config, related_weights={"e1": 0.8}
        )
        without = build_adjacency(
            [edge for edge in edges if edge["type"] != "supersede"],
            config,
            related_weights={"e1": 0.8},
        )
        self.assertEqual(with_supersede.supersede_ignored, 2)
        self.assertEqual(without.supersede_ignored, 0)
        self.assertEqual(dict(with_supersede.neighbors), dict(without.neighbors))
        self.assertEqual(with_supersede.nodes, without.nodes)
        self.assertNotIn("x", with_supersede.nodes)
        self.assertNotIn("y", with_supersede.nodes)

        left = run_damping({"s": 1.0}, with_supersede, convergent_config())
        right = run_damping({"s": 1.0}, without, convergent_config())
        self.assertEqual(left["energies"], right["energies"])
        self.assertNotIn("x", left["energies"])
        self.assertNotIn("y", left["energies"])
        cand_left = run_assoc_cascade(
            {"s": 1.0}, with_supersede, convergent_config()
        )
        cand_right = run_assoc_cascade(
            {"s": 1.0}, without, convergent_config()
        )
        self.assertEqual(
            [item["node_id"] for item in cand_left["candidates"]],
            [item["node_id"] for item in cand_right["candidates"]],
        )
        self.assertNotIn("x", [item["node_id"] for item in cand_left["candidates"]])
        self.assertNotIn("y", [item["node_id"] for item in cand_left["candidates"]])

    def test_structural_direction_uses_up_and_down_coefficients(self) -> None:
        edge = {
            "id": "e-struct",
            "type": "structural",
            "src_id": "child",
            "dst_id": "parent",
        }
        config = convergent_config()
        adjacency = build_adjacency([edge], config)
        arcs = {
            (node, arc.target): (arc.channel, arc.weight)
            for node, items in adjacency.neighbors.items()
            for arc in items
        }
        self.assertEqual(arcs[("child", "parent")], ("structural:up", 0.8))
        self.assertEqual(arcs[("parent", "child")], ("structural:down", 0.3))

        up_result = run_assoc_cascade({"child": 1.0}, adjacency, config)
        self.assertEqual(up_result["degraded_level"], "L0")
        parent_candidate = next(
            item
            for item in up_result["candidates"]
            if item["node_id"] == "parent"
        )
        self.assertEqual(parent_candidate["channels"], ["structural:up"])
        self.assertEqual(parent_candidate["path"], ["child", "parent"])
        self.assertAlmostEqual(parent_candidate["validity"], 0.8)
        self.assertAlmostEqual(
            parent_candidate["edge_weights"][0], 0.8
        )

        down_result = run_assoc_cascade({"parent": 1.0}, adjacency, config)
        child_candidate = next(
            item
            for item in down_result["candidates"]
            if item["node_id"] == "child"
        )
        self.assertEqual(child_candidate["channels"], ["structural:down"])
        self.assertEqual(child_candidate["path"], ["parent", "child"])
        self.assertAlmostEqual(child_candidate["validity"], 0.3)

        # Branching graph: the structural arc competes with a related arc, so
        # changing the direction coefficient changes the transition share (a
        # pure two-node structural pair has probability 1 regardless of the
        # coefficient).
        up_edges = [edge] + [
            {
                "id": "e-alt",
                "type": "related",
                "src_id": "child",
                "dst_id": "alt",
                "weight": 0.8,
            }
        ]
        strong_up_config = convergent_config(structural_up_weight=0.8)
        weak_up_config = convergent_config(structural_up_weight=0.2)
        strong_up = run_damping(
            {"child": 1.0},
            build_adjacency(up_edges, strong_up_config),
            strong_up_config,
        )
        weak_up = run_damping(
            {"child": 1.0},
            build_adjacency(up_edges, weak_up_config),
            weak_up_config,
        )
        self.assertGreater(
            strong_up["energies"]["parent"], weak_up["energies"]["parent"]
        )
        self.assertLess(
            strong_up["energies"]["alt"], weak_up["energies"]["alt"]
        )
        # Both parent and alt only lead back to the seed, so every excursion
        # returns to it regardless of the up coefficient: seed_share is
        # invariant here.  The coefficient must instead re-split the energy
        # between the structural and related branches.  At stationarity their
        # energy ratio equals their effective arc-weight ratio:
        # (assoc_lambda * up_weight) / related_weight.
        self.assertAlmostEqual(
            strong_up["energies"]["parent"] / strong_up["energies"]["alt"],
            config.assoc_lambda * 0.8 / 0.8,
            places=6,
        )
        self.assertAlmostEqual(
            weak_up["energies"]["parent"] / weak_up["energies"]["alt"],
            config.assoc_lambda * 0.2 / 0.8,
            places=6,
        )

        down_edges = [edge] + [
            {
                "id": "e-alt2",
                "type": "related",
                "src_id": "parent",
                "dst_id": "alt2",
                "weight": 0.8,
            }
        ]
        strong_down_config = convergent_config(structural_down_weight=0.3)
        weak_down_config = convergent_config(structural_down_weight=0.1)
        strong_down = run_damping(
            {"parent": 1.0},
            build_adjacency(down_edges, strong_down_config),
            strong_down_config,
        )
        weak_down = run_damping(
            {"parent": 1.0},
            build_adjacency(down_edges, weak_down_config),
            weak_down_config,
        )
        self.assertGreater(
            strong_down["energies"]["child"], weak_down["energies"]["child"]
        )
        # Same stationary split check for the down coefficient:
        # (assoc_lambda * down_weight) / related_weight.
        self.assertAlmostEqual(
            strong_down["energies"]["child"] / strong_down["energies"]["alt2"],
            config.assoc_lambda * 0.3 / 0.8,
            places=6,
        )
        self.assertAlmostEqual(
            weak_down["energies"]["child"] / weak_down["energies"]["alt2"],
            config.assoc_lambda * 0.1 / 0.8,
            places=6,
        )

        # lambda scales structural arcs only: lambda=0 stops all structural flow
        zero_lambda = convergent_config(assoc_lambda=0.0)
        zero = run_damping(
            {"child": 1.0}, build_adjacency([edge], zero_lambda), zero_lambda
        )
        self.assertEqual(set(zero["energies"]), {"child"})
        default_lambda = run_damping(
            {"child": 1.0}, adjacency, config
        )
        self.assertGreater(default_lambda["energies"]["parent"], 0.0)

    def test_fanout_truncates_arcs_and_changes_diffusion(self) -> None:
        edges = []
        for index in range(30):
            edges.append(
                {
                    "id": f"e{index:02d}",
                    "type": "related",
                    "src_id": "center",
                    "dst_id": f"leaf-{index:02d}",
                    "weight": round(0.8 - index * 0.01, 6),
                }
            )
        narrow = build_adjacency(edges, convergent_config(fanout=10))
        wide = build_adjacency(edges, convergent_config(fanout=20))
        self.assertEqual(len(narrow.neighbors["center"]), 10)
        self.assertEqual(len(wide.neighbors["center"]), 20)
        # Center starts with 30 arcs; each leaf has one arc back to center.
        self.assertEqual(narrow.fanout_truncated, 20)
        self.assertEqual(wide.fanout_truncated, 10)

        narrow_energy = run_damping(
            {"center": 1.0}, narrow, convergent_config(fanout=10)
        )
        wide_energy = run_damping(
            {"center": 1.0}, wide, convergent_config(fanout=20)
        )
        for index in range(10):
            self.assertIn(f"leaf-{index:02d}", narrow_energy["energies"])
        for index in range(10, 20):
            self.assertNotIn(f"leaf-{index:02d}", narrow_energy["energies"])
            self.assertIn(f"leaf-{index:02d}", wide_energy["energies"])
        self.assertNotIn("leaf-29", wide_energy["energies"])
        self.assertAlmostEqual(
            sum(narrow_energy["energies"].values()),
            sum(wide_energy["energies"].values()),
            places=6,
        )

    def test_budget_stops_iteration_and_reports_budget_reason(self) -> None:
        config = replace(
            default_config(), max_iters=200, epsilon=1e-12
        )
        # call 1 now=0, call 2 iter1=0, call 3 iter2=0, call 4 iter3=0.3 -> stop
        clock = ScriptedClock([0.0, 0.0, 0.0, 0.3], default=0.3)
        result = run_damping(
            {"s": 1.0}, CYCLE_ADJ, config, clock=clock, deadline=0.2
        )
        self.assertTrue(result["timed_out"])
        self.assertFalse(result["converged"])
        self.assertEqual(result["stop_reason"], "budget")
        self.assertEqual(result["iterations"], 2)
        self.assertTrue(all(value >= 0.0 for value in result["energies"].values()))

    def test_epsilon_and_max_iters_are_externally_tunable(self) -> None:
        fast = run_damping(
            {"s": 1.0},
            CYCLE_ADJ,
            convergent_config(epsilon=0.1, max_iters=200),
        )
        slow = run_damping(
            {"s": 1.0},
            CYCLE_ADJ,
            convergent_config(epsilon=1e-5, max_iters=200),
        )
        self.assertTrue(fast["converged"])
        self.assertTrue(slow["converged"])
        self.assertLess(fast["iterations"], slow["iterations"])
        capped = run_damping(
            {"s": 1.0},
            CYCLE_ADJ,
            convergent_config(epsilon=1e-5, max_iters=3),
        )
        self.assertFalse(capped["converged"])
        self.assertEqual(capped["iterations"], 3)

    def test_run_chain_a_and_chain_edges(self) -> None:
        config = convergent_config()
        result = run_chain_a({"s": 1.0}, CYCLE_ADJ, config)
        self.assertFalse(result["timed_out"])
        self.assertTrue(result["converged"])
        self.assertIn("c", result["energies"])
        self.assertTrue(all(value >= 0.0 for value in result["energies"].values()))
        shrunk = run_chain_a({"s": 1.0}, CYCLE_ADJ, config, shrink=True)
        self.assertEqual(shrunk["effective_hop_limit"], 100)
        self.assertEqual(shrunk["effective_frontier_limit"], 25)
        self.assertEqual(result["effective_hop_limit"], 200)
        self.assertEqual(result["effective_frontier_limit"], 50)


class CascadeTests(unittest.TestCase):
    def test_force_modes_produce_all_four_levels_with_identical_schema(self) -> None:
        config = convergent_config()
        factory_calls: list[int] = []

        def factory():
            factory_calls.append(1)
            return CYCLE_ADJ

        l0 = run_assoc_cascade(
            {"s": 1.0}, CYCLE_ADJ, config, query_id="qid-schema"
        )
        l1 = run_assoc_cascade(
            {"s": 1.0}, CYCLE_ADJ, config, mode="L1", query_id="qid-schema"
        )
        l2 = run_assoc_cascade(
            {"s": 1.0}, CYCLE_ADJ, config, mode="L2", query_id="qid-schema"
        )
        l3 = run_assoc_cascade(
            {"s": 1.0}, None, config, mode="L3", adjacency_factory=factory,
            query_id="qid-schema",
        )
        results = {"L0": l0, "L1": l1, "L2": l2, "L3": l3}
        self.assertEqual(l0["degraded_level"], "L0")
        self.assertEqual(l0["assoc"]["method"], "B")
        self.assertEqual(l1["degraded_level"], "L1")
        self.assertEqual(l1["assoc"]["method"], "A")
        self.assertEqual(l2["degraded_level"], "L2")
        self.assertEqual(l2["assoc"]["method"], "A-shrink")
        self.assertEqual(l3["degraded_level"], "L3")
        self.assertEqual(l3["assoc"]["method"], "seed-only")
        self.assertEqual(factory_calls, [])
        self.assertEqual(l3["assoc"]["node_count"], 0)
        self.assertEqual([item["node_id"] for item in l3["candidates"]], ["s"])
        self.assertTrue(all(item["channels"] == ["seed"] for item in l3["candidates"]))

        top_keys = set(l0)
        for level, result in results.items():
            self.assertEqual(set(result), top_keys, level)
            self.assertEqual(set(result["assoc"]), set(l0["assoc"]), level)
            self.assertEqual(
                set(result["assoc"]["budgets"]), set(l0["assoc"]["budgets"]), level
            )
            self.assertEqual(
                set(result["assoc"]["candidate_stats"]),
                set(l0["assoc"]["candidate_stats"]),
                level,
            )
            self.assertEqual(
                set(result["assoc"]["explore"]), set(l0["assoc"]["explore"]), level
            )
        reference_candidate_types = schema_signature(l0["candidates"][0])
        for level, result in results.items():
            self.assertTrue(result["candidates"], level)
            for candidate in result["candidates"]:
                self.assertEqual(
                    schema_signature(candidate), reference_candidate_types, level
                )
        for level, result in results.items():
            self.assertEqual(
                result["assoc"]["degraded"], level != "L0", level
            )
            self.assertTrue(result["assoc"]["inference_only"], level)
            self.assertFalse(result["assoc"]["fact"], level)
            self.assertEqual(result["assoc"]["statement"], INFERENCE_NOTICE)
            self.assertEqual(
                result["assoc"]["algorithm_version"], ALGORITHM_VERSION
            )
            self.assertEqual(result["assoc"]["query_id"], "qid-schema")
        self.assertEqual(
            run_assoc_cascade(
                {"s": 1.0}, CYCLE_ADJ, config, mode="seed"
            )["degraded_level"],
            "L3",
        )
        with self.assertRaises(ValueError):
            run_assoc_cascade({"s": 1.0}, CYCLE_ADJ, config, mode="nope")

    def test_b_timeout_then_a_starts_from_a_fresh_full_slice(self) -> None:
        config = replace(
            default_config(), max_iters=200, epsilon=1e-100
        )
        # 1 t0, 2 total check, 3 b_start, 4 B now, 5..24 twenty B iterations,
        # 25 the 21st B deadline check at 0.2 (200ms), 26 b_used.
        # 27 a_start (0.2), 28 A now, A iterations below 0.3 -> L1.
        clock = ScriptedClock([0.0] * 24 + [0.2] * 6, default=0.2)
        result = run_assoc_cascade({"s": 1.0}, CYCLE_ADJ, config, clock=clock)
        self.assertEqual(result["degraded_level"], "L1")
        self.assertEqual(result["assoc"]["method"], "A")
        self.assertEqual(result["assoc"]["reason"], "b_timeout")
        budgets = result["assoc"]["budgets"]
        self.assertEqual(budgets["b_allocated_ms"], 200.0)
        self.assertEqual(budgets["b_used_ms"], 200.0)
        self.assertEqual(budgets["a_allocated_ms"], 100.0)
        self.assertEqual(budgets["a_used_ms"], 0.0)
        self.assertTrue(result["candidates"])

    def test_a_timeout_with_exhausted_total_budget_falls_to_l3_seeds_only(self) -> None:
        config = replace(
            default_config(), max_iters=200, epsilon=1e-100
        )
        clock = ScriptedClock(
            [0.0] * 24 + [0.2, 0.2, 0.2, 0.2, 0.31, 0.31, 0.31], default=0.31
        )
        result = run_assoc_cascade({"s": 1.0}, CYCLE_ADJ, config, clock=clock)
        self.assertEqual(result["degraded_level"], "L3")
        self.assertEqual(result["assoc"]["method"], "seed-only")
        self.assertEqual(result["assoc"]["reason"], "a_timeout")
        self.assertTrue(result["degraded"])
        budgets = result["assoc"]["budgets"]
        self.assertEqual(budgets["b_used_ms"], 200.0)
        self.assertEqual(budgets["a_allocated_ms"], 100.0)
        self.assertEqual(budgets["a_used_ms"], 110.0)
        self.assertEqual(budgets["a2_allocated_ms"], 0.0)
        self.assertEqual([item["node_id"] for item in result["candidates"]], ["s"])
        seed_candidate = result["candidates"][0]
        self.assertEqual(seed_candidate["path"], ["s"])
        self.assertEqual(seed_candidate["channels"], ["seed"])
        self.assertFalse(seed_candidate["explore"])
        self.assertEqual(result["assoc"]["strongest_paths"], [])

    def test_a_timeout_then_shrunk_a_l2_and_total_budget_cap(self) -> None:
        base = replace(
            default_config(), max_iters=20, epsilon=1e-100
        )
        # B runs its 20 iterations (epsilon tiny -> not converged, no timeout),
        # A times out at 0.1; shrink A gets a fresh slice bounded by remaining.
        clock = ScriptedClock(
            [0.0] * 24 + [0.0, 0.0, 0.0, 0.1, 0.1, 0.1], default=0.1
        )
        full = run_assoc_cascade({"s": 1.0}, CYCLE_ADJ, base, clock=clock)
        self.assertEqual(full["degraded_level"], "L2")
        self.assertEqual(full["assoc"]["method"], "A-shrink")
        self.assertEqual(full["assoc"]["reason"], "a_timeout")
        budgets = full["assoc"]["budgets"]
        self.assertEqual(budgets["b_used_ms"], 0.0)
        self.assertEqual(budgets["a_used_ms"], 100.0)
        self.assertEqual(budgets["a2_allocated_ms"], 100.0)
        effective = full["assoc"]["effective_params"]
        self.assertTrue(effective["shrink"])
        self.assertEqual(effective["fanout"], 25)
        self.assertEqual(effective["max_iters"], 10)
        self.assertEqual(effective["hop_limit"], 10)
        self.assertEqual(effective["frontier_limit"], 25)

        # Total budget 150ms: shrink A is additionally capped by the remaining
        # 50ms of the total budget (even though a_budget_ms is 100).
        tight = replace(base, assoc_budget_ms=150)
        clock2 = ScriptedClock(
            [0.0] * 27 + [0.1, 0.1, 0.1], default=0.1
        )
        capped = run_assoc_cascade({"s": 1.0}, CYCLE_ADJ, tight, clock=clock2)
        self.assertEqual(capped["degraded_level"], "L2")
        capped_budgets = capped["assoc"]["budgets"]
        self.assertEqual(capped_budgets["a_allocated_ms"], 100.0)
        self.assertEqual(capped_budgets["a2_allocated_ms"], 50.0)
        self.assertLessEqual(
            capped_budgets["b_used_ms"]
            + capped_budgets["a_used_ms"]
            + capped_budgets["a2_used_ms"],
            150.0 + 1e-6,
        )

    def test_large_graph_skips_b_and_direct_damping_refuses_to_iterate(self) -> None:
        large_nodes = ("s", "a") + tuple(f"n{i:03d}" for i in range(100))
        adjacency = Adjacency(
            neighbors={
                "s": (Arc("a", 0.5, "related", "related"),),
                "a": (Arc("s", 0.5, "related", "related"),),
            },
            nodes=large_nodes,
            edge_count=2,
        )
        config = convergent_config(max_nodes=100)
        refused = run_damping({"s": 1.0}, adjacency, config)
        self.assertTrue(refused["refused"])
        self.assertFalse(refused["converged"])
        self.assertEqual(refused["iterations"], 0)
        self.assertEqual(refused["stop_reason"], "max_nodes")
        self.assertEqual(refused["energies"], {"s": 1.0})

        calls: list[int] = []

        def factory():
            calls.append(1)
            return adjacency

        result = run_assoc_cascade(
            {"s": 1.0}, None, config, adjacency_factory=factory
        )
        self.assertEqual(calls, [1])
        self.assertEqual(result["degraded_level"], "L1")
        self.assertEqual(result["assoc"]["method"], "A")
        self.assertEqual(result["assoc"]["reason"], "large_graph")
        self.assertEqual(result["assoc"]["node_count"], len(large_nodes))
        self.assertEqual(result["assoc"]["budgets"]["b_allocated_ms"], 0.0)
        self.assertEqual(result["assoc"]["budgets"]["b_used_ms"], 0.0)
        self.assertIn("a", [item["node_id"] for item in result["candidates"]])

        never = run_assoc_cascade(
            {"s": 1.0}, None, config, mode="L3", adjacency_factory=factory
        )
        self.assertEqual(len(calls), 1)
        self.assertEqual(never["degraded_level"], "L3")

    def test_graph_builder_failure_degrades_to_l3_without_raising(self) -> None:
        config = convergent_config()
        calls: list[int] = []

        def broken():
            calls.append(1)
            raise RuntimeError("edges unavailable")

        result = run_assoc_cascade(
            {"s": 1.0}, None, config, adjacency_factory=broken
        )
        self.assertEqual(calls, [1])
        self.assertEqual(result["degraded_level"], "L3")
        self.assertEqual(result["assoc"]["method"], "seed-only")
        self.assertIn("graph_unavailable", result["assoc"]["reason"])
        self.assertEqual([item["node_id"] for item in result["candidates"]], ["s"])

    def test_related_disabled_returns_empty_candidates_without_graph(self) -> None:
        config = convergent_config(related_enabled=False)
        calls: list[int] = []
        result = run_assoc_cascade(
            {"s": 1.0},
            None,
            config,
            adjacency_factory=lambda: calls.append(1),
        )
        self.assertEqual(calls, [])
        self.assertEqual(result["degraded_level"], "L0")
        self.assertFalse(result["degraded"])
        self.assertEqual(result["candidates"], [])
        self.assertEqual(result["assoc"]["method"], "disabled")
        self.assertEqual(result["assoc"]["reason"], "related_disabled")
        self.assertFalse(result["assoc"]["enabled"])


class CandidateTests(unittest.TestCase):
    def test_threshold_and_cap_filter_without_touching_adjacency(self) -> None:
        graph = star_adjacency(34)
        config = convergent_config(
            candidate_threshold=0.001,
            candidate_cap=20,
            explore_enabled=False,
        )
        baseline = run_assoc_cascade({"s": 1.0}, graph, config)
        self.assertEqual(len(baseline["candidates"]), 20)
        self.assertEqual(
            len(baseline["candidates"]), baseline["assoc"]["candidate_stats"]["cap"]
        )

        wider = run_assoc_cascade(
            {"s": 1.0}, graph, replace(config, candidate_cap=30)
        )
        self.assertEqual(len(wider["candidates"]), 30)
        self.assertEqual(baseline["assoc"]["node_count"], wider["assoc"]["node_count"])

        strict = run_assoc_cascade(
            {"s": 1.0}, graph, replace(config, candidate_threshold=0.2)
        )
        self.assertEqual(strict["candidates"], [])
        self.assertEqual(
            strict["assoc"]["candidate_stats"]["dropped_by_threshold"], 34
        )
        self.assertEqual(strict["assoc"]["candidate_stats"]["threshold_passed"], 0)

        # candidate_threshold is independent of lifecycle thresholds and is
        # reported verbatim from the injected config.
        self.assertAlmostEqual(
            baseline["assoc"]["candidate_stats"]["threshold"], 0.001
        )
        for candidate in baseline["candidates"]:
            self.assertGreaterEqual(candidate["score"], 0.001)
        self.assertEqual(
            [item["score"] for item in baseline["candidates"]],
            sorted(
                [item["score"] for item in baseline["candidates"]], reverse=True
            ),
        )

    def test_edge_floor_only_filters_retrieval_edges(self) -> None:
        edges = [
            {"id": "strong", "type": "related", "src_id": "s", "dst_id": "a"},
            {"id": "mid", "type": "related", "src_id": "s", "dst_id": "b"},
            {"id": "low", "type": "related", "src_id": "s", "dst_id": "c"},
            {"id": "tiny", "type": "related", "src_id": "s", "dst_id": "d"},
        ]
        weights = {"strong": 0.9, "mid": 0.3, "low": 0.1, "tiny": 0.05}
        config = convergent_config(candidate_threshold=0.001)
        unfiltered = build_adjacency(edges, config, related_weights=weights)
        self.assertEqual(unfiltered.edge_floor_filtered, 0)
        self.assertEqual(set(unfiltered.neighbors["s"][i].target for i in range(4)), {"a", "b", "c", "d"})
        self.assertEqual(set(unfiltered.nodes), {"s", "a", "b", "c", "d"})

        filtered = build_adjacency(
            edges, replace(config, edge_floor=0.2), related_weights=weights
        )
        self.assertEqual(filtered.edge_floor_filtered, 2)
        self.assertEqual(
            {arc.target for arc in filtered.neighbors["s"]}, {"a", "b"}
        )
        self.assertEqual(set(filtered.nodes), {"s", "a", "b", "c", "d"})
        result_open = run_assoc_cascade(
            {"s": 1.0}, unfiltered, config
        )
        result_floor = run_assoc_cascade(
            {"s": 1.0}, filtered, replace(config, edge_floor=0.2)
        )
        open_ids = {item["node_id"] for item in result_open["candidates"]}
        floor_ids = {item["node_id"] for item in result_floor["candidates"]}
        self.assertEqual(open_ids, {"a", "b", "c", "d"})
        self.assertEqual(floor_ids, {"a", "b"})
        self.assertEqual(unfiltered.edge_count, 8)
        self.assertEqual(filtered.edge_count, 4)
        self.assertEqual(filtered.nodes, unfiltered.nodes)

    def test_exploration_quota_ratio_is_configurable_and_flags_candidates(self) -> None:
        graph = star_adjacency(34)
        config = convergent_config(
            candidate_threshold=0.01, candidate_cap=20
        )
        for quota, expected in ((0.1, 2), (0.15, 3), (0.2, 4)):
            result = run_assoc_cascade(
                {"s": 1.0}, graph, replace(config, explore_quota_ratio=quota)
            )
            self.assertEqual(result["degraded_level"], "L0")
            self.assertEqual(len(result["candidates"]), 20)
            explore = [item for item in result["candidates"] if item["explore"]]
            self.assertEqual(len(explore), expected)
            self.assertEqual(result["assoc"]["explore"]["count"], expected)
            self.assertAlmostEqual(
                result["assoc"]["explore"]["ratio"], expected / 20.0
            )
            self.assertAlmostEqual(result["assoc"]["candidate_stats"]["explore_ratio"], expected / 20.0)
            self.assertGreaterEqual(expected / 20.0, 0.1)
            self.assertLessEqual(expected / 20.0, 0.2)
            self.assertEqual(
                set(result["assoc"]["explore"]["selected"]),
                {item["node_id"] for item in explore},
            )
            for item in explore:
                self.assertIn("explore", item["sources"])
                self.assertTrue(item["inference_only"])
                self.assertEqual(item["channels"], ["related"])
            # Every candidate remains sorted by energy (primary rank key).
            scores = [item["energy"] for item in result["candidates"]]
            self.assertEqual(scores, sorted(scores, reverse=True))

        disabled = run_assoc_cascade(
            {"s": 1.0}, graph, replace(config, explore_enabled=False)
        )
        self.assertEqual(
            [item for item in disabled["candidates"] if item["explore"]], []
        )
        self.assertEqual(disabled["assoc"]["explore"]["count"], 0)

    def test_exploration_budget_timeout_truncates_only_exploration(self) -> None:
        graph = star_adjacency(34)
        config = convergent_config(
            candidate_threshold=0.01,
            candidate_cap=20,
            explore_quota_ratio=0.2,
            explore_budget_ms=2,
            assoc_budget_ms=100000,
            damping_budget_ms=100000,
            a_budget_ms=100000,
            epsilon=0.01,
        )
        clock = StepClock(0.01)  # every clock read advances 10ms
        result = run_assoc_cascade({"s": 1.0}, graph, config, clock=clock)
        self.assertEqual(result["degraded_level"], "L0")
        self.assertTrue(result["assoc"]["explore"]["truncated"])
        self.assertEqual(result["assoc"]["explore"]["count"], 0)
        self.assertTrue(result["assoc"]["explore"]["enabled"])
        # Main candidates are unaffected by the exploration timeout.
        self.assertEqual(len(result["candidates"]), 20)
        self.assertEqual(result["assoc"]["candidate_stats"]["normal_selected"], 20)

    def test_validity_and_diversity_weights_are_secondary_energy_tie_keys(self) -> None:
        validity_graph = {
            "s": [
                ("p1", 0.3, "related"),
                ("p2", 0.3, "related"),
                ("p3", 0.3, "related"),
                ("p4", 0.3, "related"),
            ],
            "p1": [("zzz", 1.0, "related")],
            "p2": [("zzz", 1.0, "related")],
            "p3": [("aaa", 0.2, "related")],
            "p4": [("aaa", 0.2, "related")],
            "zzz": [],
            "aaa": [],
        }
        base = convergent_config(candidate_threshold=0.01)
        for weight, expected in ((0.0, ["aaa", "zzz"]), (0.2, ["zzz", "aaa"])):
            result = run_assoc_cascade(
                {"s": 1.0}, validity_graph, replace(base, validity_weight=weight)
            )
            order = [
                item["node_id"]
                for item in result["candidates"]
                if item["node_id"] in ("aaa", "zzz")
            ]
            self.assertEqual(order, expected)
            by_id = {item["node_id"]: item for item in result["candidates"]}
            self.assertAlmostEqual(by_id["aaa"]["energy"], by_id["zzz"]["energy"])
            if weight == 0.2:
                self.assertGreater(by_id["zzz"]["validity"], by_id["aaa"]["validity"])

        diversity_graph = {
            "s": [
                ("p1", 0.25, "related"),
                ("p2", 0.25, "related"),
                ("p3", 0.5, "related"),
            ],
            "p1": [("zzz", 1.0, "related")],
            "p2": [("zzz", 1.0, "related")],
            "p3": [("aaa", 1.0, "related")],
            "zzz": [],
            "aaa": [],
        }
        for weight, expected in ((0.0, ["aaa", "zzz"]), (0.2, ["zzz", "aaa"])):
            result = run_assoc_cascade(
                {"s": 1.0},
                diversity_graph,
                replace(base, diversity_weight=weight, validity_weight=0.0),
            )
            order = [
                item["node_id"]
                for item in result["candidates"]
                if item["node_id"] in ("aaa", "zzz")
            ]
            self.assertEqual(order, expected)
            by_id = {item["node_id"]: item for item in result["candidates"]}
            self.assertAlmostEqual(by_id["aaa"]["energy"], by_id["zzz"]["energy"])
            if weight == 0.2:
                self.assertGreater(
                    by_id["zzz"]["diversity"], by_id["aaa"]["diversity"]
                )

    def test_candidates_carry_path_channels_and_strongest_path_endpoints(self) -> None:
        result = run_assoc_cascade(
            {"s": 1.0}, CYCLE_ADJ, convergent_config()
        )
        self.assertFalse(result["degraded"])
        by_id = {item["node_id"]: item for item in result["candidates"]}
        self.assertEqual(by_id["a"]["path"], ["s", "a"])
        self.assertEqual(by_id["a"]["channels"], ["related"])
        self.assertEqual(by_id["c"]["path"], ["s", "a", "c"])
        self.assertEqual(by_id["c"]["seed"], "s")
        self.assertEqual(by_id["c"]["depth"], 2)
        self.assertEqual(by_id["a"]["path_channels"], ["related"])
        self.assertTrue(result["strongest_paths"])
        top = result["strongest_paths"][0]
        self.assertEqual(top["endpoints"], [top["nodes"][0], top["nodes"][-1]])
        self.assertEqual(top["seed"], top["nodes"][0])
        self.assertEqual(top["target"], top["nodes"][-1])
        self.assertEqual(top["energy"], by_id[top["target"]]["energy"])
        self.assertEqual(result["assoc"]["strongest_paths"], result["strongest_paths"])
        # Seeds are never returned as expansion candidates in L0-L2 (already
        # present in the caller's candidate map); candidate energies are sorted.
        self.assertNotIn("s", by_id)
        self.assertEqual(
            [item["energy"] for item in result["candidates"]],
            sorted([item["energy"] for item in result["candidates"]], reverse=True),
        )


class AdapterTests(unittest.TestCase):
    def _build_engine(self):
        stack = support.make_stack(
            self, overrides={"search.semantic.enabled": False}
        )
        engine = stack.engine
        actor = user_actor()
        scene_id = stack.scene_id

        def node(identifier, title):
            return support.make_node(
                engine,
                title=title,
                body=f"{title} body",
                node_id=identifier,
                scene_id=scene_id,
            )

        seed = node("seed", "Seed")
        related = node("related", "Related")
        parent = node("parent", "Parent")
        through = node("through", "Through anchor")
        old = node("old", "Old")
        new = node("new", "New")
        anchor_id = "anchor:v1:session:" + "a" * 32
        support.make_node(
            engine,
            title="会话锚点",
            body="anchor body",
            node_id=anchor_id,
            source_kind="system",
        )

        def ctx(tag):
            return context(engine, f"op:t1832:{tag}", actor)

        rel_edge = engine.edges.get_or_create_related(
            seed.id, related.id, actor, ctx("rel")
        )
        engine.edges.append_related_delta(
            rel_edge.id,
            "U",
            "+",
            0.6,
            observation_evidence("rel-u"),
            actor,
            engine.edge_params,
            ctx("rel-u"),
        )
        engine.edges.create_structural(
            seed.id, parent.id, observation_evidence("struct"), actor, ctx("struct")
        )
        anchor_edge_1 = engine.edges.get_or_create_related(
            seed.id, anchor_id, actor, ctx("anchor1")
        )
        engine.edges.append_related_delta(
            anchor_edge_1.id,
            "U",
            "+",
            0.5,
            observation_evidence("anchor-u1"),
            actor,
            engine.edge_params,
            ctx("anchor-u1"),
        )
        anchor_edge_2 = engine.edges.get_or_create_related(
            anchor_id, through.id, actor, ctx("anchor2")
        )
        engine.edges.append_related_delta(
            anchor_edge_2.id,
            "U",
            "+",
            0.5,
            observation_evidence("anchor-u2"),
            actor,
            engine.edge_params,
            ctx("anchor-u2"),
        )
        engine.edges.create_supersede(
            seed.id, old.id, observation_evidence("supersede"), actor, ctx("supersede")
        )
        return stack, engine, seed, related, parent, through, old, anchor_id, rel_edge

    @staticmethod
    def _storage_digest(engine) -> dict:
        connection = sqlite3.connect(str(engine.db_path))
        try:
            counts = {
                table: int(
                    connection.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
                )
                for table in (
                    "nodes",
                    "edges",
                    "edge_events",
                    "edge_snapshot",
                    "feedback_events",
                )
            }
            snapshot = connection.execute(
                "SELECT edge_id, u, a, p, weight FROM edge_snapshot ORDER BY edge_id"
            ).fetchall()
            return {"counts": counts, "snapshot": [tuple(row) for row in snapshot]}
        finally:
            connection.close()

    def test_adapter_is_port_and_read_only_across_anchor_supersede_and_paths(self) -> None:
        (
            stack,
            engine,
            seed,
            related,
            parent,
            through,
            old,
            anchor_id,
            rel_edge,
        ) = self._build_engine()
        config = convergent_config()
        adapter = RelatedExpansionAdapter(engine, config=config)
        self.assertIsInstance(adapter, RelatedExpansionPort)
        nodes = list(engine.nodes.list(status="active"))
        before = self._storage_digest(engine)
        result = adapter.propagate(
            query="seed",
            seeds={seed.id: 1.0},
            graph_nodes=nodes,
            anchor_exclusion_enabled=True,
            query_id="qid-adapter-1",
        )
        after = self._storage_digest(engine)
        self.assertEqual(before, after)
        self.assertEqual(result["degraded_level"], "L0")
        self.assertEqual(result["assoc"]["method"], "B")
        self.assertFalse(result["degraded"])
        self.assertTrue(result["assoc"]["inference_only"])
        self.assertFalse(result["assoc"]["fact"])
        self.assertEqual(result["assoc"]["query_id"], "qid-adapter-1")
        self.assertEqual(result["assoc"]["modes"], ["related"])
        ids = [item["node_id"] for item in result["candidates"]]
        self.assertIn(related.id, ids)
        self.assertIn(parent.id, ids)
        self.assertIn(through.id, ids)
        self.assertNotIn(anchor_id, ids)
        self.assertNotIn(old.id, ids)
        by_id = {item["node_id"]: item for item in result["candidates"]}
        # Related edge uses the storage read-time composed w (same U/A/P formula).
        composed = engine.edges.get_snapshot(rel_edge.id).weight
        self.assertAlmostEqual(by_id[related.id]["edge_weights"][0], composed)
        self.assertEqual(by_id[related.id]["path"], [seed.id, related.id])
        self.assertEqual(by_id[related.id]["channels"], ["related"])
        self.assertEqual(by_id[parent.id]["channels"], ["structural:up"])
        self.assertEqual(
            by_id[through.id]["path"], [seed.id, anchor_id, through.id]
        )
        self.assertTrue(
            any(anchor_id in path["nodes"] for path in result["strongest_paths"])
            or anchor_id in by_id[through.id]["path"]
        )
        for candidate in result["candidates"]:
            self.assertTrue(candidate["inference_only"])
            self.assertEqual(candidate["seed"], seed.id)

        # anchor exclusion off: anchor content becomes recall-eligible; the
        # supersede target still receives nothing.
        included = adapter.propagate(
            query="seed",
            seeds={seed.id: 1.0},
            graph_nodes=nodes,
            anchor_exclusion_enabled=False,
            query_id="qid-adapter-2",
        )
        included_ids = [item["node_id"] for item in included["candidates"]]
        self.assertIn(anchor_id, included_ids)
        self.assertNotIn(old.id, included_ids)
        self.assertEqual(before, self._storage_digest(engine))

        # Functional wrappers share the port contract.
        direct = damp_expand(
            {seed.id: 1.0}, None, config, query_id="qid-damp"
        )
        self.assertEqual(set(direct), set(result))
        engine_level = related_expand(
            engine,
            {seed.id: 1.0},
            config=config,
            graph_nodes=nodes,
            query_id="qid-related",
        )
        self.assertEqual(engine_level["degraded_level"], "L0")
        self.assertEqual(set(engine_level), set(result))
        self.assertEqual(before, self._storage_digest(engine))

    def test_adapter_reads_related_enabled_hot_from_parameter_store(self) -> None:
        stack, engine, seed, *_rest = self._build_engine()
        root = Path(tempfile.mkdtemp(prefix="knowu-assoc-adapter-"))
        self.addCleanup(lambda: __import__("shutil").rmtree(root, True))
        path = root / "overrides.json"
        path.write_text(
            '{"schema_version": 1, "overrides": {"search.related.enabled": false}}',
            encoding="utf-8",
        )
        store = ParameterStore(path)
        self.addCleanup(store.close)
        adapter = RelatedExpansionAdapter(engine, store)
        nodes = list(engine.nodes.list(status="active"))
        disabled = adapter.propagate(
            query="seed",
            seeds={seed.id: 1.0},
            graph_nodes=nodes,
            anchor_exclusion_enabled=True,
            query_id="qid-disabled",
        )
        self.assertEqual(disabled["candidates"], [])
        self.assertEqual(disabled["assoc"]["method"], "disabled")
        self.assertEqual(disabled["degraded_level"], "L0")
        self.assertFalse(disabled["degraded"])

    def test_adapter_exploration_exposes_candidates_without_any_channel_or_storage_write(self) -> None:
        stack = support.make_stack(
            self, overrides={"search.semantic.enabled": False}
        )
        engine = stack.engine
        actor = user_actor()
        scene_id = stack.scene_id

        def node(identifier, title):
            return support.make_node(
                engine,
                title=title,
                body=f"{title} body",
                node_id=identifier,
                scene_id=scene_id,
            )

        seed = node("seed", "Seed")
        leaves = [node(f"leaf-{i}", f"Leaf {i}") for i in range(6)]
        child = node("child-low", "Child Low")

        def ctx(tag):
            return context(engine, f"op:t1832-exp:{tag}", actor)

        for index, leaf in enumerate(leaves):
            edge = engine.edges.get_or_create_related(
                seed.id, leaf.id, actor, ctx(f"leaf-{index}")
            )
            engine.edges.append_related_delta(
                edge.id,
                "U",
                "+",
                0.6,
                observation_evidence(f"leaf-{index}"),
                actor,
                engine.edge_params,
                ctx(f"leaf-u-{index}"),
            )
        low_edge = engine.edges.get_or_create_related(
            leaves[-1].id, child.id, actor, ctx("child")
        )
        engine.edges.append_related_delta(
            low_edge.id,
            "U",
            "+",
            0.05,
            observation_evidence("child"),
            actor,
            engine.edge_params,
            ctx("child-u"),
        )
        config = convergent_config(
            candidate_threshold=0.01,
            candidate_cap=20,
            explore_quota_ratio=0.15,
            explore_budget_ms=30,
        )
        adapter = RelatedExpansionAdapter(engine, config=config)
        nodes = list(engine.nodes.list(status="active"))
        before = self._storage_digest(engine)
        result = adapter.propagate(
            query="seed",
            seeds={seed.id: 1.0},
            graph_nodes=nodes,
            anchor_exclusion_enabled=True,
            query_id="qid-explore",
        )
        after = self._storage_digest(engine)
        self.assertEqual(before, after)
        explore = [item for item in result["candidates"] if item["explore"]]
        self.assertEqual(result["assoc"]["explore"]["count"], 1)
        self.assertEqual([item["node_id"] for item in explore], [child.id])
        self.assertEqual(result["assoc"]["explore"]["selected"], [child.id])
        ratio = result["assoc"]["explore"]["ratio"]
        self.assertGreaterEqual(ratio, 0.1)
        self.assertLessEqual(ratio, 0.2)
        self.assertIn("explore", explore[0]["sources"])
        self.assertEqual(explore[0]["channels"], ["related"])
        self.assertTrue(explore[0]["inference_only"])
        # No edge/feedback rows were created: exploration exposure alone cannot
        # add P/U (feedback is only via the normal post-query feedback path).
        self.assertEqual(before["counts"]["feedback_events"], 0)
        self.assertEqual(before["counts"]["edges"], after["counts"]["edges"])
        self.assertFalse(result["assoc"]["fact"])


if __name__ == "__main__":
    unittest.main()
