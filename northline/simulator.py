"""Execution risk & paper trading simulator (Section 9).

Strictly PAPER ONLY — contains zero live signing, wallet, or order-submission logic.
Models each leg independently with:
- Configurable execution latency & adverse price drift during execution
- Real order-book depth walking (taker) or conservative queue fill model (passive maker)
- Partial fills & residual unhedged exposure + conservative unwind/mark loss
- Failed-leg events
- Capital lock-up & settlement delay
"""

from __future__ import annotations

import random
from dataclasses import dataclass
from decimal import Decimal
from typing import Mapping, Sequence, Tuple

from .config import Settings
from .execution import walk_order_book
from .fees import FeeSchedule
from .orderbook import NormalizedOrderBook
from .strategies.base import OpportunityCandidate
from .types import BPS_DENOM, MarketMetadata, ONE, Outcome, ReasonCode, SafetyViolationError, Side, ZERO, quantize_floor


@dataclass(frozen=True, slots=True)
class SimulatedLegFill:
    market_id: str
    outcome: Outcome
    side: Side
    requested_qty: Decimal
    filled_qty: Decimal
    residual_qty: Decimal
    avg_fill_price: Decimal | None
    net_shares: Decimal
    net_collateral: Decimal
    fee_value_usd: Decimal
    latency_ms: float
    status: str  # "FILLED" | "PARTIAL" | "FAILED"


@dataclass(frozen=True, slots=True)
class PaperTradeRecord:
    trade_id: str
    opportunity_id: str
    strategy: str
    ts_ms: float
    unlock_ts_ms: float
    legs: Tuple[SimulatedLegFill, ...]
    capital_locked: Decimal
    expected_guaranteed_pnl: Decimal
    simulated_pnl: Decimal
    unhedged_exposure: Decimal
    partial_fill_occurred: bool
    failed_leg_occurred: bool
    reason_code: ReasonCode
    detail: str


def simulate_passive_maker_fill(
    queue_ahead_qty: Decimal,
    observed_trade_through_qty: Decimal,
    order_qty: Decimal,
    decay_factor: Decimal = Decimal("0.25"),
) -> Decimal:
    """Conservative passive queue model — never assumes a touch fills.

    A passive order only fills once observed aggressive flow strictly exceeds
    `(queue_ahead_qty * (1 + decay_factor))` (accounting for queue re-adds ahead).
    """
    if order_qty <= ZERO or observed_trade_through_qty <= ZERO:
        return ZERO
    effective_ahead = max(ZERO, queue_ahead_qty) * (ONE + max(ZERO, decay_factor))
    excess = observed_trade_through_qty - effective_ahead
    if excess <= ZERO:
        return ZERO
    return order_qty if excess >= order_qty else excess


class PaperSimulator:
    """Deterministic, reproducible paper execution engine."""

    def __init__(self, settings: Settings, seed: int = 2026) -> None:
        self._s = settings
        self._rng = random.Random(seed)
        self._seq = 0

    def simulate_opportunity(
        self,
        opp: OpportunityCandidate,
        books: Mapping[str, NormalizedOrderBook],
        markets: Mapping[str, MarketMetadata],
        now_ms: float,
        force_deterministic_no_faults: bool = False,
    ) -> PaperTradeRecord:
        if not self._s.paper_only:
            raise SafetyViolationError("PaperSimulator refuses non-paper mode")
        if opp.evaluation is None or not opp.is_verified_arb:
            raise ValueError(f"Refusing to simulate unverified opportunity {opp.opportunity_id}")

        self._seq += 1
        trade_id = f"PAPER-{self._seq:06d}"
        latency_ms = self._s.default_execution_latency_ms
        drift_frac = (
            Decimal(self._s.adverse_drift_bps_per_sec)
            * Decimal(str(latency_ms / 1000.0))
            / BPS_DENOM
        )

        leg_fills: list[SimulatedLegFill] = []
        partial_any = False
        failed_any = False
        total_locked = ZERO
        min_net_shares: Decimal | None = None
        max_net_shares = ZERO
        total_adverse_drift_cost = ZERO

        for leg_exec in opp.evaluation.legs:
            mid = leg_exec.market_id
            book = books.get(mid)
            meta = markets.get(mid)
            if book is None or meta is None:
                failed_any = True
                leg_fills.append(
                    SimulatedLegFill(
                        mid, leg_exec.outcome, leg_exec.side,
                        leg_exec.walk.target_quantity, ZERO, leg_exec.walk.target_quantity,
                        None, ZERO, ZERO, ZERO, latency_ms, "FAILED",
                    )
                )
                continue

            req_qty = leg_exec.walk.target_quantity
            status = "FILLED"
            if not force_deterministic_no_faults:
                roll = Decimal(str(self._rng.random()))
                if roll < self._s.leg_failure_probability:
                    failed_any = True
                    status = "FAILED"
                    leg_fills.append(
                        SimulatedLegFill(
                            mid, leg_exec.outcome, leg_exec.side,
                            req_qty, ZERO, req_qty, None, ZERO, ZERO, ZERO, latency_ms, status,
                        )
                    )
                    continue
                if roll < (self._s.leg_failure_probability + self._s.partial_fill_probability):
                    fill_ratio = Decimal(str(round(self._rng.uniform(0.35, 0.90), 4)))
                    target_qty = quantize_floor(req_qty * fill_ratio, meta.size_step)
                    if target_qty < meta.min_order_size:
                        target_qty = meta.min_order_size
                    if target_qty > req_qty:
                        target_qty = req_qty
                    if target_qty < req_qty:
                        partial_any = True
                        status = "PARTIAL"
                else:
                    target_qty = req_qty
            else:
                target_qty = req_qty

            schedule = FeeSchedule(
                fee_rate_bps=meta.fee_rate_bps,
                referral_discount_verified=self._s.referral_discount_verified,
                referral_discount_fraction=self._s.referral_discount_fraction,
                fee_buy_mode=self._s.fee_buy_mode,
                share_step=meta.size_step,
            )
            walk = walk_order_book(
                book=book,
                outcome=leg_exec.outcome,
                side=leg_exec.side,
                target_quantity=target_qty,
                fee_schedule=schedule,
                allow_partial=True,
            )
            if walk.filled_quantity <= ZERO:
                failed_any = True
                status = "FAILED"
                leg_fills.append(
                    SimulatedLegFill(
                        mid, leg_exec.outcome, leg_exec.side,
                        req_qty, ZERO, req_qty, None, ZERO, ZERO, ZERO, latency_ms, status,
                    )
                )
                continue

            if walk.filled_quantity < req_qty:
                partial_any = True
                status = "PARTIAL"

            adverse_cost = walk.gross_collateral * drift_frac
            total_adverse_drift_cost += adverse_cost
            leg_cap = walk.net_collateral if leg_exec.side == Side.BUY else max(ZERO, walk.filled_quantity - walk.net_collateral)
            total_locked += leg_cap
            if min_net_shares is None or walk.net_shares < min_net_shares:
                min_net_shares = walk.net_shares
            if walk.net_shares > max_net_shares:
                max_net_shares = walk.net_shares

            leg_fills.append(
                SimulatedLegFill(
                    market_id=mid,
                    outcome=leg_exec.outcome,
                    side=leg_exec.side,
                    requested_qty=req_qty,
                    filled_qty=walk.filled_quantity,
                    residual_qty=req_qty - walk.filled_quantity,
                    avg_fill_price=walk.vwap,
                    net_shares=walk.net_shares,
                    net_collateral=walk.net_collateral,
                    fee_value_usd=walk.total_fee_value_usd,
                    latency_ms=latency_ms,
                    status=status,
                )
            )

        if failed_any:
            # All filled legs in a broken multi-leg trade represent unhedged USD exposure.
            unhedged = total_locked
            # Conservative unwind mark loss: 5% spread/slippage haircut on unhedged exposure.
            sim_pnl = -(unhedged * Decimal("0.05")) - total_adverse_drift_cost
            rc = ReasonCode.FAILED_LEG_EVENT
            detail = "One or more legs failed; residual exposure flagged"
        elif partial_any and min_net_shares is not None:
            # Sum residual USD exposure across every over-filled leg relative to the matched core.
            unhedged = ZERO
            for lf in leg_fills:
                excess_shares = max(ZERO, lf.net_shares - min_net_shares)
                if excess_shares > ZERO:
                    unit_exp = (
                        (lf.avg_fill_price if lf.side == Side.BUY else (ONE - lf.avg_fill_price))
                        if lf.avg_fill_price is not None
                        else ONE
                    )
                    unhedged += excess_shares * unit_exp
            # Hedged core earns proportional edge; unhedged tail takes conservative unwind haircut.
            matched_cost_ratio = (min_net_shares / max_net_shares) if max_net_shares > ZERO else ZERO
            sim_pnl = (
                opp.evaluation.guaranteed_profit * matched_cost_ratio
                - (unhedged * Decimal("0.03"))
                - total_adverse_drift_cost
            )
            rc = ReasonCode.PARTIAL_FILL_RESIDUAL
            detail = f"Partial fill unhedged_usd={unhedged}"
        else:
            unhedged = ZERO
            # Reflect any adverse book movement between validation and simulated fill.
            book_move_slippage = max(ZERO, total_locked - opp.evaluation.required_capital)
            sim_pnl = opp.evaluation.guaranteed_profit - book_move_slippage - total_adverse_drift_cost
            rc = ReasonCode.OK_VERIFIED_ARB
            detail = "All legs paper-filled cleanly"

        unlock_ts_ms = now_ms + (self._s.settlement_delay_s * 1000.0)
        return PaperTradeRecord(
            trade_id=trade_id,
            opportunity_id=opp.opportunity_id,
            strategy=opp.strategy.value,
            ts_ms=now_ms,
            unlock_ts_ms=unlock_ts_ms,
            legs=tuple(leg_fills),
            capital_locked=total_locked,
            expected_guaranteed_pnl=opp.evaluation.guaranteed_profit,
            simulated_pnl=sim_pnl,
            unhedged_exposure=unhedged,
            partial_fill_occurred=partial_any,
            failed_leg_occurred=failed_any,
            reason_code=rc,
            detail=detail,
        )
