"""Depth-aware single-pass order-book execution calculator (Section 5).

Walks real executable levels in priority order (never invents liquidity) and computes:
- total gross cost / proceeds
- net shares received (BUY, after exact share-deducted fees) or net proceeds (SELL)
- VWAP, best executable price, worst executable price
- market impact & effective spread (bps)
- max executable size
- residual unfilled quantity
- per-level FillFeeBreakdown records
- efficient multi-size curve evaluation in a single linear pass
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
from typing import Iterable, Sequence, Tuple

from .fees import FeeSchedule, FillFeeBreakdown, calculate_fill_fee
from .orderbook import NormalizedOrderBook
from .types import (
    BPS_DENOM,
    Outcome,
    PriceLevel,
    ReasonCode,
    Side,
    ZERO,
)


@dataclass(frozen=True, slots=True)
class LevelFill:
    price: Decimal
    quantity: Decimal
    fee: FillFeeBreakdown


@dataclass(frozen=True, slots=True)
class ExecutionWalkResult:
    market_id: str
    outcome: Outcome
    side: Side
    target_quantity: Decimal
    filled_quantity: Decimal
    residual_quantity: Decimal
    best_price: Decimal | None
    worst_price: Decimal | None
    vwap: Decimal | None
    gross_collateral: Decimal        # Gross notional paid (BUY) or received (SELL)
    net_collateral: Decimal          # Net cash paid (BUY) or net proceeds received (SELL)
    net_shares: Decimal              # Shares actually received (BUY) or sold (SELL)
    total_fee_shares: Decimal        # BUY share-deducted fee total
    total_fee_collateral_cash: Decimal  # SELL collateral-deducted fee total
    total_fee_value_usd: Decimal     # Economic value of all fees at execution prices
    impact_bps: Decimal              # Slippage from best level to VWAP
    effective_spread_bps: Decimal    # 2 * |VWAP - midpoint| / midpoint * 10000 (if midpoint exists)
    max_book_quantity: Decimal
    levels_consumed: int
    fills: Tuple[LevelFill, ...]
    rejected_reason: ReasonCode | None = None

    @property
    def fully_filled(self) -> bool:
        return self.residual_quantity == ZERO and self.filled_quantity > ZERO


def _midpoint_for_outcome(book: NormalizedOrderBook, outcome: Outcome) -> Decimal | None:
    if outcome == Outcome.YES:
        b = book.yes_best_bid
        a = book.yes_best_ask
    else:
        b = book.no_best_bid
        a = book.no_best_ask
    if b is None or a is None:
        return None
    return (b.price + a.price) / Decimal("2")


def walk_order_book(
    book: NormalizedOrderBook,
    outcome: Outcome,
    side: Side,
    target_quantity: Decimal,
    fee_schedule: FeeSchedule,
    max_slippage_bps: int | None = None,
    allow_partial: bool = False,
) -> ExecutionWalkResult:
    """Single-pass depth walk consuming levels in strict price-priority order."""
    if target_quantity <= ZERO:
        return ExecutionWalkResult(
            market_id=book.market_id,
            outcome=outcome,
            side=side,
            target_quantity=target_quantity,
            filled_quantity=ZERO,
            residual_quantity=max(ZERO, target_quantity),
            best_price=None,
            worst_price=None,
            vwap=None,
            gross_collateral=ZERO,
            net_collateral=ZERO,
            net_shares=ZERO,
            total_fee_shares=ZERO,
            total_fee_collateral_cash=ZERO,
            total_fee_value_usd=ZERO,
            impact_bps=ZERO,
            effective_spread_bps=ZERO,
            max_book_quantity=ZERO,
            levels_consumed=0,
            fills=(),
            rejected_reason=ReasonCode.MIN_ORDER_SIZE_NOT_MET,
        )

    levels = list(book.iter_executable_levels(outcome, side))
    max_qty = sum((l.quantity for l in levels), ZERO)
    if not levels or max_qty == ZERO:
        reason = (
            ReasonCode.PENDING_SETTLEMENT_ONLY
            if book.pending_settlement_total > ZERO
            else ReasonCode.INSUFFICIENT_LIQUIDITY
        )
        return ExecutionWalkResult(
            market_id=book.market_id,
            outcome=outcome,
            side=side,
            target_quantity=target_quantity,
            filled_quantity=ZERO,
            residual_quantity=target_quantity,
            best_price=None,
            worst_price=None,
            vwap=None,
            gross_collateral=ZERO,
            net_collateral=ZERO,
            net_shares=ZERO,
            total_fee_shares=ZERO,
            total_fee_collateral_cash=ZERO,
            total_fee_value_usd=ZERO,
            impact_bps=ZERO,
            effective_spread_bps=ZERO,
            max_book_quantity=ZERO,
            levels_consumed=0,
            fills=(),
            rejected_reason=reason,
        )

    remaining = target_quantity
    best_price = levels[0].price
    worst_price = best_price
    gross_collateral = ZERO
    net_collateral = ZERO
    net_shares = ZERO
    total_fee_shares = ZERO
    total_fee_cash = ZERO
    total_fee_value = ZERO
    fills: list[LevelFill] = []

    for lvl in levels:
        if remaining <= ZERO:
            break
        take = lvl.quantity if lvl.quantity <= remaining else remaining
        fee = calculate_fill_fee(side=side, price=lvl.price, shares=take, schedule=fee_schedule, is_maker=False)
        fills.append(LevelFill(price=lvl.price, quantity=take, fee=fee))
        worst_price = lvl.price
        gross_collateral += fee.gross_collateral
        net_collateral += fee.net_collateral
        net_shares += fee.net_shares
        total_fee_shares += fee.fee_shares
        total_fee_cash += fee.fee_collateral_cash
        total_fee_value += fee.fee_collateral_value
        remaining -= take

    filled = target_quantity - remaining
    vwap = gross_collateral / filled if filled > ZERO else None
    impact_bps = ZERO
    if vwap is not None and best_price > ZERO:
        diff = (vwap - best_price) if side == Side.BUY else (best_price - vwap)
        impact_bps = (diff / best_price) * BPS_DENOM
        if impact_bps < ZERO:
            impact_bps = ZERO

    midpoint = _midpoint_for_outcome(book, outcome)
    effective_spread_bps = ZERO
    if vwap is not None and midpoint is not None and midpoint > ZERO:
        effective_spread_bps = (abs(vwap - midpoint) * Decimal("2") / midpoint) * BPS_DENOM

    rejected: ReasonCode | None = None
    if remaining > ZERO and not allow_partial:
        rejected = ReasonCode.INSUFFICIENT_LIQUIDITY
    elif max_slippage_bps is not None and impact_bps > Decimal(max_slippage_bps):
        rejected = ReasonCode.EXCESSIVE_SLIPPAGE

    return ExecutionWalkResult(
        market_id=book.market_id,
        outcome=outcome,
        side=side,
        target_quantity=target_quantity,
        filled_quantity=filled,
        residual_quantity=remaining,
        best_price=best_price,
        worst_price=worst_price,
        vwap=vwap,
        gross_collateral=gross_collateral,
        net_collateral=net_collateral,
        net_shares=net_shares,
        total_fee_shares=total_fee_shares,
        total_fee_collateral_cash=total_fee_cash,
        total_fee_value_usd=total_fee_value,
        impact_bps=impact_bps,
        effective_spread_bps=effective_spread_bps,
        max_book_quantity=max_qty,
        levels_consumed=len(fills),
        fills=tuple(fills),
        rejected_reason=rejected,
    )


def walk_multiple_sizes(
    book: NormalizedOrderBook,
    outcome: Outcome,
    side: Side,
    candidate_sizes: Sequence[Decimal],
    fee_schedule: FeeSchedule,
    max_slippage_bps: int | None = None,
    allow_partial: bool = False,
) -> list[ExecutionWalkResult]:
    """Evaluate candidate sizes in a single linear pass over the book.

    Maintains exact per-level aggregation (never double-rounds a split level across
    successive target quantities) so every result matches `walk_order_book` bit-for-bit.
    """
    if not candidate_sizes:
        return []
    results_by_size: dict[Decimal, ExecutionWalkResult] = {}
    for s in candidate_sizes:
        if s <= ZERO and s not in results_by_size:
            results_by_size[s] = ExecutionWalkResult(
                market_id=book.market_id,
                outcome=outcome,
                side=side,
                target_quantity=s,
                filled_quantity=ZERO,
                residual_quantity=max(ZERO, s),
                best_price=None,
                worst_price=None,
                vwap=None,
                gross_collateral=ZERO,
                net_collateral=ZERO,
                net_shares=ZERO,
                total_fee_shares=ZERO,
                total_fee_collateral_cash=ZERO,
                total_fee_value_usd=ZERO,
                impact_bps=ZERO,
                effective_spread_bps=ZERO,
                max_book_quantity=ZERO,
                levels_consumed=0,
                fills=(),
                rejected_reason=ReasonCode.MIN_ORDER_SIZE_NOT_MET,
            )

    ordered = sorted(set(s for s in candidate_sizes if s > ZERO))
    if not ordered:
        return [results_by_size[s] for s in candidate_sizes]

    levels = list(book.iter_executable_levels(outcome, side))
    max_qty = sum((l.quantity for l in levels), ZERO)
    midpoint = _midpoint_for_outcome(book, outcome)

    if not levels or max_qty == ZERO:
        reason = (
            ReasonCode.PENDING_SETTLEMENT_ONLY
            if book.pending_settlement_total > ZERO
            else ReasonCode.INSUFFICIENT_LIQUIDITY
        )
        for s in ordered:
            results_by_size[s] = ExecutionWalkResult(
                market_id=book.market_id,
                outcome=outcome,
                side=side,
                target_quantity=s,
                filled_quantity=ZERO,
                residual_quantity=s,
                best_price=None,
                worst_price=None,
                vwap=None,
                gross_collateral=ZERO,
                net_collateral=ZERO,
                net_shares=ZERO,
                total_fee_shares=ZERO,
                total_fee_collateral_cash=ZERO,
                total_fee_value_usd=ZERO,
                impact_bps=ZERO,
                effective_spread_bps=ZERO,
                max_book_quantity=ZERO,
                levels_consumed=0,
                fills=(),
                rejected_reason=reason,
            )
        return [results_by_size[s] for s in candidate_sizes]

    # Single sweep: track finalized full levels separately from the active partial level.
    lvl_idx = 0
    lvl_used = ZERO
    best_price = levels[0].price

    done_filled = ZERO
    done_gross = ZERO
    done_net_col = ZERO
    done_net_shares = ZERO
    done_fee_shares = ZERO
    done_fee_cash = ZERO
    done_fee_value = ZERO
    done_fills: list[LevelFill] = []

    for target in ordered:
        need = target - (done_filled + lvl_used)
        while need > ZERO and lvl_idx < len(levels):
            lvl = levels[lvl_idx]
            avail = lvl.quantity - lvl_used
            if avail <= need:
                # Finish entire level at once -> finalize exact fee for full level qty.
                fee = calculate_fill_fee(
                    side=side, price=lvl.price, shares=lvl.quantity, schedule=fee_schedule, is_maker=False
                )
                done_fills.append(LevelFill(price=lvl.price, quantity=lvl.quantity, fee=fee))
                done_filled += lvl.quantity
                done_gross += fee.gross_collateral
                done_net_col += fee.net_collateral
                done_net_shares += fee.net_shares
                done_fee_shares += fee.fee_shares
                done_fee_cash += fee.fee_collateral_cash
                done_fee_value += fee.fee_collateral_value
                need -= avail
                lvl_idx += 1
                lvl_used = ZERO
            else:
                lvl_used += need
                need = ZERO

        # Provisional fee for the currently partially-consumed level (if any).
        if lvl_used > ZERO and lvl_idx < len(levels):
            cur_lvl = levels[lvl_idx]
            p_fee = calculate_fill_fee(
                side=side, price=cur_lvl.price, shares=lvl_used, schedule=fee_schedule, is_maker=False
            )
            cur_filled = done_filled + lvl_used
            cur_gross = done_gross + p_fee.gross_collateral
            cur_net_col = done_net_col + p_fee.net_collateral
            cur_net_shares = done_net_shares + p_fee.net_shares
            cur_fee_shares = done_fee_shares + p_fee.fee_shares
            cur_fee_cash = done_fee_cash + p_fee.fee_collateral_cash
            cur_fee_value = done_fee_value + p_fee.fee_collateral_value
            cur_worst = cur_lvl.price
            cur_fills = tuple(done_fills) + (LevelFill(price=cur_lvl.price, quantity=lvl_used, fee=p_fee),)
        else:
            cur_filled = done_filled
            cur_gross = done_gross
            cur_net_col = done_net_col
            cur_net_shares = done_net_shares
            cur_fee_shares = done_fee_shares
            cur_fee_cash = done_fee_cash
            cur_fee_value = done_fee_value
            cur_worst = done_fills[-1].price if done_fills else best_price
            cur_fills = tuple(done_fills)

        residual = target - cur_filled
        vwap = cur_gross / cur_filled if cur_filled > ZERO else None
        impact_bps = ZERO
        if vwap is not None and best_price > ZERO:
            diff = (vwap - best_price) if side == Side.BUY else (best_price - vwap)
            impact_bps = max(ZERO, (diff / best_price) * BPS_DENOM)
        eff_spread_bps = ZERO
        if vwap is not None and midpoint is not None and midpoint > ZERO:
            eff_spread_bps = (abs(vwap - midpoint) * Decimal("2") / midpoint) * BPS_DENOM

        rejected: ReasonCode | None = None
        if residual > ZERO and not allow_partial:
            rejected = ReasonCode.INSUFFICIENT_LIQUIDITY
        elif max_slippage_bps is not None and impact_bps > Decimal(max_slippage_bps):
            rejected = ReasonCode.EXCESSIVE_SLIPPAGE

        results_by_size[target] = ExecutionWalkResult(
            market_id=book.market_id,
            outcome=outcome,
            side=side,
            target_quantity=target,
            filled_quantity=cur_filled,
            residual_quantity=residual,
            best_price=best_price,
            worst_price=cur_worst,
            vwap=vwap,
            gross_collateral=cur_gross,
            net_collateral=cur_net_col,
            net_shares=cur_net_shares,
            total_fee_shares=cur_fee_shares,
            total_fee_collateral_cash=cur_fee_cash,
            total_fee_value_usd=cur_fee_value,
            impact_bps=impact_bps,
            effective_spread_bps=eff_spread_bps,
            max_book_quantity=max_qty,
            levels_consumed=len(cur_fills),
            fills=cur_fills,
            rejected_reason=rejected,
        )

    return [results_by_size[s] for s in candidate_sizes]


def cumulative_depth_breakpoints(
    book: NormalizedOrderBook,
    outcome: Outcome,
    side: Side,
    max_levels: int = 32,
) -> list[Decimal]:
    """Return exact cumulative executable quantities at each level transition."""
    out: list[Decimal] = []
    acc = ZERO
    for idx, lvl in enumerate(book.iter_executable_levels(outcome, side)):
        if idx >= max_levels:
            break
        acc += lvl.quantity
        out.append(acc)
    return out
