"""Core configuration, Settings.assets, CLI, and ledger lifecycle tests."""

from __future__ import annotations

import os
import tempfile
import unittest

from northline.cli import main as cli_main
from northline.config import Settings, load_settings
from northline.ledger import AuditLedger
from northline.types import SafetyViolationError


class TestConfigAndLedgerLifecycle(unittest.TestCase):
    def test_settings_assets_locked_bnb_only(self) -> None:
        self.assertEqual(Settings.assets, ("BNB",))
        s = load_settings()
        self.assertEqual(s.assets, ("BNB",))
        self.assertEqual(s.allowed_venue, "predict.fun")
        self.assertTrue(s.paper_only)

    def test_settings_rejects_non_bnb(self) -> None:
        with self.assertRaises(SafetyViolationError):
            Settings(assets=("BTC",))
        with self.assertRaises(SafetyViolationError):
            Settings(assets=("BNB", "ETH"))

    def test_settings_rejects_other_venue_or_live_mode(self) -> None:
        with self.assertRaises(SafetyViolationError):
            Settings(allowed_venue="polymarket")
        with self.assertRaises(SafetyViolationError):
            Settings(paper_only=False)

    def test_verify_consistent_on_clean_ledger(self) -> None:
        ledger = AuditLedger(":memory:")
        ledger.append_event("BOOT", {"mode": "replay"})
        ledger.append_event("MARKET_ADDED", {"market_id": "bnb-1"})
        res = ledger.verify()
        self.assertTrue(res.ok)
        self.assertEqual(res.event_count, 2)
        ledger.close()

    def test_verify_detects_divergence(self) -> None:
        ledger = AuditLedger(":memory:")
        ledger.append_event("MARKET_ADDED", {"market_id": "bnb-1"})
        ledger.append_event("PAPER_TRADE", {"pnl": "1.25"})
        # Tamper directly with row payload in SQLite.
        ledger._conn.execute("""UPDATE events SET payload_json = '{"pnl":"999.00"}' WHERE seq = 2""")
        ledger._conn.commit()
        res = ledger.verify()
        self.assertFalse(res.ok)
        self.assertEqual(res.broken_seq, 2)
        ledger.close()

    def test_init_idempotent(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            db = os.path.join(td, "ledger.db")
            ledger = AuditLedger(db)
            ledger.append_event("E1", {"a": 1})
            ledger.init()
            ledger.init()
            self.assertEqual(ledger.count(), 1)
            self.assertTrue(ledger.verify().ok)
            ledger.close()

    def test_reset_wipes_events(self) -> None:
        ledger = AuditLedger(":memory:")
        ledger.append_event("E1", {"a": 1})
        ledger.append_event("E2", {"a": 2})
        self.assertEqual(ledger.count(), 2)
        ledger.reset()
        self.assertEqual(ledger.count(), 0)
        self.assertTrue(ledger.verify().ok)
        ledger.append_event("E3", {"a": 3})
        self.assertEqual(ledger.list_events()[0]["seq"], 1)
        ledger.close()

    def test_cli_run_sim(self) -> None:
        rc = cli_main(["run-sim", "--in-memory"])
        self.assertEqual(rc, 0)

    def test_step13_regressions_ledger_guards_cli_and_telemetry_histogram(self) -> None:
        from northline.telemetry import LatencyHistogram

        # Ledger reset on brand-new empty DB + invalid event_type / NaN timestamp guards.
        with tempfile.TemporaryDirectory() as td:
            db = os.path.join(td, "empty.db")
            self.assertEqual(cli_main(["init-ledger", "--db", db]), 0)
            self.assertEqual(cli_main(["reset-ledger", "--db", db]), 0)
            self.assertEqual(cli_main(["verify-ledger", "--db", db]), 0)

        with AuditLedger(":memory:") as ledger:
            with self.assertRaises(ValueError):
                ledger.append_event("   ", {"x": 1})
            with self.assertRaises(ValueError):
                ledger.append_event("BAD_TS", {"x": 1}, ts_ms=float("nan"))

        # LatencyHistogram ignores NaN/inf and clamps negative values.
        hist = LatencyHistogram()
        hist.record(float("nan"))
        hist.record(float("inf"))
        hist.record(-5.0)
        hist.record(10.0)
        pct = hist.percentiles()
        self.assertEqual(pct["count"], 2)
        self.assertEqual(pct["p50"], 0.0)
        self.assertEqual(pct["max"], 10.0)
