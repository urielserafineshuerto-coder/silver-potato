"""Performance regression benchmark across 250 simulated BNB markets."""

from __future__ import annotations

import time
import unittest
from decimal import Decimal

from northline.adapters.base import RawBookSnapshot
from northline.adapters.replay import ReplayAdapter
from northline.config import Settings
from northline.engine import NorthlineEngine
from northline.ledger import AuditLedger
from northline.types import (
    ConditionType,
    Direction,
    MarketMetadata,
    MarketStatus,
    ObservationMode,
    ResolutionSource,
    TieBreakRule,
    VoidPolicy,
)


class TestPerformanceBenchmarks(unittest.TestCase):
    def test_250_bnb_markets_update_latency(self) -> None:
        now_s = time.time()
        oracle = ResolutionSource("Chainlink", "BNB/USD", "SPOT")
        markets = []
        streams = {}
        for i in range(250):
            mid = f"bnb-bench-{i}"
            strike = Decimal(str(500 + (i % 50) * 10))
            markets.append(
                MarketMetadata(
                    mid, "BNB", "predict.fun", f"{mid}-y", f"{mid}-n",
                    Decimal("0.01"), Decimal("0.01"), 200, MarketStatus.TRADABLE,
                    now_s + 3600.0, f"series-{i // 10}", f"ev-{i // 10}", oracle,
                    f"BNB >= {strike}", TieBreakRule.GTE_YES, VoidPolicy.REFUND_COST,
                    ConditionType.GREATER_OR_EQUAL, Direction.ABOVE,
                    ObservationMode.SPOT_AT_EXPIRY, 0.0, now_s + 3600.0, strike,
                    estimated_liquidity_usd=Decimal("500"),
                )
            )
            streams[mid] = [
                RawBookSnapshot(mid, now_s * 1000.0 + i, 1, [("0.48", "50")], [("0.50", "50")])
            ]

        s = Settings(max_queue_size=1024, worker_count=1)
        ledger = AuditLedger(":memory:")
        engine = NorthlineEngine(s, ReplayAdapter(markets, streams), ledger=ledger)
        import asyncio
        asyncio.run(engine.refresh_discovery(now_s=now_s))
        t0 = time.perf_counter()
        for mid, snaps in streams.items():
            engine.process_snapshot(snaps[0], now_ms=snaps[0].ts_ms + 5.0)
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        pct = engine.telemetry.update_latency_ms.percentiles()
        # Sanity regression bound across sandboxed CPU (generous p99 ceiling).
        self.assertLess(pct["p50"], 50.0, f"p50 too high: {pct}, total={elapsed_ms:.1f}ms")
        self.assertEqual(engine.registry.count(), 250)
        ledger.close()
