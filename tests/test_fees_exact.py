"""Independent reference test cases for exact Predict.fun fee calculations."""

from __future__ import annotations

import unittest
from decimal import Decimal

from northline.fees import FeeSchedule, calculate_fill_fee, gross_shares_for_net_buy
from northline.types import Side


class TestExactFees(unittest.TestCase):
    def test_buy_200bps_at_0_50_reference(self) -> None:
        # Reference: 100 shares at $0.50, 200 bps (2%).
        # fee_collateral = 0.02 * min(0.50, 0.50) * 100 = $1.00.
        # Deducted in shares: 1.00 / 0.50 = 2.00 shares -> 98.00 net shares.
        sched = FeeSchedule(fee_rate_bps=200)
        res = calculate_fill_fee(Side.BUY, Decimal("0.50"), Decimal("100"), sched)
        self.assertEqual(res.gross_collateral, Decimal("50"))
        self.assertEqual(res.fee_shares, Decimal("2"))
        self.assertEqual(res.net_shares, Decimal("98"))
        self.assertEqual(res.fee_collateral_value, Decimal("1"))

    def test_buy_200bps_at_0_80_reference(self) -> None:
        # fee_collateral = 0.02 * min(0.80, 0.20) * 100 = $0.40.
        # fee_shares = 0.40 / 0.80 = 0.50 shares -> 99.50 net shares.
        sched = FeeSchedule(fee_rate_bps=200)
        res = calculate_fill_fee(Side.BUY, Decimal("0.80"), Decimal("100"), sched)
        self.assertEqual(res.fee_shares, Decimal("0.50"))
        self.assertEqual(res.net_shares, Decimal("99.50"))

    def test_sell_200bps_reduces_collateral(self) -> None:
        # Sell 100 shares at $0.60, 200 bps -> fee = 0.02 * 0.40 * 100 = $0.80.
        # Net proceeds = 60.00 - 0.80 = $59.20.
        sched = FeeSchedule(fee_rate_bps=200)
        res = calculate_fill_fee(Side.SELL, Decimal("0.60"), Decimal("100"), sched)
        self.assertEqual(res.fee_shares, Decimal("0"))
        self.assertEqual(res.fee_collateral_cash, Decimal("0.80"))
        self.assertEqual(res.net_collateral, Decimal("59.20"))

    def test_maker_fee_is_zero(self) -> None:
        sched = FeeSchedule(fee_rate_bps=200)
        res = calculate_fill_fee(Side.BUY, Decimal("0.40"), Decimal("50"), sched, is_maker=True)
        self.assertEqual(res.fee_shares, Decimal("0"))
        self.assertEqual(res.net_shares, Decimal("50"))
        self.assertEqual(res.fee_collateral_value, Decimal("0"))

    def test_unverified_referral_discount_ignored(self) -> None:
        sched_unv = FeeSchedule(fee_rate_bps=200, referral_discount_verified=False, referral_discount_fraction=Decimal("0.10"))
        sched_ver = FeeSchedule(fee_rate_bps=200, referral_discount_verified=True, referral_discount_fraction=Decimal("0.10"))
        self.assertEqual(sched_unv.effective_fee_bps, Decimal("200"))
        self.assertEqual(sched_ver.effective_fee_bps, Decimal("180"))

    def test_inverse_gross_shares_delivers_at_least_target_net(self) -> None:
        sched = FeeSchedule(fee_rate_bps=200, share_step=Decimal("0.01"))
        for p in ("0.15", "0.33", "0.50", "0.73", "0.91"):
            gross = gross_shares_for_net_buy(Decimal("50"), Decimal(p), sched)
            res = calculate_fill_fee(Side.BUY, Decimal(p), gross, sched)
            self.assertGreaterEqual(res.net_shares, Decimal("50"))

    def test_step6_regressions_inverse_rounding_and_schedule_guards(self) -> None:
        # Non-step target where fee_shares ceiling could undercut target without post-check.
        sched = FeeSchedule(fee_rate_bps=200, share_step=Decimal("0.01"))
        gross = gross_shares_for_net_buy(Decimal("50.001"), Decimal("0.50"), sched)
        res = calculate_fill_fee(Side.BUY, Decimal("0.50"), gross, sched)
        self.assertGreaterEqual(res.net_shares, Decimal("50.001"))

        # Boundary prices must raise ValueError in gross_shares_for_net_buy.
        with self.assertRaises(ValueError):
            gross_shares_for_net_buy(Decimal("10"), Decimal("0"), sched)
        with self.assertRaises(ValueError):
            gross_shares_for_net_buy(Decimal("10"), Decimal("1"), sched)

        # Non-positive step sizes must raise ValueError in FeeSchedule.
        with self.assertRaises(ValueError):
            FeeSchedule(fee_rate_bps=200, share_step=Decimal("0"))
        with self.assertRaises(ValueError):
            FeeSchedule(fee_rate_bps=200, collateral_step=Decimal("-0.01"))
