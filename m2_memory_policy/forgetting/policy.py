"""Pure forgetting policy: four signal classes, exposure weakening, silent-zero and recovery.

This module never touches storage. All numeric parameters are injected through
``ForgettingParams`` resolved from the single parameter source; no calendar-based decay
is modelled anywhere in the forgetting path. Events are driven only by feedback
(exposure / adoption / correction) while unexposed time passes with zero evidence.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Iterable, Mapping, Sequence

from m1_memory_core.storage import EdgeComposeParams, compose_related_weight

CHANNELS = ("U", "A", "P")

SIGNAL_UNEXPOSED_SILENCE = "unexposed_silence"
SIGNAL_EXPOSURE_UNADOPTED = "exposure_unadopted"
SIGNAL_STRONG_NEGATIVE = "strong_negative"
SIGNAL_ADOPTION = "adoption"
SIGNAL_NOOP = "noop"

FORGETTING_PARAMETER_KEYS = (
    "evo_enabled",
    "edge.evo_consecutive_n",
    "edge.evo_weaken_step",
    "edge.silent_zero_threshold",
    "edge.existence_threshold",
    "edge.edge_floor",
    "edge.w_cap",
    "edge.w_cap_ratio",
    "edge.channel_cap.u",
    "edge.channel_cap.a",
    "edge.channel_cap.p",
    "edge.snapshot.replay_tolerance",
)


def _require_number(source: Any, key: str) -> float:
    value = source.get(key)
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise TypeError(f"{key} must be a number")
    return float(value)


def _require_int(source: Any, key: str) -> int:
    value = source.get(key)
    if isinstance(value, bool) or not isinstance(value, int):
        raise TypeError(f"{key} must be an integer")
    return int(value)


def _require_bool(source: Any, key: str) -> bool:
    value = source.get(key)
    if not isinstance(value, bool):
        raise TypeError(f"{key} must be a boolean")
    return value


@dataclass(frozen=True)
class ForgettingParams:
    """Typed forgetting view over the registry; every field must come from the parameter source."""

    evo_enabled: bool
    consecutive_n: int
    weaken_step: float
    silent_zero_threshold: float
    existence_threshold: float
    edge_floor: float
    w_cap: float
    w_cap_ratio: float
    cap_u: float
    cap_a: float
    cap_p: float
    replay_tolerance: float

    def __post_init__(self) -> None:
        if not isinstance(self.evo_enabled, bool):
            raise TypeError("evo_enabled must be a boolean")
        if isinstance(self.consecutive_n, bool) or not isinstance(self.consecutive_n, int) or self.consecutive_n < 2:
            raise ValueError("consecutive_n must be an integer >= 2")
        for name in (
            "weaken_step",
            "silent_zero_threshold",
            "existence_threshold",
            "edge_floor",
            "w_cap",
            "w_cap_ratio",
            "cap_u",
            "cap_a",
            "cap_p",
            "replay_tolerance",
        ):
            value = getattr(self, name)
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                raise TypeError(f"{name} must be a number")
            if value < 0:
                raise ValueError(f"{name} must be >= 0")
        if self.weaken_step <= 0:
            raise ValueError("weaken_step must be > 0")
        for name in ("w_cap", "w_cap_ratio", "cap_u", "cap_a", "cap_p"):
            if getattr(self, name) <= 0:
                raise ValueError(f"{name} must be > 0")

    def compose_params(self) -> EdgeComposeParams:
        return EdgeComposeParams(
            w_cap=self.w_cap,
            w_cap_ratio=self.w_cap_ratio,
            cap_u=self.cap_u,
            cap_a=self.cap_a,
            cap_p=self.cap_p,
        )


def resolve_forgetting_params(source: Any) -> ForgettingParams:
    """Read every forgetting key from the injected source (no default fallback)."""

    return ForgettingParams(
        evo_enabled=_require_bool(source, "evo_enabled"),
        consecutive_n=_require_int(source, "edge.evo_consecutive_n"),
        weaken_step=_require_number(source, "edge.evo_weaken_step"),
        silent_zero_threshold=_require_number(source, "edge.silent_zero_threshold"),
        existence_threshold=_require_number(source, "edge.existence_threshold"),
        edge_floor=_require_number(source, "edge.edge_floor"),
        w_cap=_require_number(source, "edge.w_cap"),
        w_cap_ratio=_require_number(source, "edge.w_cap_ratio"),
        cap_u=_require_number(source, "edge.channel_cap.u"),
        cap_a=_require_number(source, "edge.channel_cap.a"),
        cap_p=_require_number(source, "edge.channel_cap.p"),
        replay_tolerance=_require_number(source, "edge.snapshot.replay_tolerance"),
    )


# --------------------------------------------------------------------------- thresholds
def compose_forgetting_weight(u: float, a: float, p: float, params: ForgettingParams) -> float:
    """Single read-time composition formula (delegated to M1); includes w_cap and w_cap_ratio."""

    return compose_related_weight(float(u), float(a), float(p), params.compose_params())


def exists_at_weight(weight: float, params: ForgettingParams) -> bool:
    """Existence layer: strict less-than the threshold means no edge (w >= threshold exists)."""

    return float(weight) >= float(params.existence_threshold)


def silent_boundary_met(weight: float, params: ForgettingParams) -> bool:
    """Silent conversion boundary is inclusive: w <= silent_zero_threshold."""

    return float(weight) <= float(params.silent_zero_threshold)


def retrieval_candidate_at_weight(weight: float, params: ForgettingParams) -> bool:
    """Retrieval-only filter: existence AND optional edge_floor; never changes stored channels."""

    if not exists_at_weight(weight, params):
        return False
    floor = float(params.edge_floor)
    return floor <= 0 or float(weight) >= floor


# --------------------------------------------------------------------------- signals
def classify_signal(
    tier: str | None,
    *,
    rejected: Sequence[str] = (),
    direction: str | None = None,
    has_feedback: bool = True,
) -> str:
    """Map a feedback event (or its absence) to the four forgetting signal classes.

    * unexposed silence — no feedback call or explicit T7: zero evidence, no action.
    * exposure unadopted — T6 (effect irrelevant / unused / exposed-unadopted): count and,
      from the n-th consecutive round, weaken existing non-zero channels.
    * strong negative — T1 / rejected / T3 negative: direct strong negative through feedback,
      independent of the consecutive counter.
    * adoption — T2 / T4 / T3 positive: clears the counter and raises channels via feedback.
    """

    if not has_feedback or tier == "T7":
        return SIGNAL_UNEXPOSED_SILENCE
    if tier == "T5":
        return SIGNAL_NOOP
    if tier == "T6":
        return SIGNAL_EXPOSURE_UNADOPTED
    if rejected or tier == "T1" or (tier == "T3" and direction == "-"):
        return SIGNAL_STRONG_NEGATIVE
    if tier in ("T2", "T3", "T4") and direction in (None, "+"):
        return SIGNAL_ADOPTION
    return SIGNAL_NOOP


# --------------------------------------------------------------------------- pure planners
def _channels(channels: Mapping[str, Any]) -> dict[str, float]:
    return {channel: max(0.0, float(channels.get(channel, 0.0) or 0.0)) for channel in CHANNELS}


def weakening_deltas(
    edge_id: str,
    channels: Mapping[str, Any],
    params: ForgettingParams,
    *,
    consecutive_after: int,
) -> list[dict[str, Any]]:
    """Tiny negative deltas for the n-th+ consecutive unadopted exposure (pure mirror)."""

    values = _channels(channels)
    if not params.evo_enabled or int(consecutive_after) < int(params.consecutive_n):
        return []
    deltas: list[dict[str, Any]] = []
    for channel in CHANNELS:
        current = values[channel]
        if current <= 0:
            continue
        magnitude = round(min(current, float(params.weaken_step)), 10)
        if magnitude <= 0:
            continue
        after = round(max(0.0, current - magnitude), 10)
        deltas.append(
            {
                "edge_id": edge_id,
                "channel": channel,
                "direction": "-",
                "magnitude": magnitude,
                "before": current,
                "after": after,
                "applied": True,
                "kind": "exposure_weaken",
            }
        )
    return deltas


def silence_deltas(
    edge_id: str,
    channels: Mapping[str, Any],
    params: ForgettingParams,
) -> list[dict[str, Any]]:
    """Return ledger-ready deltas zeroing all positive channels when w <= silent threshold."""

    values = _channels(channels)
    total = values["U"] + values["A"] + values["P"]
    if total <= 0:
        return []
    weight = compose_forgetting_weight(values["U"], values["A"], values["P"], params)
    if not silent_boundary_met(weight, params):
        return []
    deltas: list[dict[str, Any]] = []
    for channel in CHANNELS:
        value = values[channel]
        if value <= 0:
            continue
        deltas.append(
            {
                "edge_id": edge_id,
                "channel": channel,
                "direction": "-",
                "magnitude": float(value),
                "before": float(value),
                "after": 0.0,
                "applied": True,
                "kind": "silence_zero",
                "weight_before": weight,
            }
        )
    return deltas


def silence_candidates(
    channel_states: Mapping[str, Mapping[str, Any]],
    params: ForgettingParams,
    *,
    edge_ids: Iterable[str] | None = None,
) -> list[dict[str, Any]]:
    """Low-weight edges that qualify for an explicit silent-zero transition."""

    restrict = None if edge_ids is None else {str(item) for item in edge_ids}
    out: list[dict[str, Any]] = []
    for edge_id in sorted(channel_states):
        if restrict is not None and edge_id not in restrict:
            continue
        values = _channels(channel_states[edge_id])
        total = values["U"] + values["A"] + values["P"]
        if total <= 0:
            continue
        weight = compose_forgetting_weight(values["U"], values["A"], values["P"], params)
        if silent_boundary_met(weight, params):
            out.append(
                {
                    "edge_id": edge_id,
                    "u": values["U"],
                    "a": values["A"],
                    "p": values["P"],
                    "weight": weight,
                    "threshold": float(params.silent_zero_threshold),
                }
            )
    return out


def restore_candidates(
    silent_before: Iterable[str],
    positive_edges: Iterable[str],
) -> list[str]:
    """Edges that were silent and received at least one positive (adoption) channel action."""

    return sorted(set(silent_before) & set(positive_edges))
