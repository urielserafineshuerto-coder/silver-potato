"""Strategy C: Related-Market Pricing Arbitrage (proven UP/DOWN complement pairs)."""

from __future__ import annotations

from decimal import Decimal

from ..relationships import RelationshipType, VerifiedRelationship
from ..scenarios import SettlementScenario
from ..sizing import LegSpec, SizingConstraints, optimize_position_size
from ..types import BPS_DENOM, MarketStatus, ONE, Outcome, ReasonCode, Side, StrategyKind, ZERO
from .base import OpportunityCandidate, StrategyContext, StrategyModule


class RelatedMarketStrategy(StrategyModule):
    kind = StrategyKind.RELATED_MARKET

    def fast_prefilter(self, rel: VerifiedRelationship, ctx: StrategyContext) -> bool:
        if (
            rel.rel_type != RelationshipType.COMPLEMENT_PAIR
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
        min_edge = Decimal(ctx.settings.prefilter_min_edge_bps)
        # Either (YES_A + YES_B < 1) OR (NO_A + NO_B < 1)
        yy = (ba.yes_best_ask.price + bb.yes_best_ask.price) if (ba.yes_best_ask and bb.yes_best_ask) else ONE
        nn = (ba.no_best_ask.price + bb.no_best_ask.price) if (ba.no_best_ask and bb.no_best_ask) else ONE
        ey = ((ONE - yy) / yy) * BPS_DENOM if ZERO < yy < ONE else ZERO
        en = ((ONE - nn) / nn) * BPS_DENOM if ZERO < nn < ONE else ZERO
        return ey >= min_edge or en >= min_edge

    def full_validate(self, rel: VerifiedRelationship, ctx: StrategyContext) -> list[OpportunityCandidate]:
        if rel.rel_type != RelationshipType.COMPLEMENT_PAIR or len(rel.market_ids) != 2:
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

        scenarios = [
            SettlementScenario("A_YES_B_NO", "A wins, B loses", {a_id: Outcome.YES, b_id: Outcome.NO}),
            SettlementScenario("A_NO_B_YES", "A loses, B wins", {a_id: Outcome.NO, b_id: Outcome.YES}),
        ]
        freshness = max(ctx.now_ms - ba.ts_ms, ctx.now_ms - bb.ts_ms)
        min_tte = max(0.0, min(ma.expiration_ts, mb.expiration_ts) - (ctx.now_ms / 1000.0))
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

        results: list[OpportunityCandidate] = []
        for label, out_a, out_b, pa, pb in (
            (
                "YY",
                Outcome.YES,
                Outcome.YES,
                ba.yes_best_ask.price if ba.yes_best_ask else ONE,
                bb.yes_best_ask.price if bb.yes_best_ask else ONE,
            ),
            (
                "NN",
                Outcome.NO,
                Outcome.NO,
                ba.no_best_ask.price if ba.no_best_ask else ONE,
                bb.no_best_ask.price if bb.no_best_ask else ONE,
            ),
        ):
            if (pa + pb) >= ONE:
                continue
            legs = [
                LegSpec(a_id, out_a, Side.BUY, ba, ctx.fee_schedule(a_id), ma.size_step, ma.min_order_size),
                LegSpec(b_id, out_b, Side.BUY, bb, ctx.fee_schedule(b_id), mb.size_step, mb.min_order_size),
            ]
            pf_bps = ((ONE - (pa + pb)) / (pa + pb)) * BPS_DENOM
            sizing = optimize_position_size(legs, scenarios, constraints, rel.confidence)
            ok = sizing.evaluation is not None and sizing.evaluation.is_verified_arb
            results.append(
                OpportunityCandidate(
                    opportunity_id=f"C_{label}:{rel.relationship_id}:{int(ctx.now_ms)}",
                    strategy=self.kind,
                    relationship_id=rel.relationship_id,
                    market_ids=(a_id, b_id),
                    legs_desc=((a_id, out_a, Side.BUY), (b_id, out_b, Side.BUY)),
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
            )
        return results
