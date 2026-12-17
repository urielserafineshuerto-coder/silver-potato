"""Tests for single-pass depth-aware order-book walking and multi-size sweeps."""

from __future__ import annotations

import unittest
from decimal import Decimal

from northline.execution import walk_multiple_sizes, walk_order_book
from northline.fees import FeeSchedule
from northline.orderbook import build_snapshot_book
from northline.types import Outcome, ReasonCode, Side


class TestExecutionWalker(unittest.TestCase):
    def setUp(self) -> None:
        self.book, res = build_snapshot_book(
            "bnb-1",
            raw_yes_bids=[("0.48", "30"), ("0.45", "50")],
            raw_yes_asks=[("0.50", "20"), ("0.55", "40"), ("0.65", "40")],
            price_tick=Decimal("0.01"),
            size_step=Decimal("0.01"),
            ts_ms=1000.0,
        )
        assert res.valid and self.book is not None
        self.sched = FeeSchedule(fee_rate_bps=200, share_step=Decimal("0.01"))

    def test_multi_level_vwap_and_per_level_fees(self) -> None:
        w = walk_order_book(self.book, Outcome.YES, Side.BUY, Decimal("50"), self.sched)
        # 20 @ 0.50 (=10.00) + 30 @ 0.55 (=16.50) -> gross 26.50, VWAP 0.53.
        self.assertTrue(w.fully_filled)
        self.assertEqual(w.gross_collateral, Decimal("26.50"))
        self.assertEqual(w.vwap, Decimal("0.53"))
        self.assertEqual(w.levels_consumed, 2)
        self.assertGreater(w.impact_bps, Decimal("0"))
        # Level 1 fee: 0.02*0.50*20/0.50 = 0.40 shares.
        # Level 2 fee: 0.02*0.45*30/0.55 = 0.4909... -> ceil(0.01) = 0.50 shares.
        self.assertEqual(w.total_fee_shares, Decimal("0.90"))
        self.assertEqual(w.net_shares, Decimal("49.10"))

    def test_single_pass_multi_size_matches_individual_walks(self) -> None:
        sizes = [Decimal("10"), Decimal("20"), Decimal("50"), Decimal("100"), Decimal("120")]
        batch = walk_multiple_sizes(self.book, Outcome.YES, Side.BUY, sizes, self.sched)
        for s, b_res in zip(sizes, batch):
            one = walk_order_book(self.book, Outcome.YES, Side.BUY, s, self.sched)
            self.assertEqual(b_res.filled_quantity, one.filled_quantity)
            self.assertEqual(b_res.gross_collateral, one.gross_collateral)
            self.assertEqual(b_res.net_shares, one.net_shares)
            self.assertEqual(b_res.rejected_reason, one.rejected_reason)
            self.assertEqual(b_res.levels_consumed, one.levels_consumed)
            self.assertEqual(b_res.total_fee_shares, one.total_fee_shares)
            self.assertEqual(b_res.vwap, one.vwap)

    def test_reject_excessive_slippage_and_liquidity(self) -> None:
        w_slip = walk_order_book(self.book, Outcome.YES, Side.BUY, Decimal("90"), self.sched, max_slippage_bps=100)
        self.assertEqual(w_slip.rejected_reason, ReasonCode.EXCESSIVE_SLIPPAGE)
        w_liq = walk_order_book(self.book, Outcome.YES, Side.BUY, Decimal("150"), self.sched)
        self.assertEqual(w_liq.rejected_reason, ReasonCode.INSUFFICIENT_LIQUIDITY)
        self.assertEqual(w_liq.residual_quantity, Decimal("50"))

    def test_step5_regressions_multi_size_full_parity_all_sides_and_nonpositive(self) -> None:
        # Unsorted, duplicate, zero, and negative sizes must match walk_order_book 1-to-1 across all outcomes/sides.
        sizes = [Decimal("50"), Decimal("0"), Decimal("-5"), Decimal("10"), Decimal("50"), Decimal("120")]
        for outcome in (Outcome.YES, Outcome.NO):
            for side in (Side.BUY, Side.SELL):
                for allow_partial in (False, True):
                    batch = walk_multiple_sizes(
                        self.book, outcome, side, sizes, self.sched,
                        max_slippage_bps=300, allow_partial=allow_partial,
                    )
                    self.assertEqual(len(batch), len(sizes))
                    for s, b_res in zip(sizes, batch):
                        one = walk_order_book(
                            self.book, outcome, side, s, self.sched,
                            max_slippage_bps=300, allow_partial=allow_partial,
                        )
                        self.assertEqual(b_res, one)
