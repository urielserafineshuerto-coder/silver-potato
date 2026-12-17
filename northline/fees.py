"""Exact Predict.fun fee engine (Section 6).

Formula:
    fee_collateral = (effective_fee_bps / 10000) * min(price, 1 - price) * shares

Rules:
- Maker fee = 0 exactly.
- Referral discount is applied ONLY when `referral_discount_verified=True`.
- BUY taker fills: fee is deducted in SHARES.
  - Default `fee_buy_mode="shares_by_price"`: dimensionally exact share fee
    `fee_shares = ceil_step(fee_collateral / price, size_step)`.
    (So `fee_shares * price == fee_collateral` up to conservative upward rounding.)
  - Optional `fee_buy_mode="direct_shares"`: raw formula unit deducted directly as shares.
- SELL taker fills: fee reduces collateral proceeds:
  `fee_collateral = ceil_step(raw_fee, collateral_step)`.
- Rounding ALWAYS favors conservatism: fees rounded UP, net shares/proceeds rounded DOWN.
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal

from .types import (
    BPS_DENOM,
    ONE,
    Side,
    ZERO,
    quantize_ceil,
    quantize_floor,
    to_decimal,
)


@dataclass(frozen=True, slots=True)
class FeeSchedule:
    """Fee configuration for a single market + verified referral state."""
    fee_rate_bps: int
    referral_discount_verified: bool = False
    referral_discount_fraction: Decimal = ZERO
    fee_buy_mode: str = "shares_by_price"
    collateral_step: Decimal = Decimal("0.000001")
    share_step: Decimal = Decimal("0.000001")

    def __post_init__(self) -> None:
        if self.fee_rate_bps < 0 or self.fee_rate_bps > 10000:
            raise ValueError(f"Invalid fee_rate_bps: {self.fee_rate_bps}")
        if self.fee_buy_mode not in ("shares_by_price", "direct_shares"):
            raise ValueError(f"Invalid fee_buy_mode: {self.fee_buy_mode}")
        if not (ZERO <= self.referral_discount_fraction <= Decimal("0.50")):
            raise ValueError(f"Invalid referral_discount_fraction: {self.referral_discount_fraction}")
        if self.collateral_step <= ZERO:
            raise ValueError(f"Invalid collateral_step: {self.collateral_step}")
        if self.share_step <= ZERO:
            raise ValueError(f"Invalid share_step: {self.share_step}")

    @property
    def effective_fee_bps(self) -> Decimal:
        """Return effective taker fee bps after applying ONLY verified referral discounts."""
        base = to_decimal(self.fee_rate_bps)
        if not self.referral_discount_verified or self.referral_discount_fraction == ZERO:
            return base
        return base * (ONE - self.referral_discount_fraction)

    @property
    def effective_rate(self) -> Decimal:
        return self.effective_fee_bps / BPS_DENOM


@dataclass(frozen=True, slots=True)
class FillFeeBreakdown:
    """Exact per-fill fee calculation result."""
    side: Side
    is_maker: bool
    execution_price: Decimal
    gross_shares: Decimal
    gross_collateral: Decimal
    effective_fee_bps: Decimal
    fee_collateral_value: Decimal  # Economic collateral value of the fee
    fee_shares: Decimal            # Shares deducted (nonzero for BUY taker)
    fee_collateral_cash: Decimal   # Collateral deducted from proceeds (nonzero for SELL taker)
    net_shares: Decimal            # Shares received (BUY) or delivered (SELL)
    net_collateral: Decimal        # Cash paid (BUY, positive) or received (SELL, positive)


def compute_exact_fee_raw(price: Decimal, shares: Decimal, effective_rate: Decimal) -> Decimal:
    """Compute raw formula: rate * min(price, 1 - price) * shares."""
    if not (ZERO < price < ONE):
        if price == ZERO or price == ONE:
            return ZERO
        raise ValueError(f"Price must be in [0, 1], got {price}")
    if shares < ZERO:
        raise ValueError(f"Shares must be non-negative, got {shares}")
    if effective_rate < ZERO:
        raise ValueError(f"Fee rate must be non-negative, got {effective_rate}")
    edge_factor = price if price <= (ONE - price) else (ONE - price)
    return effective_rate * edge_factor * shares


def calculate_fill_fee(
    side: Side,
    price: Decimal,
    shares: Decimal,
    schedule: FeeSchedule,
    is_maker: bool = False,
) -> FillFeeBreakdown:
    """Calculate exact taker or maker fee for a single simulated fill at `price`."""
    p = to_decimal(price)
    q = to_decimal(shares)
    if p <= ZERO or p >= ONE:
        raise ValueError(f"Executable fill price must be strictly in (0, 1), got {p}")
    if q < ZERO:
        raise ValueError(f"Fill shares must be >= 0, got {q}")

    gross_collateral = q * p
    if is_maker or q == ZERO or schedule.effective_fee_bps == ZERO:
        return FillFeeBreakdown(
            side=side,
            is_maker=is_maker,
            execution_price=p,
            gross_shares=q,
            gross_collateral=gross_collateral,
            effective_fee_bps=ZERO if is_maker else schedule.effective_fee_bps,
            fee_collateral_value=ZERO,
            fee_shares=ZERO,
            fee_collateral_cash=ZERO,
            net_shares=q,
            net_collateral=gross_collateral,
        )

    raw_fee = compute_exact_fee_raw(p, q, schedule.effective_rate)

    if side == Side.BUY:
        if schedule.fee_buy_mode == "shares_by_price":
            raw_fee_shares = raw_fee / p
        else:
            raw_fee_shares = raw_fee
        fee_shares = quantize_ceil(raw_fee_shares, schedule.share_step)
        if fee_shares > q:
            fee_shares = q
        net_shares = quantize_floor(q - fee_shares, schedule.share_step)
        fee_value = fee_shares * p
        return FillFeeBreakdown(
            side=side,
            is_maker=False,
            execution_price=p,
            gross_shares=q,
            gross_collateral=quantize_ceil(gross_collateral, schedule.collateral_step),
            effective_fee_bps=schedule.effective_fee_bps,
            fee_collateral_value=fee_value,
            fee_shares=fee_shares,
            fee_collateral_cash=ZERO,
            net_shares=net_shares,
            net_collateral=quantize_ceil(gross_collateral, schedule.collateral_step),
        )

    # SELL: fee reduces collateral proceeds.
    fee_cash = quantize_ceil(raw_fee, schedule.collateral_step)
    net_proceeds = quantize_floor(gross_collateral - fee_cash, schedule.collateral_step)
    if net_proceeds < ZERO:
        net_proceeds = ZERO
    return FillFeeBreakdown(
        side=side,
        is_maker=False,
        execution_price=p,
        gross_shares=q,
        gross_collateral=gross_collateral,
        effective_fee_bps=schedule.effective_fee_bps,
        fee_collateral_value=fee_cash,
        fee_shares=ZERO,
        fee_collateral_cash=fee_cash,
        net_shares=q,
        net_collateral=net_proceeds,
    )


def gross_shares_for_net_buy(
    target_net_shares: Decimal,
    price: Decimal,
    schedule: FeeSchedule,
) -> Decimal:
    """Invert BUY fee formula to solve gross shares needed to end up with >= target_net_shares.

    For `shares_by_price`:
      fee_rate_in_shares = rate * min(p, 1 - p) / p
      net = gross * (1 - fee_rate_in_shares)
      gross = target_net / (1 - fee_rate_in_shares)
    """
    target = to_decimal(target_net_shares)
    p = to_decimal(price)
    if p <= ZERO or p >= ONE:
        raise ValueError(f"Executable fill price must be strictly in (0, 1), got {p}")
    if target <= ZERO:
        return ZERO
    if schedule.effective_fee_bps == ZERO:
        return quantize_ceil(target, schedule.share_step)
    edge_factor = p if p <= (ONE - p) else (ONE - p)
    if schedule.fee_buy_mode == "shares_by_price":
        frac = schedule.effective_rate * edge_factor / p
    else:
        frac = schedule.effective_rate * edge_factor
    if frac >= ONE:
        raise ValueError("Effective fee consumes 100% of shares; cannot solve gross shares")
    raw_gross = target / (ONE - frac)
    gross = quantize_ceil(raw_gross, schedule.share_step)
    # Guarantee exact post-rounding net_shares >= target even across discrete share_step ceilings.
    while calculate_fill_fee(Side.BUY, p, gross, schedule, is_maker=False).net_shares < target:
        gross += schedule.share_step
    return gross
