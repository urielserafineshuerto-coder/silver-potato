"""Optimal multi-leg position sizing engine (Section 8).

Selects the exact executable quantity that MAXIMIZES worst-case guaranteed net profit
(not blindly max size!), respecting:
- real executable depth across all legs (penalizing deep, worse levels automatically)
- exact level-boundary breakpoints (piecewise-linear optimum candidates) + smart grid
- exact fee-equalization option so BUY fee-share deductions leave zero unhedged dust
- min order size & size_step precision
- remaining paper capital & per-opportunity / per-market limits
- max slippage bps
- min guaranteed profit & min net edge bps
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
from typing import Mapping, Sequence, Tuple

from .execution import walk_order_book
from .fees import FeeSchedule, calculate_fill_fee, gross_shares_for_net_buy
from .orderbook import NormalizedOrderBook
from .scenarios import ScenarioEvaluation, SettlementScenario, StrategyLegExec, evaluate_scenarios
from .types import Outcome, ReasonCode, Side, ZERO, quantize_ceil, quantize_floor


@dataclass(frozen=True, slots=True)
class LegSpec:
    """Un-sized strategy leg specification."""
    market_id: str
    outcome: Outcome
    side: Side
    book: NormalizedOrderBook
    fee_schedule: FeeSchedule
    size_step: Decimal
    min_order_size: Decimal


@dataclass(frozen=True, slots=True)
class SizingConstraints:
    max_capital_usd: Decimal
    per_market_remaining_usd: Mapping[str, Decimal]
    max_slippage_bps: int
    min_guaranteed_profit_usd: Decimal
    min_net_edge_bps: int
    slippage_buffer_bps: int
    safety_buffer_usd: Decimal
    max_breakpoints: int = 64
    equalize_net_buy_shares: bool = True


@dataclass(frozen=True, slots=True)
class SizingResult:
    selected_target_size: Decimal
    evaluation: ScenarioEvaluation | None
    candidates_evaluated: int
    rejected_reason: ReasonCode | None = None
    detail: str = ""


def _build_candidate_sizes(
    legs: Sequence[LegSpec],
    min_size: Decimal,
    max_size: Decimal,
    size_step: Decimal,
    max_breakpoints: int,
    equalize_net_buy_shares: bool = True,
) -> list[Decimal]:
    """Generate smart candidate sizes: min, exact level breakpoints (gross & net), and smooth interior grid."""
    if max_size < min_size or max_size <= ZERO:
        return []
    candidates: set[Decimal] = set()
    candidates.add(quantize_ceil(min_size, size_step))
    candidates.add(quantize_floor(max_size, size_step))

    for leg in legs:
        cum_gross = ZERO
        cum_net = ZERO
        for idx, lvl in enumerate(leg.book.iter_executable_levels(leg.outcome, leg.side)):
            if idx >= max_breakpoints:
                break
            cum_gross += lvl.quantity
            q_gross = quantize_floor(cum_gross, size_step)
            if min_size <= q_gross <= max_size:
                candidates.add(q_gross)
            if equalize_net_buy_shares and leg.side == Side.BUY:
                fee = calculate_fill_fee(leg.side, lvl.price, lvl.quantity, leg.fee_schedule, is_maker=False)
                cum_net += fee.net_shares
                q_net = quantize_floor(cum_net, size_step)
                if min_size <= q_net <= max_size:
                    candidates.add(q_net)

    # Interior grid (20 evenly spaced fractions) catches smooth optima under capital/fee limits.
    steps = 20
    span = max_size - min_size
    if span > ZERO:
        for i in range(1, steps):
            raw = min_size + (span * Decimal(i) / Decimal(steps))
            q = quantize_floor(raw, size_step)
            if min_size <= q <= max_size:
                candidates.add(q)

    return sorted(c for c in candidates if min_size <= c <= max_size)


def optimize_position_size(
    legs: Sequence[LegSpec],
    scenarios: Sequence[SettlementScenario],
    constraints: SizingConstraints,
    settlement_confidence: Decimal = Decimal("1.0"),
) -> SizingResult:
    """Find the size maximizing guaranteed net profit subject to all execution & risk limits."""
    if not legs or not scenarios:
        return SizingResult(ZERO, None, 0, ReasonCode.UNVERIFIED_RELATIONSHIP, "Empty legs or scenarios")

    if settlement_confidence < Decimal("1.0"):
        return SizingResult(ZERO, None, 0, ReasonCode.UNVERIFIED_RELATIONSHIP, "Settlement confidence < 1.0")

    if constraints.max_capital_usd <= ZERO:
        return SizingResult(ZERO, None, 0, ReasonCode.RISK_CAPITAL_EXCEEDED, "max_capital_usd <= 0")

    for leg in legs:
        if leg.size_step <= ZERO or leg.min_order_size < ZERO:
            raise ValueError(f"Invalid leg step/min_order_size for {leg.market_id}")

    common_step = max(leg.size_step for leg in legs)
    common_min = max(leg.min_order_size for leg in legs)

    # Determine tightest executable depth across all legs.
    depth_caps: list[Decimal] = []
    for leg in legs:
        avail = sum((l.quantity for l in leg.book.iter_executable_levels(leg.outcome, leg.side)), ZERO)
        if avail <= ZERO:
            reason = (
                ReasonCode.PENDING_SETTLEMENT_ONLY
                if leg.book.pending_settlement_total > ZERO
                else ReasonCode.INSUFFICIENT_LIQUIDITY
            )
            return SizingResult(ZERO, None, 0, reason, f"Zero depth in {leg.market_id}")
        depth_caps.append(avail)

    # Rough capital cap based on TOB prices (upper bound on feasible share count),
    # including per-market remaining capital limits so the exact cap boundary is tested.
    est_unit_cost = ZERO
    est_market_unit_cost: dict[str, Decimal] = {}
    for leg in legs:
        first_lvl = next(iter(leg.book.iter_executable_levels(leg.outcome, leg.side)), None)
        if first_lvl is None:
            return SizingResult(ZERO, None, 0, ReasonCode.INSUFFICIENT_LIQUIDITY)
        unit_c = first_lvl.price if leg.side == Side.BUY else (Decimal("1") - first_lvl.price)
        est_unit_cost += unit_c
        est_market_unit_cost[leg.market_id] = est_market_unit_cost.get(leg.market_id, ZERO) + unit_c

    max_cap_shares = (
        constraints.max_capital_usd / est_unit_cost if est_unit_cost > ZERO else min(depth_caps)
    )
    per_market_caps = [max_cap_shares]
    for mid, m_unit in est_market_unit_cost.items():
        m_rem = constraints.per_market_remaining_usd.get(mid)
        if m_rem is not None:
            if m_rem <= ZERO:
                return SizingResult(ZERO, None, 0, ReasonCode.RISK_MARKET_LIMIT_EXCEEDED, f"{mid} remaining capital <= 0")
            if m_unit > ZERO:
                per_market_caps.append(m_rem / m_unit)

    max_feasible = min(min(depth_caps), min(per_market_caps))
    max_feasible = quantize_floor(max_feasible, common_step)

    if max_feasible < common_min:
        return SizingResult(
            ZERO,
            None,
            0,
            ReasonCode.MIN_ORDER_SIZE_NOT_MET,
            f"max_feasible={max_feasible} < min_order_size={common_min}",
        )

    candidates = _build_candidate_sizes(
        legs,
        common_min,
        max_feasible,
        common_step,
        constraints.max_breakpoints,
        equalize_net_buy_shares=constraints.equalize_net_buy_shares,
    )
    if not candidates:
        return SizingResult(ZERO, None, 0, ReasonCode.MIN_ORDER_SIZE_NOT_MET, "No feasible candidate sizes")

    best_size = ZERO
    best_eval: ScenarioEvaluation | None = None
    last_reject_reason: ReasonCode = ReasonCode.NEGATIVE_WORST_CASE_SCENARIO
    last_detail = ""
    evaluated = 0

    all_buy = all(leg.side == Side.BUY for leg in legs)

    for target_q in candidates:
        exec_legs: list[StrategyLegExec] = []
        used_per_market: dict[str, Decimal] = {}
        leg_failed = False

        for leg in legs:
            # Fee equalization: compute slightly higher gross BUY shares so net shares match target_q.
            q_req = target_q
            if constraints.equalize_net_buy_shares and all_buy and leg.side == Side.BUY:
                top_lvl = next(iter(leg.book.iter_executable_levels(leg.outcome, leg.side)), None)
                if top_lvl is not None:
                    est_gross = gross_shares_for_net_buy(target_q, top_lvl.price, leg.fee_schedule)
                    q_req = quantize_ceil(est_gross, leg.size_step)

            walk = walk_order_book(
                book=leg.book,
                outcome=leg.outcome,
                side=leg.side,
                target_quantity=q_req,
                fee_schedule=leg.fee_schedule,
                max_slippage_bps=constraints.max_slippage_bps,
                allow_partial=False,
            )
            # If fee-equalized qty slightly exceeded top depth, fall back cleanly to raw target_q.
            if walk.rejected_reason == ReasonCode.INSUFFICIENT_LIQUIDITY and q_req != target_q:
                walk = walk_order_book(
                    book=leg.book,
                    outcome=leg.outcome,
                    side=leg.side,
                    target_quantity=target_q,
                    fee_schedule=leg.fee_schedule,
                    max_slippage_bps=constraints.max_slippage_bps,
                    allow_partial=False,
                )
            if walk.rejected_reason is not None:
                last_reject_reason = walk.rejected_reason
                last_detail = f"{leg.market_id} rejected at qty={q_req}: {walk.rejected_reason.value}"
                leg_failed = True
                break

            # Per-market capital limit check (aggregated across legs touching the same market).
            m_cap = constraints.per_market_remaining_usd.get(leg.market_id)
            if m_cap is not None:
                leg_cap = walk.net_collateral if leg.side == Side.BUY else max(ZERO, walk.filled_quantity - walk.net_collateral)
                used_per_market[leg.market_id] = used_per_market.get(leg.market_id, ZERO) + leg_cap
                if used_per_market[leg.market_id] > m_cap:
                    last_reject_reason = ReasonCode.RISK_MARKET_LIMIT_EXCEEDED
                    last_detail = f"{leg.market_id} needs {used_per_market[leg.market_id]} > remaining {m_cap}"
                    leg_failed = True
                    break

            exec_legs.append(StrategyLegExec(leg.market_id, leg.outcome, leg.side, walk))

        if leg_failed:
            continue

        evaluated += 1
        ev = evaluate_scenarios(
            legs=exec_legs,
            scenarios=scenarios,
            slippage_buffer_bps=constraints.slippage_buffer_bps,
            safety_buffer_usd=constraints.safety_buffer_usd,
            settlement_confidence=settlement_confidence,
        )

        if ev.required_capital > constraints.max_capital_usd:
            last_reject_reason = ReasonCode.RISK_CAPITAL_EXCEEDED
            last_detail = f"required_capital={ev.required_capital} > {constraints.max_capital_usd}"
            continue

        if not ev.is_verified_arb:
            last_reject_reason = ev.rejection_reason or ReasonCode.NEGATIVE_WORST_CASE_SCENARIO
            last_detail = f"worst_scenario={ev.worst_scenario_id} profit={ev.guaranteed_profit}"
            continue

        if ev.guaranteed_profit < constraints.min_guaranteed_profit_usd:
            last_reject_reason = ReasonCode.BELOW_MIN_PROFIT
            last_detail = f"guaranteed_profit={ev.guaranteed_profit} < {constraints.min_guaranteed_profit_usd}"
            continue

        if ev.net_edge_bps < Decimal(constraints.min_net_edge_bps):
            last_reject_reason = ReasonCode.BELOW_MIN_EDGE
            last_detail = f"net_edge_bps={ev.net_edge_bps} < {constraints.min_net_edge_bps}"
            continue

        # Maximize guaranteed net profit; break ties by higher net edge.
        if (
            best_eval is None
            or ev.guaranteed_profit > best_eval.guaranteed_profit
            or (ev.guaranteed_profit == best_eval.guaranteed_profit and ev.net_edge_bps > best_eval.net_edge_bps)
        ):
            best_size = target_q
            best_eval = ev

    if best_eval is None:
        return SizingResult(ZERO, None, evaluated, last_reject_reason, last_detail)
    return SizingResult(best_size, best_eval, evaluated, None, "OPTIMAL_FOUND")
