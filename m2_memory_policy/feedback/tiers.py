"""T1–T7 feedback tier taxonomy, legacy effect mapping and direction rules (v5.1).

Frozen mapping (v5.1.0-spec B.4.5):
* legacy effect=helped -> T2 (U+), referenced -> T4 (A+), irrelevant -> T6 (exposure only),
  wrong -> T1 (strong negative on existing non-zero channels, correction_required).
* explicit tier wins over effect; effect is derived from the tier when only tier is given.
"""

from __future__ import annotations

from typing import Any

TIER_VALUES = ("T1", "T2", "T3", "T4", "T5", "T6", "T7")
EFFECT_VALUES = ("helped", "referenced", "irrelevant", "wrong")

# Legacy four-value effect -> tier (kept for old clients that never send tier).
LEGACY_EFFECT_TO_TIER = {
    "helped": "T2",
    "referenced": "T4",
    "irrelevant": "T6",
    "wrong": "T1",
}

# Tier -> default/derived effect written to feedback_events.effect (NOT NULL four-value CHECK).
TIER_DEFAULT_EFFECT = {
    "T1": "wrong",
    "T2": "helped",
    "T3": "referenced",
    "T4": "referenced",
    "T5": "irrelevant",
    "T6": "irrelevant",
    "T7": "irrelevant",
}

# Channels a tier may adjust. T5–T7 never write channels.
TIER_CHANNELS = {
    "T1": ("U", "A", "P"),
    "T2": ("U",),
    "T3": ("A",),
    "T4": ("A",),
    "T5": (),
    "T6": (),
    "T7": (),
}

# Allowed explicit tier_direction: T1 only "-", T2/T4 only "+", T3 "+" (default) or "-".
# T5–T7 have no channel action and therefore reject any direction.
TIER_DIRECTIONS = {
    "T1": ("-",),
    "T2": ("+",),
    "T3": ("+", "-"),
    "T4": ("+",),
    "T5": (),
    "T6": (),
    "T7": (),
}

TIER_DEFAULT_DIRECTION = {
    "T1": "-",
    "T2": "+",
    "T3": "+",
    "T4": "+",
    "T5": None,
    "T6": None,
    "T7": None,
}

# Human readable intent per tier (for receipts/attribution, not logic).
TIER_LABELS = {
    "T1": "correction_rejection_strong_negative",
    "T2": "explicit_adoption_u_positive",
    "T3": "a_channel_signed_signal",
    "T4": "weak_positive_a",
    "T5": "no_channel_action_ledger_only",
    "T6": "exposure_unadopted_counter_only",
    "T7": "no_action_unexposed_silence",
}


class FeedbackTierError(ValueError):
    """Invalid tier/effect combination (mapped by M2 services to E_FEEDBACK_EVENT_INVALID)."""

    def __init__(self, message: str, *, details: dict[str, Any] | None = None) -> None:
        super().__init__(message)
        self.message = message
        self.details = dict(details or {})


def normalize_tier(tier: Any) -> str | None:
    if tier is None or tier == "":
        return None
    if not isinstance(tier, str):
        raise FeedbackTierError("tier must be a string T1..T7", details={"tier": tier})
    value = tier.strip().upper() if tier.strip().lower().startswith("t") else tier.strip()
    if value not in TIER_VALUES:
        raise FeedbackTierError("tier must be one of T1..T7", details={"tier": tier})
    return value


def normalize_effect(effect: Any) -> str | None:
    if effect is None or effect == "":
        return None
    if not isinstance(effect, str) or effect not in EFFECT_VALUES:
        raise FeedbackTierError(
            "effect must be one of helped|referenced|irrelevant|wrong",
            details={"effect": effect},
        )
    return effect


def resolve_feedback_tier(
    effect: Any = None,
    tier: Any = None,
    tier_direction: Any = None,
) -> dict[str, Any]:
    """Resolve (effect, tier, tier_direction) into the effective tier/effect/direction.

    * at least one of ``tier`` and ``effect`` must be present;
    * explicit ``tier`` wins over ``effect`` (ledger effect is derived from the tier);
    * direction is validated against the resolved tier (T1 only "-", T2/T4 only "+",
      T3 "+"/"-", T5–T7 none).
    """

    normalized_tier = normalize_tier(tier)
    normalized_effect = normalize_effect(effect)
    if normalized_tier is None and normalized_effect is None:
        raise FeedbackTierError(
            "tier 与 effect 至少提供一个",
            details={"field": "tier|effect"},
        )
    explicit_tier = normalized_tier is not None
    resolved_tier = normalized_tier or LEGACY_EFFECT_TO_TIER[normalized_effect]
    direction = None if tier_direction is None or tier_direction == "" else tier_direction
    if direction is not None:
        if not isinstance(direction, str) or direction not in ("+", "-"):
            raise FeedbackTierError(
                "tier_direction must be '+' or '-'",
                details={"tier_direction": tier_direction, "tier": resolved_tier},
            )
    allowed = TIER_DIRECTIONS[resolved_tier]
    if direction is not None and direction not in allowed:
        raise FeedbackTierError(
            f"tier {resolved_tier} 不允许 tier_direction={direction!r}",
            details={
                "tier": resolved_tier,
                "tier_direction": direction,
                "allowed_directions": list(allowed),
            },
        )
    effective_direction = direction if direction is not None else TIER_DEFAULT_DIRECTION[resolved_tier]
    # Explicit tier always wins: ledger effect is the tier derived default, even when the
    # caller also passed a conflicting legacy effect.
    effective_effect = TIER_DEFAULT_EFFECT[resolved_tier] if explicit_tier else normalized_effect
    return {
        "tier": resolved_tier,
        "effect": effective_effect,
        "direction": effective_direction,
        "tier_direction": direction,
        "explicit_tier": explicit_tier,
        "legacy_effect": normalized_effect,
        "label": TIER_LABELS[resolved_tier],
    }
