"""Strategy B: Mutually Exclusive / Exhaustive Outcome Rebalancing Arbitrage.

For a proven partition {M_1, ..., M_n} where exactly one outcome resolves YES:
1. LONG BUNDLE: Buy YES on every M_i. Payout = 1.00 in every state.
2. SHORT BUNDLE: Buy NO on every M_i. Payout = (n - 1) in every state.
"""

from __future__ import annotations

from decimal import Decimal

from ..relationships import RelationshipType, VerifiedRelationship
from ..scenarios import SettlementScenario
from ..sizing import LegSpec, SizingConstraints, optimize_position_size
from ..types import BPS_DENOM, MarketStatus, ONE, Outcome, ReasonCode, Side, StrategyKind, ZERO
from .base import OpportunityCandidate, StrategyContext, StrategyModule


def exhaustive_scenarios(market_ids: tuple[str, ...]) -> list[SettlementScenario]:
    out: list[SettlementScenario] = []
    for winner in market_ids:
        outcomes = {mid: (Outcome.YES if mid == winner else Outcome.NO) for mid in market_ids}
        out.append(SettlementScenario(f"WIN_{winner}", f"{winner} resolves YES", outcomes))
    return out


class ExhaustiveRebalancingStrategy(StrategyModule):
    kind = StrategyKind.EXHAUSTIVE

    def fast_prefilter(self, rel: VerifiedRelationship, ctx: StrategyContext) -> bool:
        if (
            rel.rel_type != RelationshipType.MUTUALLY_EXCLUSIVE_EXHAUSTIVE
            or rel.confidence < ONE
            or rel.confidence < ctx.settings.min_settlement_confidence
            or len(rel.market_ids) < 2
        ):
            return False
        now_s = ctx.now_ms / 1000.0
        sum_yes = ZERO
        sum_no = ZERO
        long_ready = True
        short_ready = True
        for mid in rel.market_ids:
            m = ctx.markets.get(mid)
            b = ctx.books.get(mid)
            if m is None or m.status != MarketStatus.TRADABLE or m.expiration_ts <= now_s:
                return False
            if b is None or b.is_stale(ctx.now_ms, ctx.settings.max_staleness_ms) or b.is_crossed():
                return False
            ya = b.yes_best_ask
            na = b.no_best_ask
            if ya is None:
                long_ready = False
            else:
                sum_yes += ya.price
            if na is None:
                short_ready = False
            else:
                sum_no += na.price
        n = Decimal(len(rel.market_ids))
        long_edge = ((ONE - sum_yes) / sum_yes) * BPS_DENOM if (long_ready and ZERO < sum_yes < ONE) else ZERO
        short_edge = (((n - ONE) - sum_no) / sum_no) * BPS_DENOM if (short_ready and ZERO < sum_no < (n - ONE)) else ZERO
        min_edge = Decimal(ctx.settings.prefilter_min_edge_bps)
        return long_edge >= min_edge or short_edge >= min_edge

    def full_validate(self, rel: VerifiedRelationship, ctx: StrategyContext) -> list[OpportunityCandidate]:
        if rel.rel_type != RelationshipType.MUTUALLY_EXCLUSIVE_EXHAUSTIVE or len(rel.market_ids) < 2:
            return []
        mids = rel.market_ids
        books = [ctx.books.get(mid) for mid in mids]
        metas = [ctx.markets.get(mid) for mid in mids]
        if any(b is None for b in books) or any(m is None for m in metas):
            return []
        now_s = ctx.now_ms / 1000.0
        if any(m.status != MarketStatus.TRADABLE or m.expiration_ts <= now_s for m in metas if m is not None):
            return []
        if any(b.is_stale(ctx.now_ms, ctx.settings.max_staleness_ms) or b.is_crossed() for b in books if b is not None):
            return []

        scenarios = exhaustive_scenarios(mids)
        freshness = max(ctx.now_ms - b.ts_ms for b in books if b is not None)
        min_tte = max(0.0, min(m.expiration_ts for m in metas if m is not None) - (ctx.now_ms / 1000.0))
        cap = min(ctx.available_capital_usd, ctx.settings.max_capital_per_opportunity_usd)
        constraints = SizingConstraints(
            max_capital_usd=cap,
            per_market_remaining_usd=ctx.per_market_remaining_usd,
            max_slippage_bps=ctx.settings.max_slippage_bps,
            min_guaranteed_profit_usd=ctx.settings.min_guaranteed_profit_usd,
            min_net_edge_bps=ctx.settings.min_net_edge_bps,
            slippage_buffer_bps=ctx.settings.slippage_buffer_bps,
            safety_buffer_usd=ctx.settings.safety_buffer_usd,
            max_breakpoints=ctx.settings.max_sizing_breakpoints,
        )

        out: list[OpportunityCandidate] = []
        n = Decimal(len(mids))

        # Check LONG bundle (Buy all YES)
        long_sum = ZERO
        long_ready = True
        long_legs: list[LegSpec] = []
        for mid, b, m in zip(mids, books, metas):
            assert b is not None and m is not None
            if b.yes_best_ask is None:
                long_ready = False
                break
            long_sum += b.yes_best_ask.price
            long_legs.append(LegSpec(mid, Outcome.YES, Side.BUY, b, ctx.fee_schedule(mid), m.size_step, m.min_order_size))
        if long_ready and long_sum < ONE:
            pf_bps = ((ONE - long_sum) / long_sum) * BPS_DENOM if long_sum > ZERO else ZERO
            sizing = optimize_position_size(long_legs, scenarios, constraints, rel.confidence)
            ok = sizing.evaluation is not None and sizing.evaluation.is_verified_arb
            out.append(
                OpportunityCandidate(
                    opportunity_id=f"B_LONG:{rel.relationship_id}:{int(ctx.now_ms)}",
                    strategy=self.kind,
                    relationship_id=rel.relationship_id,
                    market_ids=mids,
                    legs_desc=tuple((mid, Outcome.YES, Side.BUY) for mid in mids),
                    detected_ts_ms=ctx.now_ms,
                    prefilter_edge_bps=pf_bps,
                    is_verified_arb=ok,
                    evaluation=sizing.evaluation,
                    selected_size=sizing.selected_target_size,
                    settlement_confidence=rel.confidence,
                    data_freshness_ms=freshness,
                    min_time_to_expiration_s=min_tte,
                    reason_code=ReasonCode.OK_VERIFIED_ARB if ok else (sizing.rejected_reason or ReasonCode.NEGATIVE_WORST_CASE_SCENARIO),
                    detail=f"Long exhaustive bundle ({len(mids)} YES)" if ok else sizing.detail,
                )
            )

        # Check SHORT bundle (Buy all NO -> payout n - 1)
        short_sum = ZERO
        short_ready = True
        short_legs: list[LegSpec] = []
        for mid, b, m in zip(mids, books, metas):
            assert b is not None and m is not None
            if b.no_best_ask is None:
                short_ready = False
                break
            short_sum += b.no_best_ask.price
            short_legs.append(LegSpec(mid, Outcome.NO, Side.BUY, b, ctx.fee_schedule(mid), m.size_step, m.min_order_size))
        if short_ready and short_sum < (n - ONE):
            pf_bps = (((n - ONE) - short_sum) / short_sum) * BPS_DENOM if short_sum > ZERO else ZERO
            sizing = optimize_position_size(short_legs, scenarios, constraints, rel.confidence)
            ok = sizing.evaluation is not None and sizing.evaluation.is_verified_arb
            out.append(
                OpportunityCandidate(
                    opportunity_id=f"B_SHORT:{rel.relationship_id}:{int(ctx.now_ms)}",
                    strategy=self.kind,
                    relationship_id=rel.relationship_id,
                    market_ids=mids,
                    legs_desc=tuple((mid, Outcome.NO, Side.BUY) for mid in mids),
                    detected_ts_ms=ctx.now_ms,
                    prefilter_edge_bps=pf_bps,
                    is_verified_arb=ok,
                    evaluation=sizing.evaluation,
                    selected_size=sizing.selected_target_size,
                    settlement_confidence=rel.confidence,
                    data_freshness_ms=freshness,
                    min_time_to_expiration_s=min_tte,
                    reason_code=ReasonCode.OK_VERIFIED_ARB if ok else (sizing.rejected_reason or ReasonCode.NEGATIVE_WORST_CASE_SCENARIO),
                    detail=f"Short exhaustive bundle ({len(mids)} NO, payout={n-1})" if ok else sizing.detail,
                )
            )
        return out
