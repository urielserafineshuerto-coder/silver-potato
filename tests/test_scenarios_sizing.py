"""Independent reference tests for worst-case scenario profit & optimal sizing."""

from __future__ import annotations

import unittest
from decimal import Decimal

from northline.execution import walk_order_book
from northline.fees import FeeSchedule
from northline.orderbook import build_snapshot_book
from northline.scenarios import StrategyLegExec, evaluate_scenarios
from northline.sizing import LegSpec, SizingConstraints, optimize_position_size
from northline.strategies.implication import implication_scenarios
from northline.types import Outcome, ReasonCode, Side


class TestScenariosAndSizing(unittest.TestCase):
    def test_exact_share_deduction_no_double_counting(self) -> None:
        # Buy 100 YES(B) @ 0.30 + Buy 100 NO(A) @ 0.60, 200 bps.
        # Cash spent = 30 + 60 = $90.00.
        # YES(B) fee = 0.02 * 0.30 * 100 / 0.30 = 2.00 shares -> 98.00 net.
        # NO(A) fee = 0.02 * 0.40 * 100 / 0.60 = 1.333334 -> 98.666666 net.
        # Worst case (A=1, B=1): payout 98.00 -> profit = 98.00 - 90.00 = $8.00 (0 buffers)!
        # Note: naive subtraction of $0.60+$0.80=$1.40 would wrongly claim $8.60 profit!
        ba, _ = build_snapshot_book("A", [("0.40", "100")], [("0.42", "100")], Decimal("0.01"), Decimal("0.000001"), 1000.0)
        bb, _ = build_snapshot_book("B", [("0.28", "100")], [("0.30", "100")], Decimal("0.01"), Decimal("0.000001"), 1000.0)
        assert ba and bb
        sched = FeeSchedule(fee_rate_bps=200, share_step=Decimal("0.000001"))
        wa = walk_order_book(ba, Outcome.NO, Side.BUY, Decimal("100"), sched)
        wb = walk_order_book(bb, Outcome.YES, Side.BUY, Decimal("100"), sched)
        ev = evaluate_scenarios(
            [StrategyLegExec("B", Outcome.YES, Side.BUY, wb), StrategyLegExec("A", Outcome.NO, Side.BUY, wa)],
            implication_scenarios("A", "B"),
            slippage_buffer_bps=0,
            safety_buffer_usd=Decimal("0"),
        )
        self.assertTrue(ev.is_verified_arb)
        self.assertEqual(ev.worst_scenario_id, "A1_B1")
        self.assertEqual(ev.guaranteed_profit, Decimal("8.000000"))

    def test_optimizer_stops_before_bad_deep_level(self) -> None:
        # Level 1 has huge edge (50 shares: YES_B 0.30 + NO_A 0.55 = 0.85).
        # Level 2 is terrible (100 shares: YES_B 0.55 + NO_A 0.65 = 1.20 -> negative marginal profit!).
        ba, _ = build_snapshot_book("A", [("0.45", "50"), ("0.35", "100")], [("0.47", "100")], Decimal("0.01"), Decimal("0.01"), 1000.0)
        bb, _ = build_snapshot_book("B", [("0.28", "50")], [("0.30", "50"), ("0.55", "100")], Decimal("0.01"), Decimal("0.01"), 1000.0)
        assert ba and bb
        sched = FeeSchedule(fee_rate_bps=200, share_step=Decimal("0.01"))
        legs = [
            LegSpec("B", Outcome.YES, Side.BUY, bb, sched, Decimal("0.01"), Decimal("1")),
            LegSpec("A", Outcome.NO, Side.BUY, ba, sched, Decimal("0.01"), Decimal("1")),
        ]
        res = optimize_position_size(
            legs,
            implication_scenarios("A", "B"),
            SizingConstraints(
                max_capital_usd=Decimal("300"),
                per_market_remaining_usd={"A": Decimal("300"), "B": Decimal("300")},
                max_slippage_bps=5000,
                min_guaranteed_profit_usd=Decimal("0.05"),
                min_net_edge_bps=10,
                slippage_buffer_bps=0,
                safety_buffer_usd=Decimal("0"),
                equalize_net_buy_shares=False,
            ),
        )
        self.assertIsNotNone(res.evaluation)
        assert res.evaluation is not None
        self.assertTrue(res.evaluation.is_verified_arb)
        # Must pick ~50 (NOT 150!) because level 2 destroys guaranteed profit.
        self.assertLessEqual(res.selected_target_size, Decimal("60"))
        self.assertGreater(res.evaluation.guaranteed_profit, Decimal("5"))

    def test_step7_and_step8_regressions_buffers_outcomes_and_fee_equalized_breakpoints(self) -> None:
        from northline.scenarios import SettlementScenario

        ba, _ = build_snapshot_book("A", [("0.45", "50"), ("0.20", "100")], [("0.47", "100")], Decimal("0.01"), Decimal("0.01"), 1000.0)
        bb, _ = build_snapshot_book("B", [("0.28", "50")], [("0.30", "50"), ("0.85", "100")], Decimal("0.01"), Decimal("0.01"), 1000.0)
        assert ba and bb
        sched = FeeSchedule(fee_rate_bps=200, share_step=Decimal("0.01"))
        wa = walk_order_book(ba, Outcome.NO, Side.BUY, Decimal("20"), sched)
        wb = walk_order_book(bb, Outcome.YES, Side.BUY, Decimal("20"), sched)

        # Negative buffers must raise ValueError.
        with self.assertRaises(ValueError):
            evaluate_scenarios([StrategyLegExec("B", Outcome.YES, Side.BUY, wb)], implication_scenarios("A", "B"), slippage_buffer_bps=-1)
        with self.assertRaises(ValueError):
            evaluate_scenarios([StrategyLegExec("B", Outcome.YES, Side.BUY, wb)], implication_scenarios("A", "B"), safety_buffer_usd=Decimal("-0.01"))

        # Mismatched walk metadata must raise ValueError.
        with self.assertRaises(ValueError):
            evaluate_scenarios([StrategyLegExec("A", Outcome.YES, Side.BUY, wb)], implication_scenarios("A", "B"))

        # Unrecognized scenario outcome string must be rejected, never silently treated as 0 payout.
        bad_scen = [SettlementScenario("BAD", "Invalid outcome", {"A": "BOGUS", "B": Outcome.YES})]
        ev_bad = evaluate_scenarios(
            [StrategyLegExec("B", Outcome.YES, Side.BUY, wb), StrategyLegExec("A", Outcome.NO, Side.BUY, wa)],
            bad_scen,
        )
        self.assertFalse(ev_bad.is_verified_arb)
        self.assertEqual(ev_bad.rejection_reason, ReasonCode.UNVERIFIED_RELATIONSHIP)

        # Step 8: With equalize_net_buy_shares=True and tight max_slippage_bps=50, net breakpoint (~49)
        # hits exact level-1 boundary (50 gross) without spilling into level 2 (0.85)!
        legs = [
            LegSpec("B", Outcome.YES, Side.BUY, bb, sched, Decimal("0.01"), Decimal("1")),
            LegSpec("A", Outcome.NO, Side.BUY, ba, sched, Decimal("0.01"), Decimal("1")),
        ]
        res_eq = optimize_position_size(
            legs,
            implication_scenarios("A", "B"),
            SizingConstraints(
                max_capital_usd=Decimal("300"),
                per_market_remaining_usd={"A": Decimal("300"), "B": Decimal("300")},
                max_slippage_bps=50,
                min_guaranteed_profit_usd=Decimal("0.05"),
                min_net_edge_bps=10,
                slippage_buffer_bps=0,
                safety_buffer_usd=Decimal("0"),
                equalize_net_buy_shares=True,
            ),
        )
        self.assertIsNotNone(res_eq.evaluation)
        assert res_eq.evaluation is not None
        self.assertTrue(res_eq.evaluation.is_verified_arb)
        # Should consume full level 1 (~49 net shares, NOT stuck at smaller interior grid step!)
        self.assertGreaterEqual(res_eq.selected_target_size, Decimal("48"))
        for leg_exec in res_eq.evaluation.legs:
            self.assertEqual(leg_exec.walk.levels_consumed, 1)

        # Zero per-market remaining capital must return RISK_MARKET_LIMIT_EXCEEDED cleanly.
        res_zero = optimize_position_size(
            legs,
            implication_scenarios("A", "B"),
            SizingConstraints(
                max_capital_usd=Decimal("300"),
                per_market_remaining_usd={"A": Decimal("0"), "B": Decimal("300")},
                max_slippage_bps=500,
                min_guaranteed_profit_usd=Decimal("0.05"),
                min_net_edge_bps=10,
                slippage_buffer_bps=0,
                safety_buffer_usd=Decimal("0"),
            ),
        )
        self.assertEqual(res_zero.rejected_reason, ReasonCode.RISK_MARKET_LIMIT_EXCEEDED)
