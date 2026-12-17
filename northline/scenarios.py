"""Scenario-based worst-case profit engine using exact Decimal arithmetic (Section 7).

Guarantee:
    profit[s] = payout[s] - total_cost + sell_proceeds - slippage_buffer - safety_buffer
    guaranteed_profit = min(profit[s] for s in valid_scenarios)
    net_edge = guaranteed_profit / required_capital

Note on fee accounting (zero double-counting):
- BUY legs deduct taker fee in SHARES inside `ExecutionWalkResult.net_shares`.
  Therefore `payout[s]` uses `net_shares` directly — winning legs lose the exact
  full $1.00 redemption value per deducted fee share, and losing legs lose $0.00.
- SELL legs deduct taker fee in COLLATERAL inside `ExecutionWalkResult.net_collateral`.
  Therefore `sell_proceeds` already reflects the exact post-fee cash received.
- Both embedded share-fee value and cash fee are reported explicitly for auditing.
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
from typing import Mapping, Sequence, Tuple

from .execution import ExecutionWalkResult
from .types import BPS_DENOM, ONE, Outcome, ReasonCode, Side, ZERO


@dataclass(frozen=True, slots=True)
class SettlementScenario:
    """Single deterministic settlement outcome across all markets in a strategy."""
    scenario_id: str
    description: str
    outcomes: Mapping[str, Outcome | str]  # market_id -> Outcome.YES | Outcome.NO | "VOID_REFUND" | "VOID_HALF"


@dataclass(frozen=True, slots=True)
class StrategyLegExec:
    """Executed leg bound to its ExecutionWalkResult."""
    market_id: str
    outcome: Outcome
    side: Side
    walk: ExecutionWalkResult


@dataclass(frozen=True, slots=True)
class ScenarioEvaluation:
    """Complete exact payoff breakdown across all valid settlement scenarios."""
    legs: Tuple[StrategyLegExec, ...]
    scenario_profits: Tuple[Tuple[str, Decimal, Decimal], ...]  # (scenario_id, payout, net_profit)
    total_buy_cost: Decimal
    total_sell_proceeds: Decimal
    total_embedded_fee_shares_value: Decimal
    total_sell_fee_cash: Decimal
    slippage_buffer: Decimal
    safety_buffer: Decimal
    required_capital: Decimal
    worst_scenario_id: str
    guaranteed_profit: Decimal
    best_profit: Decimal
    net_edge: Decimal
    net_edge_bps: Decimal
    settlement_confidence: Decimal
    is_verified_arb: bool
    rejection_reason: ReasonCode | None = None

    @property
    def total_economic_fees(self) -> Decimal:
        return self.total_embedded_fee_shares_value + self.total_sell_fee_cash


def evaluate_scenarios(
    legs: Sequence[StrategyLegExec],
    scenarios: Sequence[SettlementScenario],
    slippage_buffer_bps: int = 10,
    safety_buffer_usd: Decimal = Decimal("0.02"),
    settlement_confidence: Decimal = ONE,
) -> ScenarioEvaluation:
    """Evaluate exact worst-case profit across every valid settlement scenario."""
    if slippage_buffer_bps < 0:
        raise ValueError(f"slippage_buffer_bps must be >= 0, got {slippage_buffer_bps}")
    if safety_buffer_usd < ZERO:
        raise ValueError(f"safety_buffer_usd must be >= 0, got {safety_buffer_usd}")
    if not legs or not scenarios:
        return ScenarioEvaluation(
            legs=tuple(legs),
            scenario_profits=(),
            total_buy_cost=ZERO,
            total_sell_proceeds=ZERO,
            total_embedded_fee_shares_value=ZERO,
            total_sell_fee_cash=ZERO,
            slippage_buffer=ZERO,
            safety_buffer=safety_buffer_usd,
            required_capital=ZERO,
            worst_scenario_id="NONE",
            guaranteed_profit=ZERO,
            best_profit=ZERO,
            net_edge=ZERO,
            net_edge_bps=ZERO,
            settlement_confidence=settlement_confidence,
            is_verified_arb=False,
            rejection_reason=ReasonCode.UNVERIFIED_RELATIONSHIP,
        )

    total_buy_cost = ZERO
    total_sell_proceeds = ZERO
    total_sell_collateral_lock = ZERO
    total_fee_share_value = ZERO
    total_sell_fee_cash = ZERO
    gross_notional = ZERO

    for leg in legs:
        w = leg.walk
        if w.market_id != leg.market_id or w.outcome != leg.outcome or w.side != leg.side:
            raise ValueError(
                f"StrategyLegExec mismatch: leg=({leg.market_id},{leg.outcome},{leg.side}) "
                f"vs walk=({w.market_id},{w.outcome},{w.side})"
            )
        if w.rejected_reason is not None or not w.fully_filled:
            return ScenarioEvaluation(
                legs=tuple(legs),
                scenario_profits=(),
                total_buy_cost=ZERO,
                total_sell_proceeds=ZERO,
                total_embedded_fee_shares_value=ZERO,
                total_sell_fee_cash=ZERO,
                slippage_buffer=ZERO,
                safety_buffer=safety_buffer_usd,
                required_capital=ZERO,
                worst_scenario_id="UNFILLED",
                guaranteed_profit=ZERO,
                best_profit=ZERO,
                net_edge=ZERO,
                net_edge_bps=ZERO,
                settlement_confidence=settlement_confidence,
                is_verified_arb=False,
                rejection_reason=w.rejected_reason or ReasonCode.INSUFFICIENT_LIQUIDITY,
            )
        gross_notional += w.gross_collateral
        if leg.side == Side.BUY:
            total_buy_cost += w.net_collateral
            total_fee_share_value += w.total_fee_value_usd
        else:
            total_sell_proceeds += w.net_collateral
            total_sell_fee_cash += w.total_fee_collateral_cash
            # Short binary token requires up to $1.00/share liability lock (minus received proceeds).
            total_sell_collateral_lock += max(ZERO, w.filled_quantity - w.net_collateral)

    slippage_buffer = gross_notional * (Decimal(slippage_buffer_bps) / BPS_DENOM)
    required_capital = total_buy_cost + total_sell_collateral_lock

    scenario_profits: list[Tuple[str, Decimal, Decimal]] = []
    worst_profit: Decimal | None = None
    worst_id = ""
    best_profit: Decimal | None = None

    for s in scenarios:
        payout = ZERO
        for leg in legs:
            m_outcome = s.outcomes.get(leg.market_id)
            if m_outcome is None:
                return ScenarioEvaluation(
                    legs=tuple(legs),
                    scenario_profits=(),
                    total_buy_cost=total_buy_cost,
                    total_sell_proceeds=total_sell_proceeds,
                    total_embedded_fee_shares_value=total_fee_share_value,
                    total_sell_fee_cash=total_sell_fee_cash,
                    slippage_buffer=slippage_buffer,
                    safety_buffer=safety_buffer_usd,
                    required_capital=required_capital,
                    worst_scenario_id=s.scenario_id,
                    guaranteed_profit=ZERO,
                    best_profit=ZERO,
                    net_edge=ZERO,
                    net_edge_bps=ZERO,
                    settlement_confidence=settlement_confidence,
                    is_verified_arb=False,
                    rejection_reason=ReasonCode.UNVERIFIED_RELATIONSHIP,
                )
            w = leg.walk
            if m_outcome == "VOID_REFUND":
                # Cost refunded for BUY; conservative full gross liability refunded for SELL (taker fee not recovered).
                if leg.side == Side.BUY:
                    payout += w.net_collateral
                else:
                    payout -= w.gross_collateral
            elif m_outcome == "VOID_HALF":
                if leg.side == Side.BUY:
                    payout += w.net_shares * Decimal("0.5")
                else:
                    payout -= w.filled_quantity * Decimal("0.5")
            elif m_outcome in (Outcome.YES, Outcome.NO):
                if leg.side == Side.BUY:
                    if m_outcome == leg.outcome:
                        payout += w.net_shares
                else:
                    if m_outcome == leg.outcome:
                        payout -= w.filled_quantity
            else:
                return ScenarioEvaluation(
                    legs=tuple(legs),
                    scenario_profits=(),
                    total_buy_cost=total_buy_cost,
                    total_sell_proceeds=total_sell_proceeds,
                    total_embedded_fee_shares_value=total_fee_share_value,
                    total_sell_fee_cash=total_sell_fee_cash,
                    slippage_buffer=slippage_buffer,
                    safety_buffer=safety_buffer_usd,
                    required_capital=required_capital,
                    worst_scenario_id=s.scenario_id,
                    guaranteed_profit=ZERO,
                    best_profit=ZERO,
                    net_edge=ZERO,
                    net_edge_bps=ZERO,
                    settlement_confidence=settlement_confidence,
                    is_verified_arb=False,
                    rejection_reason=ReasonCode.UNVERIFIED_RELATIONSHIP,
                )

        net_profit = payout - total_buy_cost + total_sell_proceeds - slippage_buffer - safety_buffer_usd
        scenario_profits.append((s.scenario_id, payout, net_profit))
        if worst_profit is None or net_profit < worst_profit:
            worst_profit = net_profit
            worst_id = s.scenario_id
        if best_profit is None or net_profit > best_profit:
            best_profit = net_profit

    assert worst_profit is not None and best_profit is not None
    if required_capital > ZERO:
        net_edge = worst_profit / required_capital
        net_edge_bps = net_edge * BPS_DENOM
    else:
        net_edge = ZERO
        net_edge_bps = ZERO

    rejection: ReasonCode | None = None
    is_arb = True
    if settlement_confidence < ONE:
        is_arb = False
        rejection = ReasonCode.UNVERIFIED_RELATIONSHIP
    elif required_capital <= ZERO:
        is_arb = False
        rejection = ReasonCode.UNVERIFIED_RELATIONSHIP
    elif worst_profit <= ZERO:
        is_arb = False
        rejection = ReasonCode.NEGATIVE_WORST_CASE_SCENARIO

    return ScenarioEvaluation(
        legs=tuple(legs),
        scenario_profits=tuple(scenario_profits),
        total_buy_cost=total_buy_cost,
        total_sell_proceeds=total_sell_proceeds,
        total_embedded_fee_shares_value=total_fee_share_value,
        total_sell_fee_cash=total_sell_fee_cash,
        slippage_buffer=slippage_buffer,
        safety_buffer=safety_buffer_usd,
        required_capital=required_capital,
        worst_scenario_id=worst_id,
        guaranteed_profit=worst_profit,
        best_profit=best_profit,
        net_edge=net_edge,
        net_edge_bps=net_edge_bps,
        settlement_confidence=settlement_confidence,
        is_verified_arb=is_arb,
        rejection_reason=rejection,
    )
