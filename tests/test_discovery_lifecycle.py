"""Tests for automated BNB-only market discovery, lifecycle, caching, and rate limiting."""

from __future__ import annotations

import asyncio
import time
import unittest
from decimal import Decimal

from northline.adapters.predict_fun import PredictFunReadOnlyAdapter, parse_predict_fun_market
from northline.adapters.replay import ReplayAdapter, build_default_bnb_scenario_suite
from northline.config import Settings
from northline.discovery import MarketRegistry, PredictiveRateLimiter
from northline.engine import NorthlineEngine
from northline.ledger import AuditLedger
from northline.ranking import OpportunityLifecycleRecord
from northline.types import (
    LifecycleState,
    MarketMetadata,
    MarketStatus,
    ReasonCode,
    ResolutionSource,
)


def _mk(
    mid: str,
    underlying: str = "BNB",
    venue: str = "predict.fun",
    status: MarketStatus = MarketStatus.TRADABLE,
    tte: float = 3600.0,
    liq: str = "100",
    series: str = "bnb-1h",
    now_s: float = 1000.0,
    yes_tok: str | None = None,
    no_tok: str | None = None,
    tick: str = "0.01",
    step: str = "0.01",
    fee_bps: int = 200,
    rules: str = "BNB >= 700",
    t_lo: str | None = "700",
    activity: float = 1.0,
) -> MarketMetadata:
    return MarketMetadata(
        market_id=mid,
        underlying=underlying,
        venue=venue,
        yes_token_id=f"{mid}-y" if yes_tok is None else yes_tok,
        no_token_id=f"{mid}-n" if no_tok is None else no_tok,
        price_tick=Decimal(tick),
        size_step=Decimal(step),
        fee_rate_bps=fee_bps,
        status=status,
        expiration_ts=now_s + tte,
        series_id=series,
        event_id=f"ev-{mid}",
        resolution_source=ResolutionSource("Chainlink", "BNB/USD", "SPOT"),
        settlement_rules=rules,
        threshold_low=Decimal(t_lo) if t_lo is not None else None,
        estimated_liquidity_usd=Decimal(liq),
        activity_score=activity,
    )


class TestDiscoveryLifecycle(unittest.TestCase):
    def test_strict_bnb_and_venue_filter(self) -> None:
        reg = MarketRegistry(Settings())
        now_s = 1000.0
        raw = [
            _mk("bnb-ok", now_s=now_s),
            _mk("btc-no", underlying="BTC", now_s=now_s),
            _mk("eth-no", underlying="ETH", now_s=now_s),
            _mk("poly-no", venue="polymarket", now_s=now_s),
            _mk("halted", status=MarketStatus.HALTED, now_s=now_s),
            _mk("expired", tte=-5.0, now_s=now_s),
            _mk("low-liq", liq="1.00", now_s=now_s),
        ]
        diff = reg.apply_listing(raw, now_s=now_s)
        self.assertEqual([m.market_id for m in diff.added], ["bnb-ok"])
        self.assertEqual(len(diff.rejected), 6)
        rej_map = {mid: rc for mid, rc, _ in diff.rejected}
        self.assertEqual(rej_map["btc-no"], ReasonCode.NON_BNB_REJECTED)
        self.assertEqual(rej_map["poly-no"], ReasonCode.NON_BNB_REJECTED)
        self.assertEqual(rej_map["expired"], ReasonCode.MARKET_EXPIRED)

    def test_malformed_metadata_and_duplicates_rejected(self) -> None:
        reg = MarketRegistry(Settings())
        now_s = 1000.0
        raw = [
            _mk("bnb-good", now_s=now_s),
            _mk("bnb-good", now_s=now_s),  # Duplicate ID in same listing
            _mk("bnb-notok", yes_tok="", no_tok="", now_s=now_s),
            _mk("bnb-sametok", yes_tok="same", no_tok="same", now_s=now_s),
            _mk("bnb-badtick", tick="0", now_s=now_s),
            _mk("bnb-badstep", step="0", now_s=now_s),
            _mk("bnb-badfee", fee_bps=-10, now_s=now_s),
            _mk("bnb-norules", rules="   ", now_s=now_s),
        ]
        diff = reg.apply_listing(raw, now_s=now_s)
        self.assertEqual([m.market_id for m in diff.added], ["bnb-good"])
        self.assertEqual(len(diff.rejected), 7)

    def test_threshold_range_and_min_tte_secondary_filters(self) -> None:
        s = Settings(
            min_threshold=Decimal("600"),
            max_threshold=Decimal("800"),
            min_time_to_expiration_s=120.0,
        )
        reg = MarketRegistry(s)
        now_s = 1000.0
        raw = [
            _mk("bnb-in", t_lo="700", tte=600.0, now_s=now_s),
            _mk("bnb-too-low", t_lo="500", tte=600.0, now_s=now_s),
            _mk("bnb-too-high", t_lo="900", tte=600.0, now_s=now_s),
            _mk("bnb-too-soon", t_lo="700", tte=60.0, now_s=now_s),
        ]
        diff = reg.apply_listing(raw, now_s=now_s)
        self.assertEqual([m.market_id for m in diff.added], ["bnb-in"])
        self.assertEqual(len(diff.rejected), 3)

    def test_differential_add_update_remove_and_adaptive_scan(self) -> None:
        reg = MarketRegistry(Settings(base_scan_interval_s=15.0, urgent_scan_interval_s=3.0, urgent_tte_threshold_s=1800.0))
        now_s = 1000.0
        m1 = _mk("bnb-1", tte=7200.0, activity=1.0, now_s=now_s)
        d1 = reg.apply_listing([m1], now_s=now_s)
        self.assertEqual(len(d1.added), 1)
        self.assertEqual(reg.adaptive_scan_interval_s(now_s), 15.0)

        # Operational activity spike updates in-place WITHOUT marking contract updated!
        m1_hot = _mk("bnb-1", tte=7200.0, activity=3.0, now_s=now_s)
        d_hot = reg.apply_listing([m1_hot], now_s=now_s)
        self.assertEqual(len(d_hot.updated), 0)
        self.assertEqual(reg.adaptive_scan_interval_s(now_s), 3.0)

        # Contract TTE change triggers diff.updated
        m1_urgent = _mk("bnb-1", tte=600.0, activity=1.0, now_s=now_s)
        d2 = reg.apply_listing([m1_urgent], now_s=now_s)
        self.assertEqual(len(d2.updated), 1)
        self.assertEqual(reg.adaptive_scan_interval_s(now_s), 3.0)

        # Local expiration sweep works between REST polls
        expired = reg.sweep_expired(now_s=now_s + 601.0)
        self.assertEqual(expired, ("bnb-1",))
        self.assertEqual(reg.count(), 0)

    def test_predictive_rate_limiter_monotonic_no_rewind(self) -> None:
        lim = PredictiveRateLimiter(max_per_minute=10, throttle_threshold=0.80, initial_time=100.0)
        backoffs = []
        for _ in range(10):
            ok, b = lim.try_acquire(1.0, now=100.0)
            self.assertTrue(ok)
            backoffs.append(b)
        self.assertGreater(backoffs[-1], 0.0)
        ok_extra, wait = lim.try_acquire(1.0, now=100.0)
        self.assertFalse(ok_extra)
        self.assertGreater(wait, 0.0)
        # Passing an earlier timestamp must NOT rewind _last or manufacture tokens.
        ok_past, _ = lim.try_acquire(1.0, now=50.0)
        self.assertFalse(ok_past)
        self.assertEqual(lim._last, 100.0)

    def test_parse_predict_fun_null_dicts_iso_and_ms_timestamps(self) -> None:
        m_iso = parse_predict_fun_market({
            "id": " m-iso ",
            "categoryMeta": None,
            "underlying": " bnb ",
            "yesTokenId": "y1",
            "noTokenId": "n1",
            "status": "OPEN",
            "expirationTs": "2026-12-20T00:00:00Z",
            "resolutionSource": None,
            "canonicalRules": None,
            "settlementRules": "BNB >= 700",
        })
        self.assertEqual(m_iso.market_id, "m-iso")
        self.assertEqual(m_iso.underlying, "BNB")
        self.assertGreater(m_iso.expiration_ts, 1_700_000_000.0)
        self.assertLess(m_iso.expiration_ts, 2_000_000_000.0)

        # Millisecond epoch auto-normalized to seconds.
        m_ms = parse_predict_fun_market({
            "id": "m-ms",
            "underlying": "BNB",
            "expirationTs": 1797472255000,
        })
        self.assertAlmostEqual(m_ms.expiration_ts, 1797472255.0, places=3)

        # Null categoryMeta with missing underlying does not crash.
        m_empty = parse_predict_fun_market({"id": "m-null", "categoryMeta": None})
        self.assertEqual(m_empty.underlying, "")

    def test_pagination_cycle_guard_in_predict_fun_adapter(self) -> None:
        s = Settings()
        adapter = PredictFunReadOnlyAdapter(s, max_pages=10)
        calls = 0

        def fake_get(url, params=None):
            nonlocal calls
            calls += 1
            return {
                "data": [{"id": f"m-{calls}", "underlying": "BNB"}],
                "cursor": "STUCK_CURSOR",
            }

        adapter._get_json = fake_get  # type: ignore[method-assign]
        res = asyncio.run(adapter.fetch_markets())
        # Page 1 gets STUCK_CURSOR, page 2 sees STUCK_CURSOR again and terminates!
        self.assertEqual(calls, 2)
        self.assertEqual(len(res), 2)

    def test_exact_invalidation_cache_and_dynamic_sub_unsub(self) -> None:
        now_s = time.time()
        s = Settings(cache_ttl_s=30.0)
        markets, streams = build_default_bnb_scenario_suite(now_s)

        class CountingReplayAdapter(ReplayAdapter):
            def __init__(self, mkts, strms):
                super().__init__(mkts, strms)
                self.fetch_calls = 0

            async def fetch_markets(self):
                self.fetch_calls += 1
                return await super().fetch_markets()

        adapter = CountingReplayAdapter(markets, streams)
        ledger = AuditLedger(":memory:")
        engine = NorthlineEngine(s, adapter, ledger=ledger)

        # Run full cycle: verifies dynamic subscription & Strategy B active opp.
        asyncio.run(engine.run_once_cycle(simulate_no_faults=True))
        self.assertEqual(adapter.fetch_calls, 1)
        self.assertEqual(len(engine._subscribed_markets), 8)

        # Second discovery call within cache_ttl_s hits cache (zero extra REST call).
        asyncio.run(engine.refresh_discovery(now_s=now_s + 5.0, force=False))
        self.assertEqual(adapter.fetch_calls, 1)
        self.assertGreaterEqual(engine.telemetry.counters["discovery_cache_hits"], 1)

        # Strategy B opp MUST invalidate when member market bnb-bkt-lo is unsubscribed!
        b_opps = [oid for oid in engine._active_opps if oid.startswith("B_LONG:")]
        self.assertTrue(len(b_opps) >= 1)
        self.assertEqual(engine._active_opps[b_opps[0]].state, LifecycleState.ACTIVE)

        # Unrelated market ID substring ("bnb-1" vs "bnb-10") must NOT cross-invalidate!
        rec10 = OpportunityLifecycleRecord("A:imp:bnb-10->bnb-12:999", LifecycleState.ACTIVE, market_ids=("bnb-10", "bnb-12"))
        engine._active_opps[rec10.opportunity_id] = rec10
        engine._market_to_opps.setdefault("bnb-10", set()).add(rec10.opportunity_id)
        engine._market_to_opps.setdefault("bnb-12", set()).add(rec10.opportunity_id)
        engine.unsubscribe_market("bnb-1", now_s * 1000.0, "DELISTED")
        self.assertEqual(engine._active_opps[rec10.opportunity_id].state, LifecycleState.ACTIVE)

        # Now unsubscribe bnb-bkt-lo -> Strategy B opp MUST become INVALIDATED & unsubscribed!
        engine.unsubscribe_market("bnb-bkt-lo", now_s * 1000.0, "DELISTED")
        self.assertEqual(engine._active_opps[b_opps[0]].state, LifecycleState.INVALIDATED)
        self.assertNotIn("bnb-bkt-lo", engine._subscribed_markets)
        self.assertIsNone(engine.books.get_unchecked("bnb-bkt-lo"))

        # Sweeping past exp1 immediately evicts all 1h markets and unsubscribes them.
        evicted = engine.sweep_expired_markets(now_s=now_s + 4000.0)
        self.assertIn("bnb-ge-750-1h", evicted)
        self.assertNotIn("bnb-ge-750-1h", engine._subscribed_markets)
        self.assertIn("bnb-touch-760-2h", engine._subscribed_markets)  # 2h market still alive!
        ledger.close()

    def test_predict_fun_adapter_async_context_and_resilient_ws_stream(self) -> None:
        from unittest.mock import patch

        class FakeWebSocket:
            def __init__(self, frames):
                self._frames = list(frames)
                self.sent = []

            async def __aenter__(self):
                return self

            async def __aexit__(self, exc_type, exc, tb):
                return False

            async def send(self, data: str) -> None:
                self.sent.append(data)

            def __aiter__(self):
                return self

            async def __anext__(self):
                if not self._frames:
                    raise StopAsyncIteration
                return self._frames.pop(0)

        frames = [
            "pong",  # Plain-text heartbeat (invalid JSON)
            "[1, 2, 3]",  # JSON array (non-dict)
            '{"topic": "predictOrderbook/bnb-1", "data": {"marketId": "bnb-1", "sequence": 7, "updateTimestampMs": 1500, "bids": [["0.45", "20"]], "asks": [["0.47", "20"]]}}',
        ]
        fake_ws = FakeWebSocket(frames)
        captured_kwargs = {}

        def fake_connect(url, **kwargs):
            captured_kwargs.update(kwargs)
            return fake_ws

        async def _run():
            s = Settings(request_timeout_s=3.5)
            async with PredictFunReadOnlyAdapter(s) as adapter:
                self.assertFalse(adapter.closed)
                with patch("websockets.connect", side_effect=fake_connect):
                    snaps = [snap async for snap in adapter.stream_snapshots(["bnb-1"])]
                self.assertEqual(len(snaps), 1)
                self.assertEqual(snaps[0].market_id, "bnb-1")
                self.assertEqual(snaps[0].sequence, 7)
                self.assertEqual(captured_kwargs.get("open_timeout"), 3.5)
                self.assertEqual(captured_kwargs.get("close_timeout"), 3.5)
            self.assertTrue(adapter.closed)

        asyncio.run(_run())

    def test_authentic_predict_fun_v1_market_and_resting_orderbook_schema(self) -> None:
        # Exact MarketWithStats JSON shape returned by GET https://api.predict.fun/v1/markets
        raw_v1_market = {
            "id": 123,
            "title": "Will BNB reach $850 this week?",
            "question": "Will BNB/USD close at or above $850?",
            "description": "",
            "tradingStatus": "OPEN",
            "status": "REGISTERED",
            "feeRateBps": 100,
            "decimalPrecision": 2,
            "categorySlug": "crypto-bnb-weekly",
            "outcomes": [
                {"name": "No", "indexSet": 2, "onChainId": "tok-123-no"},
                {"name": "Yes", "indexSet": 1, "onChainId": "tok-123-yes"},
            ],
            "createdAt": "2026-12-10T00:00:00Z",
        }
        meta = parse_predict_fun_market(raw_v1_market)
        self.assertEqual(meta.market_id, "123")
        self.assertEqual(meta.underlying, "BNB")
        self.assertEqual(meta.status, MarketStatus.TRADABLE)
        self.assertEqual(meta.price_tick, Decimal("0.01"))
        self.assertEqual(meta.yes_token_id, "tok-123-yes")
        self.assertEqual(meta.no_token_id, "tok-123-no")
        self.assertGreater(meta.expiration_ts, time.time())

        # Closed tradingStatus MUST override status="REGISTERED"
        closed_v1 = dict(raw_v1_market, id=124, tradingStatus="CLOSED")
        self.assertNotEqual(parse_predict_fun_market(closed_v1).status, MarketStatus.TRADABLE)

        # Resting live orderbook whose last trade was 10 minutes ago must still load cleanly via REST fetch!
        s = Settings(mode="live_read_only", min_market_liquidity_usd=Decimal("0"))
        adapter = PredictFunReadOnlyAdapter(s, api_key="live-key")
        try:
            ten_min_ago_ms = int((time.time() - 600.0) * 1000)

            def fake_get(url, params=None):
                if url.endswith("/orderbook"):
                    return {
                        "success": True,
                        "data": {
                            "version": 9,
                            "marketId": 123,
                            "updateTimestampMs": ten_min_ago_ms,
                            "asks": [[0.62, 1500.5], [0.63, 800]],
                            "bids": [[0.61, 2000], [0.60, 1200]],
                            "settlementsPending": {"asks": [[0.62, 300.5]], "bids": []},
                        },
                    }
                return {"success": True, "data": [raw_v1_market], "cursor": None}

            adapter._get_json = fake_get  # type: ignore[method-assign]
            with AuditLedger(":memory:") as ledger:
                engine = NorthlineEngine(s, adapter, ledger=ledger)
                monitored = asyncio.run(engine.refresh_discovery(force=True, fetch_initial_books=True))
                self.assertEqual(monitored, 1)
                live_book = engine.books.get_unchecked("123")
                self.assertIsNotNone(live_book)
                assert live_book is not None
                self.assertEqual(live_book.sequence, 9)
                self.assertEqual(live_book.yes_best_ask.price, Decimal("0.62"))
                self.assertEqual(live_book.level_qty(live_book.yes_best_ask), Decimal("1200.0"))
                self.assertEqual(live_book.no_best_ask.price, Decimal("0.39"))
        finally:
            adapter.close()

    def test_sanitize_api_key_and_http_401_detail_surfacing(self) -> None:
        from unittest.mock import MagicMock
        import requests
        from northline.adapters.predict_fun import sanitize_api_key

        self.assertEqual(sanitize_api_key('  "abc-123"  '), "abc-123")
        self.assertEqual(sanitize_api_key("PREDICT_FUN_API_KEY='abc-123'"), "abc-123")
        self.assertEqual(sanitize_api_key("Bearer abc-123"), "abc-123")
        self.assertEqual(sanitize_api_key("x-api-key: abc-123"), "abc-123")

        s = Settings(mode="live_read_only")
        adapter = PredictFunReadOnlyAdapter(s, api_key='  "bad-key"  ')
        try:
            self.assertEqual(adapter._session.headers.get("x-api-key"), "bad-key")

            mock_resp = MagicMock()
            mock_resp.status_code = 401
            mock_resp.reason = "Unauthorized"
            mock_resp.url = "https://api.predict.fun/v1/markets"
            mock_resp.json.return_value = {"success": False, "error": {"message": "Invalid or revoked API key"}}
            mock_resp.text = '{"success":false}'
            mock_resp.raise_for_status.side_effect = requests.HTTPError("401 Client Error: Unauthorized", response=mock_resp)
            adapter._session.get = MagicMock(return_value=mock_resp)

            with self.assertRaises(requests.HTTPError) as ctx:
                adapter._get_json("https://api.predict.fun/v1/markets")
            self.assertIn("Invalid or revoked API key", str(ctx.exception))
        finally:
            adapter.close()

    def test_categories_fallback_discovers_bnb_and_404_orderbook_returns_none(self) -> None:
        import requests

        s = Settings(mode="live_read_only", min_market_liquidity_usd=Decimal("0"))
        adapter = PredictFunReadOnlyAdapter(s, max_pages=2)
        try:
            def fake_get(url, params=None):
                if url.endswith("/categories"):
                    return {
                        "success": True,
                        "data": [
                            {
                                "slug": "bnb-updown-15m-1797510600",
                                "markets": [
                                    {
                                        "id": 5377630,
                                        "title": "BNB Up or Down - 15m",
                                        "question": "BNB Up or Down - 15m",
                                        "tradingStatus": "OPEN",
                                        "status": "REGISTERED",
                                        "feeRateBps": 200,
                                        "decimalPrecision": 2,
                                        "categorySlug": "bnb-updown-15m-1797510600",
                                        "outcomes": [
                                            {"name": "Up", "indexSet": 1, "onChainId": "tok-up"},
                                            {"name": "Down", "indexSet": 2, "onChainId": "tok-dn"},
                                        ],
                                    }
                                ],
                            }
                        ],
                        "cursor": None,
                    }
                if url.endswith("/orderbook"):
                    resp = requests.Response()
                    resp.status_code = 404
                    raise requests.HTTPError("404 Not Found", response=resp)
                return {
                    "success": True,
                    "data": [{"id": 1, "title": "US Election Market", "tradingStatus": "OPEN"}],
                    "cursor": None,
                }

            adapter._get_json = fake_get  # type: ignore[method-assign]
            mkts = asyncio.run(adapter.fetch_markets())
            bnb_mkts = [m for m in mkts if m.underlying == "BNB"]
            self.assertEqual(len(bnb_mkts), 1)
            self.assertEqual(bnb_mkts[0].market_id, "5377630")
            self.assertIsNone(asyncio.run(adapter.fetch_orderbook_snapshot("5377630")))
        finally:
            adapter.close()

    def test_live_orderbook_float64_quantity_artifacts_conservatively_floored(self) -> None:
        raw_v1_market = {
            "id": 5307107,
            "title": "BNB Up or Down - December 18",
            "tradingStatus": "OPEN",
            "status": "REGISTERED",
            "feeRateBps": 200,
            "decimalPrecision": 2,
            "categorySlug": "bnb-updown-15m",
            "outcomes": [
                {"name": "Up", "indexSet": 1, "onChainId": "tok-up-5307107"},
                {"name": "Down", "indexSet": 2, "onChainId": "tok-dn-5307107"},
            ],
        }
        s = Settings(mode="live_read_only", min_market_liquidity_usd=Decimal("0"))
        adapter = PredictFunReadOnlyAdapter(s, api_key="live-key")
        try:
            def fake_get(url, params=None):
                if url.endswith("/orderbook"):
                    return {
                        "success": True,
                        "data": {
                            "version": 12,
                            "marketId": 5307107,
                            "updateTimestampMs": 1736696400000,
                            "asks": [[0.5300000000000001, 122.83636999999999]],
                            "bids": [[0.51, 113.65348999999999]],
                            "settlementsPending": {"asks": [[0.53, 10.123456789]], "bids": []},
                        },
                    }
                return {"success": True, "data": [raw_v1_market], "cursor": None}

            adapter._get_json = fake_get  # type: ignore[method-assign]
            with AuditLedger(":memory:") as ledger:
                engine = NorthlineEngine(s, adapter, ledger=ledger)
                monitored = asyncio.run(engine.refresh_discovery(force=True, fetch_initial_books=True))
                self.assertEqual(monitored, 1)
                book = engine.books.get_unchecked("5307107")
                self.assertIsNotNone(book)
                assert book is not None
                self.assertEqual(book.yes_best_ask.price, Decimal("0.53"))
                self.assertEqual(book.level_qty(book.yes_best_ask), Decimal("112.712912"))
                self.assertEqual(book.yes_best_bid.price, Decimal("0.51"))
                self.assertEqual(book.level_qty(book.yes_best_bid), Decimal("113.653489"))
        finally:
            adapter.close()
