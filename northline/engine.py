"""Pure event-driven, priority-queued Northline 2.0 arbitrage engine (Section 12).

Architecture highlights:
- Cross-platform event loop: uses `uvloop` automatically on Linux/macOS, skips safely on Windows.
- Bounded priority queue with backpressure:
  * Priority 0: invalidation / delisting / expired market events (NEVER dropped).
  * Priority 1: book updates impacting high-edge or active markets.
  * Priority 2: standard book snapshots (superseded older snapshots for the same market coalesce!).
  * Priority 3: discovery refresh / telemetry ticks.
- Two-phase evaluation: microsecond TOB pre-filter -> full depth, fee, scenario, sizing & risk check.
- Automatic paper simulation + hash-chained SQLite audit ledger persistence.
- Circuit breakers for data quality error rate, latency p99 spikes, and paper drawdown.
"""

from __future__ import annotations

import asyncio
import collections
import itertools
import signal
import sys
import time
from dataclasses import asdict, dataclass, field
from decimal import Decimal
from typing import Deque, Dict, List, Optional, Set

from .adapters.base import RawBookSnapshot, VenueAdapter
from .backtest import HistoricalStore
from .config import Settings
from .discovery import MarketRegistry, PredictiveRateLimiter
from .ledger import AuditLedger
from .orderbook import OrderBookStore, build_snapshot_book
from .ranking import (
    OpportunityLifecycleRecord,
    RankedOpportunity,
    classify_and_score,
    rank_opportunities,
)
from .relationships import RelationshipEngine
from .risk import RiskManager
from .simulator import PaperSimulator, PaperTradeRecord
from .strategies import (
    ConsistencyIntegrityStrategy,
    CrossExpirationStrategy,
    ExhaustiveRebalancingStrategy,
    ImplicationArbitrageStrategy,
    OpportunityCandidate,
    RelatedMarketStrategy,
    StrategyContext,
    StrategyModule,
)
from .telemetry import TelemetryRegistry
from .types import Classification, LifecycleState, ReasonCode, Side, ZERO


def install_fast_event_loop() -> str:
    """Install uvloop on non-Windows platforms when available; safe fallback on Windows."""
    if sys.platform != "win32":
        try:
            import uvloop  # type: ignore[import-not-found]
            asyncio.set_event_loop_policy(uvloop.EventLoopPolicy())
            return "uvloop"
        except ImportError:
            pass
    return "asyncio"


@dataclass(order=True)
class EngineEvent:
    priority: int
    seq: int
    kind: str = field(compare=False)
    market_id: str = field(compare=False, default="")
    payload: object = field(compare=False, default=None)
    enqueued_ms: float = field(compare=False, default=0.0)


class NorthlineEngine:
    """Fully automated, BNB-only, paper-only arbitrage engine orchestrator."""

    def __init__(
        self,
        settings: Settings,
        adapter: VenueAdapter,
        ledger: AuditLedger | None = None,
        history: HistoricalStore | None = None,
        seed: int = 2026,
    ) -> None:
        self.settings = settings
        self.adapter = adapter
        self.limiter = getattr(adapter, 'rate_limiter', None) or PredictiveRateLimiter(settings.max_requests_per_minute, settings.throttle_threshold)
        self.registry = MarketRegistry(settings)
        self.books = OrderBookStore(
            max_staleness_ms=settings.max_staleness_ms,
            strict_crossed_check=settings.strict_crossed_check,
        )
        self.relationships = RelationshipEngine()
        self.risk = RiskManager(settings)
        self.simulator = PaperSimulator(settings, seed=seed)
        self.ledger = ledger or AuditLedger(settings.ledger_db_path)
        self.history = history
        self.telemetry = TelemetryRegistry()
        self.consistency = ConsistencyIntegrityStrategy()
        self.strategies: List[StrategyModule] = [
            ImplicationArbitrageStrategy(),
            ExhaustiveRebalancingStrategy(),
            RelatedMarketStrategy(),
            CrossExpirationStrategy(),
        ]

        self._queue: asyncio.PriorityQueue[EngineEvent] = asyncio.PriorityQueue(maxsize=settings.max_queue_size)
        self._priority0_overflow: Deque[EngineEvent] = collections.deque()
        self._coalesced_snapshots: Dict[str, RawBookSnapshot] = {}
        self._event_seq = itertools.count(1)
        self._stop_event = asyncio.Event()
        self._active_opps: Dict[str, OpportunityLifecycleRecord] = {}
        self._market_to_opps: Dict[str, Set[str]] = {}
        self._subscribed_markets: Set[str] = set()
        self._paper_trades: List[PaperTradeRecord] = []
        self._latest_ranked: List[RankedOpportunity] = []
        self._all_ranked: List[RankedOpportunity] = []
        self._pending_coalesce: Set[str] = set()
        self._high_edge_markets: Set[str] = set()

    def _next_seq(self) -> int:
        return next(self._event_seq)

    def enqueue_event(self, priority: int, kind: str, market_id: str = "", payload: object = None) -> bool:
        """Non-blocking enqueue with safe backpressure policy (Priority 0 invalidations NEVER drop)."""
        now_ms = time.time() * 1000.0
        ev = EngineEvent(priority=priority, seq=self._next_seq(), kind=kind, market_id=market_id, payload=payload, enqueued_ms=now_ms)
        if kind == "BOOK_SNAPSHOT" and self._queue.full():
            # Coalesce latest snapshot per market under saturation rather than losing fresh state.
            if self.settings.backpressure_drop_policy == "coalesce_stale" and isinstance(payload, RawBookSnapshot):
                prev = self._coalesced_snapshots.get(market_id)
                if prev is None or payload.sequence >= prev.sequence:
                    self._coalesced_snapshots[market_id] = payload
                    self._pending_coalesce.add(market_id)
            self.telemetry.inc("queue_backpressure_drops")
            return False
        try:
            self._queue.put_nowait(ev)
            self.telemetry.set_gauge("queue_depth", float(self._queue.qsize() + len(self._priority0_overflow)))
            return True
        except asyncio.QueueFull:
            if priority == 0:
                self._priority0_overflow.append(ev)
                self.telemetry.set_gauge("queue_depth", float(self._queue.qsize() + len(self._priority0_overflow)))
                return True
            self.telemetry.inc("queue_backpressure_drops")
            return False

    def subscribe_market(self, market_id: str, ts_ms: float) -> None:
        """Register an eligible BNB market as actively subscribed."""
        if market_id not in self._subscribed_markets:
            self._subscribed_markets.add(market_id)
            self.telemetry.inc("markets_subscribed")
            self.telemetry.set_gauge("subscribed_markets", float(len(self._subscribed_markets)))
            self.ledger.append_event("MARKET_SUBSCRIBED", {"market_id": market_id}, ts_ms)

    def unsubscribe_market(self, market_id: str, ts_ms: float, reason: str = "MARKET_REMOVED") -> None:
        """Instantly unsubscribe a market, cancel related opportunities, and clean all state."""
        was_sub = market_id in self._subscribed_markets
        self._subscribed_markets.discard(market_id)
        self.books.remove(market_id)
        self.relationships.remove_market(market_id)
        self._invalidate_market_opportunities(market_id, ts_ms, reason)
        self.telemetry.set_gauge("subscribed_markets", float(len(self._subscribed_markets)))
        if was_sub:
            self.telemetry.inc("markets_unsubscribed")
            self.ledger.append_event("MARKET_UNSUBSCRIBED", {"market_id": market_id, "reason": reason}, ts_ms)

    def sweep_expired_markets(self, now_s: float | None = None) -> list[str]:
        """Immediately evict and clean any registered markets that have crossed expiration_ts."""
        t_s = now_s if now_s is not None else time.time()
        expired = list(self.registry.sweep_expired(now_s=t_s))
        for mid in expired:
            self.telemetry.inc("markets_removed")
            self.telemetry.inc_reason(ReasonCode.MARKET_EXPIRED.value)
            self.unsubscribe_market(mid, t_s * 1000.0, "MARKET_EXPIRED")
            self.ledger.append_event("MARKET_REMOVED", {"market_id": mid, "reason": "MARKET_EXPIRED"}, t_s * 1000.0)
        if expired:
            self.telemetry.set_gauge("markets_monitored", float(self.registry.count()))
        return expired

    async def refresh_discovery(
        self,
        now_s: float | None = None,
        force: bool = False,
        fetch_initial_books: bool = False,
    ) -> int:
        """Discover BNB markets with caching, differential updates, dynamic sub/unsub & cleanup."""
        t_s = now_s if now_s is not None else time.time()
        self.sweep_expired_markets(now_s=t_s)

        if not force and self.registry.cache_valid(now_s=t_s):
            self.telemetry.inc("discovery_cache_hits")
            return self.registry.count()

        raw = await self.adapter.fetch_markets()
        self.telemetry.inc("markets_discovered_raw", len(raw))
        diff = self.registry.apply_listing(raw, now_s=t_s)

        for mid, reason, detail in diff.rejected:
            self.telemetry.inc_reason(reason.value)
            self.ledger.append_event("DISCOVERY_REJECT", {"market_id": mid, "reason": reason.value, "detail": detail}, t_s * 1000.0)

        for m in diff.added:
            self.telemetry.inc("markets_added")
            self.subscribe_market(m.market_id, t_s * 1000.0)
            self.relationships.upsert_market(m)
            self.ledger.append_event("MARKET_ADDED", {"market_id": m.market_id, "series": m.series_id, "fee_bps": m.fee_rate_bps}, t_s * 1000.0)
            if self.history is not None:
                self.history.record(t_s * 1000.0, "METADATA", m.market_id, {"event": "ADDED", "fee_bps": m.fee_rate_bps})

        if fetch_initial_books and diff.added:
            sem = asyncio.Semaphore(8)

            async def _fetch_book(mid: str) -> RawBookSnapshot | None:
                async with sem:
                    return await self.adapter.fetch_orderbook_snapshot(mid)

            fetched = await asyncio.gather(
                *(_fetch_book(m.market_id) for m in diff.added),
                return_exceptions=True,
            )
            for idx, res in enumerate(fetched):
                if isinstance(res, RawBookSnapshot):
                    self.process_snapshot(res, now_ms=t_s * 1000.0)
                elif isinstance(res, Exception):
                    self.telemetry.inc("worker_errors")
                    mid = diff.added[idx].market_id if idx < len(diff.added) else ""
                    self.ledger.append_event(
                        "BOOK_FETCH_ERROR",
                        {"market_id": mid, "error": str(res)[:300]},
                        t_s * 1000.0,
                    )

        for m in diff.updated:
            self.telemetry.inc("markets_updated")
            self.relationships.upsert_market(m)
            self._invalidate_market_opportunities(m.market_id, t_s * 1000.0, "METADATA_UPDATED")

        for mid in diff.removed:
            self.telemetry.inc("markets_removed")
            self.unsubscribe_market(mid, t_s * 1000.0, "MARKET_REMOVED")
            self.ledger.append_event("MARKET_REMOVED", {"market_id": mid}, t_s * 1000.0)

        self.telemetry.set_gauge("markets_monitored", float(self.registry.count()))
        return self.registry.count()

    def _invalidate_market_opportunities(self, market_id: str, now_ms: float, note: str) -> None:
        self._high_edge_markets.discard(market_id)
        opp_ids = list(self._market_to_opps.get(market_id, ()))
        for oid in opp_ids:
            rec = self._active_opps.get(oid)
            if rec is not None:
                if rec.state not in (LifecycleState.INVALIDATED, LifecycleState.EXPIRED, LifecycleState.SETTLED):
                    rec.transition(LifecycleState.INVALIDATED, now_ms, note)
                    self.telemetry.inc("opportunities_invalidated")
                for other_mid in rec.market_ids:
                    if other_mid != market_id and other_mid in self._market_to_opps:
                        self._market_to_opps[other_mid].discard(oid)
        self._market_to_opps.pop(market_id, None)

    def process_snapshot(
        self,
        snap: RawBookSnapshot,
        now_ms: float | None = None,
        simulate_no_faults: bool = False,
    ) -> List[RankedOpportunity]:
        """Synchronously process a single full YES-indexed snapshot through the 2-phase pipeline."""
        t0 = time.perf_counter()
        clock_ms = now_ms if now_ms is not None else snap.ts_ms
        meta = self.registry.get(snap.market_id, now_s=clock_ms / 1000.0)
        if meta is None:
            self.telemetry.inc("unknown_market_snapshots")
            return []

        book, val = build_snapshot_book(
            market_id=snap.market_id,
            raw_yes_bids=snap.yes_bids,
            raw_yes_asks=snap.yes_asks,
            price_tick=meta.price_tick,
            size_step=meta.size_step,
            ts_ms=snap.ts_ms,
            sequence=snap.sequence,
            received_ts_ms=clock_ms,
            settlements_pending=snap.settlements_pending,
            exclude_pending_settlement=self.settings.exclude_pending_settlement,
            strict_crossed_check=self.settings.strict_crossed_check,
        )
        if book is None or not val.valid:
            self.telemetry.inc("data_quality_errors")
            self.telemetry.inc_reason((val.reason or ReasonCode.DATA_INTEGRITY_ALERT).value)
            self._invalidate_market_opportunities(snap.market_id, clock_ms, f"BAD_BOOK:{val.detail}")
            self.ledger.append_event(
                "BOOK_REJECTED",
                {"market_id": snap.market_id, "reason": (val.reason or ReasonCode.DATA_INTEGRITY_ALERT).value, "detail": val.detail},
                clock_ms,
            )
            self._check_data_quality_breaker()
            return []

        store_res = self.books.replace_snapshot(book, now_ms=clock_ms)
        if not store_res.valid:
            self.telemetry.inc("stale_snapshots_rejected")
            self.telemetry.inc_reason((store_res.reason or ReasonCode.STALE_ORDERBOOK).value)
            self._invalidate_market_opportunities(snap.market_id, clock_ms, f"STALE:{store_res.detail}")
            return []

        if self.history is not None:
            self.history.record(
                snap.ts_ms,
                "BOOK_SNAPSHOT",
                snap.market_id,
                {"sequence": snap.sequence, "bids": len(book.yes_bids), "asks": len(book.yes_asks), "pending": str(book.pending_settlement_total)},
            )

        # Build read-only snapshot context.
        markets_map = self.registry.snapshot_all()
        books_map = self.books.snapshot_all()
        per_mkt_rem = {mid: self.risk.remaining_capital_for_market(mid) for mid in markets_map}
        ctx = StrategyContext(
            settings=self.settings,
            markets=markets_map,
            books=books_map,
            per_market_remaining_usd=per_mkt_rem,
            available_capital_usd=self.risk.portfolio.cash_available,
            now_ms=clock_ms,
        )

        # Strategy E: Single-market integrity audit.
        alerts = self.consistency.check_market(book, ctx)
        for alert in alerts:
            self.telemetry.inc("integrity_alerts")
            self.telemetry.inc_reason(alert.reason.value)
            self.ledger.append_event("INTEGRITY_ALERT", {"market_id": alert.market_id, "reason": alert.reason.value, "detail": alert.detail}, clock_ms)

        # Strategies A–D: Two-phase evaluation on relationships touching this market.
        rels = self.relationships.relationships_for_market(snap.market_id)
        ranked: List[RankedOpportunity] = []
        for rel in rels:
            for strat in self.strategies:
                self.telemetry.inc("prefilter_runs")
                if not strat.fast_prefilter(rel, ctx):
                    continue
                self.telemetry.inc("full_validation_runs")
                cands = strat.full_validate(rel, ctx)
                for cand in cands:
                    ranked_item = self._handle_candidate(cand, markets_map, books_map, clock_ms, simulate_no_faults)
                    ranked.append(ranked_item)

        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        self.telemetry.update_latency_ms.record(elapsed_ms)
        self.telemetry.inc("snapshots_processed")
        self._check_latency_breaker()
        if ranked:
            self.telemetry.detection_latency_ms.record(elapsed_ms)
            ordered_ranked = rank_opportunities(ranked)
            self._latest_ranked = ordered_ranked
            self._all_ranked.extend(ordered_ranked)
        self._update_portfolio_gauges()
        return rank_opportunities(ranked)

    def _handle_candidate(
        self,
        cand: OpportunityCandidate,
        markets_map: Dict[str, object],
        books_map: Dict[str, object],
        now_ms: float,
        simulate_no_faults: bool,
    ) -> RankedOpportunity:
        lc = OpportunityLifecycleRecord(cand.opportunity_id, LifecycleState.DETECTED, market_ids=cand.market_ids)
        if cand.is_verified_arb and cand.evaluation is not None:
            lc.transition(LifecycleState.VALIDATED, now_ms, "Verified arb math")
            lc.transition(LifecycleState.SIZED, now_ms, f"size={cand.selected_size}")
            per_mkt_cap: Dict[str, Decimal] = {}
            per_series_cap: Dict[str, Decimal] = {}
            for leg in cand.evaluation.legs:
                c = leg.walk.net_collateral if leg.side == Side.BUY else max(ZERO, leg.walk.filled_quantity - leg.walk.net_collateral)
                per_mkt_cap[leg.market_id] = per_mkt_cap.get(leg.market_id, ZERO) + c
                m = markets_map.get(leg.market_id)
                if m is not None:
                    sid = m.series_id  # type: ignore[attr-defined]
                    per_series_cap[sid] = per_series_cap.get(sid, ZERO) + c
            risk_dec = self.risk.evaluate_trade(
                required_capital=cand.evaluation.required_capital,
                per_market_capital=per_mkt_cap,
                per_series_capital=per_series_cap,
            )
            ranked_item = classify_and_score(cand, self.settings, risk_dec)
            if ranked_item.classification == Classification.PAPER_TEST and risk_dec.approved:
                trade = self.simulator.simulate_opportunity(
                    cand, books_map, markets_map, now_ms, force_deterministic_no_faults=simulate_no_faults  # type: ignore[arg-type]
                )
                self._paper_trades.append(trade)
                # Reserve ACTUAL filled per-market / per-series capital (exact under partial/failed legs).
                actual_mkt_cap: Dict[str, Decimal] = {}
                actual_series_cap: Dict[str, Decimal] = {}
                for lf in trade.legs:
                    if lf.filled_qty <= ZERO:
                        continue
                    c = lf.net_collateral if lf.side == Side.BUY else max(ZERO, lf.filled_qty - lf.net_collateral)
                    actual_mkt_cap[lf.market_id] = actual_mkt_cap.get(lf.market_id, ZERO) + c
                    m = markets_map.get(lf.market_id)
                    if m is not None:
                        sid = m.series_id  # type: ignore[attr-defined]
                        actual_series_cap[sid] = actual_series_cap.get(sid, ZERO) + c
                if trade.capital_locked > ZERO or trade.unhedged_exposure > ZERO:
                    self.risk.reserve_position(
                        required_capital=trade.capital_locked,
                        per_market_capital=actual_mkt_cap,
                        per_series_capital=actual_series_cap,
                        unhedged_amount=trade.unhedged_exposure,
                    )
                lc.transition(LifecycleState.PAPER_SIMULATED, now_ms, trade.trade_id)
                lc.transition(LifecycleState.ACTIVE, now_ms, "Locked until settlement")
                self._high_edge_markets.update(cand.market_ids)
                if trade.partial_fill_occurred:
                    self.telemetry.inc("partial_fills")
                if trade.failed_leg_occurred:
                    self.telemetry.inc("failed_legs")
                self.telemetry.inc("paper_fills")
                self.ledger.append_event(
                    "PAPER_TRADE",
                    {
                        "trade_id": trade.trade_id,
                        "opportunity_id": cand.opportunity_id,
                        "strategy": trade.strategy,
                        "capital_locked": str(trade.capital_locked),
                        "expected_pnl": str(trade.expected_guaranteed_pnl),
                        "simulated_pnl": str(trade.simulated_pnl),
                        "unhedged": str(trade.unhedged_exposure),
                        "partial": trade.partial_fill_occurred,
                        "failed": trade.failed_leg_occurred,
                        "reason": trade.reason_code.value,
                    },
                    now_ms,
                )
        else:
            ranked_item = classify_and_score(cand, self.settings, None)
            lc.transition(LifecycleState.INVALIDATED, now_ms, ranked_item.reason_code.value)

        lc.classification = ranked_item.classification
        lc.reason_code = ranked_item.reason_code
        self._active_opps[cand.opportunity_id] = lc
        for mid in cand.market_ids:
            self._market_to_opps.setdefault(mid, set()).add(cand.opportunity_id)
        self.telemetry.inc_classification(ranked_item.classification.value)
        self.telemetry.inc_reason(ranked_item.reason_code.value)
        return ranked_item

    def _check_data_quality_breaker(self) -> None:
        errs = self.telemetry.counters.get("data_quality_errors", 0)
        ok = self.telemetry.counters.get("snapshots_processed", 0)
        total = errs + ok
        if total >= 20 and (errs / total) > self.settings.max_data_quality_error_rate:
            self.risk.trip_breaker(ReasonCode.CIRCUIT_BREAKER_DATA_QUALITY)

    def _check_latency_breaker(self) -> None:
        pct = self.telemetry.update_latency_ms.percentiles()
        if pct["count"] >= 20 and pct["p99"] > self.settings.max_latency_p99_ms:
            self.risk.trip_breaker(ReasonCode.CIRCUIT_BREAKER_LATENCY)

    def _update_portfolio_gauges(self) -> None:
        p = self.risk.portfolio
        self.telemetry.set_gauge("paper_cash_usd", float(p.cash_available))
        self.telemetry.set_gauge("paper_locked_usd", float(p.locked_capital))
        self.telemetry.set_gauge("paper_realized_pnl_usd", float(p.realized_pnl))
        self.telemetry.set_gauge("capital_utilization", float(p.capital_utilization))
        self.telemetry.set_gauge("max_unhedged_usd", float(p.max_unhedged_exposure_seen))
        self.telemetry.set_gauge("rate_limit_utilization", self.limiter.utilization())

    def _drain_priority0_overflow(self) -> None:
        while self._priority0_overflow:
            ev = self._priority0_overflow.popleft()
            if ev.kind == "INVALIDATE":
                self._invalidate_market_opportunities(ev.market_id, time.time() * 1000.0, str(ev.payload))

    def _drain_coalesced_snapshots(self, simulate_no_faults: bool = False) -> None:
        while self._pending_coalesce:
            mid = self._pending_coalesce.pop()
            snap = self._coalesced_snapshots.pop(mid, None)
            if snap is not None:
                self.process_snapshot(snap, simulate_no_faults=simulate_no_faults)

    async def _worker(self, simulate_no_faults: bool = False) -> None:
        while not self._stop_event.is_set() or not self._queue.empty() or self._priority0_overflow or self._pending_coalesce:
            self._drain_priority0_overflow()
            try:
                ev = await asyncio.wait_for(self._queue.get(), timeout=0.05)
            except asyncio.TimeoutError:
                self._drain_coalesced_snapshots(simulate_no_faults=simulate_no_faults)
                continue
            try:
                self._drain_priority0_overflow()
                if ev.kind == "INVALIDATE":
                    self._invalidate_market_opportunities(ev.market_id, time.time() * 1000.0, str(ev.payload))
                elif ev.kind == "BOOK_SNAPSHOT" and isinstance(ev.payload, RawBookSnapshot):
                    snap = ev.payload
                    if ev.market_id in self._pending_coalesce:
                        latest = self._coalesced_snapshots.get(ev.market_id)
                        if latest is not None and latest.sequence >= snap.sequence:
                            snap = latest
                            self._coalesced_snapshots.pop(ev.market_id, None)
                            self._pending_coalesce.discard(ev.market_id)
                    self.process_snapshot(snap, simulate_no_faults=simulate_no_faults)
            except Exception:
                self.telemetry.inc("worker_errors")
            finally:
                self._queue.task_done()
                self.telemetry.set_gauge("queue_depth", float(self._queue.qsize() + len(self._priority0_overflow)))
        self._drain_priority0_overflow()
        self._drain_coalesced_snapshots(simulate_no_faults=simulate_no_faults)

    async def run_once_cycle(self, simulate_no_faults: bool = True) -> dict:
        """Run one complete automated discovery -> stream -> validate -> simulate cycle."""
        self._stop_event.clear()
        await self.refresh_discovery()
        mids = list(self.registry.snapshot_all().keys())
        async for snap in self.adapter.stream_snapshots(mids):
            prio = 1 if snap.market_id in self._high_edge_markets else 2
            self.enqueue_event(prio, "BOOK_SNAPSHOT", snap.market_id, snap)
        workers = [
            asyncio.create_task(self._worker(simulate_no_faults=simulate_no_faults))
            for _ in range(max(1, self.settings.worker_count))
        ]
        try:
            await self._queue.join()
            self._stop_event.set()
            await asyncio.gather(*workers)
        except BaseException:
            self._stop_event.set()
            for w in workers:
                if not w.done():
                    w.cancel()
            await asyncio.gather(*workers, return_exceptions=True)
            raise
        return self.status_report()

    def stop(self) -> None:
        self._stop_event.set()

    def install_signal_handlers(self) -> None:
        """Windows-safe SIGINT/SIGTERM graceful shutdown registration."""
        def _handler(signum, frame):
            self.stop()
        for sig_name in ("SIGINT", "SIGTERM"):
            sig = getattr(signal, sig_name, None)
            if sig is not None:
                try:
                    signal.signal(sig, _handler)
                except (ValueError, OSError):
                    pass

    @property
    def paper_trades(self) -> List[PaperTradeRecord]:
        return list(self._paper_trades)

    @property
    def latest_ranked(self) -> List[RankedOpportunity]:
        return list(self._latest_ranked)

    @property
    def all_ranked(self) -> List[RankedOpportunity]:
        return rank_opportunities(list(self._all_ranked))

    def status_report(self) -> dict:
        return {
            "venue": self.settings.allowed_venue,
            "assets": list(self.settings.assets),
            "paper_only": self.settings.paper_only,
            "markets_monitored": self.registry.count(),
            "verified_relationships": len(self.relationships.all_verified()),
            "rejected_relationships": len(self.relationships.all_rejected()),
            "paper_trades_executed": len(self._paper_trades),
            "ledger_verify": asdict(self.ledger.verify()),
            "telemetry": self.telemetry.snapshot(),
        }
