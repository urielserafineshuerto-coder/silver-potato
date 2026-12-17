"""Tests for historical store, gap detection, causal replay no-look-ahead, and splits."""

from __future__ import annotations

import unittest

from northline.backtest import CausalReplayEngine, HistoricalStore, holdout_split, walk_forward_splits
from northline.types import LookAheadError


class TestHistoricalBacktest(unittest.TestCase):
    def test_gap_detection_and_causal_no_lookahead(self) -> None:
        hs = HistoricalStore(":memory:")
        hs.record(1000.0, "BOOK_SNAPSHOT", "bnb-1", {"seq": 1})
        hs.record(2000.0, "BOOK_SNAPSHOT", "bnb-1", {"seq": 2})
        hs.record(12000.0, "BOOK_SNAPSHOT", "bnb-1", {"seq": 3})  # 10s gap!
        gaps = hs.detect_gaps(max_gap_ms=5000.0)
        self.assertEqual(len(gaps), 1)
        self.assertEqual(gaps[0].gap_ms, 10000.0)

        recs = hs.load_all()
        engine = CausalReplayEngine(recs)
        it = iter(engine)
        first = next(it)
        self.assertEqual(first.ts_ms, 1000.0)
        # Future read MUST raise LookAheadError.
        with self.assertRaises(LookAheadError):
            engine.read_at_or_before(2000.0)
        self.assertEqual(len(engine.read_at_or_before(1000.0)), 1)

        wf = walk_forward_splits(recs, n_folds=2, train_ratio=0.5)
        self.assertEqual(len(wf), 2)
        dev, hold = holdout_split(recs, holdout_fraction=0.34)
        self.assertGreater(len(dev), 0)
        self.assertGreater(len(hold), 0)
        self.assertLessEqual(dev[-1].ts_ms, hold[0].ts_ms)
        hs.close()

    def test_step14_regressions_same_timestamp_no_leak_and_split_guards(self) -> None:
        with HistoricalStore(":memory:") as hs:
            # Two simultaneous events at ts_ms = 1000.0
            hs.record(1000.0, "BOOK_SNAPSHOT", "bnb-a", {"seq": 1})
            hs.record(1000.0, "BOOK_SNAPSHOT", "bnb-b", {"seq": 2})
            hs.record(2000.0, "BOOK_SNAPSHOT", "bnb-a", {"seq": 3})
            with self.assertRaises(ValueError):
                hs.record(float("nan"), "BOOK_SNAPSHOT", "bnb-a", {})
            recs = hs.load_all()

        engine = CausalReplayEngine(recs)
        it = iter(engine)
        r1 = next(it)
        self.assertEqual(r1.market_id, "bnb-a")
        # Must NOT leak undelivered simultaneous record bnb-b!
        visible = engine.read_at_or_before(1000.0)
        self.assertEqual(len(visible), 1)
        self.assertEqual(visible[0].market_id, "bnb-a")

        r2 = next(it)
        self.assertEqual(r2.market_id, "bnb-b")
        self.assertEqual(len(engine.read_at_or_before(1000.0)), 2)

        # Re-iterating engine resets cursor cleanly.
        self.assertEqual(len(list(engine)), 3)

        # Split ratio validation & non-empty holdout on extreme ratio.
        with self.assertRaises(ValueError):
            walk_forward_splits(recs, n_folds=2, train_ratio=1.0)
        with self.assertRaises(ValueError):
            holdout_split(recs, holdout_fraction=0.0)
        dev, hold = holdout_split(recs, holdout_fraction=0.01)
        self.assertEqual(len(dev), 2)
        self.assertEqual(len(hold), 1)
