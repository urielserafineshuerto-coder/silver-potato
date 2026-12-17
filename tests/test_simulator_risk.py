"""Tests for paper simulator (partial/failed legs, passive queue) & risk circuit breakers."""

from __future__ import annotations

import unittest
from decimal import Decimal

from northline.adapters.replay import build_default_bnb_scenario_suite
from northline.config import Settings
from northline.orderbook import build_snapshot_book
from northline.relationships import RelationshipEngine, RelationshipType
from northline.risk import RiskManager
from northline.simulator import PaperSimulator, simulate_passive_maker_fill
from northline.strategies import ImplicationArbitrageStrategy, StrategyContext
from northline.types import ReasonCode, ZERO


class TestSimulatorAndRisk(unittest.TestCase):
    def test_passive_queue_never_assumes_touch_fill(self) -> None:
        # 100 ahead, decay 0.25 -> must trade through 125 before any fill.
        self.assertEqual(simulate_passive_maker_fill(Decimal("100"), Decimal("100"), Decimal("20")), ZERO)
        self.assertEqual(simulate_passive_maker_fill(Decimal("100"), Decimal("125"), Decimal("20")), ZERO)
        self.assertEqual(simulate_passive_maker_fill(Decimal("100"), Decimal("135"), Decimal("20")), Decimal("10"))
        self.assertEqual(simulate_passive_maker_fill(Decimal("100"), Decimal("200"), Decimal("20")), Decimal("20"))

    def test_risk_limits_and_drawdown_breaker(self) -> None:
        s = Settings(
            total_paper_capital_usd=Decimal("300"),
            max_capital_per_opportunity_usd=Decimal("100"),
            max_capital_per_market_usd=Decimal("120"),
            daily_loss_limit_usd=Decimal("15"),
            max_drawdown_pct=Decimal("0.10"),
        )
        rm = RiskManager(s)
        self.assertFalse(rm.evaluate_trade(Decimal("101"), {"m1": Decimal("101")}, {"s1": Decimal("101")}).approved)
        self.assertTrue(rm.evaluate_trade(Decimal("80"), {"m1": Decimal("80")}, {"s1": Decimal("80")}).approved)
        rm.reserve_position(Decimal("80"), {"m1": Decimal("80")}, {"s1": Decimal("80")})
        self.assertEqual(
            rm.evaluate_trade(Decimal("50"), {"m1": Decimal("50")}, {"s1": Decimal("50")}).reason,
            ReasonCode.RISK_MARKET_LIMIT_EXCEEDED,
        )
        # Settle with loss exceeding daily loss limit -> trips breaker!
        rm.settle_position(Decimal("80"), Decimal("-20"), {"m1": Decimal("80")}, {"s1": Decimal("80")})
        cb = rm.check_circuit_breakers()
        self.assertFalse(cb.approved)
        self.assertEqual(cb.reason, ReasonCode.CIRCUIT_BREAKER_DAILY_LOSS)

    def test_partial_and_failed_leg_simulation(self) -> None:
        now_s = 1000.0
        s = Settings(partial_fill_probability=Decimal("0.8"), leg_failure_probability=Decimal("0.2"))
        markets, streams = build_default_bnb_scenario_suite(now_s)
        re = RelationshipEngine()
        mmap, bmap = {}, {}
        for m in markets:
            if m.underlying == "BNB":
                re.upsert_market(m)
                mmap[m.market_id] = m
                if m.market_id in streams:
                    snap = streams[m.market_id][0]
                    b, _ = build_snapshot_book(m.market_id, snap.yes_bids, snap.yes_asks, m.price_tick, m.size_step, snap.ts_ms)
                    if b:
                        bmap[m.market_id] = b
        imp_rel = [r for r in re.all_verified() if r.rel_type == RelationshipType.IMPLICATION][0]
        ctx = StrategyContext(s, mmap, bmap, {k: Decimal("150") for k in mmap}, Decimal("300"), now_s * 1000.0)
        cand = ImplicationArbitrageStrategy().full_validate(imp_rel, ctx)[0]
        sim = PaperSimulator(s, seed=42)
        seen_fault = False
        for _ in range(15):
            rec = sim.simulate_opportunity(cand, bmap, mmap, now_s * 1000.0)
            if rec.partial_fill_occurred or rec.failed_leg_occurred:
                seen_fault = True
                break
        self.assertTrue(seen_fault)

    def test_step9_and_step10_regressions_non_pow10_step_book_drift_and_risk_latch(self) -> None:
        from dataclasses import replace

        now_s = 1000.0
        s = Settings(partial_fill_probability=Decimal("1.0"), leg_failure_probability=Decimal("0.0"))
        markets, streams = build_default_bnb_scenario_suite(now_s)
        re = RelationshipEngine()
        mmap, bmap = {}, {}
        for m in markets:
            if m.underlying == "BNB":
                m_half = replace(m, size_step=Decimal("0.5"))
                re.upsert_market(m_half)
                mmap[m_half.market_id] = m_half
                if m_half.market_id in streams:
                    snap = streams[m_half.market_id][0]
                    b, _ = build_snapshot_book(m_half.market_id, snap.yes_bids, snap.yes_asks, m_half.price_tick, Decimal("0.5"), snap.ts_ms)
                    if b:
                        bmap[m_half.market_id] = b
        imp_rel = [r for r in re.all_verified() if r.rel_type == RelationshipType.IMPLICATION][0]
        ctx = StrategyContext(s, mmap, bmap, {k: Decimal("150") for k in mmap}, Decimal("300"), now_s * 1000.0)
        cand = ImplicationArbitrageStrategy().full_validate(imp_rel, ctx)[0]
        sim = PaperSimulator(s, seed=7)
        rec = sim.simulate_opportunity(cand, bmap, mmap, now_s * 1000.0)
        self.assertTrue(rec.partial_fill_occurred)
        for lf in rec.legs:
            self.assertEqual(lf.filled_qty % Decimal("0.5"), ZERO)

        # Adverse book move between validation and execution MUST reduce simulated_pnl.
        b_worse, _ = build_snapshot_book("bnb-ge-700-1h", [("0.28", "50")], [("0.35", "200")], Decimal("0.01"), Decimal("0.5"), now_s * 1000.0)
        assert b_worse is not None
        bmap_worse = dict(bmap)
        bmap_worse["bnb-ge-700-1h"] = b_worse
        rec_clean = sim.simulate_opportunity(cand, bmap, mmap, now_s * 1000.0, force_deterministic_no_faults=True)
        rec_moved = sim.simulate_opportunity(cand, bmap_worse, mmap, now_s * 1000.0, force_deterministic_no_faults=True)
        self.assertLess(rec_moved.simulated_pnl, rec_clean.simulated_pnl)

        # Step 10: settle_position latches breaker immediately even if a later profit arrives before check_circuit_breakers().
        rm = RiskManager(Settings(daily_loss_limit_usd=Decimal("10")))
        rm.reserve_position(Decimal("50"), {"m1": Decimal("50")}, {"s1": Decimal("50")})
        rm.settle_position(Decimal("50"), Decimal("-12"), {"m1": Decimal("50")}, {"s1": Decimal("50")})
        rm.reserve_position(Decimal("50"), {"m2": Decimal("50")}, {"s1": Decimal("50")})
        rm.settle_position(Decimal("50"), Decimal("20"), {"m2": Decimal("50")}, {"s1": Decimal("50")})
        self.assertFalse(rm.check_circuit_breakers().approved)

        # Negative capital rejected.
        with self.assertRaises(ValueError):
            rm.evaluate_trade(Decimal("10"), {"m1": Decimal("-5")}, {})
