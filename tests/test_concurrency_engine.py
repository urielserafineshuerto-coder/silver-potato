"""End-to-end async engine lifecycle, concurrency, and backpressure tests."""

from __future__ import annotations

import asyncio
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal

from northline.adapters.replay import ReplayAdapter, build_default_bnb_scenario_suite
from northline.config import Settings
from northline.engine import NorthlineEngine
from northline.ledger import AuditLedger
from northline.orderbook import OrderBookStore, build_snapshot_book


class TestConcurrencyAndEngine(unittest.TestCase):
    def test_concurrent_orderbook_readers_and_writers(self) -> None:
        store = OrderBookStore(max_staleness_ms=5000.0)
        now = time.time() * 1000.0

        def writer(wid: int) -> None:
            for i in range(1, 50):
                b, _ = build_snapshot_book(
                    f"bnb-{wid % 4}",
                    [("0.45", "10")], [("0.47", "10")],
                    Decimal("0.01"), Decimal("0.01"),
                    now + i, sequence=i,
                )
                if b:
                    store.replace_snapshot(b, now_ms=now + i + 1)

        def reader() -> int:
            seen = 0
            for _ in range(200):
                snap = store.snapshot_all()
                for b in snap.values():
                    assert b.yes_best_bid is not None and b.no_best_ask is not None
                    assert b.yes_best_bid.price + b.no_best_ask.price == Decimal("1")
                    seen += 1
            return seen

        with ThreadPoolExecutor(max_workers=6) as ex:
            futs = [ex.submit(writer, i) for i in range(4)] + [ex.submit(reader) for _ in range(2)]
            for f in futs:
                f.result()

    def test_end_to_end_automated_cycle(self) -> None:
        s = Settings(max_queue_size=128, worker_count=2, total_paper_capital_usd=Decimal("300"))
        markets, streams = build_default_bnb_scenario_suite()
        adapter = ReplayAdapter(markets, streams)
        ledger = AuditLedger(":memory:")
        engine = NorthlineEngine(s, adapter, ledger=ledger)
        report = asyncio.run(engine.run_once_cycle(simulate_no_faults=True))
        self.assertEqual(report["assets"], ["BNB"])
        self.assertTrue(report["paper_only"])
        self.assertEqual(report["markets_monitored"], 8)  # BTC decoy excluded!
        self.assertGreaterEqual(report["verified_relationships"], 3)
        self.assertGreaterEqual(report["paper_trades_executed"], 1)
        self.assertTrue(report["ledger_verify"]["ok"])
        ledger.close()

    def test_step11_and_step12_regressions_ranking_priority0_coalesce_and_breakers(self) -> None:
        from northline.adapters.base import RawBookSnapshot
        from northline.ranking import OpportunityLifecycleRecord, classify_and_score
        from northline.risk import RiskDecision
        from northline.strategies.base import OpportunityCandidate
        from northline.types import Classification, LifecycleState, Outcome, ReasonCode, Side, StrategyKind, ZERO

        # Step 11: Circuit breaker classifies as REJECT; capital limit classifies as WATCH.
        s = Settings(max_queue_size=1, worker_count=1, max_latency_p99_ms=5.0)
        markets, streams = build_default_bnb_scenario_suite()
        adapter = ReplayAdapter(markets, streams)
        ledger = AuditLedger(":memory:")
        engine = NorthlineEngine(s, adapter, ledger=ledger)
        asyncio.run(engine.refresh_discovery())

        # Fill queue of size 1 with a standard BOOK_SNAPSHOT, then enqueue Priority 0 INVALIDATE -> MUST NOT drop!
        rec = OpportunityLifecycleRecord("opp-test-p0", LifecycleState.ACTIVE, market_ids=("bnb-ge-750-1h", "bnb-ge-700-1h"))
        engine._active_opps[rec.opportunity_id] = rec
        engine._market_to_opps.setdefault("bnb-ge-750-1h", set()).add(rec.opportunity_id)
        engine._market_to_opps.setdefault("bnb-ge-700-1h", set()).add(rec.opportunity_id)

        snap1 = streams["bnb-ge-750-1h"][0]
        snap2 = RawBookSnapshot(snap1.market_id, snap1.ts_ms + 10.0, 2, [("0.41", "50")], [("0.43", "50")])
        self.assertTrue(engine.enqueue_event(2, "BOOK_SNAPSHOT", snap1.market_id, snap1))
        # Queue is now full -> second snapshot coalesces, Priority 0 invalidation overflows safely!
        self.assertFalse(engine.enqueue_event(2, "BOOK_SNAPSHOT", snap2.market_id, snap2))
        self.assertTrue(engine.enqueue_event(0, "INVALIDATE", "bnb-ge-750-1h", "HALTED"))

        async def _drain() -> None:
            w = asyncio.create_task(engine._worker(simulate_no_faults=True))
            await engine._queue.join()
            engine.stop()
            await w

        asyncio.run(_drain())
        self.assertEqual(engine._active_opps["opp-test-p0"].state, LifecycleState.INVALIDATED)
        # Orphaned reference removed from sibling market too!
        self.assertNotIn("opp-test-p0", engine._market_to_opps.get("bnb-ge-700-1h", set()))
        # Coalesced newer sequence 2 was applied!
        latest_book = engine.books.get_unchecked("bnb-ge-750-1h")
        assert latest_book is not None
        self.assertEqual(latest_book.sequence, 2)

        # Latency p99 circuit breaker trips when >= 20 samples exceed max_latency_p99_ms.
        for _ in range(25):
            engine.telemetry.update_latency_ms.record(50.0)
        engine._check_latency_breaker()
        cb = engine.risk.check_circuit_breakers()
        self.assertFalse(cb.approved)
        self.assertEqual(cb.reason, ReasonCode.CIRCUIT_BREAKER_LATENCY)

        # Step 11: Ranking checks (circuit breaker -> REJECT, negative freshness clamped <= 1.0).
        from northline.scenarios import ScenarioEvaluation
        fake_eval = ScenarioEvaluation(
            legs=(), scenario_profits=(("S1", Decimal("10"), Decimal("1")),),
            total_buy_cost=Decimal("9"), total_sell_proceeds=ZERO,
            total_embedded_fee_shares_value=ZERO, total_sell_fee_cash=ZERO,
            slippage_buffer=ZERO, safety_buffer=ZERO, required_capital=Decimal("9"),
            worst_scenario_id="S1", guaranteed_profit=Decimal("1"), best_profit=Decimal("1"),
            net_edge=Decimal("0.1"), net_edge_bps=Decimal("1000"),
            settlement_confidence=Decimal("1"), is_verified_arb=True,
        )
        cand = OpportunityCandidate(
            "opp-1", StrategyKind.IMPLICATION, "rel-1", ("a", "b"),
            (("b", Outcome.YES, Side.BUY), ("a", Outcome.NO, Side.BUY)),
            1000.0, Decimal("500"), True, fake_eval, Decimal("10"),
            Decimal("1"), -50.0, 3600.0, ReasonCode.OK_VERIFIED_ARB, "ok",
        )
        r_cb = classify_and_score(cand, s, RiskDecision(False, ReasonCode.CIRCUIT_BREAKER_LATENCY, "slow"))
        self.assertEqual(r_cb.classification, Classification.REJECT)
        r_cap = classify_and_score(cand, s, RiskDecision(False, ReasonCode.RISK_CONCURRENT_EXCEEDED, "cap"))
        self.assertEqual(r_cap.classification, Classification.WATCH)
        r_ok = classify_and_score(cand, s, RiskDecision(True))
        self.assertEqual(r_ok.classification, Classification.PAPER_TEST)
        self.assertEqual(Decimal(r_ok.score_breakdown["freshness_score"]), Decimal("1"))
        ledger.close()

    def test_run_once_cycle_cancels_workers_cleanly_on_cancellation(self) -> None:
        s = Settings(max_queue_size=16, worker_count=3)
        markets, streams = build_default_bnb_scenario_suite()
        with AuditLedger(":memory:") as ledger:
            engine = NorthlineEngine(s, ReplayAdapter(markets, streams), ledger=ledger)
            started = asyncio.Event()

            async def slow_worker(simulate_no_faults: bool = False) -> None:
                started.set()
                await asyncio.sleep(10.0)

            engine._worker = slow_worker  # type: ignore[method-assign]

            async def _run_and_cancel() -> None:
                task = asyncio.create_task(engine.run_once_cycle())
                await asyncio.wait_for(started.wait(), timeout=2.0)
                task.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await task
                await asyncio.sleep(0.01)
                current = asyncio.current_task()
                pending = [t for t in asyncio.all_tasks() if t is not current and not t.done()]
                self.assertEqual(pending, [])

            asyncio.run(_run_and_cancel())

    def test_worker_exception_does_not_stall_queue_and_records_metric(self) -> None:
        s = Settings(max_queue_size=16, worker_count=1)
        markets, streams = build_default_bnb_scenario_suite()
        with AuditLedger(":memory:") as ledger:
            engine = NorthlineEngine(s, ReplayAdapter(markets, streams), ledger=ledger)
            orig_process = engine.process_snapshot
            calls = 0

            def flaky_process(snap, now_ms=None, simulate_no_faults=False):
                nonlocal calls
                calls += 1
                if calls == 1:
                    raise RuntimeError("transient parse glitch")
                return orig_process(snap, now_ms=now_ms, simulate_no_faults=simulate_no_faults)

            engine.process_snapshot = flaky_process  # type: ignore[method-assign]
            report = asyncio.run(asyncio.wait_for(engine.run_once_cycle(simulate_no_faults=True), timeout=2.0))
            self.assertEqual(report["telemetry"]["counters"].get("worker_errors"), 1)
            self.assertGreater(calls, 1)

    def test_refresh_discovery_fetches_initial_books_concurrently(self) -> None:
        from northline.adapters.base import RawBookSnapshot

        markets, streams = build_default_bnb_scenario_suite()
        active_fetches = 0
        max_concurrent = 0

        class SlowBookAdapter(ReplayAdapter):
            async def fetch_orderbook_snapshot(self, market_id: str) -> RawBookSnapshot | None:
                nonlocal active_fetches, max_concurrent
                active_fetches += 1
                if active_fetches > max_concurrent:
                    max_concurrent = active_fetches
                await asyncio.sleep(0.03)
                active_fetches -= 1
                return await super().fetch_orderbook_snapshot(market_id)

        s = Settings(max_queue_size=64, worker_count=2)
        with AuditLedger(":memory:") as ledger:
            engine = NorthlineEngine(s, SlowBookAdapter(markets, streams), ledger=ledger)
            count = asyncio.run(engine.refresh_discovery(fetch_initial_books=True))
            self.assertEqual(count, 8)
            self.assertGreater(max_concurrent, 1)
