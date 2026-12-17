"""Tests for deterministic canonical relationship proofs, AI quarantine, and strategies A–E."""

from __future__ import annotations

import unittest
from decimal import Decimal

from northline.adapters.replay import build_default_bnb_scenario_suite
from northline.config import Settings
from northline.orderbook import build_snapshot_book
from northline.relationships import RelationshipEngine, RelationshipType
from northline.strategies import (
    ConsistencyIntegrityStrategy,
    CrossExpirationStrategy,
    ExhaustiveRebalancingStrategy,
    ImplicationArbitrageStrategy,
    RelatedMarketStrategy,
    StrategyContext,
)
from northline.types import (
    ConditionType,
    Direction,
    MarketMetadata,
    MarketStatus,
    ObservationMode,
    ReasonCode,
    ResolutionSource,
    TieBreakRule,
    VoidPolicy,
)


class TestRelationshipsAndStrategies(unittest.TestCase):
    def test_title_spoof_rejected_and_ai_quarantined(self) -> None:
        now_s = 1000.0
        markets, _ = build_default_bnb_scenario_suite(now_s)
        re = RelationshipEngine()
        for m in markets:
            if m.underlying == "BNB":
                re.upsert_market(m)

        # bnb-ge-750-1h and bnb-ge-700-pyth have different oracle/aggregation despite identical titles!
        rels = re.all_verified()
        pair_ids = {r.market_ids for r in rels}
        self.assertNotIn(("bnb-ge-750-1h", "bnb-ge-700-pyth"), pair_ids)
        self.assertIn(("bnb-ge-750-1h", "bnb-ge-700-1h"), pair_ids)

        # AI tries to force-approve mismatched pair -> MUST be quarantined & rejected!
        ai_res = re.submit_ai_proposal("bnb-ge-750-1h", "bnb-ge-700-pyth", "Same title!")
        self.assertEqual(ai_res.reason, ReasonCode.RESOLUTION_SOURCE_MISMATCH)
        self.assertEqual(re.ai_proposals_count(), 1)

    def test_up_down_tie_break_gap_rejected(self) -> None:
        oracle = ResolutionSource("Chainlink", "BNB/USD", "SPOT")
        m_up = MarketMetadata(
            "bnb-up", "BNB", "predict.fun", "y1", "n1", Decimal("0.01"), Decimal("0.01"), 200,
            MarketStatus.TRADABLE, 5000.0, "s", "e", oracle, "S > 700",
            TieBreakRule.STRICT_GT_YES, VoidPolicy.REFUND_COST,
            ConditionType.UP, Direction.UP, ObservationMode.SPOT_AT_EXPIRY, 0.0, 5000.0, Decimal("700"),
        )
        m_dn_bad = MarketMetadata(
            "bnb-dn-bad", "BNB", "predict.fun", "y2", "n2", Decimal("0.01"), Decimal("0.01"), 200,
            MarketStatus.TRADABLE, 5000.0, "s", "e", oracle, "S < 700",
            TieBreakRule.STRICT_LT_YES, VoidPolicy.REFUND_COST,
            ConditionType.DOWN, Direction.DOWN, ObservationMode.SPOT_AT_EXPIRY, 0.0, 5000.0, Decimal("700"),
        )
        m_dn_ok = MarketMetadata(
            "bnb-dn-ok", "BNB", "predict.fun", "y3", "n3", Decimal("0.01"), Decimal("0.01"), 200,
            MarketStatus.TRADABLE, 5000.0, "s", "e", oracle, "S <= 700",
            TieBreakRule.LTE_YES, VoidPolicy.REFUND_COST,
            ConditionType.DOWN, Direction.DOWN, ObservationMode.SPOT_AT_EXPIRY, 0.0, 5000.0, Decimal("700"),
        )
        re = RelationshipEngine()
        re.upsert_market(m_up)
        re.upsert_market(m_dn_bad)
        self.assertEqual(len(re.all_verified()), 0)  # Exact tie leaves gap -> REJECT!
        re.upsert_market(m_dn_ok)
        self.assertTrue(any(r.rel_type == RelationshipType.COMPLEMENT_PAIR for r in re.all_verified()))

    def test_strategies_a_b_c_d_e_fire_correctly(self) -> None:
        now_s = 1000.0
        now_ms = now_s * 1000.0
        s = Settings()
        markets, streams = build_default_bnb_scenario_suite(now_s)
        re = RelationshipEngine()
        mmap = {}
        bmap = {}
        for m in markets:
            if m.underlying == "BNB":
                re.upsert_market(m)
                mmap[m.market_id] = m
                if m.market_id in streams:
                    snap = streams[m.market_id][0]
                    b, _ = build_snapshot_book(
                        m.market_id, snap.yes_bids, snap.yes_asks,
                        m.price_tick, m.size_step, snap.ts_ms, snap.sequence,
                    )
                    if b:
                        bmap[m.market_id] = b

        ctx = StrategyContext(s, mmap, bmap, {k: Decimal("150") for k in mmap}, Decimal("300"), now_ms)
        strat_a = ImplicationArbitrageStrategy()
        strat_b = ExhaustiveRebalancingStrategy()
        strat_d = CrossExpirationStrategy()

        imp_rel = [r for r in re.all_verified() if r.rel_type == RelationshipType.IMPLICATION][0]
        self.assertTrue(strat_a.fast_prefilter(imp_rel, ctx))
        c_a = strat_a.full_validate(imp_rel, ctx)
        self.assertTrue(c_a[0].is_verified_arb)

        exh_rel = [r for r in re.all_verified() if r.rel_type == RelationshipType.MUTUALLY_EXCLUSIVE_EXHAUSTIVE][0]
        self.assertTrue(strat_b.fast_prefilter(exh_rel, ctx))
        c_b = strat_b.full_validate(exh_rel, ctx)
        self.assertTrue(any(c.is_verified_arb for c in c_b))

        x_rel = [r for r in re.all_verified() if r.rel_type == RelationshipType.CROSS_EXPIRATION_IMPLICATION][0]
        self.assertTrue(strat_d.fast_prefilter(x_rel, ctx))
        c_d = strat_d.full_validate(x_rel, ctx)
        self.assertTrue(c_d[0].is_verified_arb)

        # Strategy E detects stale book alert.
        stale_ctx = StrategyContext(s, mmap, bmap, {k: Decimal("150") for k in mmap}, Decimal("300"), now_ms + 10_000.0)
        alerts = ConsistencyIntegrityStrategy().check_market(bmap["bnb-ge-750-1h"], stale_ctx)
        self.assertTrue(any(a.reason == ReasonCode.STALE_ORDERBOOK for a in alerts))

    def test_strategy_c_related_market_up_down_fires(self) -> None:
        now_s = 1000.0
        now_ms = now_s * 1000.0
        s = Settings()
        oracle = ResolutionSource("Chainlink", "BNB/USD", "SPOT")
        m_up = MarketMetadata(
            "bnb-up-c", "BNB", "predict.fun", "yu", "nu", Decimal("0.01"), Decimal("0.01"), 200,
            MarketStatus.TRADABLE, now_s + 3600.0, "sc", "ec", oracle, "S >= 700",
            TieBreakRule.GTE_YES, VoidPolicy.REFUND_COST,
            ConditionType.UP, Direction.UP, ObservationMode.SPOT_AT_EXPIRY, 0.0, now_s + 3600.0, Decimal("700"),
        )
        m_dn = MarketMetadata(
            "bnb-dn-c", "BNB", "predict.fun", "yd", "nd", Decimal("0.01"), Decimal("0.01"), 200,
            MarketStatus.TRADABLE, now_s + 3600.0, "sc", "ec", oracle, "S < 700",
            TieBreakRule.STRICT_LT_YES, VoidPolicy.REFUND_COST,
            ConditionType.DOWN, Direction.DOWN, ObservationMode.SPOT_AT_EXPIRY, 0.0, now_s + 3600.0, Decimal("700"),
        )
        re = RelationshipEngine()
        re.upsert_market(m_up)
        re.upsert_market(m_dn)
        rel = [r for r in re.all_verified() if r.rel_type == RelationshipType.COMPLEMENT_PAIR][0]
        b_up, _ = build_snapshot_book("bnb-up-c", [("0.40", "60")], [("0.42", "60")], Decimal("0.01"), Decimal("0.01"), now_ms)
        b_dn, _ = build_snapshot_book("bnb-dn-c", [("0.44", "60")], [("0.46", "60")], Decimal("0.01"), Decimal("0.01"), now_ms)
        assert b_up and b_dn
        mmap = {"bnb-up-c": m_up, "bnb-dn-c": m_dn}
        bmap = {"bnb-up-c": b_up, "bnb-dn-c": b_dn}
        ctx = StrategyContext(s, mmap, bmap, {"bnb-up-c": Decimal("150"), "bnb-dn-c": Decimal("150")}, Decimal("300"), now_ms)
        strat_c = RelatedMarketStrategy()
        self.assertTrue(strat_c.fast_prefilter(rel, ctx))
        cands = strat_c.full_validate(rel, ctx)
        self.assertTrue(any(c.is_verified_arb for c in cands))

    def test_step3_regressions_empty_oracle_swapped_tiebreak_and_group_invalidation(self) -> None:
        oracle = ResolutionSource("Chainlink", "BNB/USD", "SPOT")
        empty_oracle = ResolutionSource("", "", "")

        # Empty oracle fields must NOT match each other.
        m_e1 = MarketMetadata(
            "bnb-e1", "BNB", "predict.fun", "y1", "n1", Decimal("0.01"), Decimal("0.01"), 200,
            MarketStatus.TRADABLE, 5000.0, "s", "e", empty_oracle, "S >= 750",
            TieBreakRule.GTE_YES, VoidPolicy.REFUND_COST,
            ConditionType.GREATER_OR_EQUAL, Direction.ABOVE, ObservationMode.SPOT_AT_EXPIRY, 0.0, 5000.0, Decimal("750"),
        )
        m_e2 = MarketMetadata(
            "bnb-e2", "BNB", "predict.fun", "y2", "n2", Decimal("0.01"), Decimal("0.01"), 200,
            MarketStatus.TRADABLE, 5000.0, "s", "e", empty_oracle, "S >= 700",
            TieBreakRule.GTE_YES, VoidPolicy.REFUND_COST,
            ConditionType.GREATER_OR_EQUAL, Direction.ABOVE, ObservationMode.SPOT_AT_EXPIRY, 0.0, 5000.0, Decimal("700"),
        )
        re0 = RelationshipEngine()
        re0.upsert_market(m_e1)
        re0.upsert_market(m_e2)
        self.assertEqual(len(re0.all_verified()), 0)

        # Swapped UP/DOWN tie-breaks (UP=STRICT_LT_YES, DOWN=GTE_YES) must be REJECTED!
        m_up_swap = MarketMetadata(
            "bnb-up-sw", "BNB", "predict.fun", "y1", "n1", Decimal("0.01"), Decimal("0.01"), 200,
            MarketStatus.TRADABLE, 5000.0, "s", "e", oracle, "UP",
            TieBreakRule.STRICT_LT_YES, VoidPolicy.REFUND_COST,
            ConditionType.UP, Direction.UP, ObservationMode.SPOT_AT_EXPIRY, 0.0, 5000.0, Decimal("700"),
        )
        m_dn_swap = MarketMetadata(
            "bnb-dn-sw", "BNB", "predict.fun", "y2", "n2", Decimal("0.01"), Decimal("0.01"), 200,
            MarketStatus.TRADABLE, 5000.0, "s", "e", oracle, "DOWN",
            TieBreakRule.GTE_YES, VoidPolicy.REFUND_COST,
            ConditionType.DOWN, Direction.DOWN, ObservationMode.SPOT_AT_EXPIRY, 0.0, 5000.0, Decimal("700"),
        )
        re_sw = RelationshipEngine()
        re_sw.upsert_market(m_up_swap)
        re_sw.upsert_market(m_dn_swap)
        self.assertEqual(len(re_sw.all_verified()), 0)

        # Cross-expiration equal-threshold with UNKNOWN tie-break must be rejected.
        m_t1 = MarketMetadata(
            "bnb-t1", "BNB", "predict.fun", "y1", "n1", Decimal("0.01"), Decimal("0.01"), 200,
            MarketStatus.TRADABLE, 4000.0, "st", "et", oracle, "Touch >= 760 1h",
            TieBreakRule.UNKNOWN, VoidPolicy.REFUND_COST,
            ConditionType.GREATER_OR_EQUAL, Direction.ABOVE, ObservationMode.TOUCH_ANYTIME, 1000.0, 4000.0, Decimal("760"),
        )
        m_t2 = MarketMetadata(
            "bnb-t2", "BNB", "predict.fun", "y2", "n2", Decimal("0.01"), Decimal("0.01"), 200,
            MarketStatus.TRADABLE, 8000.0, "st", "et", oracle, "Touch >= 760 2h",
            TieBreakRule.UNKNOWN, VoidPolicy.REFUND_COST,
            ConditionType.GREATER_OR_EQUAL, Direction.ABOVE, ObservationMode.TOUCH_ANYTIME, 1000.0, 8000.0, Decimal("760"),
        )
        re_t = RelationshipEngine()
        re_t.upsert_market(m_t1)
        re_t.upsert_market(m_t2)
        self.assertEqual(len(re_t.all_verified()), 0)

        # Exhaustive group: adding an overlapping 3rd market MUST purge the stale 2-market exhaustive proof;
        # removing that 3rd market MUST restore the 2-market exhaustive proof!
        g_lo = MarketMetadata(
            "bnb-g-lo", "BNB", "predict.fun", "y1", "n1", Decimal("0.01"), Decimal("0.01"), 200,
            MarketStatus.TRADABLE, 5000.0, "sg", "eg", oracle, "<700",
            TieBreakRule.STRICT_LT_YES, VoidPolicy.REFUND_COST,
            ConditionType.LESS_THAN, Direction.BELOW, ObservationMode.SPOT_AT_EXPIRY, 0.0, 5000.0, None, Decimal("700"),
            group_id="grp-dyn",
        )
        g_hi = MarketMetadata(
            "bnb-g-hi", "BNB", "predict.fun", "y2", "n2", Decimal("0.01"), Decimal("0.01"), 200,
            MarketStatus.TRADABLE, 5000.0, "sg", "eg", oracle, ">=700",
            TieBreakRule.GTE_YES, VoidPolicy.REFUND_COST,
            ConditionType.GREATER_OR_EQUAL, Direction.ABOVE, ObservationMode.SPOT_AT_EXPIRY, 0.0, 5000.0, Decimal("700"), None,
            group_id="grp-dyn",
        )
        g_overlap = MarketMetadata(
            "bnb-g-ov", "BNB", "predict.fun", "y3", "n3", Decimal("0.01"), Decimal("0.01"), 200,
            MarketStatus.TRADABLE, 5000.0, "sg", "eg", oracle, "[690,710)",
            TieBreakRule.GTE_YES, VoidPolicy.REFUND_COST,
            ConditionType.RANGE, Direction.BETWEEN, ObservationMode.SPOT_AT_EXPIRY, 0.0, 5000.0, Decimal("690"), Decimal("710"),
            group_id="grp-dyn",
        )
        re_g = RelationshipEngine()
        re_g.upsert_market(g_lo)
        re_g.upsert_market(g_hi)
        exh_rels = [r for r in re_g.all_verified() if r.rel_type == RelationshipType.MUTUALLY_EXCLUSIVE_EXHAUSTIVE]
        self.assertEqual(len(exh_rels), 1)
        re_g.upsert_market(g_overlap)
        exh_rels_after = [r for r in re_g.all_verified() if r.rel_type == RelationshipType.MUTUALLY_EXCLUSIVE_EXHAUSTIVE]
        self.assertEqual(len(exh_rels_after), 0)
        re_g.remove_market("bnb-g-ov")
        exh_rels_restored = [r for r in re_g.all_verified() if r.rel_type == RelationshipType.MUTUALLY_EXCLUSIVE_EXHAUSTIVE]
        self.assertEqual(len(exh_rels_restored), 1)

    def test_step4_regressions_exhaustive_onesided_book_expired_and_parity_alert(self) -> None:
        from northline.orderbook import NormalizedOrderBook
        from northline.types import PriceLevel

        now_s = 1000.0
        now_ms = now_s * 1000.0
        s = Settings()
        markets, streams = build_default_bnb_scenario_suite(now_s)
        re = RelationshipEngine()
        mmap = {}
        bmap = {}
        for m in markets:
            if m.underlying == "BNB":
                re.upsert_market(m)
                mmap[m.market_id] = m
                if m.market_id in streams:
                    snap = streams[m.market_id][0]
                    b, _ = build_snapshot_book(
                        m.market_id, snap.yes_bids, snap.yes_asks,
                        m.price_tick, m.size_step, snap.ts_ms, snap.sequence,
                    )
                    if b:
                        bmap[m.market_id] = b

        # Remove YES bids on one bucket (so no_best_ask is None), keeping YES asks intact!
        b_no_bids, _ = build_snapshot_book("bnb-bkt-lo", [], [("0.25", "75")], Decimal("0.01"), Decimal("0.01"), now_ms)
        assert b_no_bids is not None
        bmap["bnb-bkt-lo"] = b_no_bids
        ctx = StrategyContext(s, mmap, bmap, {k: Decimal("150") for k in mmap}, Decimal("300"), now_ms)
        exh_rel = [r for r in re.all_verified() if r.rel_type == RelationshipType.MUTUALLY_EXCLUSIVE_EXHAUSTIVE][0]
        strat_b = ExhaustiveRebalancingStrategy()
        # LONG bundle must STILL pass fast_prefilter and validate!
        self.assertTrue(strat_b.fast_prefilter(exh_rel, ctx))
        c_b = strat_b.full_validate(exh_rel, ctx)
        self.assertTrue(any(c.is_verified_arb for c in c_b))

        # Expired market must be rejected by strategies even if book timestamp looks fresh.
        imp_rel = [r for r in re.all_verified() if r.rel_type == RelationshipType.IMPLICATION][0]
        expired_now_ms = (now_s + 4000.0) * 1000.0
        b_fresh_a, _ = build_snapshot_book("bnb-ge-750-1h", [("0.42", "80")], [("0.44", "60")], Decimal("0.01"), Decimal("0.01"), expired_now_ms)
        b_fresh_b, _ = build_snapshot_book("bnb-ge-700-1h", [("0.28", "50")], [("0.30", "80")], Decimal("0.01"), Decimal("0.01"), expired_now_ms)
        assert b_fresh_a and b_fresh_b
        bmap_exp = dict(bmap)
        bmap_exp["bnb-ge-750-1h"] = b_fresh_a
        bmap_exp["bnb-ge-700-1h"] = b_fresh_b
        ctx_exp = StrategyContext(s, mmap, bmap_exp, {k: Decimal("150") for k in mmap}, Decimal("300"), expired_now_ms)
        strat_a = ImplicationArbitrageStrategy()
        self.assertFalse(strat_a.fast_prefilter(imp_rel, ctx_exp))
        self.assertEqual(strat_a.full_validate(imp_rel, ctx_exp), [])

        # Strategy E emits DATA_INTEGRITY_ALERT on same-market parity anomaly even with strict_crossed_check=False.
        crossed = NormalizedOrderBook(
            "bnb-ge-750-1h", Decimal("0.01"), Decimal("0.01"), now_ms, now_ms, 1,
            yes_bids=(PriceLevel(Decimal("0.60"), Decimal("10")),),
            yes_asks=(PriceLevel(Decimal("0.55"), Decimal("10")),),
        )
        ctx_relaxed = StrategyContext(Settings(strict_crossed_check=False), mmap, bmap, {}, Decimal("300"), now_ms)
        alerts = ConsistencyIntegrityStrategy().check_market(crossed, ctx_relaxed)
        self.assertTrue(any(a.reason == ReasonCode.DATA_INTEGRITY_ALERT for a in alerts))
