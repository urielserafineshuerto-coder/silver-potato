"""Read-only offline & live-read-only presentation helper for the Northline 2.0 dashboard.

All financial math, order-book walks, fee deductions, scenario payoffs, and risk reservations
execute inside `NorthlineEngine` using exact `decimal.Decimal` arithmetic. Conversion to
pandas DataFrames happens exclusively at the presentation boundary for charting and tables.
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone
from decimal import Decimal
import json
import os
from typing import Any

import pandas as pd

from .adapters.predict_fun import PredictFunReadOnlyAdapter, sanitize_api_key
from .adapters.replay import ReplayAdapter, build_default_bnb_scenario_suite
from .backtest import HistoricalStore
from .config import load_settings
from .engine import NorthlineEngine
from .ledger import AuditLedger
from .types import Outcome, Side, ZERO


STRATEGY_OPTIONS = [
    "A_IMPLICATION",
    "B_EXHAUSTIVE",
    "C_RELATED_MARKET",
    "D_CROSS_EXPIRATION",
]

CLASSIFICATION_OPTIONS = [
    "PAPER_TEST",
    "WATCH",
    "INVESTIGATE",
    "REJECT",
]


def _empty_trades_df() -> pd.DataFrame:
    return pd.DataFrame(
        {
            "trade_id": pd.Series(dtype="string"),
            "strategy": pd.Series(dtype="string"),
            "strategy_tags": pd.Series(dtype="object"),
            "status_tags": pd.Series(dtype="object"),
            "capital_locked": pd.Series(dtype="float"),
            "expected_pnl": pd.Series(dtype="float"),
            "simulated_pnl": pd.Series(dtype="float"),
            "unhedged_usd": pd.Series(dtype="float"),
            "legs_count": pd.Series(dtype="int64"),
            "legs_summary": pd.Series(dtype="string"),
            "inspect": pd.Series(dtype="string"),
        }
    )


def _empty_candidates_df() -> pd.DataFrame:
    return pd.DataFrame(
        {
            "opportunity_id": pd.Series(dtype="string"),
            "strategy": pd.Series(dtype="string"),
            "classification": pd.Series(dtype="string"),
            "classification_tags": pd.Series(dtype="object"),
            "reason_tags": pd.Series(dtype="object"),
            "guaranteed_profit": pd.Series(dtype="float"),
            "net_edge_bps": pd.Series(dtype="float"),
            "selected_size": pd.Series(dtype="float"),
            "score": pd.Series(dtype="float"),
            "markets": pd.Series(dtype="string"),
            "detail": pd.Series(dtype="string"),
        }
    )


def _empty_snapshot(settings: Any, error_msg: str) -> dict[str, Any]:
    now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")
    return {
        "summary": {
            "venue": settings.allowed_venue,
            "assets": list(settings.assets),
            "paper_only": settings.paper_only,
            "mode": settings.mode,
            "fetched_at_utc": now_iso,
            "markets_monitored": 0,
            "verified_relationships": 0,
            "rejected_relationships": 0,
            "paper_trades_executed": 0,
            "candidates_evaluated": 0,
            "ledger_ok": True,
            "ledger_events": 0,
            "total_expected_pnl_str": "$0.0000",
            "total_simulated_pnl_str": "$0.0000",
            "pnl_drift_delta": 0.0,
            "locked_capital_str": "$0.00",
            "cash_available_str": f"${settings.total_paper_capital_usd:.2f}",
            "utilization_pct_str": "0.0% utilized",
            "total_unhedged_str": "$0.00",
            "partial_fills": 0,
            "failed_legs": 0,
            "raw_markets_discovered": 0,
            "books_loaded": 0,
            "error": error_msg,
        },
        "risk": {
            "initial_capital": float(settings.total_paper_capital_usd),
            "cash_available": float(settings.total_paper_capital_usd),
            "locked_capital": 0.0,
            "utilization_pct": 0.0,
            "drawdown_pct": 0.0,
            "max_concurrent_usd": float(settings.max_concurrent_exposure_usd),
            "max_opportunity_usd": float(settings.max_capital_per_opportunity_usd),
            "max_market_usd": float(settings.max_capital_per_market_usd),
            "max_unhedged_usd": float(settings.max_unhedged_exposure_usd),
            "daily_loss_limit_usd": float(settings.daily_loss_limit_usd),
            "max_drawdown_pct": float(settings.max_drawdown_pct * Decimal("100")),
            "breaker_tripped": False,
            "breaker_reason": "OK",
        },
        "trades_df": _empty_trades_df(),
        "trade_details": {},
        "candidates_df": _empty_candidates_df(),
        "markets_df": pd.DataFrame(),
        "orderbook_ladders": {},
        "live_books": {},
        "relationships_df": pd.DataFrame(),
        "rejected_relationships_df": pd.DataFrame(),
        "exposure_df": pd.DataFrame(),
        "breakers_df": pd.DataFrame(),
        "ledger_df": pd.DataFrame(),
    }


def build_dashboard_settings(
    sim_mode: str = "Deterministic",
    rest_base_url: str | None = None,
    paper_capital_usd: float | Decimal | None = None,
) -> Any:
    """Build validated Settings for the requested dashboard mode and bankroll."""
    is_live = sim_mode == "Live Read-Only"
    overrides: dict[str, Any] = {"mode": "live_read_only" if is_live else "replay"}
    if is_live:
        # Predict.fun /v1/markets omits inline liquidityUsd (liquidity lives on orderbooks/stats).
        overrides["min_market_liquidity_usd"] = Decimal("0")
    if rest_base_url and rest_base_url.strip():
        clean_url = rest_base_url.strip()
        overrides["rest_base_url"] = clean_url
        if "api-testnet.predict.fun" in clean_url.lower():
            overrides["ws_url"] = "wss://ws-testnet.predict.fun/ws"
    if paper_capital_usd is not None:
        bankroll = Decimal(str(paper_capital_usd))
        overrides["total_paper_capital_usd"] = bankroll
        if bankroll < Decimal("100.00"):
            overrides["max_capital_per_opportunity_usd"] = bankroll
        if bankroll < Decimal("250.00"):
            overrides["max_concurrent_exposure_usd"] = (bankroll * Decimal("0.85")).quantize(Decimal("0.01"))
        else:
            overrides["max_concurrent_exposure_usd"] = (bankroll * Decimal("0.8333")).quantize(Decimal("0.01"))
    return load_settings(**overrides)


def run_dashboard_simulation(
    sim_mode: str = "Deterministic",
    seed: int = 42,
    api_key: str | None = None,
    rest_base_url: str | None = None,
    paper_capital_usd: float | Decimal | None = None,
) -> dict[str, Any]:
    """Run one BNB-only paper cycle (offline replay or live read-only Predict.fun)."""
    is_live = sim_mode == "Live Read-Only"
    simulate_no_faults = sim_mode == "Deterministic"
    settings = build_dashboard_settings(
        sim_mode=sim_mode,
        rest_base_url=rest_base_url,
        paper_capital_usd=paper_capital_usd,
    )

    if is_live:
        resolved_key = sanitize_api_key(
            api_key if api_key is not None else os.environ.get(settings.api_key_env, "")
        )
        is_testnet = "api-testnet.predict.fun" in settings.rest_base_url.lower()
        if not resolved_key and not is_testnet:
            return _empty_snapshot(
                settings,
                (
                    f"Missing {settings.api_key_env}. Enter a read-only API key in the sidebar "
                    "(session-only), switch Network to Testnet (no key required), or configure .streamlit/secrets.toml."
                ),
            )
        adapter: Any = PredictFunReadOnlyAdapter(settings, api_key=resolved_key)
    else:
        markets, streams = build_default_bnb_scenario_suite()
        adapter = ReplayAdapter(markets, streams)

    with AuditLedger(":memory:") as ledger, HistoricalStore(":memory:") as history:
        engine = NorthlineEngine(
            settings=settings,
            adapter=adapter,
            ledger=ledger,
            history=history,
            seed=2026 if simulate_no_faults else seed,
        )
        try:
            if is_live:
                asyncio.run(engine.refresh_discovery(force=True, fetch_initial_books=True))
                report = engine.status_report()
            else:
                report = asyncio.run(engine.run_once_cycle(simulate_no_faults=simulate_no_faults))
        except Exception as exc:
            return _empty_snapshot(settings, f"Live read-only fetch failed: {exc}")
        finally:
            if is_live and hasattr(adapter, "close"):
                adapter.close()

        return build_dashboard_snapshot(engine=engine, settings=settings, report=report, ledger=ledger)


def build_dashboard_snapshot(
    engine: NorthlineEngine,
    settings: Any,
    report: dict[str, Any],
    ledger: AuditLedger,
    extra_summary: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Serialize live engine state into immutable presentation DataFrames & summary dicts."""
    if True:
        now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S.%f")[:-3] + " UTC"
        ledger_events = ledger.list_events(limit=500)
        trades = engine.paper_trades
        all_ranked = engine.all_ranked
        opp_by_id = {r.opportunity.opportunity_id: r for r in all_ranked}

        total_exp_pnl = sum((t.expected_guaranteed_pnl for t in trades), ZERO)
        total_sim_pnl = sum((t.simulated_pnl for t in trades), ZERO)
        total_unhedged = sum((t.unhedged_exposure for t in trades), ZERO)
        p = engine.risk.portfolio

        trade_rows: list[dict[str, Any]] = []
        trade_details: dict[str, dict[str, Any]] = {}
        for t in trades:
            legs_summary = " · ".join(
                f"{lf.side.value} {lf.filled_qty} {lf.outcome.value}@{(lf.avg_fill_price or ZERO):.2f} ({lf.market_id}, net={lf.net_shares})"
                for lf in t.legs
            )
            trade_rows.append(
                {
                    "trade_id": str(t.trade_id),
                    "strategy": str(t.strategy),
                    "strategy_tags": [str(t.strategy)],
                    "status_tags": [str(t.reason_code.value)],
                    "capital_locked": float(t.capital_locked),
                    "expected_pnl": float(t.expected_guaranteed_pnl),
                    "simulated_pnl": float(t.simulated_pnl),
                    "unhedged_usd": float(t.unhedged_exposure),
                    "legs_count": len(t.legs),
                    "legs_summary": legs_summary,
                    "inspect": ":material/visibility: Inspect",
                }
            )

            leg_detail_rows = [
                {
                    "market_id": lf.market_id,
                    "side": lf.side.value,
                    "outcome": lf.outcome.value,
                    "requested_qty": float(lf.requested_qty),
                    "filled_qty": float(lf.filled_qty),
                    "avg_price": float(lf.avg_fill_price or ZERO),
                    "net_shares": float(lf.net_shares),
                    "net_collateral": float(lf.net_collateral),
                    "fee_usd": float(lf.fee_value_usd),
                    "latency_ms": float(lf.latency_ms),
                    "status": lf.status,
                }
                for lf in t.legs
            ]

            scenario_rows: list[dict[str, Any]] = []
            proof_text = t.detail
            ranked_match = opp_by_id.get(t.opportunity_id)
            if ranked_match is not None:
                proof_text = ranked_match.opportunity.detail
                ev = ranked_match.opportunity.evaluation
                if ev is not None:
                    for sid, payout, net_prof in ev.scenario_profits:
                        scenario_rows.append(
                            {
                                "scenario": sid,
                                "payout_usd": float(payout),
                                "net_profit_usd": float(net_prof),
                                "is_worst_case": sid == ev.worst_scenario_id,
                            }
                        )

            trade_details[str(t.trade_id)] = {
                "trade_id": str(t.trade_id),
                "opportunity_id": t.opportunity_id,
                "strategy": str(t.strategy),
                "reason": t.reason_code.value,
                "proof": proof_text,
                "capital_locked": float(t.capital_locked),
                "expected_pnl": float(t.expected_guaranteed_pnl),
                "simulated_pnl": float(t.simulated_pnl),
                "unhedged_usd": float(t.unhedged_exposure),
                "legs": leg_detail_rows,
                "scenarios": scenario_rows,
            }

        trades_df = pd.DataFrame(trade_rows) if trade_rows else _empty_trades_df()

        cand_rows: list[dict[str, Any]] = []
        for r in all_ranked:
            ev = r.opportunity.evaluation
            cand_rows.append(
                {
                    "opportunity_id": r.opportunity.opportunity_id,
                    "strategy": r.opportunity.strategy.value,
                    "classification": r.classification.value,
                    "classification_tags": [r.classification.value],
                    "reason_tags": [r.reason_code.value],
                    "guaranteed_profit": float(ev.guaranteed_profit) if ev else 0.0,
                    "net_edge_bps": float(ev.net_edge_bps) if ev else 0.0,
                    "selected_size": float(r.opportunity.selected_size),
                    "score": float(r.score),
                    "markets": ", ".join(r.opportunity.market_ids),
                    "detail": r.detail,
                }
            )
        candidates_df = pd.DataFrame(cand_rows) if cand_rows else _empty_candidates_df()

        market_rows: list[dict[str, Any]] = []
        orderbook_ladders: dict[str, pd.DataFrame] = {}
        live_books: dict[str, dict[str, Any]] = {}
        books_map = engine.books.snapshot_all()
        for mid, meta in sorted(engine.registry.snapshot_all().items()):
            book = books_map.get(mid)
            yb_lvl = book.yes_best_bid if book else None
            ya_lvl = book.yes_best_ask if book else None
            nb_lvl = book.no_best_bid if book else None
            na_lvl = book.no_best_ask if book else None

            yb = float(yb_lvl.price) if yb_lvl else 0.0
            yb_qty = float(book.level_qty(yb_lvl)) if (book and yb_lvl) else 0.0
            ya = float(ya_lvl.price) if ya_lvl else 0.0
            ya_qty = float(book.level_qty(ya_lvl)) if (book and ya_lvl) else 0.0
            nb = float(nb_lvl.price) if nb_lvl else 0.0
            nb_qty = float(book.level_qty(nb_lvl)) if (book and nb_lvl) else 0.0
            na = float(na_lvl.price) if na_lvl else 0.0
            na_qty = float(book.level_qty(na_lvl)) if (book and na_lvl) else 0.0
            spread_bps = (
                float((ya_lvl.price - yb_lvl.price) * Decimal("10000"))
                if (ya_lvl and yb_lvl)
                else 0.0
            )
            depth_usd = float(book.executable_notional_usd()) if book else 0.0
            display_title = (meta.title or meta.settlement_rules or mid).strip()

            market_rows.append(
                {
                    "market_id": mid,
                    "title": display_title,
                    "underlying": meta.underlying,
                    "series_id": meta.series_id,
                    "fee_bps": int(meta.fee_rate_bps),
                    "yes_bid": yb,
                    "yes_bid_qty": yb_qty,
                    "yes_ask": ya,
                    "yes_ask_qty": ya_qty,
                    "no_bid": nb,
                    "no_bid_qty": nb_qty,
                    "no_ask": na,
                    "no_ask_qty": na_qty,
                    "spread_bps": spread_bps,
                    "pending_shares": float(book.pending_settlement_total) if book else 0.0,
                    "sequence": int(book.sequence) if book else 0,
                    "executable_depth_usd": depth_usd,
                }
            )
            ladder_rows: list[dict[str, Any]] = []
            yes_table_rows: list[dict[str, Any]] = []
            no_table_rows: list[dict[str, Any]] = []
            if book is not None:
                # Build YES order book table (asks descending toward spread, then bids descending)
                ask_levels_exec = list(book.iter_executable_levels(Outcome.YES, Side.BUY))
                cum_yes_ask = ZERO
                yes_ask_rows_asc: list[dict[str, Any]] = []
                raw_ask_pending = {lvl.price: lvl.pending_quantity for lvl in book.yes_asks}
                for lvl in ask_levels_exec:
                    cum_yes_ask += lvl.quantity
                    yes_ask_rows_asc.append(
                        {
                            "side_tags": ["YES ASK"],
                            "price": float(lvl.price),
                            "shares": float(lvl.quantity),
                            "pending_excluded": float(raw_ask_pending.get(lvl.price, ZERO)),
                            "cum_shares": float(cum_yes_ask),
                            "notional_usd": float(lvl.price * lvl.quantity),
                        }
                    )
                for row in reversed(yes_ask_rows_asc):
                    yes_table_rows.append(row)

                cum_yes_bid = ZERO
                raw_bid_pending = {lvl.price: lvl.pending_quantity for lvl in book.yes_bids}
                for lvl in book.iter_executable_levels(Outcome.YES, Side.SELL):
                    cum_yes_bid += lvl.quantity
                    yes_table_rows.append(
                        {
                            "side_tags": ["YES BID"],
                            "price": float(lvl.price),
                            "shares": float(lvl.quantity),
                            "pending_excluded": float(raw_bid_pending.get(lvl.price, ZERO)),
                            "cum_shares": float(cum_yes_bid),
                            "notional_usd": float(lvl.price * lvl.quantity),
                        }
                    )
                    ladder_rows.append(
                        {
                            "level": f"YES bid ${lvl.price:.2f}",
                            "side": "YES bid",
                            "price": float(lvl.price),
                            "shares": float(lvl.quantity),
                            "notional_usd": float(lvl.price * lvl.quantity),
                        }
                    )
                for lvl in ask_levels_exec:
                    ladder_rows.append(
                        {
                            "level": f"YES ask ${lvl.price:.2f}",
                            "side": "YES ask",
                            "price": float(lvl.price),
                            "shares": float(lvl.quantity),
                            "notional_usd": float(lvl.price * lvl.quantity),
                        }
                    )

                # Build Derived NO complement book (`1 - YES`)
                no_ask_exec = list(book.iter_executable_levels(Outcome.NO, Side.BUY))
                cum_no_ask = ZERO
                no_ask_rows_asc: list[dict[str, Any]] = []
                for lvl in no_ask_exec:
                    cum_no_ask += lvl.quantity
                    no_ask_rows_asc.append(
                        {
                            "side_tags": ["NO ASK"],
                            "price": float(lvl.price),
                            "shares": float(lvl.quantity),
                            "cum_shares": float(cum_no_ask),
                            "notional_usd": float(lvl.price * lvl.quantity),
                        }
                    )
                    ladder_rows.append(
                        {
                            "level": f"NO ask ${lvl.price:.2f}",
                            "side": "Derived NO ask",
                            "price": float(lvl.price),
                            "shares": float(lvl.quantity),
                            "notional_usd": float(lvl.price * lvl.quantity),
                        }
                    )
                for row in reversed(no_ask_rows_asc):
                    no_table_rows.append(row)

                cum_no_bid = ZERO
                for lvl in book.iter_executable_levels(Outcome.NO, Side.SELL):
                    cum_no_bid += lvl.quantity
                    no_table_rows.append(
                        {
                            "side_tags": ["NO BID"],
                            "price": float(lvl.price),
                            "shares": float(lvl.quantity),
                            "cum_shares": float(cum_no_bid),
                            "notional_usd": float(lvl.price * lvl.quantity),
                        }
                    )

            orderbook_ladders[mid] = pd.DataFrame(ladder_rows)
            live_books[mid] = {
                "market_id": mid,
                "title": display_title,
                "series_id": meta.series_id,
                "fee_bps": int(meta.fee_rate_bps),
                "min_order_size": float(meta.min_order_size),
                "book": book,
                "yes_book_df": pd.DataFrame(
                    yes_table_rows,
                    columns=["side_tags", "price", "shares", "pending_excluded", "cum_shares", "notional_usd"],
                ),
                "no_book_df": pd.DataFrame(
                    no_table_rows,
                    columns=["side_tags", "price", "shares", "cum_shares", "notional_usd"],
                ),
            }
        markets_df = pd.DataFrame(market_rows)

        rel_rows = [
            {
                "relationship_id": rel.relationship_id,
                "type_tags": [rel.rel_type.value],
                "markets": ", ".join(rel.market_ids),
                "confidence": float(rel.confidence),
                "proof_summary": rel.proof_summary,
            }
            for rel in sorted(engine.relationships.all_verified(), key=lambda r: r.relationship_id)
        ]
        relationships_df = pd.DataFrame(rel_rows)

        rej_rows = [
            {
                "markets": ", ".join(rj.market_ids),
                "reason_tags": [rj.reason.value],
                "detail": rj.detail,
                "source": rj.source,
            }
            for rj in sorted(engine.relationships.all_rejected(), key=lambda r: r.market_ids)
        ]
        rejected_relationships_df = pd.DataFrame(rej_rows)

        exp_rows = [
            {
                "market_id": mid,
                "locked_usd": float(p.market_exposure.get(mid, ZERO)),
                "remaining_cap_usd": float(engine.risk.remaining_capital_for_market(mid)),
                "market_cap_usd": float(settings.max_capital_per_market_usd),
            }
            for mid in sorted(engine.registry.snapshot_all().keys())
        ]
        exposure_df = pd.DataFrame(exp_rows)

        cb_decision = engine.risk.check_circuit_breakers()
        lat_pct = engine.telemetry.update_latency_ms.percentiles()
        errs = engine.telemetry.counters.get("data_quality_errors", 0)
        ok_snaps = engine.telemetry.counters.get("snapshots_processed", 0)
        err_rate = (errs / (errs + ok_snaps)) if (errs + ok_snaps) > 0 else 0.0
        breakers_df = pd.DataFrame(
            [
                {
                    "breaker": "Daily paper loss",
                    "current": f"${p.daily_pnl:.2f}",
                    "threshold": f"-${settings.daily_loss_limit_usd:.2f}",
                    "status_tags": ["TRIPPED" if p.daily_pnl <= -settings.daily_loss_limit_usd else "HEALTHY"],
                },
                {
                    "breaker": "Portfolio drawdown",
                    "current": f"{float(p.drawdown_pct * Decimal('100')):.2f}%",
                    "threshold": f"{float(settings.max_drawdown_pct * Decimal('100')):.1f}%",
                    "status_tags": ["TRIPPED" if p.drawdown_pct >= settings.max_drawdown_pct else "HEALTHY"],
                },
                {
                    "breaker": "Data quality error rate",
                    "current": f"{err_rate * 100:.1f}%",
                    "threshold": f"{settings.max_data_quality_error_rate * 100:.1f}%",
                    "status_tags": ["TRIPPED" if (errs + ok_snaps >= 20 and err_rate > settings.max_data_quality_error_rate) else "HEALTHY"],
                },
                {
                    "breaker": "Update latency p99",
                    "current": f"{lat_pct['p99']:.2f} ms",
                    "threshold": f"{settings.max_latency_p99_ms:.1f} ms",
                    "status_tags": ["TRIPPED" if (lat_pct["count"] >= 20 and lat_pct["p99"] > settings.max_latency_p99_ms) else "HEALTHY"],
                },
            ]
        )

        ledger_rows = [
            {
                "seq": int(ev["seq"]),
                "event_type": str(ev["event_type"]),
                "event_tags": [str(ev["event_type"])],
                "payload_summary": json.dumps(ev["payload"], sort_keys=True),
                "prev_hash": str(ev["prev_hash"])[:12] + "…",
                "entry_hash": str(ev["entry_hash"])[:12] + "…",
            }
            for ev in ledger_events
        ]
        ledger_df = pd.DataFrame(ledger_rows)

        book_diag_errors: list[str] = []
        for ev in ledger_events:
            et = ev.get("event_type")
            if et in ("BOOK_FETCH_ERROR", "BOOK_REJECTED"):
                pl = ev.get("payload") or {}
                msg = pl.get("error") or pl.get("detail") or pl.get("reason") or et
                if len(book_diag_errors) < 3:
                    book_diag_errors.append(f"{pl.get('market_id', '')}: {msg}")

        summary = {
            "venue": report["venue"],
            "assets": list(report["assets"]),
            "paper_only": bool(report["paper_only"]),
            "mode": settings.mode,
            "fetched_at_utc": now_iso,
            "markets_monitored": int(report["markets_monitored"]),
            "verified_relationships": int(report["verified_relationships"]),
            "rejected_relationships": int(report["rejected_relationships"]),
            "paper_trades_executed": len(trades),
            "candidates_evaluated": len(all_ranked),
            "ledger_ok": bool(report["ledger_verify"]["ok"]),
            "ledger_events": int(report["ledger_verify"]["event_count"]),
            "total_expected_pnl_str": f"${total_exp_pnl:.4f}",
            "total_simulated_pnl_str": f"${total_sim_pnl:.4f}",
            "pnl_drift_delta": float(total_sim_pnl - total_exp_pnl),
            "locked_capital_str": f"${p.locked_capital:.2f}",
            "cash_available_str": f"${p.cash_available:.2f}",
            "utilization_pct_str": f"{(p.capital_utilization * Decimal('100')):.1f}% utilized",
            "total_unhedged_str": f"${total_unhedged:.2f}",
            "partial_fills": int(engine.telemetry.counters.get("partial_fills", 0)),
            "failed_legs": int(engine.telemetry.counters.get("failed_legs", 0)),
            "raw_markets_discovered": int(engine.telemetry.counters.get("markets_discovered_raw", 0)),
            "books_loaded": len(books_map),
            "book_errors_count": int(engine.telemetry.counters.get("worker_errors", 0))
            + int(engine.telemetry.counters.get("data_quality_errors", 0)),
            "book_error_sample": " | ".join(book_diag_errors),
        }
        if extra_summary:
            summary.update(extra_summary)

        risk = {
            "initial_capital": float(p.initial_capital),
            "cash_available": float(p.cash_available),
            "locked_capital": float(p.locked_capital),
            "utilization_pct": float(p.capital_utilization * Decimal("100")),
            "drawdown_pct": float(p.drawdown_pct * Decimal("100")),
            "max_concurrent_usd": float(settings.max_concurrent_exposure_usd),
            "max_opportunity_usd": float(settings.max_capital_per_opportunity_usd),
            "max_market_usd": float(settings.max_capital_per_market_usd),
            "max_unhedged_usd": float(settings.max_unhedged_exposure_usd),
            "daily_loss_limit_usd": float(settings.daily_loss_limit_usd),
            "max_drawdown_pct": float(settings.max_drawdown_pct * Decimal("100")),
            "breaker_tripped": not cb_decision.approved,
            "breaker_reason": cb_decision.reason.value if cb_decision.reason else "OK",
        }

        return {
            "summary": summary,
            "risk": risk,
            "trades_df": trades_df,
            "trade_details": trade_details,
            "candidates_df": candidates_df,
            "markets_df": markets_df,
            "orderbook_ladders": orderbook_ladders,
            "live_books": live_books,
            "relationships_df": relationships_df,
            "rejected_relationships_df": rejected_relationships_df,
            "exposure_df": exposure_df,
            "breakers_df": breakers_df,
            "ledger_df": ledger_df,
        }
