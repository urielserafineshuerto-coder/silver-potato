"""Background real-time WebSocket + arbitrage prover feed for sub-second dashboard updates.

Architecture:
- Runs a dedicated daemon asyncio event loop per live configuration.
- Performs initial REST discovery + order-book hydration, then streams full-snapshot
  WebSocket updates (`stream_snapshots`) into `NorthlineEngine.process_snapshot`,
  evaluating arbitrage proofs, ranking, paper fills, and audit-ledger events in real time.
- Exposes O(1) thread-safe `get_latest_snapshot()` so 100ms UI fragments read fresh state
  without burning REST API rate limits.
"""

from __future__ import annotations

import asyncio
from decimal import Decimal
import os
import threading
import time
from typing import Any

from .adapters.predict_fun import PredictFunReadOnlyAdapter, sanitize_api_key
from .backtest import HistoricalStore
from .dashboard_data import _empty_snapshot, build_dashboard_settings, build_dashboard_snapshot
from .engine import NorthlineEngine
from .ledger import AuditLedger


class LiveArbitrageFeed:
    """Thread-safe background WebSocket + periodic discovery runner for live arbitrage."""

    def __init__(
        self,
        api_key: str | None = None,
        rest_base_url: str | None = None,
        paper_capital_usd: float | Decimal | None = None,
        discovery_interval_s: float = 15.0,
    ) -> None:
        self._settings = build_dashboard_settings(
            sim_mode="Live Read-Only",
            rest_base_url=rest_base_url,
            paper_capital_usd=paper_capital_usd,
        )
        self._api_key = sanitize_api_key(
            api_key if api_key is not None else os.environ.get(self._settings.api_key_env, "")
        )
        self._discovery_interval_s = max(5.0, float(discovery_interval_s))
        self._lock = threading.Lock()
        self._stop_event = threading.Event()
        self._feed_version = 0
        self._ws_ticks = 0
        self._ws_connected = False
        self._ws_status = "Connecting…"

        is_testnet = "api-testnet.predict.fun" in self._settings.rest_base_url.lower()
        if not self._api_key and not is_testnet:
            self._latest = _empty_snapshot(
                self._settings,
                (
                    f"Missing {self._settings.api_key_env}. Enter a read-only API key in the sidebar "
                    "(session-only), switch Network to Testnet (no key required), or configure .streamlit/secrets.toml."
                ),
            )
            self._thread: threading.Thread | None = None
            return

        self._latest = _empty_snapshot(self._settings, "")
        self._latest["summary"]["ws_connected"] = False
        self._latest["summary"]["ws_ticks"] = 0
        self._latest["summary"]["ws_status"] = "Initializing live BNB feed…"
        self._latest["summary"]["feed_version"] = 0

        self._thread = threading.Thread(target=self._run_thread, daemon=True, name="northline-live-ws")
        self._thread.start()

    def get_latest_snapshot(self) -> dict[str, Any]:
        with self._lock:
            return self._latest

    def stop(self) -> None:
        self._stop_event.set()
        if self._thread is not None and self._thread.is_alive():
            self._thread.join(timeout=2.0)

    def _publish(self, engine: NorthlineEngine, ledger: AuditLedger) -> None:
        self._feed_version += 1
        snap = build_dashboard_snapshot(
            engine=engine,
            settings=self._settings,
            report=engine.status_report(),
            ledger=ledger,
            extra_summary={
                "ws_connected": self._ws_connected,
                "ws_ticks": self._ws_ticks,
                "ws_status": self._ws_status,
                "feed_version": self._feed_version,
            },
        )
        with self._lock:
            self._latest = snap

    def _run_thread(self) -> None:
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        try:
            loop.run_until_complete(self._async_main())
        finally:
            pending = asyncio.all_tasks(loop)
            for task in pending:
                task.cancel()
            if pending:
                loop.run_until_complete(asyncio.gather(*pending, return_exceptions=True))
            loop.close()

    async def _async_main(self) -> None:
        adapter = PredictFunReadOnlyAdapter(self._settings, api_key=self._api_key)
        with AuditLedger(":memory:") as ledger, HistoricalStore(":memory:") as history:
            engine = NorthlineEngine(
                settings=self._settings,
                adapter=adapter,
                ledger=ledger,
                history=history,
                seed=2026,
            )
            try:
                await engine.refresh_discovery(force=True, fetch_initial_books=True)
                self._ws_status = "Initial REST sync complete; starting WS…"
                self._publish(engine, ledger)
            except Exception as exc:
                err_snap = _empty_snapshot(self._settings, f"Live read-only fetch failed: {exc}")
                with self._lock:
                    self._latest = err_snap
                adapter.close()
                return

            async def _ws_loop() -> None:
                backoff_s = 1.0
                while not self._stop_event.is_set():
                    sub_ids = sorted(engine._subscribed_markets)
                    if not sub_ids:
                        self._ws_connected = False
                        self._ws_status = "No subscribed BNB markets; waiting for discovery"
                        await asyncio.sleep(1.0)
                        continue
                    try:
                        self._ws_connected = True
                        self._ws_status = f"Streaming WS ({len(sub_ids)} BNB markets)"
                        self._publish(engine, ledger)
                        last_pub = time.monotonic()
                        async for raw_snap in adapter.stream_snapshots(sub_ids):
                            if self._stop_event.is_set():
                                break
                            self._ws_ticks += 1
                            engine.process_snapshot(raw_snap, now_ms=time.time() * 1000.0)
                            now_m = time.monotonic()
                            if (now_m - last_pub) >= 0.05:
                                self._publish(engine, ledger)
                                last_pub = now_m
                            backoff_s = 1.0
                        self._publish(engine, ledger)
                        await asyncio.sleep(0.2)
                    except asyncio.CancelledError:
                        raise
                    except Exception as exc:
                        self._ws_connected = False
                        self._ws_status = f"WS reconnecting ({type(exc).__name__})"
                        self._publish(engine, ledger)
                        await asyncio.sleep(backoff_s)
                        backoff_s = min(15.0, backoff_s * 2.0)

            async def _discovery_loop() -> None:
                while not self._stop_event.is_set():
                    await asyncio.sleep(self._discovery_interval_s)
                    if self._stop_event.is_set():
                        break
                    try:
                        await engine.refresh_discovery(force=True, fetch_initial_books=True)
                        self._publish(engine, ledger)
                    except asyncio.CancelledError:
                        raise
                    except Exception:
                        pass

            ws_task = asyncio.create_task(_ws_loop())
            disc_task = asyncio.create_task(_discovery_loop())
            try:
                while not self._stop_event.is_set():
                    await asyncio.sleep(0.1)
            finally:
                ws_task.cancel()
                disc_task.cancel()
                await asyncio.gather(ws_task, disc_task, return_exceptions=True)
                adapter.close()
