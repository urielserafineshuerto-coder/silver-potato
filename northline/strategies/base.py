"""Base two-phase strategy interface (fast TOB pre-filter -> full depth validation)."""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Mapping, Tuple

from ..config import Settings
from ..fees import FeeSchedule
from ..orderbook import NormalizedOrderBook
from ..relationships import VerifiedRelationship
from ..scenarios import ScenarioEvaluation
from ..types import MarketMetadata, Outcome, ReasonCode, Side, StrategyKind


@dataclass(frozen=True, slots=True)
class StrategyContext:
    settings: Settings
    markets: Mapping[str, MarketMetadata]
    books: Mapping[str, NormalizedOrderBook]
    per_market_remaining_usd: Mapping[str, Decimal]
    available_capital_usd: Decimal
    now_ms: float

    def fee_schedule(self, market_id: str) -> FeeSchedule:
        m = self.markets[market_id]
        return FeeSchedule(
            fee_rate_bps=m.fee_rate_bps,
            referral_discount_verified=self.settings.referral_discount_verified,
            referral_discount_fraction=self.settings.referral_discount_fraction,
            fee_buy_mode=self.settings.fee_buy_mode,
            share_step=m.size_step,
        )


@dataclass(frozen=True, slots=True)
class OpportunityCandidate:
    opportunity_id: str
    strategy: StrategyKind
    relationship_id: str
    market_ids: Tuple[str, ...]
    legs_desc: Tuple[Tuple[str, Outcome, Side], ...]
    detected_ts_ms: float
    prefilter_edge_bps: Decimal
    is_verified_arb: bool
    evaluation: ScenarioEvaluation | None
    selected_size: Decimal
    settlement_confidence: Decimal
    data_freshness_ms: float
    min_time_to_expiration_s: float
    reason_code: ReasonCode
    detail: str
    metadata: dict = field(default_factory=dict)


class StrategyModule(ABC):
    kind: StrategyKind

    @abstractmethod
    def fast_prefilter(self, rel: VerifiedRelationship, ctx: StrategyContext) -> bool:
        """Microsecond top-of-book check. True => proceed to full depth validation."""

    @abstractmethod
    def full_validate(self, rel: VerifiedRelationship, ctx: StrategyContext) -> list[OpportunityCandidate]:
        """Full depth walk, exact fees, multi-scenario payoff, and sizing."""
