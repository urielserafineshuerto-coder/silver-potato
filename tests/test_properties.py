"""Deterministic property-based invariant tests (zero external deps required)."""

from __future__ import annotations

import random
import unittest
from decimal import Decimal

from northline.fees import FeeSchedule, calculate_fill_fee
from northline.orderbook import build_snapshot_book
from northline.types import ONE, Side, ZERO


class TestPropertyInvariants(unittest.TestCase):
    def test_property_complement_and_priority_invariant(self) -> None:
        rng = random.Random(1337)
        tick = Decimal("0.01")
        for trial in range(200):
            bid_c = rng.randint(1, 95)
            ask_c = rng.randint(bid_c + 1, 99)
            bids = [(f"{max(1, bid_c - i * 2) / 100:.2f}", str(rng.randint(1, 200))) for i in range(4)]
            asks = [(f"{min(99, ask_c + i * 2) / 100:.2f}", str(rng.randint(1, 200))) for i in range(4)]
            book, res = build_snapshot_book(f"bnb-{trial}", bids, asks, tick, Decimal("0.01"), 1000.0 + trial)
            self.assertTrue(res.valid)
            assert book is not None
            self.assertTrue(book.verify_invariants().valid)
            self.assertEqual(book.yes_best_bid.price + book.no_best_ask.price, ONE)
            self.assertEqual(book.yes_best_ask.price + book.no_best_bid.price, ONE)
            self.assertGreater(book.no_best_ask.price, book.no_best_bid.price)

    def test_property_fee_bounds_and_symmetry(self) -> None:
        rng = random.Random(2026)
        for _ in range(300):
            p_c = rng.randint(1, 99)
            p = Decimal(p_c) / Decimal("100")
            q = Decimal(rng.randint(1, 500))
            bps = rng.choice([0, 50, 100, 180, 200, 350])
            sched = FeeSchedule(fee_rate_bps=bps, share_step=Decimal("0.000001"))
            fb = calculate_fill_fee(Side.BUY, p, q, sched)
            fs = calculate_fill_fee(Side.SELL, p, q, sched)
            # Net shares strictly in [0, q], net proceeds strictly in [0, q*p]
            self.assertGreaterEqual(fb.net_shares, ZERO)
            self.assertLessEqual(fb.net_shares, q)
            self.assertGreaterEqual(fs.net_collateral, ZERO)
            self.assertLessEqual(fs.net_collateral, q * p)
            # Symmetry of collateral fee formula at p and (1 - p)
            fs_comp = calculate_fill_fee(Side.SELL, ONE - p, q, sched)
            self.assertEqual(fs.fee_collateral_cash, fs_comp.fee_collateral_cash)

    def test_property_walk_multiple_sizes_bit_identical_and_inverse_fee(self) -> None:
        from northline.execution import walk_multiple_sizes, walk_order_book
        from northline.fees import gross_shares_for_net_buy
        from northline.types import Outcome

        rng = random.Random(4242)
        tick = Decimal("0.01")
        for trial in range(80):
            bid_c = rng.randint(10, 80)
            ask_c = rng.randint(bid_c + 1, 90)
            bids = [(f"{max(1, bid_c - i * 3) / 100:.2f}", str(rng.randint(5, 80))) for i in range(4)]
            asks = [(f"{min(99, ask_c + i * 3) / 100:.2f}", str(rng.randint(5, 80))) for i in range(4)]
            book, res = build_snapshot_book(f"bnb-p-{trial}", bids, asks, tick, Decimal("0.01"), 1000.0 + trial)
            self.assertTrue(res.valid)
            assert book is not None
            sched = FeeSchedule(fee_rate_bps=rng.choice([0, 150, 200]), share_step=Decimal("0.01"))
            sizes = [Decimal(rng.randint(0, 250)) for _ in range(8)]
            outcome = rng.choice([Outcome.YES, Outcome.NO])
            side = rng.choice([Side.BUY, Side.SELL])
            batch = walk_multiple_sizes(book, outcome, side, sizes, sched, max_slippage_bps=400)
            for s, b_res in zip(sizes, batch):
                one = walk_order_book(book, outcome, side, s, sched, max_slippage_bps=400)
                self.assertEqual(b_res, one)

            # Inverse BUY fee always yields >= target net shares.
            p = Decimal(rng.randint(5, 95)) / Decimal("100")
            target = Decimal(rng.randint(1, 300)) / Decimal("10")
            gross = gross_shares_for_net_buy(target, p, sched)
            filled = calculate_fill_fee(Side.BUY, p, gross, sched)
            self.assertGreaterEqual(filled.net_shares, target)
