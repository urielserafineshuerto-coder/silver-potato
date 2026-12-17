"""Canonical structured market model (Section 3).

Converts MarketMetadata into a title-independent canonical predicate used exclusively
by the deterministic relationship prover. Free-text titles are intentionally excluded
from equality, hashing, and rule matching.
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from decimal import Decimal
from typing import Tuple

from .types import (
    ConditionType,
    Direction,
    MarketMetadata,
    ObservationMode,
    ResolutionSource,
    SafetyViolationError,
    TieBreakRule,
    VoidPolicy,
)


@dataclass(frozen=True, slots=True)
class CanonicalMarket:
    """Title-free canonical representation of a BNB market's settlement contract."""
    market_id: str
    event_id: str
    series_id: str
    group_id: str
    underlying: str
    condition_type: ConditionType
    direction: Direction
    threshold_low: Decimal | None
    threshold_high: Decimal | None
    category_label: str
    observation_mode: ObservationMode
    observation_window_start: float
    observation_window_end: float
    expiration_ts: float
    resolution_source: ResolutionSource
    tie_break_rule: TieBreakRule
    void_policy: VoidPolicy
    settlement_rules_hash: str
    outcome_set: Tuple[str, ...]

    def compatibility_signature(self) -> Tuple:
        """Exact settlement compatibility key (intentionally excludes market title)."""
        return (
            self.underlying,
            self.resolution_source.normalized_key(),
            self.tie_break_rule,
            self.void_policy,
            self.outcome_set,
        )

    def window_key(self) -> Tuple[ObservationMode, float, float, float]:
        return (
            self.observation_mode,
            self.observation_window_start,
            self.observation_window_end,
            self.expiration_ts,
        )


def _hash_settlement_rules(rules: str) -> str:
    normalized = " ".join(rules.strip().lower().split())
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest()[:16]


def canonicalize_market(meta: MarketMetadata) -> CanonicalMarket:
    """Build a CanonicalMarket strictly enforcing underlying == 'BNB'."""
    underlying = meta.underlying.strip().upper()
    if underlying != "BNB":
        raise SafetyViolationError(
            f"Canonicalizer rejected non-BNB market {meta.market_id} (underlying={meta.underlying!r})"
        )
    if meta.venue.strip().lower() != "predict.fun":
        raise SafetyViolationError(
            f"Canonicalizer rejected non-Predict.fun market {meta.market_id} (venue={meta.venue!r})"
        )
    rules_hash = _hash_settlement_rules(meta.settlement_rules)
    win_end = meta.observation_window_end if meta.observation_window_end > 0 else meta.expiration_ts
    return CanonicalMarket(
        market_id=meta.market_id,
        event_id=meta.event_id.strip(),
        series_id=meta.series_id.strip(),
        group_id=meta.group_id.strip(),
        underlying="BNB",
        condition_type=meta.condition_type,
        direction=meta.direction,
        threshold_low=meta.threshold_low,
        threshold_high=meta.threshold_high,
        category_label=meta.category_label.strip().upper(),
        observation_mode=meta.observation_mode,
        observation_window_start=meta.observation_window_start,
        observation_window_end=win_end,
        expiration_ts=meta.expiration_ts,
        resolution_source=meta.resolution_source,
        tie_break_rule=meta.tie_break_rule,
        void_policy=meta.void_policy,
        settlement_rules_hash=rules_hash,
        outcome_set=tuple(x.strip().upper() for x in meta.outcome_set),
    )


def rules_fingerprints_compatible(a: CanonicalMarket, b: CanonicalMarket) -> bool:
    """Verify exact underlying, non-empty resolution source, and void policy match."""
    ka = a.resolution_source.normalized_key()
    kb = b.resolution_source.normalized_key()
    return (
        a.underlying == "BNB"
        and b.underlying == "BNB"
        and bool(ka[0]) and bool(ka[1]) and bool(ka[2])
        and ka == kb
        and a.void_policy == b.void_policy
        and a.void_policy != VoidPolicy.UNKNOWN
        and a.outcome_set == ("YES", "NO")
        and b.outcome_set == ("YES", "NO")
    )
