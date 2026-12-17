"""Tests for shared YES book, exact complement NO, full snapshot replace, and rejections."""

from __future__ import annotations

import unittest
from decimal import Decimal

from northline.orderbook import OrderBookStore, build_snapshot_book
from northline.types import Outcome, ReasonCode, Side


class TestOrderBookInvariants(unittest.TestCase):
    def test_complement_derivation_exact(self) -> None:
        book, res = build_snapshot_book(
            "bnb-1",
            raw_yes_bids=[("0.60", "100"), ("0.55", "50")],
            raw_yes_asks=[("0.62", "40"), ("0.70", "90")],
            price_tick=Decimal("0.01"),
            size_step=Decimal("0.01"),
            ts_ms=1000.0,
            sequence=1,
        )
        self.assertTrue(res.valid)
        assert book is not None
        self.assertEqual(book.no_best_ask.price, Decimal("0.40"))
        self.assertEqual(book.no_best_ask.quantity, Decimal("100"))
        self.assertEqual(book.no_best_bid.price, Decimal("0.38"))
        self.assertEqual(book.no_best_bid.quantity, Decimal("40"))
        self.assertEqual(book.yes_best_bid.price + book.no_best_ask.price, Decimal("1"))
        self.assertEqual(book.yes_best_ask.price + book.no_best_bid.price, Decimal("1"))

        # Check priority ordering for BUY NO (ascending) and SELL NO (descending).
        no_asks = list(book.iter_executable_levels(Outcome.NO, Side.BUY))
        self.assertEqual([l.price for l in no_asks], [Decimal("0.40"), Decimal("0.45")])
        no_bids = list(book.iter_executable_levels(Outcome.NO, Side.SELL))
        self.assertEqual([l.price for l in no_bids], [Decimal("0.38"), Decimal("0.30")])

    def test_pending_settlement_excluded_from_depth(self) -> None:
        book, res = build_snapshot_book(
            "bnb-1",
            raw_yes_bids=[("0.50", "100")],
            raw_yes_asks=[("0.52", "80")],
            price_tick=Decimal("0.01"),
            size_step=Decimal("0.01"),
            ts_ms=1000.0,
            settlements_pending=[
                {"side": "BID", "price": "0.50", "size": "100"},  # Fully locked!
                {"side": "ASK", "price": "0.52", "size": "30"},   # 50 remains!
            ],
        )
        self.assertTrue(res.valid)
        assert book is not None
        self.assertIsNone(book.yes_best_bid)
        self.assertEqual(book.level_qty(book.yes_best_ask), Decimal("50"))
        self.assertEqual(book.pending_settlement_total, Decimal("130"))

    def test_crossed_and_precision_violations_rejected(self) -> None:
        b_cross, r_cross = build_snapshot_book(
            "bnb-1", [("0.55", "10")], [("0.55", "10")],
            Decimal("0.01"), Decimal("0.01"), 1000.0,
        )
        self.assertIsNone(b_cross)
        self.assertEqual(r_cross.reason, ReasonCode.CROSSED_ORDERBOOK)

        b_prec, r_prec = build_snapshot_book(
            "bnb-1", [("0.555", "10")], [("0.60", "10")],
            Decimal("0.01"), Decimal("0.01"), 1000.0,
        )
        self.assertIsNone(b_prec)
        self.assertEqual(r_prec.reason, ReasonCode.PRECISION_VIOLATION)

    def test_full_snapshot_replace_and_stale_rejection(self) -> None:
        store = OrderBookStore(max_staleness_ms=500.0)
        b1, _ = build_snapshot_book("bnb-1", [("0.40", "10"), ("0.35", "20")], [("0.42", "10")], Decimal("0.01"), Decimal("0.01"), 1000.0, sequence=1)
        b2, _ = build_snapshot_book("bnb-1", [("0.41", "5")], [("0.43", "5")], Decimal("0.01"), Decimal("0.01"), 1100.0, sequence=2)
        assert b1 and b2
        self.assertTrue(store.replace_snapshot(b1, now_ms=1100.0).valid)
        self.assertTrue(store.replace_snapshot(b2, now_ms=1200.0).valid)
        cur = store.get("bnb-1", now_ms=1200.0)
        assert cur is not None
        # Must NOT retain old 0.35 level from b1 (replace, never delta merge).
        self.assertEqual(len(cur.yes_bids), 1)
        self.assertEqual(cur.yes_best_bid.price, Decimal("0.41"))
        # Stale read returns None.
        self.assertIsNone(store.get("bnb-1", now_ms=2000.0))
        # Out-of-order seq rejected.
        b_old, _ = build_snapshot_book("bnb-1", [("0.40", "10")], [("0.42", "10")], Decimal("0.01"), Decimal("0.01"), 1150.0, sequence=1)
        assert b_old
        self.assertEqual(store.replace_snapshot(b_old, now_ms=1200.0).reason, ReasonCode.STALE_ORDERBOOK)

    def test_step2_regressions_pending_malformed_and_store_invariant_gate(self) -> None:
        from northline.orderbook import NormalizedOrderBook
        from northline.types import PriceLevel

        # Malformed or negative settlements_pending must reject cleanly (never raise unhandled).
        b_neg, r_neg = build_snapshot_book(
            "bnb-1", [("0.50", "10")], [("0.52", "10")],
            Decimal("0.01"), Decimal("0.01"), 1000.0,
            settlements_pending=[{"side": "BID", "price": "0.50", "size": "-5"}],
        )
        self.assertIsNone(b_neg)
        self.assertEqual(r_neg.reason, ReasonCode.PRECISION_VIOLATION)

        b_bad_side, r_bad_side = build_snapshot_book(
            "bnb-1", [("0.50", "10")], [("0.52", "10")],
            Decimal("0.01"), Decimal("0.01"), 1000.0,
            settlements_pending=[{"side": "BOGUS", "price": "0.50", "size": "5"}],
        )
        self.assertIsNone(b_bad_side)
        self.assertEqual(r_bad_side.reason, ReasonCode.PRECISION_VIOLATION)

        # Pending settlement at a price not present in raw levels is still counted in pending_settlement_total.
        b_pend_only, r_pend_only = build_snapshot_book(
            "bnb-1", [], [], Decimal("0.01"), Decimal("0.01"), 1000.0,
            settlements_pending=[{"side": "BID", "price": "0.50", "size": "25"}],
        )
        self.assertTrue(r_pend_only.valid)
        assert b_pend_only is not None
        self.assertEqual(b_pend_only.pending_settlement_total, Decimal("25"))

        # Zero/negative size_step rejected even on empty books.
        b_step0, r_step0 = build_snapshot_book("bnb-1", [], [], Decimal("0.01"), Decimal("0"), 1000.0)
        self.assertIsNone(b_step0)
        self.assertEqual(r_step0.reason, ReasonCode.PRECISION_VIOLATION)

        # NaN timestamp treated as stale and rejected.
        b_nan, r_nan = build_snapshot_book("bnb-1", [("0.40", "10")], [("0.42", "10")], Decimal("0.01"), Decimal("0.01"), float("nan"))
        self.assertIsNone(b_nan)
        self.assertEqual(r_nan.reason, ReasonCode.STALE_ORDERBOOK)

        # Direct-constructed book skips fully-pending top level for yes_best_bid and store rejects crossed direct book.
        direct_book = NormalizedOrderBook(
            market_id="bnb-1", price_tick=Decimal("0.01"), size_step=Decimal("0.01"),
            ts_ms=1000.0, received_ts_ms=1000.0, sequence=1,
            yes_bids=(PriceLevel(Decimal("0.55"), Decimal("10"), Decimal("10")), PriceLevel(Decimal("0.50"), Decimal("20"), Decimal("0"))),
            yes_asks=(PriceLevel(Decimal("0.52"), Decimal("15"), Decimal("0")),),
        )
        self.assertEqual(direct_book.yes_best_bid.price, Decimal("0.50"))
        self.assertEqual(direct_book.no_best_ask.price, Decimal("0.50"))

        crossed_direct = NormalizedOrderBook(
            market_id="bnb-1", price_tick=Decimal("0.01"), size_step=Decimal("0.01"),
            ts_ms=1000.0, received_ts_ms=1000.0, sequence=1,
            yes_bids=(PriceLevel(Decimal("0.60"), Decimal("10")),),
            yes_asks=(PriceLevel(Decimal("0.55"), Decimal("10")),),
        )
        store = OrderBookStore(max_staleness_ms=5000.0)
        res_store = store.replace_snapshot(crossed_direct, now_ms=1000.0)
        self.assertFalse(res_store.valid)
        self.assertEqual(res_store.reason, ReasonCode.CROSSED_ORDERBOOK)
        self.assertIsNone(store.get_unchecked("bnb-1"))

    def test_predict_fun_v1_dict_settlements_pending_excluded(self) -> None:
        # Official dev.predict.fun schema: settlementsPending is {"asks": [[p, q]], "bids": [[p, q]]}.
        book, res = build_snapshot_book(
            "123",
            raw_yes_bids=[[0.61, 2000], [0.60, 1200]],
            raw_yes_asks=[[0.62, 1500.125], [0.63, 800]],
            price_tick=Decimal("0.01"),
            size_step=Decimal("0.000001"),
            ts_ms=1736696400000.0,
            sequence=1,
            settlements_pending={
                "asks": [[0.62, 310]],
                "bids": [[0.61, 500]],
            },
        )
        self.assertTrue(res.valid, f"Expected valid book, got {res}")
        assert book is not None
        self.assertEqual(book.level_qty(book.yes_best_ask), Decimal("1190.125"))
        self.assertEqual(book.level_qty(book.yes_best_bid), Decimal("1500"))
        self.assertEqual(book.pending_settlement_total, Decimal("810"))
