"""Restart-damped associative diffusion (B), chain expansion (A) and L0-L3 cascade.

Implements T-1832 (KU-PRD-C-5699 / 5700 / 5764 / 5765) as a pure-Python module:

* **B** - restart-damped, personalised diffusion over a read-only graph.
  Related arcs use the read-time composed weight (``w = w_cap * min(1,
  w_cap_ratio * (u+a+p))`` - supplied by the edge store snapshot, never written
  here); structural arcs are directed: stored lower->upper uses
  ``edge.structural.up_weight`` and the reverse uses
  ``edge.structural.down_weight``, scaled by ``search.related.lambda``.
  Supersede edges never enter the adjacency.
* **A** - chain expansion used for degradation: restart-free bounded frontier
  walk with exponential attenuation (``w / max_edge * (1 - mu)`` per hop).
* **L0-L3** - L0 = converged B; L1 = B timeout / not converged / over
  ``max_nodes`` -> A with a *fresh* ``a_budget_ms`` slice; L2 = A timeout ->
  shrunk A (halved fanout / iterations, still bounded by A + total budget);
  L3 = seeds only, no graph needed.  All four levels return the same schema.
* **Candidates** - ``search.candidate.threshold`` / ``search.candidate.cap`` /
  ``edge.edge_floor`` and ``search.explore.*`` are injected through
  :class:`AssocConfig`; nothing defaulted or written in the algorithm.
  ``diversity_weight`` / ``validity_weight`` are secondary ranking keys and
  exploration signals; primary candidate ordering is by energy.
* **Generalisation** - outputs are associative inferences only: every
  candidate/assoc payload marks ``inference_only=True`` / ``fact=False`` and
  no assertion text is generated.  Exploration candidates are returned through
  the normal ``candidates`` list (so they are exposed/feedback through the
  ordinary retrieval path); this module never writes U/A/P or storage.

All configuration arrives via :func:`config_from_parameters` (ParameterStore)
or a caller-injected :class:`AssocConfig`; M1 does not import M2.  Time is
judged by injectable ``clock`` callables and absolute deadlines (monotonic
seconds), so tests never sleep on budgets.
"""

from __future__ import annotations

import math
import sqlite3
import time
from collections import deque
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping

from ..storage import compose_related_weight
from .expansion import is_anchor_node

ALGORITHM_VERSION = "v5.1-b-damping-1"
INFERENCE_NOTICE = (
    "关联联想结果，仅用于候选排序与曝光，不构成事实断言；"
    "如需沉淀为事实须另行提供范围与证据。"
)
_MODES = ("auto", "B", "A", "L1", "L2", "L3", "seed")


# ---------------------------------------------------------------------------
# Configuration (injected, never defaulted inside the algorithm)
# ---------------------------------------------------------------------------


def _require_bool(name: str, value: Any) -> bool:
    if not isinstance(value, bool):
        raise ValueError(f"{name} must be a boolean")
    return value


def _require_int(name: str, value: Any, minimum: int, maximum: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"{name} must be an integer")
    if value < minimum or value > maximum:
        raise ValueError(f"{name} must be within [{minimum}, {maximum}]")
    return value


def _require_number(
    name: str, value: Any, minimum: float, maximum: float, *, exclusive_min: bool = False
) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{name} must be a number")
    number = float(value)
    if not math.isfinite(number):
        raise ValueError(f"{name} must be finite")
    if exclusive_min:
        if number <= minimum or number > maximum:
            raise ValueError(f"{name} must be within ({minimum}, {maximum}]")
    elif number < minimum or number > maximum:
        raise ValueError(f"{name} must be within [{minimum}, {maximum}]")
    return number


@dataclass(frozen=True)
class AssocConfig:
    """Every tunable of T-1832; unique source is the M2 ParameterStore.

    Field names are local; :func:`config_from_parameters` maps the frozen
    registry keys (``search.related.*`` / ``search.assoc.*`` /
    ``search.candidate.*`` / ``search.explore.*`` / ``edge.edge_floor`` /
    ``edge.structural.*``).  There are **no defaults** here.
    """

    related_enabled: bool
    restart_alpha: float
    max_iters: int
    epsilon: float
    fanout: int
    assoc_lambda: float
    assoc_mu: float
    diversity_weight: float
    validity_weight: float
    max_nodes: int
    assoc_budget_ms: int
    damping_budget_ms: int
    a_budget_ms: int
    candidate_threshold: float
    candidate_cap: int
    edge_floor: float
    explore_enabled: bool
    explore_quota_ratio: float
    explore_budget_ms: int
    structural_up_weight: float
    structural_down_weight: float

    def __post_init__(self) -> None:
        _require_bool("related_enabled", self.related_enabled)
        _require_bool("explore_enabled", self.explore_enabled)
        object.__setattr__(
            self,
            "restart_alpha",
            _require_number("restart_alpha", self.restart_alpha, 0.05, 0.35),
        )
        object.__setattr__(
            self, "max_iters", _require_int("max_iters", self.max_iters, 1, 200)
        )
        object.__setattr__(
            self,
            "epsilon",
            _require_number("epsilon", self.epsilon, 0.0, 0.1, exclusive_min=True),
        )
        object.__setattr__(
            self, "fanout", _require_int("fanout", self.fanout, 10, 100)
        )
        for name in ("assoc_lambda", "assoc_mu", "diversity_weight", "validity_weight"):
            object.__setattr__(
                self, name, _require_number(name, getattr(self, name), 0.0, 1.0)
            )
        object.__setattr__(
            self, "max_nodes", _require_int("max_nodes", self.max_nodes, 100, 1_000_000)
        )
        object.__setattr__(
            self,
            "assoc_budget_ms",
            _require_int("assoc_budget_ms", self.assoc_budget_ms, 10, 100_000),
        )
        object.__setattr__(
            self,
            "damping_budget_ms",
            _require_int("damping_budget_ms", self.damping_budget_ms, 1, 100_000),
        )
        object.__setattr__(
            self,
            "a_budget_ms",
            _require_int("a_budget_ms", self.a_budget_ms, 1, 100_000),
        )
        object.__setattr__(
            self,
            "candidate_threshold",
            _require_number("candidate_threshold", self.candidate_threshold, 0.0, 1.0),
        )
        object.__setattr__(
            self,
            "candidate_cap",
            _require_int("candidate_cap", self.candidate_cap, 20, 500),
        )
        object.__setattr__(
            self,
            "edge_floor",
            _require_number("edge_floor", self.edge_floor, 0.0, 0.2),
        )
        object.__setattr__(
            self,
            "explore_quota_ratio",
            _require_number("explore_quota_ratio", self.explore_quota_ratio, 0.1, 0.2),
        )
        object.__setattr__(
            self,
            "explore_budget_ms",
            _require_int("explore_budget_ms", self.explore_budget_ms, 2, 1000),
        )
        for name in ("structural_up_weight", "structural_down_weight"):
            object.__setattr__(
                self, name, _require_number(name, getattr(self, name), 0.0, 1.0)
            )

    def as_dict(self) -> dict[str, Any]:
        return {name: getattr(self, name) for name in self.__dataclass_fields__}


def _param_bool(parameters: Any, key: str) -> bool:
    getter = getattr(parameters, "get_bool", None)
    value = getter(key) if callable(getter) else parameters.get(key)
    if not isinstance(value, bool):
        raise ValueError(f"{key} must be a boolean")
    return value


def _param_int(parameters: Any, key: str) -> int:
    getter = getattr(parameters, "get_int", None)
    value = getter(key) if callable(getter) else parameters.get(key)
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"{key} must be an integer")
    return value


def _param_number(parameters: Any, key: str) -> float:
    value = parameters.get(key)
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{key} must be a number")
    return float(value)


def config_from_parameters(parameters: Any) -> AssocConfig:
    """Read all T-1832 keys from the single ParameterStore (duck typed).

    The store is read on every call; the port adapter calls this per query so
    hot-reloaded registry values take effect without any cached defaults.
    """

    return AssocConfig(
        related_enabled=_param_bool(parameters, "search.related.enabled"),
        restart_alpha=_param_number(parameters, "search.related.restart_alpha"),
        max_iters=_param_int(parameters, "search.related.max_iters"),
        epsilon=_param_number(parameters, "search.related.epsilon"),
        fanout=_param_int(parameters, "search.related.fanout"),
        assoc_lambda=_param_number(parameters, "search.related.lambda"),
        assoc_mu=_param_number(parameters, "search.related.mu"),
        diversity_weight=_param_number(parameters, "search.related.diversity_weight"),
        validity_weight=_param_number(parameters, "search.related.validity_weight"),
        max_nodes=_param_int(parameters, "search.related.max_nodes"),
        assoc_budget_ms=_param_int(parameters, "search.assoc.budget_ms"),
        damping_budget_ms=_param_int(parameters, "search.assoc.damping_budget_ms"),
        a_budget_ms=_param_int(parameters, "search.assoc.a_budget_ms"),
        candidate_threshold=_param_number(parameters, "search.candidate.threshold"),
        candidate_cap=_param_int(parameters, "search.candidate.cap"),
        edge_floor=_param_number(parameters, "edge.edge_floor"),
        explore_enabled=_param_bool(parameters, "search.explore.enabled"),
        explore_quota_ratio=_param_number(parameters, "search.explore.quota_ratio"),
        explore_budget_ms=_param_int(parameters, "search.explore.budget_ms"),
        structural_up_weight=_param_number(parameters, "edge.structural.up_weight"),
        structural_down_weight=_param_number(parameters, "edge.structural.down_weight"),
    )


# ---------------------------------------------------------------------------
# Read-only adjacency
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Arc:
    """One directed propagation arc."""

    target: str
    weight: float
    relation: str  # "related" | "structural"
    channel: str  # "related" | "structural:up" | "structural:down"
    edge_id: str = ""
    direction: str = ""  # "" | "up" | "down"


@dataclass(frozen=True)
class Adjacency:
    """Prepared read-only graph (directed arcs, fanout already truncated)."""

    neighbors: Mapping[str, tuple[Arc, ...]]
    nodes: tuple[str, ...]
    edge_count: int = 0
    edge_floor_filtered: int = 0
    fanout_truncated: int = 0
    supersede_ignored: int = 0
    other_ignored: int = 0
    self_loops_ignored: int = 0
    invalid_skipped: int = 0
    zero_weight_skipped: int = 0

    @property
    def node_count(self) -> int:
        return len(self.nodes)


def _attr(obj: Any, key: str, default: Any = None) -> Any:
    if isinstance(obj, Mapping):
        return obj.get(key, default)
    return getattr(obj, key, default)


def _edge_type(edge: Any) -> str:
    value = _attr(edge, "type")
    if value is None:
        value = _attr(edge, "edge_type")
    if value is None:
        value = _attr(edge, "relation")
    return str(value) if value is not None else ""


def _edge_id(edge: Any) -> str:
    value = _attr(edge, "id")
    if value is None:
        value = _attr(edge, "edge_id")
    return str(value) if value is not None else ""


def _node_id(value: Any) -> str | None:
    if isinstance(value, str) and value:
        return value
    return None


def _resolve_related_weight(
    edge: Any,
    edge_id: str,
    resolver: Mapping[str, Any] | Callable[[Any], Any] | None,
) -> float | None:
    value: Any = None
    if callable(resolver):
        value = resolver(edge)
    elif isinstance(resolver, Mapping):
        if edge_id in resolver:
            value = resolver[edge_id]
        else:
            value = _attr(edge, "weight")
    else:
        value = _attr(edge, "weight")
    if value is None:
        value = _attr(edge, "w")
    if value is None or isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    number = float(value)
    if not math.isfinite(number) or number < 0.0:
        return None
    return number


def build_adjacency(
    edges: Iterable[Any],
    params: AssocConfig,
    *,
    related_weights: Mapping[str, Any] | Callable[[Any], Any] | None = None,
    node_ids: Iterable[str] | None = None,
) -> Adjacency:
    """Build a read-only directed adjacency from edges (never mutates input).

    * related edges are undirected (both arcs, read-time composed weight);
    * structural edges are directed: ``src -> dst`` carries
      ``edge.structural.up_weight`` (stored lower -> upper) and ``dst -> src``
      carries ``edge.structural.down_weight``; the ``lambda`` multiplier is
      applied at propagation time, not here;
    * supersede edges are ignored completely (no nodes, no arcs, no energy);
    * ``edge_floor`` filters arcs whose raw weight is below the floor
      (retrieval-only, no storage effect);
    * at most ``fanout`` arcs per source are kept (highest weight first).

    ``related_weights`` supplies the read-time composed weight for related
    edges (mapping by edge id or callable); when omitted the edge's ``weight``
    attribute is used (convenience for pure tests).
    """

    if not isinstance(params, AssocConfig):
        raise TypeError("params must be an AssocConfig")
    raw: dict[str, list[Arc]] = {}
    all_nodes: set[str] = set()
    floor_filtered = 0
    fanout_truncated = 0
    supersede_ignored = 0
    other_ignored = 0
    self_loops_ignored = 0
    invalid_skipped = 0
    zero_weight_skipped = 0
    if node_ids is not None:
        for item in node_ids:
            if isinstance(item, str) and item:
                all_nodes.add(item)
    for edge in edges:
        edge_type = _edge_type(edge)
        edge_id = _edge_id(edge)
        if edge_type == "supersede":
            supersede_ignored += 1
            continue
        if edge_type not in ("related", "structural"):
            other_ignored += 1
            continue
        src = _node_id(_attr(edge, "src_id"))
        dst = _node_id(_attr(edge, "dst_id"))
        if src is None or dst is None:
            other_ignored += 1
            continue
        all_nodes.add(src)
        all_nodes.add(dst)
        if edge_type == "related":
            weight = _resolve_related_weight(edge, edge_id, related_weights)
            if weight is None:
                invalid_skipped += 1
                continue
            if weight <= 0.0:
                zero_weight_skipped += 1
                continue
            if weight < params.edge_floor:
                floor_filtered += 1
                continue
            if src == dst:
                self_loops_ignored += 1
                continue
            raw.setdefault(src, []).append(
                Arc(target=dst, weight=weight, relation="related", channel="related", edge_id=edge_id)
            )
            raw.setdefault(dst, []).append(
                Arc(target=src, weight=weight, relation="related", channel="related", edge_id=edge_id)
            )
        else:
            directions = (
                (src, dst, params.structural_up_weight, "structural:up", "up"),
                (dst, src, params.structural_down_weight, "structural:down", "down"),
            )
            for source, target, coefficient, channel, direction in directions:
                if not math.isfinite(float(coefficient)) or coefficient < 0.0:
                    invalid_skipped += 1
                    continue
                if coefficient <= 0.0:
                    continue
                if coefficient < params.edge_floor:
                    floor_filtered += 1
                    continue
                if source == target:
                    self_loops_ignored += 1
                    continue
                raw.setdefault(source, []).append(
                    Arc(
                        target=target,
                        weight=float(coefficient),
                        relation="structural",
                        channel=channel,
                        edge_id=edge_id,
                        direction=direction,
                    )
                )
    neighbors: dict[str, tuple[Arc, ...]] = {}
    for node, arcs in raw.items():
        def effective_sort_key(arc: Arc) -> tuple[Any, ...]:
            effective = (
                arc.weight * params.assoc_lambda
                if arc.relation == "structural"
                else arc.weight
            )
            return (
                -effective,
                arc.target,
                arc.relation,
                arc.channel,
                arc.edge_id,
            )

        ordered = sorted(
            arcs,
            key=effective_sort_key,
        )
        if len(ordered) > params.fanout:
            fanout_truncated += len(ordered) - params.fanout
            ordered = ordered[: params.fanout]
        neighbors[node] = tuple(ordered)
    edge_count = sum(len(items) for items in neighbors.values())
    return Adjacency(
        neighbors=neighbors,
        nodes=tuple(sorted(all_nodes)),
        edge_count=edge_count,
        edge_floor_filtered=floor_filtered,
        fanout_truncated=fanout_truncated,
        supersede_ignored=supersede_ignored,
        other_ignored=other_ignored,
        self_loops_ignored=self_loops_ignored,
        invalid_skipped=invalid_skipped,
        zero_weight_skipped=zero_weight_skipped,
    )


def _coerce_arc(item: Any) -> Arc | None:
    target: Any = None
    weight: Any = None
    relation = "related"
    channel: str | None = None
    direction = ""
    edge_id = ""
    if isinstance(item, Arc):
        return item
    if isinstance(item, Mapping):
        target = item.get("target", item.get("node_id", item.get("dst")))
        for key in ("weight", "w"):
            if key in item and item[key] is not None:
                weight = item[key]
                break
        relation = str(item.get("relation", "related"))
        channel = item.get("channel")
        direction = str(item.get("direction", ""))
        edge_id = str(item.get("edge_id", item.get("id", "")) or "")
    elif isinstance(item, (tuple, list)):
        if len(item) >= 2:
            target, weight = item[0], item[1]
            if len(item) >= 3 and item[2] is not None:
                raw_relation = item[2]
                if isinstance(raw_relation, Arc):
                    return raw_relation
                text = str(raw_relation)
                if text.startswith("structural:"):
                    relation, channel = "structural", text
                elif text in ("structural", "related"):
                    relation = text
                else:
                    return None
            if len(item) >= 4 and item[3] is not None:
                channel = str(item[3])
            if len(item) >= 5 and item[4] is not None:
                edge_id = str(item[4])
    else:
        target = getattr(item, "target", None)
        weight = getattr(item, "weight", None)
        raw_relation = getattr(item, "relation", None) or getattr(item, "channel", None)
        if isinstance(raw_relation, str):
            if raw_relation.startswith("structural:"):
                relation, channel = "structural", raw_relation
            elif raw_relation in ("structural", "related"):
                relation = raw_relation
            else:
                return None
        channel = getattr(item, "channel", channel)
        edge_id = str(getattr(item, "edge_id", "") or "")
    if not isinstance(target, str) or not target:
        return None
    if weight is None or isinstance(weight, bool) or not isinstance(weight, (int, float)):
        return None
    number = float(weight)
    if not math.isfinite(number) or number < 0.0:
        return None
    if relation == "structural":
        if not direction:
            if isinstance(channel, str) and ":" in channel:
                direction = channel.split(":", 1)[1]
            else:
                direction = "up"
        if direction not in ("up", "down"):
            return None
        if not channel:
            channel = f"structural:{direction}"
    else:
        relation = "related"
        channel = channel or "related"
    return Arc(
        target=target,
        weight=number,
        relation=relation,
        channel=str(channel),
        edge_id=edge_id,
        direction=direction,
    )


def _normalize_adjacency(adjacency: Any) -> Adjacency:
    if isinstance(adjacency, Adjacency):
        return adjacency
    if not isinstance(adjacency, Mapping):
        raise ValueError("adjacency must be an Adjacency or a mapping of neighbors")
    neighbors: dict[str, tuple[Arc, ...]] = {}
    nodes: set[str] = set()
    truncated = 0
    for node, items in adjacency.items():
        if not isinstance(node, str) or not node:
            continue
        nodes.add(node)
        arcs: list[Arc] = []
        if items is not None and not isinstance(items, (str, bytes, Mapping)):
            try:
                iterable = list(items)
            except TypeError:
                iterable = []
            for item in iterable:
                arc = _coerce_arc(item)
                if arc is None:
                    continue
                arcs.append(arc)
                nodes.add(arc.target)
        neighbors[node] = tuple(arcs)
    edge_count = sum(len(items) for items in neighbors.values())
    return Adjacency(
        neighbors=neighbors,
        nodes=tuple(sorted(nodes)),
        edge_count=edge_count,
        fanout_truncated=truncated,
    )


# ---------------------------------------------------------------------------
# Core helpers
# ---------------------------------------------------------------------------


def _normalize_seeds(seeds: Any) -> dict[str, float]:
    if isinstance(seeds, Mapping):
        items = list(seeds.items())
    elif seeds is None:
        items = []
    elif isinstance(seeds, (str, bytes)):
        items = [(seeds, 1.0)]
    else:
        try:
            items = [(item, 1.0) for item in seeds]
        except TypeError:
            items = []
    raw: dict[str, float] = {}
    for key, value in items:
        if not isinstance(key, str) or not key:
            continue
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            continue
        number = float(value)
        if not math.isfinite(number) or number <= 0.0:
            continue
        raw[key] = raw.get(key, 0.0) + number
    total = sum(raw.values())
    if total <= 0.0:
        return {}
    return {key: raw[key] / total for key in sorted(raw)}


def _outgoing(adjacency: Adjacency, params: AssocConfig) -> dict[str, tuple[tuple[Arc, float], ...]]:
    """Effective outgoing arcs per node with runtime fanout truncation.

    ``lambda`` scales structural arcs only; related arcs use the read-time
    composed weight as-is.  Fanout is re-applied here so callers passing a raw
    neighbor mapping get the same externally tunable fanout behaviour.
    """

    result: dict[str, tuple[tuple[Arc, float], ...]] = {}
    for node, arcs in adjacency.neighbors.items():
        weighted: list[tuple[Arc, float]] = []
        for arc in arcs:
            if not isinstance(arc, Arc):
                continue
            weight = arc.weight
            if not math.isfinite(weight) or weight <= 0.0:
                continue
            effective = (
                weight * params.assoc_lambda if arc.relation == "structural" else weight
            )
            if not math.isfinite(effective) or effective <= 0.0:
                continue
            weighted.append((arc, float(effective)))
        weighted.sort(
            key=lambda pair: (
                -pair[1],
                pair[0].target,
                pair[0].channel,
                pair[0].edge_id,
            )
        )
        if len(weighted) > params.fanout:
            weighted = weighted[: params.fanout]
        result[node] = tuple(weighted)
    return result


def _transitions(
    outgoing: Mapping[str, tuple[tuple[Arc, float], ...]]
) -> dict[str, tuple[tuple[str, float, Arc], ...]]:
    result: dict[str, tuple[tuple[str, float, Arc], ...]] = {}
    for node, arcs in outgoing.items():
        total = sum(effective for _arc, effective in arcs)
        if total <= 0.0:
            continue
        result[node] = tuple(
            (arc.target, effective / total, arc) for arc, effective in arcs
        )
    return result


def _ranking(energies: Mapping[str, float]) -> list[dict[str, Any]]:
    return [
        {"node_id": node, "energy": float(energy)}
        for node, energy in sorted(energies.items(), key=lambda pair: (-pair[1], pair[0]))
    ]


# ---------------------------------------------------------------------------
# Algorithm B: restart-damped diffusion
# ---------------------------------------------------------------------------


def run_damping(
    seeds: Mapping[str, float] | Iterable[str],
    adjacency: Any,
    params: AssocConfig,
    *,
    clock: Callable[[], float] | None = None,
    deadline: float | None = None,
) -> dict[str, Any]:
    """Run damped diffusion B and return energies (pure, read-only).

    ``new[v] = alpha * seed[v] + beta * sum_u p[u] * P(u->v)`` with
    ``beta = (1 - restart_alpha) * (1 - assoc_mu)``; ``P`` is the
    fanout-truncated, out-normalised transition mixture where structural arcs
    are scaled by ``assoc_lambda``.  Iteration stops on convergence
    (``max_abs_delta < epsilon``), ``max_iters`` or the injected deadline.
    A graph larger than ``max_nodes`` is refused *before* iterating
    (``refused=True``, ``stop_reason="max_nodes"``) so the cascade can fall
    through to chain A.  Energies are always finite and non-negative.
    """

    if not isinstance(params, AssocConfig):
        raise TypeError("params must be an AssocConfig")
    tick = clock or time.monotonic
    seed_vec = _normalize_seeds(seeds)
    adjacency_norm = _normalize_adjacency(adjacency)
    result: dict[str, Any] = {
        "energies": dict(seed_vec),
        "seed_share": 1.0 if seed_vec else 0.0,
        "iterations": 0,
        "converged": False,
        "timed_out": False,
        "refused": False,
        "stop_reason": "no_seeds",
        "node_count": adjacency_norm.node_count,
        "edge_count": adjacency_norm.edge_count,
        "ranking": [],
        "max_delta": 0.0,
    }
    if not seed_vec:
        result["converged"] = True
        result["ranking"] = _ranking(seed_vec)
        return result
    if adjacency_norm.node_count > params.max_nodes:
        result["refused"] = True
        result["stop_reason"] = "max_nodes"
        result["ranking"] = _ranking(seed_vec)
        return result
    now = tick()
    resolved_deadline = (
        float(deadline)
        if deadline is not None
        else now + float(params.damping_budget_ms) / 1000.0
    )
    outgoing = _outgoing(adjacency_norm, params)
    transitions = _transitions(outgoing)
    energies: dict[str, float] = dict(seed_vec)
    alpha = params.restart_alpha
    beta = (1.0 - alpha) * (1.0 - params.assoc_mu)
    converged = False
    timed_out = False
    iterations = 0
    max_delta = 0.0
    for _ in range(params.max_iters):
        if tick() >= resolved_deadline:
            timed_out = True
            break
        flow: dict[str, float] = {}
        for node, mass in energies.items():
            if mass <= 0.0:
                continue
            for target, probability, _arc in transitions.get(node, ()):
                flow[target] = flow.get(target, 0.0) + mass * probability
        touched = set(energies) | set(flow) | set(seed_vec)
        new_energies: dict[str, float] = {}
        delta = 0.0
        for node in touched:
            value = alpha * seed_vec.get(node, 0.0) + beta * flow.get(node, 0.0)
            if not math.isfinite(value) or value < 0.0:
                value = 0.0
            old = energies.get(node, 0.0)
            difference = abs(value - old)
            if difference > delta:
                delta = difference
            if value > 0.0:
                new_energies[node] = value
        energies = new_energies
        iterations += 1
        max_delta = delta
        if delta < params.epsilon:
            converged = True
            break
    stop_reason = (
        "budget" if timed_out else ("converged" if converged else "max_iters")
    )
    total = sum(energies.values())
    seed_share = (
        sum(energies.get(node, 0.0) for node in seed_vec) / total
        if total > 0.0
        else 0.0
    )
    result.update(
        {
            "energies": energies,
            "seed_share": float(seed_share),
            "iterations": iterations,
            "converged": converged,
            "timed_out": timed_out,
            "stop_reason": stop_reason,
            "ranking": _ranking(energies),
            "max_delta": float(max_delta),
        }
    )
    return result


# ---------------------------------------------------------------------------
# Algorithm A: chain expansion (degradation fallback)
# ---------------------------------------------------------------------------


def run_chain_a(
    seeds: Mapping[str, float] | Iterable[str],
    adjacency: Any,
    params: AssocConfig,
    *,
    clock: Callable[[], float] | None = None,
    deadline: float | None = None,
    shrink: bool = False,
) -> dict[str, Any]:
    """Chain expansion A from seeds (bounded frontier walk, read-only).

    Each hop multiplies the previous score by ``w / max_edge * (1 - mu)``;
    nodes below ``candidate_threshold`` (halved when ``shrink``) are pruned.
    Normal mode walks up to ``max_iters`` hops with a frontier of ``fanout``
    nodes; ``shrink=True`` (L2) halves both the hop limit and the frontier and
    halves the pruning floor.  The walk is acyclic (visited set) and ends when
    the frontier is empty, the hop limit is reached, or the deadline expires.
    """

    if not isinstance(params, AssocConfig):
        raise TypeError("params must be an AssocConfig")
    tick = clock or time.monotonic
    seed_vec = _normalize_seeds(seeds)
    adjacency_norm = _normalize_adjacency(adjacency)
    hop_limit = max(1, params.max_iters // 2) if shrink else params.max_iters
    frontier_limit = max(1, params.fanout // 2) if shrink else params.fanout
    result: dict[str, Any] = {
        "energies": dict(seed_vec),
        "seed_share": 1.0 if seed_vec else 0.0,
        "iterations": 0,
        "converged": True,
        "timed_out": False,
        "stop_reason": "no_seeds",
        "node_count": adjacency_norm.node_count,
        "edge_count": adjacency_norm.edge_count,
        "ranking": [],
        "parents": {},
        "truncated": False,
        "effective_hop_limit": hop_limit,
        "effective_frontier_limit": frontier_limit,
        "shrink": bool(shrink),
    }
    if not seed_vec:
        result["ranking"] = _ranking(seed_vec)
        return result
    now = tick()
    resolved_deadline = (
        float(deadline)
        if deadline is not None
        else now + float(params.a_budget_ms) / 1000.0
    )
    outgoing = _outgoing(adjacency_norm, params)
    max_edge = 1.0
    for arcs in outgoing.values():
        for _arc, effective in arcs:
            if effective > max_edge:
                max_edge = effective
    retention = 1.0 - min(0.99, params.assoc_mu)
    floor = params.candidate_threshold * (0.5 if shrink else 1.0)
    energies: dict[str, float] = dict(seed_vec)
    parents: dict[str, tuple[str, Arc]] = {}
    visited = set(seed_vec)
    frontier = sorted(seed_vec.items(), key=lambda pair: (-pair[1], pair[0]))[
        :frontier_limit
    ]
    timed_out = False
    truncated = False
    iterations = 0
    stop_reason = "frontier_exhausted"
    for _hop in range(hop_limit):
        if tick() >= resolved_deadline:
            timed_out = True
            stop_reason = "budget"
            break
        iterations += 1
        next_best: dict[str, tuple[float, str, Arc]] = {}
        for node, mass in frontier:
            for arc, effective in outgoing.get(node, ()):
                target = arc.target
                if target in visited:
                    continue
                candidate = mass * (effective / max_edge) * retention
                if candidate < floor:
                    continue
                existing = next_best.get(target)
                if existing is None or candidate > existing[0] + 1e-15:
                    next_best[target] = (candidate, node, arc)
                elif abs(candidate - existing[0]) <= 1e-15 and (
                    node,
                    arc.channel,
                    arc.edge_id,
                ) < (existing[1], existing[2].channel, existing[2].edge_id):
                    next_best[target] = (candidate, node, arc)
        if not next_best:
            stop_reason = "frontier_exhausted"
            break
        for target, (score, previous, arc) in next_best.items():
            if score > energies.get(target, 0.0):
                energies[target] = score
                parents[target] = (previous, arc)
            visited.add(target)
        ordered_next = sorted(
            next_best.items(), key=lambda pair: (-pair[1][0], pair[0])
        )
        if len(ordered_next) > frontier_limit:
            truncated = True
            ordered_next = ordered_next[:frontier_limit]
        frontier = [(target, entry[0]) for target, entry in ordered_next]
    else:
        stop_reason = "hop_limit"
    if timed_out:
        stop_reason = "budget"
    total = sum(energies.values())
    seed_share = (
        sum(energies.get(node, 0.0) for node in seed_vec) / total
        if total > 0.0
        else 0.0
    )
    result.update(
        {
            "energies": energies,
            "seed_share": float(seed_share),
            "iterations": iterations,
            "converged": not timed_out,
            "timed_out": timed_out,
            "stop_reason": stop_reason,
            "ranking": _ranking(energies),
            "parents": parents,
            "truncated": truncated,
        }
    )
    return result


# ---------------------------------------------------------------------------
# Paths / candidate selection
# ---------------------------------------------------------------------------


def _seed_candidates(
    seeds_norm: Mapping[str, float], params: AssocConfig
) -> list[dict[str, Any]]:
    ordered = sorted(seeds_norm.items(), key=lambda pair: (-pair[1], pair[0]))[
        : params.candidate_cap
    ]
    entries: list[dict[str, Any]] = []
    for node, score in ordered:
        entries.append(
            {
                "node_id": node,
                "score": float(score),
                "energy": float(score),
                "channels": ["seed"],
                "sources": ["seed"],
                "path": [node],
                "path_channels": [],
                "edge_ids": [],
                "edge_weights": [],
                "seed": node,
                "depth": 0,
                "explore": False,
                "pheromone": 0.0,
                "validity": 1.0,
                "diversity": 1.0,
                "inference_only": True,
            }
        )
    return entries


def _candidate_from_info(
    node_id: str,
    score: float,
    info: Mapping[str, Any],
    *,
    explore: bool,
    pheromone: float,
) -> dict[str, Any]:
    channels: list[str] = []
    for channel in info.get("path_channels") or ():
        if channel not in channels:
            channels.append(channel)
    if not channels:
        channels = ["seed"]
    sources = list(channels)
    if explore and "explore" not in sources:
        sources.append("explore")
    path = list(info.get("path") or [node_id])
    return {
        "node_id": node_id,
        "score": float(score),
        "energy": float(score),
        "channels": channels,
        "sources": sources,
        "path": path,
        "path_channels": list(info.get("path_channels") or ()),
        "edge_ids": list(info.get("edge_ids") or ()),
        "edge_weights": [float(weight) for weight in (info.get("edge_weights") or ())],
        "seed": str(info.get("seed") or path[0]),
        "depth": max(0, len(path) - 1),
        "explore": bool(explore),
        "pheromone": float(pheromone),
        "validity": float(info.get("validity", 1.0)),
        "diversity": float(info.get("diversity", 0.0)),
        "inference_only": True,
    }


def _chain_from_parents(
    node: str,
    parent_for: Mapping[str, tuple[str, Arc]],
    seeds_norm: Mapping[str, float],
) -> tuple[list[str], list[Arc]] | None:
    reverse_nodes = [node]
    reverse_arcs: list[Arc] = []
    current = node
    seen: set[str] = set()
    while current not in seeds_norm:
        if current in seen:
            return None
        seen.add(current)
        item = parent_for.get(current)
        if item is None:
            return None
        previous, arc = item
        if arc.target != current or not isinstance(previous, str):
            return None
        reverse_arcs.append(arc)
        reverse_nodes.append(previous)
        current = previous
        if len(reverse_nodes) > len(parent_for) + len(seeds_norm) + 2:
            return None
    reverse_nodes.reverse()
    reverse_arcs.reverse()
    return reverse_nodes, reverse_arcs


def _bfs_parents(
    outgoing: Mapping[str, tuple[tuple[Arc, float], ...]],
    seed_ids: Iterable[str],
) -> dict[str, tuple[str, Arc]]:
    seeds_sorted = sorted(set(seed_ids))
    queue = deque(seeds_sorted)
    seen = set(seeds_sorted)
    parent: dict[str, tuple[str, Arc]] = {}
    while queue:
        node = queue.popleft()
        for arc, _effective in outgoing.get(node, ()):
            target = arc.target
            if target in seen:
                continue
            seen.add(target)
            parent[target] = (node, arc)
            queue.append(target)
    return parent


def _path_metadata(
    adjacency: Adjacency,
    seeds_norm: Mapping[str, float],
    energies: Mapping[str, float],
    params: AssocConfig,
    *,
    parents: Mapping[str, tuple[str, Arc]] | None = None,
) -> dict[str, dict[str, Any]]:
    outgoing = _outgoing(adjacency, params)
    transitions = _transitions(outgoing)
    support: dict[str, list[float]] = {}
    for node in sorted(outgoing):
        mass = energies.get(node, 0.0)
        if mass <= 0.0:
            continue
        for target, probability, _arc in transitions.get(node, ()):
            support.setdefault(target, []).append(mass * probability)
    parent_for: dict[str, tuple[str, Arc]]
    if parents is not None:
        parent_for = dict(parents)
    else:
        best: dict[str, float] = {}
        parent_for = {}
        for node in sorted(outgoing):
            mass = energies.get(node, 0.0)
            if mass <= 0.0:
                continue
            for target, probability, arc in transitions.get(node, ()):
                contribution = mass * probability
                if contribution > best.get(target, -math.inf):
                    best[target] = contribution
                    parent_for[target] = (node, arc)
    bfs_parent = _bfs_parents(outgoing, seeds_norm.keys())
    result: dict[str, dict[str, Any]] = {}
    for node in energies:
        if node in seeds_norm:
            result[node] = {
                "path": [node],
                "path_channels": [],
                "edge_ids": [],
                "edge_weights": [],
                "seed": node,
                "validity": 1.0,
                "diversity": 1.0,
                "depth": 0,
            }
            continue
        chain = _chain_from_parents(node, parent_for, seeds_norm)
        if chain is None:
            chain = _chain_from_parents(node, bfs_parent, seeds_norm)
        if chain is None:
            continue
        path_nodes, path_arcs = chain
        raw_weights = [float(arc.weight) for arc in path_arcs]
        validity = (
            sum(raw_weights) / len(raw_weights) if raw_weights else 1.0
        )
        supports = support.get(node) or []
        total_support = sum(supports)
        if total_support > 0.0:
            diversity = 1.0 - (max(supports) / total_support)
            diversity = max(0.0, min(1.0, diversity))
        else:
            diversity = 0.0
        result[node] = {
            "path": path_nodes,
            "path_channels": [arc.channel for arc in path_arcs],
            "edge_ids": [arc.edge_id for arc in path_arcs],
            "edge_weights": raw_weights,
            "seed": path_nodes[0],
            "validity": float(validity),
            "diversity": float(diversity),
            "depth": len(path_arcs),
        }
    return result


def _incident_pheromones(adjacency: Adjacency) -> dict[str, float]:
    values: dict[str, float] = {}
    for node, arcs in adjacency.neighbors.items():
        for arc in arcs:
            if arc.relation != "related":
                continue
            current = values.get(node, 0.0)
            if arc.weight > current:
                values[node] = float(arc.weight)
            current = values.get(arc.target, 0.0)
            if arc.weight > current:
                values[arc.target] = float(arc.weight)
    return values


def _rank_key(params: AssocConfig) -> Callable[[Mapping[str, Any]], tuple[Any, ...]]:
    def key(candidate: Mapping[str, Any]) -> tuple[Any, ...]:
        secondary = (
            params.diversity_weight * float(candidate.get("diversity", 0.0))
            + params.validity_weight * float(candidate.get("validity", 0.0))
        )
        return (
            -float(candidate.get("energy", 0.0)),
            -secondary,
            str(candidate.get("node_id", "")),
        )

    return key


def _empty_candidate_stats(
    params: AssocConfig,
    *,
    seed_only: bool,
    total_selected: int,
    threshold_passed: int = 0,
    energy_positive: int = 0,
    normal_available: int = 0,
    normal_selected: int = 0,
    explore_pool: int = 0,
    explore_selected: int = 0,
    explore_truncated: bool = False,
    explore_ratio: float = 0.0,
    dropped_by_threshold: int = 0,
    dropped_by_cap_or_quota: int = 0,
) -> dict[str, Any]:
    return {
        "threshold": float(params.candidate_threshold),
        "cap": int(params.candidate_cap),
        "seed_only": bool(seed_only),
        "energy_positive": int(energy_positive),
        "threshold_passed": int(threshold_passed),
        "normal_available": int(normal_available),
        "normal_selected": int(normal_selected),
        "explore_pool": int(explore_pool),
        "explore_selected": int(explore_selected),
        "explore_ratio": float(explore_ratio),
        "explore_truncated": bool(explore_truncated),
        "total_selected": int(total_selected),
        "dropped_by_threshold": int(dropped_by_threshold),
        "dropped_by_cap_or_quota": int(dropped_by_cap_or_quota),
    }


def _select_candidates(
    adjacency: Adjacency,
    seeds_norm: Mapping[str, float],
    energies: Mapping[str, float],
    params: AssocConfig,
    *,
    paths: Mapping[str, Mapping[str, Any]],
    recall_allowed: set[str] | None,
    clock: Callable[[], float],
    explore_deadline: float,
) -> tuple[list[dict[str, Any]], dict[str, Any], list[dict[str, Any]], dict[str, Any]]:
    pheromones = _incident_pheromones(adjacency)
    rank_key = _rank_key(params)

    def allowed(node: str) -> bool:
        return recall_allowed is None or node in recall_allowed

    normal_meta: list[dict[str, Any]] = []
    energy_positive = 0
    for node in sorted(energies):
        if node in seeds_norm or not allowed(node):
            continue
        energy = float(energies.get(node, 0.0))
        if energy <= 0.0:
            continue
        energy_positive += 1
        if energy < params.candidate_threshold:
            continue
        info = paths.get(node)
        if info is None:
            continue
        normal_meta.append(
            _candidate_from_info(
                node,
                energy,
                info,
                explore=False,
                pheromone=pheromones.get(node, 0.0),
            )
        )
    normal_meta.sort(key=rank_key)
    normal_available = len(normal_meta)
    threshold_passed = normal_available
    cap = params.candidate_cap
    quota = float(params.explore_quota_ratio)

    normal_n = min(normal_available, cap)
    explore_n = 0
    if params.explore_enabled and normal_available > 0:
        if normal_available >= cap - int(cap * quota + 0.5):
            explore_n = int(cap * quota + 0.5)
            normal_n = min(normal_available, cap - explore_n)
        else:
            normal_n = normal_available
            explore_n = int(normal_n * quota / (1.0 - quota) + 0.5)
            explore_n = min(explore_n, cap - normal_n)
    normal_selected = normal_meta[:normal_n]
    selected_ids = {entry["node_id"] for entry in normal_selected}

    explore_pool: list[dict[str, Any]] = []
    if params.explore_enabled and explore_n > 0:
        for node in sorted(energies):
            if node in seeds_norm or node in selected_ids or not allowed(node):
                continue
            energy = float(energies.get(node, 0.0))
            if energy <= 0.0:
                continue
            info = paths.get(node)
            if info is None:
                continue
            explore_pool.append(
                _candidate_from_info(
                    node,
                    energy,
                    info,
                    explore=False,
                    pheromone=pheromones.get(node, 0.0),
                )
            )
        explore_pool.sort(
            key=lambda entry: (
                float(entry["pheromone"]),
                -(
                    params.diversity_weight * float(entry["diversity"])
                    + params.validity_weight * float(entry["validity"])
                ),
                str(entry["node_id"]),
            )
        )
    explore_selected: list[dict[str, Any]] = []
    explore_truncated = False
    if explore_n > 0 and explore_pool:
        if clock() >= explore_deadline:
            explore_truncated = True
        else:
            for entry in explore_pool:
                if len(explore_selected) >= explore_n:
                    break
                if clock() >= explore_deadline:
                    explore_truncated = True
                    break
                marked = dict(entry)
                marked["explore"] = True
                sources = list(marked["sources"])
                if "explore" not in sources:
                    sources.append("explore")
                marked["sources"] = sources
                explore_selected.append(marked)
    # Exploration is a bounded quota, never a tax on the main ranking: if the
    # exploration slice times out (or its pool is short), the reserved slots
    # are backfilled with the next energy-ranked normal candidates (excluding
    # any node already chosen for exploration).
    explore_ids = {entry["node_id"] for entry in explore_selected}
    backfill_limit = min(
        normal_available, max(0, cap - len(explore_selected))
    )
    final_normal: list[dict[str, Any]] = []
    for entry in normal_meta:
        if len(final_normal) >= backfill_limit:
            break
        if entry["node_id"] in explore_ids:
            continue
        final_normal.append(entry)
    normal_selected = final_normal
    final_entries = list(normal_selected) + explore_selected
    final_entries.sort(key=rank_key)
    total_selected = len(final_entries)
    explore_ratio = (
        float(len(explore_selected)) / float(total_selected) if total_selected else 0.0
    )
    stats = _empty_candidate_stats(
        params,
        seed_only=False,
        total_selected=total_selected,
        threshold_passed=threshold_passed,
        energy_positive=energy_positive,
        normal_available=normal_available,
        normal_selected=len(normal_selected),
        explore_pool=len(explore_pool),
        explore_selected=len(explore_selected),
        explore_truncated=explore_truncated,
        explore_ratio=explore_ratio,
        dropped_by_threshold=max(0, energy_positive - threshold_passed),
        dropped_by_cap_or_quota=max(0, normal_available - len(normal_selected))
        + max(0, len(explore_pool) - len(explore_selected)),
    )
    strongest: list[dict[str, Any]] = []
    for entry in [item for item in final_entries if not item["explore"]][:3]:
        path = list(entry["path"])
        strongest.append(
            {
                "nodes": path,
                "seed": entry["seed"],
                "target": entry["node_id"],
                "endpoints": [path[0], path[-1]] if path else [],
                "energy": float(entry["energy"]),
                "channels": list(entry["channels"]),
                "explore": False,
            }
        )
    explore_meta = {
        "enabled": bool(params.explore_enabled),
        "quota_ratio": float(params.explore_quota_ratio),
        "selected": [entry["node_id"] for entry in explore_selected],
        "count": len(explore_selected),
        "ratio": float(explore_ratio),
        "truncated": bool(explore_truncated),
        "budget_ms": float(params.explore_budget_ms),
    }
    return final_entries, stats, strongest, explore_meta


# ---------------------------------------------------------------------------
# Result assembly
# ---------------------------------------------------------------------------


def _empty_budgets(params: AssocConfig) -> dict[str, float]:
    return {
        "total_ms": float(params.assoc_budget_ms),
        "damping_budget_ms": float(params.damping_budget_ms),
        "a_budget_ms": float(params.a_budget_ms),
        "explore_budget_ms": float(params.explore_budget_ms),
        "graph_build_ms": 0.0,
        "b_allocated_ms": 0.0,
        "b_used_ms": 0.0,
        "a_allocated_ms": 0.0,
        "a_used_ms": 0.0,
        "a2_allocated_ms": 0.0,
        "a2_used_ms": 0.0,
        "explore_allocated_ms": 0.0,
        "explore_used_ms": 0.0,
    }


def _graph_info(adjacency: Any) -> dict[str, int]:
    if not isinstance(adjacency, Adjacency):
        return {
            "node_count": 0,
            "edge_count": 0,
            "edge_floor_filtered": 0,
            "fanout_truncated": 0,
            "supersede_ignored": 0,
            "other_ignored": 0,
            "self_loops_ignored": 0,
            "invalid_skipped": 0,
            "zero_weight_skipped": 0,
        }
    return {
        "node_count": int(adjacency.node_count),
        "edge_count": int(adjacency.edge_count),
        "edge_floor_filtered": int(adjacency.edge_floor_filtered),
        "fanout_truncated": int(adjacency.fanout_truncated),
        "supersede_ignored": int(adjacency.supersede_ignored),
        "other_ignored": int(adjacency.other_ignored),
        "self_loops_ignored": int(adjacency.self_loops_ignored),
        "invalid_skipped": int(adjacency.invalid_skipped),
        "zero_weight_skipped": int(adjacency.zero_weight_skipped),
    }


def _assemble_result(
    *,
    level: str,
    method: str,
    reason: str,
    params: AssocConfig,
    seeds_norm: Mapping[str, float],
    energies: Mapping[str, float],
    adjacency: Any,
    recall_allowed: set[str] | None,
    query_id: str | None,
    budgets: dict[str, float],
    iterations: int,
    converged: bool,
    timed_out: bool,
    stop_reason: str,
    clock: Callable[[], float],
    total_deadline: float,
    residual: float | None = None,
    seed_only: bool = False,
    disabled: bool = False,
    parents: Mapping[str, tuple[str, Arc]] | None = None,
    shrink: bool = False,
    hop_limit: int = 0,
    frontier_limit: int = 0,
) -> dict[str, Any]:
    graph = adjacency if isinstance(adjacency, Adjacency) else None
    info = _graph_info(graph)
    if seed_only or disabled:
        candidates = [] if disabled else _seed_candidates(seeds_norm, params)
        candidate_stats = _empty_candidate_stats(
            params,
            seed_only=seed_only,
            total_selected=len(candidates),
        )
        strongest: list[dict[str, Any]] = []
        explore_meta = {
            "enabled": bool(params.explore_enabled),
            "quota_ratio": float(params.explore_quota_ratio),
            "selected": [],
            "count": 0,
            "ratio": 0.0,
            "truncated": False,
            "budget_ms": float(params.explore_budget_ms),
        }
        budgets["explore_allocated_ms"] = 0.0
        budgets["explore_used_ms"] = 0.0
        total_energy = float(sum(seeds_norm.values()))
        seed_share = 1.0 if seeds_norm else 0.0
    else:
        ex_start = clock()
        ex_deadline = min(
            total_deadline, ex_start + float(params.explore_budget_ms) / 1000.0
        )
        budgets["explore_allocated_ms"] = round(
            max(0.0, (ex_deadline - ex_start) * 1000.0), 3
        )
        paths = _path_metadata(
            graph if graph is not None else _normalize_adjacency({}),
            seeds_norm,
            energies,
            params,
            parents=parents,
        )
        candidates, candidate_stats, strongest, explore_meta = _select_candidates(
            graph if graph is not None else _normalize_adjacency({}),
            seeds_norm,
            energies,
            params,
            paths=paths,
            recall_allowed=recall_allowed,
            clock=clock,
            explore_deadline=ex_deadline,
        )
        budgets["explore_used_ms"] = round(
            max(0.0, (clock() - ex_start) * 1000.0), 3
        )
        total_energy = float(sum(energies.values()))
        seed_share = (
            float(
                sum(energies.get(node, 0.0) for node in seeds_norm) / total_energy
            )
            if total_energy > 0.0
            else 0.0
        )
    selected_energies = {
        entry["node_id"]: float(energies.get(entry["node_id"], entry["energy"]))
        for entry in candidates
    }
    selected_energies.update(
        {node: float(score) for node, score in seeds_norm.items()}
    )
    effective_fanout = (
        max(1, params.fanout // 2) if shrink else params.fanout
    )
    effective_iters = (
        max(1, params.max_iters // 2) if shrink else params.max_iters
    )
    assoc = {
        "level": level,
        "method": method,
        "reason": reason,
        "enabled": bool(params.related_enabled),
        "degraded": level != "L0",
        "inference_only": True,
        "fact": False,
        "statement": INFERENCE_NOTICE,
        "algorithm_version": ALGORITHM_VERSION,
        "iterations": int(iterations),
        "converged": bool(converged),
        "timed_out": bool(timed_out),
        "stop_reason": stop_reason,
        # Additive observability only: a numeric residual is reported solely
        # when B produced the final result (final L0/B).  A/seed/disabled and
        # every degraded or B-then-A path report null so a mid-flight B value
        # can never masquerade as the final residual.
        "residual": None if residual is None else float(residual),
        "seed_count": len(seeds_norm),
        "seed_share": float(seed_share),
        "seeds": {node: float(score) for node, score in seeds_norm.items()},
        "energies": selected_energies,
        "energy_total": total_energy,
        "node_count": info["node_count"],
        "edge_count": info["edge_count"],
        "edge_floor_filtered": info["edge_floor_filtered"],
        "fanout_truncated": info["fanout_truncated"],
        "supersede_ignored": info["supersede_ignored"],
        "other_ignored": info["other_ignored"],
        "self_loops_ignored": info["self_loops_ignored"],
        "invalid_skipped": info["invalid_skipped"],
        "zero_weight_skipped": info["zero_weight_skipped"],
        "budgets": budgets,
        "candidate_stats": candidate_stats,
        "explore": explore_meta,
        "strongest_paths": strongest,
        "effective_params": {
            "fanout": int(effective_fanout),
            "max_iters": int(effective_iters),
            "shrink": bool(shrink),
            "hop_limit": int(hop_limit),
            "frontier_limit": int(frontier_limit),
        },
        "config": params.as_dict(),
        "query_id": query_id,
    }
    return {
        "candidates": candidates,
        "degraded": level != "L0",
        "degraded_level": level,
        "assoc": assoc,
        "strongest_paths": strongest,
    }


# ---------------------------------------------------------------------------
# L0-L3 cascade
# ---------------------------------------------------------------------------


def run_assoc_cascade(
    seeds: Mapping[str, float] | Iterable[str],
    adjacency: Any = None,
    params: AssocConfig | None = None,
    *,
    clock: Callable[[], float] | None = None,
    mode: str = "auto",
    adjacency_factory: Callable[[], Any] | None = None,
    recall_allowed: Iterable[str] | None = None,
    query_id: str | None = None,
) -> dict[str, Any]:
    """Run the L0-L3 cascade with isolated B/A/A-shrink/explore slices.

    ``mode`` is ``auto`` (production), or one of ``B``/``A``/``L1``/``L2``/
    ``L3``/``seed`` for fault injection.  ``adjacency_factory`` is lazy: L3
    and ``search.related.enabled=false`` never call it (no graph is built).
    ``recall_allowed`` limits output candidates (anchors may still be used as
    propagation intermediaries); ``None`` allows every graph node.
    """

    if params is None or not isinstance(params, AssocConfig):
        raise TypeError("params must be an AssocConfig")
    if mode not in _MODES:
        raise ValueError(f"mode must be one of {', '.join(_MODES)}")
    tick = clock or time.monotonic
    started_at = tick()
    total_deadline = started_at + float(params.assoc_budget_ms) / 1000.0
    seeds_norm = _normalize_seeds(seeds)
    budgets = _empty_budgets(params)
    allowed = (
        None
        if recall_allowed is None
        else {str(item) for item in recall_allowed if isinstance(item, str) and item}
    )

    def seed_fallback(
        level: str,
        method: str,
        reason: str,
        *,
        graph: Any = None,
        disabled: bool = False,
        stop_reason: str = "seed_only",
    ) -> dict[str, Any]:
        return _assemble_result(
            level=level,
            method=method,
            reason=reason,
            params=params,
            seeds_norm=seeds_norm,
            energies=dict(seeds_norm),
            adjacency=graph,
            recall_allowed=allowed,
            query_id=query_id,
            budgets=budgets,
            iterations=0,
            converged=True,
            timed_out=False,
            stop_reason=stop_reason,
            clock=tick,
            total_deadline=total_deadline,
            seed_only=True,
            disabled=disabled,
        )

    if not params.related_enabled:
        return seed_fallback(
            "L0", "disabled", "related_disabled", disabled=True, stop_reason="disabled"
        )
    if mode in ("L3", "seed"):
        return seed_fallback("L3", "seed-only", "forced_L3", stop_reason="forced_L3")
    if not seeds_norm:
        return seed_fallback("L3", "seed-only", "no_seeds", stop_reason="no_seeds")

    graph: Adjacency | None = None
    if adjacency is not None:
        graph = _normalize_adjacency(adjacency)
    elif adjacency_factory is not None:
        build_started = tick()
        try:
            graph = _normalize_adjacency(adjacency_factory())
        except Exception as exc:  # noqa: BLE001 - graph build failure degrades to seeds
            budgets["graph_build_ms"] = round(
                max(0.0, (tick() - build_started) * 1000.0), 3
            )
            return seed_fallback(
                "L3",
                "seed-only",
                f"graph_unavailable:{type(exc).__name__}",
                stop_reason="graph_unavailable",
            )
        budgets["graph_build_ms"] = round(
            max(0.0, (tick() - build_started) * 1000.0), 3
        )
    else:
        return seed_fallback(
            "L3", "seed-only", "graph_unavailable", stop_reason="graph_unavailable"
        )
    if tick() >= total_deadline:
        return seed_fallback(
            "L3",
            "seed-only",
            "budget_exhausted",
            graph=graph,
            stop_reason="budget",
        )

    def finish(
        level: str,
        method: str,
        reason: str,
        result: Mapping[str, Any],
        *,
        shrink: bool = False,
        stop_reason: str | None = None,
    ) -> dict[str, Any]:
        # Only the final B result at L0 carries B's last max_delta; B values
        # from a run that degraded to A (L1/L2/L3) are discarded.
        residual = (
            result.get("max_delta") if level == "L0" and method == "B" else None
        )
        return _assemble_result(
            level=level,
            method=method,
            reason=reason,
            params=params,
            seeds_norm=seeds_norm,
            energies=result["energies"],
            adjacency=graph,
            recall_allowed=allowed,
            query_id=query_id,
            budgets=budgets,
            iterations=int(result.get("iterations", 0)),
            converged=bool(result.get("converged", True)),
            timed_out=bool(result.get("timed_out", False)),
            stop_reason=stop_reason or str(result.get("stop_reason", "")),
            clock=tick,
            total_deadline=total_deadline,
            residual=residual,
            parents=result.get("parents"),
            shrink=shrink,
            hop_limit=int(result.get("effective_hop_limit", 0)),
            frontier_limit=int(result.get("effective_frontier_limit", 0)),
        )

    def run_a_attempt(
        *,
        shrink: bool,
        prefix: str,
        slice_seconds: float,
    ) -> dict[str, Any]:
        a_start = tick()
        deadline = min(
            total_deadline, a_start + max(0.0, float(slice_seconds))
        )
        budgets[f"{prefix}_allocated_ms"] = round(
            max(0.0, (deadline - a_start) * 1000.0), 3
        )
        result = run_chain_a(
            seeds_norm,
            graph,
            params,
            clock=tick,
            deadline=deadline,
            shrink=shrink,
        )
        budgets[f"{prefix}_used_ms"] = round(
            max(0.0, (tick() - a_start) * 1000.0), 3
        )
        return result

    # ---- L0: B ------------------------------------------------------------
    reason = "forced_L2"
    if mode in ("auto", "B"):
        if graph.node_count > params.max_nodes:
            reason = "large_graph"
        else:
            b_start = tick()
            b_deadline = min(
                total_deadline,
                b_start + float(params.damping_budget_ms) / 1000.0,
            )
            budgets["b_allocated_ms"] = round(
                max(0.0, (b_deadline - b_start) * 1000.0), 3
            )
            b_result = run_damping(
                seeds_norm, graph, params, clock=tick, deadline=b_deadline
            )
            budgets["b_used_ms"] = round(
                max(0.0, (tick() - b_start) * 1000.0), 3
            )
            if (
                b_result["converged"]
                and not b_result["timed_out"]
                and not b_result["refused"]
            ):
                return finish(
                    "L0",
                    "B",
                    "b_converged",
                    b_result,
                    stop_reason="converged",
                )
            if b_result["refused"]:
                reason = "max_nodes"
            elif b_result["timed_out"]:
                reason = "b_timeout"
            else:
                reason = "b_not_converged"
    elif mode in ("A", "L1"):
        reason = "forced_L1"
    elif mode == "L2":
        reason = "forced_L2"

    # ---- L2 forced: shrunk A directly ------------------------------------
    if mode == "L2":
        remaining = max(0.0, total_deadline - tick())
        shrink_slice = min(float(params.a_budget_ms) / 1000.0, remaining)
        if shrink_slice <= 0.0:
            return seed_fallback(
                "L3", "seed-only", "a_timeout", graph=graph, stop_reason="budget"
            )
        shrunk = run_a_attempt(shrink=True, prefix="a2", slice_seconds=shrink_slice)
        if not shrunk["timed_out"]:
            return finish(
                "L2", "A-shrink", "forced_L2", shrunk, shrink=True
            )
        return seed_fallback(
            "L3", "seed-only", "a_timeout", graph=graph, stop_reason="budget"
        )

    # ---- L1: A with its own fresh slice -----------------------------------
    a_result = run_a_attempt(
        shrink=False, prefix="a", slice_seconds=float(params.a_budget_ms) / 1000.0
    )
    if not a_result["timed_out"]:
        return finish("L1", "A", reason, a_result, shrink=False)

    # ---- L2: shrunk A within the remaining total budget -------------------
    remaining = max(0.0, total_deadline - tick())
    shrink_slice = min(float(params.a_budget_ms) / 1000.0, remaining)
    if shrink_slice <= 0.0:
        return seed_fallback(
            "L3", "seed-only", "a_timeout", graph=graph, stop_reason="budget"
        )
    shrunk = run_a_attempt(shrink=True, prefix="a2", slice_seconds=shrink_slice)
    if not shrunk["timed_out"]:
        return finish("L2", "A-shrink", "a_timeout", shrunk, shrink=True)
    return seed_fallback(
        "L3", "seed-only", "a_timeout", graph=graph, stop_reason="budget"
    )


def damp_expand(
    seeds: Mapping[str, float] | Iterable[str],
    adjacency: Any = None,
    params: AssocConfig | None = None,
    *,
    clock: Callable[[], float] | None = None,
    mode: str = "auto",
    adjacency_factory: Callable[[], Any] | None = None,
    recall_allowed: Iterable[str] | None = None,
    query_id: str | None = None,
) -> dict[str, Any]:
    """Public functional entry for the L0-L3 cascade (T-1834 wiring point)."""

    return run_assoc_cascade(
        seeds,
        adjacency,
        params,
        clock=clock,
        mode=mode,
        adjacency_factory=adjacency_factory,
        recall_allowed=recall_allowed,
        query_id=query_id,
    )


# ---------------------------------------------------------------------------
# RelatedExpansionPort adapter (T-1831 signature)
# ---------------------------------------------------------------------------


class RelatedExpansionAdapter:
    """Implement T-1831's ``RelatedExpansionPort`` for a MemoryEngine.

    ``parameters`` is a ParameterStore-like object read on every propagate
    (hot values); alternatively a fixed :class:`AssocConfig` can be injected
    via ``config``.  The adapter only reads edges/snapshots: related weights
    are the storage read-time composed ``w`` (same U/A/P formula and caps),
    structural weights come from ``AssocConfig``, supersede edges are never
    read.  No storage write happens here.
    """

    def __init__(
        self,
        engine: Any,
        parameters: Any | None = None,
        *,
        config: AssocConfig | None = None,
        clock: Callable[[], float] | None = None,
    ) -> None:
        if parameters is None and config is None:
            raise ValueError("parameters or config is required")
        self._engine = engine
        self._parameters = parameters
        self._config = config
        self._clock = clock or time.monotonic

    def _current_config(self) -> AssocConfig:
        if self._parameters is not None:
            return config_from_parameters(self._parameters)
        if self._config is None:  # pragma: no cover - constructor guards this
            raise ValueError("no AssocConfig available")
        return self._config

    def _related_weight_resolver(self) -> Callable[[Any], float]:
        engine = self._engine
        edges = getattr(engine, "edges", None)
        compose_params = getattr(engine, "edge_params", None)
        # Fast path: one read-only query composes every snapshot with the
        # storage's single public formula (same U/A/P caps that were applied
        # when the snapshot was written).  Falls back to the per-edge
        # EdgeStore API below when the DB cannot be read directly.
        bulk_weights = self._bulk_snapshot_weights(compose_params)

        def resolve(edge: Any) -> float:
            edge_id = getattr(edge, "id", None)
            if bulk_weights is not None and edge_id in bulk_weights:
                return bulk_weights[edge_id]
            try:
                snapshot = edges.get_snapshot(edge_id) if edges is not None else None
            except Exception:  # noqa: BLE001 - unreadable snapshot degrades weight to 0
                snapshot = None
            if snapshot is not None:
                try:
                    return float(snapshot.weight)
                except (TypeError, ValueError):
                    return 0.0
            try:
                strength = (
                    edges.related_strength(edge_id, compose_params)
                    if edges is not None
                    else None
                )
            except Exception:  # noqa: BLE001
                return 0.0
            if strength is None:
                return 0.0
            try:
                return float(strength)
            except (TypeError, ValueError):
                return 0.0

        return resolve

    def _bulk_snapshot_weights(self, compose_params: Any) -> dict[str, float] | None:
        db_path = getattr(self._engine, "db_path", None)
        if db_path is None or compose_params is None:
            return None
        try:
            uri_path = Path(str(db_path)).resolve().as_posix()
            connection = sqlite3.connect(
                f"file:{uri_path}?mode=ro", uri=True, timeout=2.0
            )
            try:
                rows = connection.execute(
                    "SELECT edge_id, u, a, p FROM edge_snapshot"
                ).fetchall()
            finally:
                connection.close()
        except Exception:  # noqa: BLE001 - fallback to the EdgeStore API
            return None
        weights: dict[str, float] = {}
        for row in rows:
            try:
                weights[str(row[0])] = float(
                    compose_related_weight(
                        float(row[1]), float(row[2]), float(row[3]), compose_params
                    )
                )
            except Exception:  # noqa: BLE001 - skip individually corrupt rows
                continue
        return weights

    def _graph_factory(
        self, cfg: AssocConfig, node_ids: list[str]
    ) -> Callable[[], Adjacency]:
        def factory() -> Adjacency:
            edges = list(
                self._engine.edges.list(edge_type="related", status="active")
            ) + list(
                self._engine.edges.list(edge_type="structural", status="active")
            )
            return build_adjacency(
                edges,
                cfg,
                related_weights=self._related_weight_resolver(),
                node_ids=node_ids,
            )

        return factory

    def propagate(
        self,
        *,
        query: str,
        seeds: Mapping[str, float],
        graph_nodes: Any,
        anchor_exclusion_enabled: bool,
        query_id: str,
    ) -> dict[str, Any]:
        """RelatedExpansionPort entry; never raises to retrieval."""

        try:
            cfg = self._current_config()
        except Exception:  # noqa: BLE001 - unreadable configuration degrades safely
            return {
                "candidates": [],
                "degraded": True,
                "degraded_level": "L3",
                "assoc": {
                    "level": "L3",
                    "method": "seed-only",
                    "reason": "config_unavailable",
                    "residual": None,
                    "enabled": False,
                    "degraded": True,
                    "inference_only": True,
                    "fact": False,
                    "statement": INFERENCE_NOTICE,
                    "algorithm_version": ALGORITHM_VERSION,
                    "query_id": query_id,
                },
                "strongest_paths": [],
            }
        try:
            nodes = list(graph_nodes or ())
            node_ids = [
                node.id
                for node in nodes
                if isinstance(getattr(node, "id", None), str)
            ]
            if anchor_exclusion_enabled:
                allowed = {
                    node.id
                    for node in nodes
                    if isinstance(getattr(node, "id", None), str)
                    and not is_anchor_node(node)
                }
            else:
                allowed = set(node_ids)
            factory = self._graph_factory(cfg, node_ids)
            result = run_assoc_cascade(
                seeds,
                None,
                cfg,
                clock=self._clock,
                mode="auto",
                adjacency_factory=factory,
                recall_allowed=allowed,
                query_id=query_id,
            )
            assoc = result.get("assoc")
            if isinstance(assoc, dict):
                assoc["query_id"] = query_id
                assoc["modes"] = ["related"]
            return result
        except Exception as exc:  # noqa: BLE001 - expansion must degrade, not raise
            try:
                seeds_norm = _normalize_seeds(seeds)
                budgets = _empty_budgets(cfg)
                return _assemble_result(
                    level="L3",
                    method="seed-only",
                    reason=f"unexpected_error:{type(exc).__name__}",
                    params=cfg,
                    seeds_norm=seeds_norm,
                    energies=dict(seeds_norm),
                    adjacency=None,
                    recall_allowed=None,
                    query_id=query_id,
                    budgets=budgets,
                    iterations=0,
                    converged=True,
                    timed_out=False,
                    stop_reason="fallback",
                    clock=time.monotonic,
                    total_deadline=0.0,
                    seed_only=True,
                )
            except Exception:  # noqa: BLE001 - last resort empty schema
                return {
                    "candidates": [],
                    "degraded": True,
                    "degraded_level": "L3",
                    "assoc": {
                        "level": "L3",
                        "method": "seed-only",
                        "reason": "unexpected_error",
                        "residual": None,
                        "degraded": True,
                        "inference_only": True,
                        "fact": False,
                        "statement": INFERENCE_NOTICE,
                        "query_id": query_id,
                    },
                    "strongest_paths": [],
                }


def related_expand(
    engine: Any,
    seeds: Mapping[str, float],
    parameters: Any | None = None,
    *,
    config: AssocConfig | None = None,
    graph_nodes: Any = None,
    anchor_exclusion_enabled: bool = True,
    query_id: str | None = None,
    query: str = "",
    clock: Callable[[], float] | None = None,
) -> dict[str, Any]:
    """Engine-level related expansion entry (builds the adapter internally)."""

    adapter = RelatedExpansionAdapter(
        engine, parameters, config=config, clock=clock
    )
    if graph_nodes is None:
        graph_nodes = list(engine.nodes.list(status="active"))
    return adapter.propagate(
        query=query,
        seeds=seeds,
        graph_nodes=graph_nodes,
        anchor_exclusion_enabled=anchor_exclusion_enabled,
        query_id=query_id or "",
    )


__all__ = [
    "ALGORITHM_VERSION",
    "Adjacency",
    "Arc",
    "AssocConfig",
    "INFERENCE_NOTICE",
    "RelatedExpansionAdapter",
    "build_adjacency",
    "config_from_parameters",
    "damp_expand",
    "related_expand",
    "run_assoc_cascade",
    "run_chain_a",
    "run_damping",
]
