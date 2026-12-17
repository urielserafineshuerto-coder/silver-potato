"""Strategy D: Cross-Expiration Logical Arbitrage (nested touch/barrier monotonicity)."""

from __future__ import annotations

from decimal import Decimal

from ..relationships import RelationshipType, VerifiedRelationship
from ..sizing import LegSpec, SizingConstraints, optimize_position_size
from ..types import BPS_DENOM, MarketStatus, ONE, Outcome, ReasonCode, Side, StrategyKind, ZERO
from .base import OpportunityCandidate, StrategyContext, StrategyModule
from .implication import implication_scenarios


class CrossExpirationStrategy(StrategyModule):
    kind = StrategyKind.CROSS_EXPIRATION

    def fast_prefilter(self, rel: VerifiedRelationship, ctx: StrategyContext) -> bool:
        if (
            rel.rel_type != RelationshipType.CROSS_EXPIRATION_IMPLICATION
            or rel.confidence < ONE
            or rel.confidence < ctx.settings.min_settlement_confidence
            or len(rel.market_ids) != 2
        ):
            return False
        a_id, b_id = rel.market_ids
        ma, mb = ctx.markets.get(a_id), ctx.markets.get(b_id)
        ba, bb = ctx.books.get(a_id), ctx.books.get(b_id)
        now_s = ctx.now_ms / 1000.0
        if ma is None or mb is None or ba is None or bb is None:
            return False
        if ma.status != MarketStatus.TRADABLE or mb.status != MarketStatus.TRADABLE or ma.expiration_ts <= now_s or mb.expiration_ts <= now_s:
            return False
        if ba.is_stale(ctx.now_ms, ctx.settings.max_staleness_ms) or bb.is_stale(ctx.now_ms, ctx.settings.max_staleness_ms):
            return False
        if ba.is_crossed() or bb.is_crossed():
            return False
        no_a = ba.no_best_ask
        yes_b = bb.yes_best_ask
        if no_a is None or yes_b is None:
            return False
        cost = yes_b.price + no_a.price
        if cost >= ONE:
            return False
        return ((ONE - cost) / cost) * BPS_DENOM >= Decimal(ctx.settings.prefilter_min_edge_bps)

    def full_validate(self, rel: VerifiedRelationship, ctx: StrategyContext) -> list[OpportunityCandidate]:
        if rel.rel_type != RelationshipType.CROSS_EXPIRATION_IMPLICATION or len(rel.market_ids) != 2:
            return []
        a_id, b_id = rel.market_ids
        ba, bb = ctx.books.get(a_id), ctx.books.get(b_id)
        ma, mb = ctx.markets.get(a_id), ctx.markets.get(b_id)
        if ba is None or bb is None or ma is None or mb is None:
            return []
        now_s = ctx.now_ms / 1000.0
        if ma.status != MarketStatus.TRADABLE or mb.status != MarketStatus.TRADABLE or ma.expiration_ts <= now_s or mb.expiration_ts <= now_s:
            return []
        if ba.is_stale(ctx.now_ms, ctx.settings.max_staleness_ms) or bb.is_stale(ctx.now_ms, ctx.settings.max_staleness_ms):
            return []
        if ba.is_crossed() or bb.is_crossed():
            return []

        no_a = ba.no_best_ask
        yes_b = bb.yes_best_ask
        if no_a is None or yes_b is None:
            return []
        tob_cost = yes_b.price + no_a.price
        pf_bps = ((ONE - tob_cost) / tob_cost) * BPS_DENOM if tob_cost > ZERO else ZERO

        legs = [
            LegSpec(b_id, Outcome.YES, Side.BUY, bb, ctx.fee_schedule(b_id), mb.size_step, mb.min_order_size),
            LegSpec(a_id, Outcome.NO, Side.BUY, ba, ctx.fee_schedule(a_id), ma.size_step, ma.min_order_size),
        ]
        scenarios = implication_scenarios(a_id, b_id)
        cap = min(ctx.available_capital_usd, ctx.settings.max_capital_per_opportunity_usd)
        sizing = optimize_position_size(
            legs=legs,
            scenarios=scenarios,
            constraints=SizingConstraints(
                max_capital_usd=cap,
                per_market_remaining_usd=ctx.per_market_remaining_usd,
                max_slippage_bps=ctx.settings.max_slippage_bps,
                min_guaranteed_profit_usd=ctx.settings.min_guaranteed_profit_usd,
                min_net_edge_bps=ctx.settings.min_net_edge_bps,
                slippage_buffer_bps=ctx.settings.slippage_buffer_bps,
                safety_buffer_usd=ctx.settings.safety_buffer_usd,
                max_breakpoints=ctx.settings.max_sizing_breakpoints,
            ),
            settlement_confidence=rel.confidence,
        )
        freshness = max(ctx.now_ms - ba.ts_ms, ctx.now_ms - bb.ts_ms)
        min_tte = max(0.0, min(ma.expiration_ts, mb.expiration_ts) - (ctx.now_ms / 1000.0))
        ok = sizing.evaluation is not None and sizing.evaluation.is_verified_arb
        return [
            OpportunityCandidate(
                opportunity_id=f"D:{rel.relationship_id}:{int(ctx.now_ms)}",
                strategy=self.kind,
                relationship_id=rel.relationship_id,
                market_ids=(a_id, b_id),
                legs_desc=((b_id, Outcome.YES, Side.BUY), (a_id, Outcome.NO, Side.BUY)),
                detected_ts_ms=ctx.now_ms,
                prefilter_edge_bps=pf_bps,
                is_verified_arb=ok,
                evaluation=sizing.evaluation,
                selected_size=sizing.selected_target_size,
                settlement_confidence=rel.confidence,
                data_freshness_ms=freshness,
                min_time_to_expiration_s=min_tte,
                reason_code=ReasonCode.OK_VERIFIED_ARB if ok else (sizing.rejected_reason or ReasonCode.NEGATIVE_WORST_CASE_SCENARIO),
                detail=rel.proof_summary if ok else sizing.detail,
            )
        ]
