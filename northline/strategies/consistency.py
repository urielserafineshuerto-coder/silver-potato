"""Strategy E: Same-Market Consistency & Data Integrity Monitoring.

Audits every active BNB market snapshot for:
- Crossed order book (YES bid >= YES ask)
- Complement invariant violations (YES + NO != 1)
- Precision/tick violations
- Staleness or pending-settlement-only books
- Executable same-market parity anomaly (note: on a single shared YES book,
  YES ask + NO ask = p_a + (1 - p_b) = 1 + (p_a - p_b) > 1 whenever uncrossed;
  if ever < 1 due to crossed/corrupted feed, raises DATA_INTEGRITY_ALERT rather
  than falsely executing phantom arbitrage!).
"""

from __future__ import annotations

from dataclasses import dataclass

from ..orderbook import NormalizedOrderBook
from ..types import ONE, ReasonCode, StrategyKind, ZERO
from .base import OpportunityCandidate, StrategyContext, StrategyModule
from ..relationships import VerifiedRelationship


@dataclass(frozen=True, slots=True)
class IntegrityAlert:
    market_id: str
    ts_ms: float
    reason: ReasonCode
    detail: str


class ConsistencyIntegrityStrategy(StrategyModule):
    kind = StrategyKind.CONSISTENCY

    def fast_prefilter(self, rel: VerifiedRelationship, ctx: StrategyContext) -> bool:
        return False  # Uses direct single-market audit entry point `check_market`.

    def full_validate(self, rel: VerifiedRelationship, ctx: StrategyContext) -> list[OpportunityCandidate]:
        return []

    def check_market(self, book: NormalizedOrderBook, ctx: StrategyContext) -> list[IntegrityAlert]:
        alerts: list[IntegrityAlert] = []
        if book.is_stale(ctx.now_ms, ctx.settings.max_staleness_ms):
            alerts.append(
                IntegrityAlert(
                    book.market_id,
                    ctx.now_ms,
                    ReasonCode.STALE_ORDERBOOK,
                    f"Age {ctx.now_ms - book.ts_ms:.1f}ms > {ctx.settings.max_staleness_ms}ms",
                )
            )
        check = book.verify_invariants(strict_crossed=ctx.settings.strict_crossed_check)
        if not check.valid:
            alerts.append(
                IntegrityAlert(
                    book.market_id,
                    ctx.now_ms,
                    check.reason or ReasonCode.DATA_INTEGRITY_ALERT,
                    check.detail,
                )
            )
        # Complement parity check across top of book.
        if book.yes_best_bid is not None and book.no_best_ask is not None:
            if book.yes_best_bid.price + book.no_best_ask.price != ONE:
                alerts.append(
                    IntegrityAlert(
                        book.market_id,
                        ctx.now_ms,
                        ReasonCode.COMPLEMENT_INVARIANT_VIOLATION,
                        f"YES bid {book.yes_best_bid.price} + NO ask {book.no_best_ask.price} != 1",
                    )
                )
        if book.yes_best_ask is not None and book.no_best_bid is not None:
            if book.yes_best_ask.price + book.no_best_bid.price != ONE:
                alerts.append(
                    IntegrityAlert(
                        book.market_id,
                        ctx.now_ms,
                        ReasonCode.COMPLEMENT_INVARIANT_VIOLATION,
                        f"YES ask {book.yes_best_ask.price} + NO bid {book.no_best_bid.price} != 1",
                    )
                )
        # Same-market parity anomaly guard: YES ask + NO ask <= 1 indicates a crossed/corrupted feed.
        if book.yes_best_ask is not None and book.no_best_ask is not None:
            if (book.yes_best_ask.price + book.no_best_ask.price) <= ONE:
                alerts.append(
                    IntegrityAlert(
                        book.market_id,
                        ctx.now_ms,
                        ReasonCode.DATA_INTEGRITY_ALERT,
                        f"Same-market parity anomaly: YES ask {book.yes_best_ask.price} + NO ask {book.no_best_ask.price} <= 1",
                    )
                )
        # Pending-settlement-only alert.
        if (
            book.pending_settlement_total > ZERO
            and not book.yes_bids
            and not book.yes_asks
        ):
            alerts.append(
                IntegrityAlert(
                    book.market_id,
                    ctx.now_ms,
                    ReasonCode.PENDING_SETTLEMENT_ONLY,
                    f"Only pending settlement liquidity ({book.pending_settlement_total}) present",
                )
            )
        return alerts
