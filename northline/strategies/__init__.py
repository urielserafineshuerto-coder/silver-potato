"""Independent two-phase arbitrage strategy modules (A–E)."""

from .base import OpportunityCandidate, StrategyContext, StrategyModule
from .consistency import ConsistencyIntegrityStrategy
from .cross_expiration import CrossExpirationStrategy
from .exhaustive import ExhaustiveRebalancingStrategy
from .implication import ImplicationArbitrageStrategy
from .related_market import RelatedMarketStrategy

__all__ = [
    "OpportunityCandidate",
    "StrategyContext",
    "StrategyModule",
    "ImplicationArbitrageStrategy",
    "ExhaustiveRebalancingStrategy",
    "RelatedMarketStrategy",
    "CrossExpirationStrategy",
    "ConsistencyIntegrityStrategy",
]
