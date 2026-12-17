"""TDD unit + Streamlit AppTest suite for the upgraded Northline 2.0 multipage dashboard."""

from __future__ import annotations

from decimal import Decimal
import os
from pathlib import Path
import unittest
from unittest.mock import patch

from streamlit.testing.v1 import AppTest


REPO_ROOT = Path(__file__).resolve().parent.parent
APP_PATH = str(REPO_ROOT / "streamlit_app.py")


class TestDashboardDataAndApp(unittest.TestCase):
    def test_run_dashboard_simulation_returns_rich_verified_bnb_snapshot(self) -> None:
        from northline.dashboard_data import run_dashboard_simulation

        snap = run_dashboard_simulation(sim_mode="Deterministic", seed=2026, paper_capital_usd=400.0)
        self.assertEqual(snap["summary"]["venue"], "predict.fun")
        self.assertEqual(snap["summary"]["assets"], ["BNB"])
        self.assertTrue(snap["summary"]["paper_only"])
        self.assertTrue(snap["summary"]["ledger_ok"])
        self.assertEqual(snap["summary"]["markets_monitored"], 8)
        self.assertEqual(snap["risk"]["initial_capital"], 400.0)
        self.assertGreaterEqual(len(snap["trades_df"]), 1)
        self.assertGreaterEqual(len(snap["candidates_df"]), len(snap["trades_df"]))
        self.assertTrue((snap["markets_df"]["underlying"] == "BNB").all())
        self.assertGreaterEqual(len(snap["relationships_df"]), 3)
        self.assertGreaterEqual(len(snap["rejected_relationships_df"]), 1)
        self.assertGreaterEqual(len(snap["ledger_df"]), 10)
        self.assertGreaterEqual(len(snap["exposure_df"]), 1)
        self.assertIn("bnb-ge-750-1h", snap["orderbook_ladders"])
        first_tid = snap["trades_df"].iloc[0]["trade_id"]
        self.assertIn(first_tid, snap["trade_details"])
        self.assertGreaterEqual(len(snap["trade_details"][first_tid]["legs"]), 2)
        self.assertGreaterEqual(len(snap["trade_details"][first_tid]["scenarios"]), 2)

    def test_live_read_only_isolates_api_key_without_mutating_environ_and_runs_paper_cycle(self) -> None:
        from northline.adapters.predict_fun import PredictFunReadOnlyAdapter
        from northline.adapters.replay import build_default_bnb_scenario_suite
        from northline.config import Settings
        from northline.dashboard_data import run_dashboard_simulation

        with patch.dict("os.environ", {}, clear=True):
            # Missing key returns clean error
            snap_err = run_dashboard_simulation(sim_mode="Live Read-Only", api_key="")
            self.assertIn("PREDICT_FUN_API_KEY", snap_err["summary"].get("error", ""))

            # Explicit api_key on PredictFunReadOnlyAdapter sets header without touching os.environ
            adapter = PredictFunReadOnlyAdapter(Settings(mode="live_read_only"), api_key="session-secret-123")
            try:
                self.assertEqual(adapter._session.headers.get("x-api-key"), "session-secret-123")
                self.assertNotIn("PREDICT_FUN_API_KEY", os.environ)
            finally:
                adapter.close()

            # Mocked live REST endpoints run full paper-only discovery + initial books without env mutation
            markets, streams = build_default_bnb_scenario_suite()

            async def fake_fetch_markets(self_adapter):
                return markets

            async def fake_fetch_book(self_adapter, market_id: str):
                seq = streams.get(market_id, [])
                return seq[0] if seq else None

            with patch.object(PredictFunReadOnlyAdapter, "fetch_markets", fake_fetch_markets), patch.object(
                PredictFunReadOnlyAdapter, "fetch_orderbook_snapshot", fake_fetch_book
            ):
                snap_live = run_dashboard_simulation(sim_mode="Live Read-Only", api_key="session-secret-123")
            self.assertNotIn("PREDICT_FUN_API_KEY", os.environ)
            self.assertFalse(snap_live["summary"].get("error"))
            self.assertEqual(snap_live["summary"]["markets_monitored"], 8)
            self.assertGreaterEqual(snap_live["summary"]["paper_trades_executed"], 1)

    def test_multipage_navigation_sidebar_charts_and_inspection_views(self) -> None:
        at = AppTest.from_file(APP_PATH, default_timeout=15).run()
        self.assertFalse(at.exception, f"Overview exception: {at.exception}")
        self.assertEqual(len(at.metric), 4)
        self.assertEqual(len(at.echarts_chart), 2)
        # Sidebar paper bankroll control exists and updates portfolio bankroll
        at.sidebar.number_input(key="paper_bankroll").set_value(500).run()
        self.assertFalse(at.exception)

        # Opportunities page: executed trades (with inspect column) + ranked candidates table
        at.switch_page("app_pages/opportunities.py").run()
        self.assertFalse(at.exception, f"Opportunities exception: {at.exception}")
        self.assertEqual(len(at.dataframe), 2)
        self.assertIn("inspect", at.dataframe[0].value.columns)

        # Markets page: markets table, order-book ladder ECharts chart, verified & rejected relationships
        at.switch_page("app_pages/markets.py").run()
        self.assertFalse(at.exception, f"Markets exception: {at.exception}")
        self.assertGreaterEqual(len(at.echarts_chart), 1)
        self.assertEqual(len(at.dataframe), 3)

        # Risk page: 4 metrics, exposure ECharts chart, circuit-breaker table
        at.switch_page("app_pages/risk.py").run()
        self.assertFalse(at.exception, f"Risk exception: {at.exception}")
        self.assertEqual(len(at.metric), 4)
        self.assertEqual(len(at.echarts_chart), 1)

        # Audit ledger page: event filter pills + ledger dataframe
        at.switch_page("app_pages/audit_ledger.py").run()
        self.assertFalse(at.exception, f"Audit ledger exception: {at.exception}")
        total_events = len(at.dataframe[0].value)
        at.pills(key="ledger_event_filter").set_value(["PAPER_TRADE"]).run()
        self.assertFalse(at.exception)
        self.assertLess(len(at.dataframe[0].value), total_events)
        self.assertGreaterEqual(len(at.dataframe[0].value), 1)

    def test_opportunities_page_filters_and_resets(self) -> None:
        at = AppTest.from_file(APP_PATH, default_timeout=15).run()
        at.switch_page("app_pages/opportunities.py").run()
        self.assertFalse(at.exception)
        initial_rows = len(at.dataframe[0].value)
        self.assertGreaterEqual(initial_rows, 3)

        at.pills(key="strategies").set_value(["A_IMPLICATION"]).run()
        self.assertFalse(at.exception)
        self.assertLess(len(at.dataframe[0].value), initial_rows)

        at.button(key="reset_filters").click().run()
        self.assertFalse(at.exception)
        self.assertEqual(len(at.dataframe[0].value), initial_rows)

    def test_entering_api_key_auto_switches_to_live_and_renders_live_trading_orderbook_page(self) -> None:
        from northline.adapters.predict_fun import PredictFunReadOnlyAdapter

        raw_v1_market = {
            "id": 777,
            "title": "BNB above $750 today?",
            "question": "Will BNB/USD trade above $750?",
            "tradingStatus": "OPEN",
            "status": "REGISTERED",
            "feeRateBps": 200,
            "decimalPrecision": 2,
            "categorySlug": "bnb-daily",
            "outcomes": [
                {"name": "Yes", "indexSet": 1, "onChainId": "tok-777-y"},
                {"name": "No", "indexSet": 2, "onChainId": "tok-777-n"},
            ],
        }

        def fake_get(self_adapter, url, params=None):
            if url.endswith("/orderbook"):
                return {
                    "success": True,
                    "data": {
                        "version": 4,
                        "marketId": 777,
                        "updateTimestampMs": 1736696400000,
                        "asks": [[0.54, 400], [0.56, 600]],
                        "bids": [[0.51, 500], [0.49, 700]],
                        "settlementsPending": {"asks": [[0.54, 50]], "bids": []},
                    },
                }
            return {"success": True, "data": [raw_v1_market], "cursor": None}

        with patch.object(PredictFunReadOnlyAdapter, "_get_json", fake_get):
            at = AppTest.from_file(APP_PATH, default_timeout=15).run()
            self.assertFalse(at.exception)
            # Entering an API key in the sidebar MUST automatically switch mode to Live Read-Only!
            at.sidebar.text_input(key="session_api_key").set_value("my-live-predict-key").run()
            self.assertFalse(at.exception, f"Auto-live switch exception: {at.exception}")
            self.assertEqual(at.segmented_control(key="sim_mode").value, "Live Read-Only")

            # Switch to the dedicated Live trading & orderbook page and simulate a paper trade ticket fill!
            at.switch_page("app_pages/live_trading.py").run()
            self.assertFalse(at.exception, f"Live trading page exception: {at.exception}")
            self.assertGreaterEqual(len(at.metric), 4)
            self.assertGreaterEqual(len(at.echarts_chart), 1)
            self.assertGreaterEqual(len(at.dataframe), 2)
            at.button(key="submit_paper_ticket").click().run()
            self.assertFalse(at.exception)
            self.assertEqual(len(at.session_state["manual_paper_fills"]), 1)

    def test_testnet_live_read_only_works_without_api_key(self) -> None:
        from northline.adapters.predict_fun import PredictFunReadOnlyAdapter
        from northline.dashboard_data import run_dashboard_simulation

        raw_v1_market = {
            "id": 888,
            "title": "BNB above $800 on Testnet?",
            "tradingStatus": "OPEN",
            "status": "REGISTERED",
            "feeRateBps": 100,
            "decimalPrecision": 2,
            "categorySlug": "bnb-testnet",
            "outcomes": [
                {"name": "Yes", "indexSet": 1, "onChainId": "tok-888-y"},
                {"name": "No", "indexSet": 2, "onChainId": "tok-888-n"},
            ],
        }

        def fake_get(self_adapter, url, params=None):
            if url.endswith("/orderbook"):
                return {
                    "success": True,
                    "data": {
                        "version": 1,
                        "marketId": 888,
                        "updateTimestampMs": 1736696400000,
                        "asks": [[0.55, 200]],
                        "bids": [[0.50, 300]],
                        "settlementsPending": {"asks": [], "bids": []},
                    },
                }
            return {"success": True, "data": [raw_v1_market], "cursor": None}

        with patch.object(PredictFunReadOnlyAdapter, "_get_json", fake_get):
            snap = run_dashboard_simulation(
                sim_mode="Live Read-Only",
                api_key="",
                rest_base_url="https://api-testnet.predict.fun",
            )
        self.assertIsNone(snap["summary"].get("error"))
        self.assertEqual(snap["summary"]["markets_monitored"], 1)

    def test_live_arbitrage_feed_processes_ws_ticks_subsecond(self) -> None:
        import time as _time
        from northline.adapters.predict_fun import PredictFunReadOnlyAdapter
        from northline.adapters.replay import build_default_bnb_scenario_suite
        from northline.live_feed import LiveArbitrageFeed

        markets, streams = build_default_bnb_scenario_suite()

        async def fake_fetch_markets(self_adapter):
            return markets

        async def fake_fetch_book(self_adapter, market_id: str):
            seq = streams.get(market_id, [])
            return seq[0] if seq else None

        async def fake_stream(self_adapter, market_ids):
            from dataclasses import replace

            for mid, seq in streams.items():
                if seq:
                    yield replace(seq[-1], ts_ms=_time.time() * 1000.0, sequence=seq[-1].sequence + 1)
                    break

        with patch.object(PredictFunReadOnlyAdapter, "fetch_markets", fake_fetch_markets), patch.object(
            PredictFunReadOnlyAdapter, "fetch_orderbook_snapshot", fake_fetch_book
        ), patch.object(PredictFunReadOnlyAdapter, "stream_snapshots", fake_stream):
            feed = LiveArbitrageFeed(
                api_key="test-key",
                rest_base_url="https://api.predict.fun",
                paper_capital_usd=400.0,
            )
            try:
                deadline = _time.monotonic() + 5.0
                snap = feed.get_latest_snapshot()
                while snap["summary"].get("ws_ticks", 0) == 0 and _time.monotonic() < deadline:
                    _time.sleep(0.05)
                    snap = feed.get_latest_snapshot()
                self.assertEqual(snap["summary"]["markets_monitored"], 8)
                self.assertGreaterEqual(snap["summary"].get("ws_ticks", 0), 1)
                self.assertGreaterEqual(snap["summary"].get("feed_version", 0), 2)
                self.assertGreaterEqual(snap["summary"]["paper_trades_executed"], 1)
            finally:
                feed.stop()
