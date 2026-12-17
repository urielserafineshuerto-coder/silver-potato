"""Command-line interface for Northline 2.0 (`python -m northline`)."""

from __future__ import annotations

import argparse
import asyncio
from dataclasses import asdict
import json
import sys

from .adapters.predict_fun import PredictFunReadOnlyAdapter
from .adapters.replay import ReplayAdapter, build_default_bnb_scenario_suite
from .backtest import HistoricalStore
from .config import load_settings
from .engine import NorthlineEngine, install_fast_event_loop
from .ledger import AuditLedger


def _cmd_run_sim(args: argparse.Namespace) -> int:
    loop_impl = install_fast_event_loop()
    settings = load_settings(args.config, mode="replay")
    markets, streams = build_default_bnb_scenario_suite()
    adapter = ReplayAdapter(markets, streams)
    ledger = AuditLedger(":memory:" if args.in_memory else settings.ledger_db_path)
    history = HistoricalStore(":memory:")
    try:
        engine = NorthlineEngine(settings, adapter, ledger=ledger, history=history)
        engine.install_signal_handlers()
        report = asyncio.run(engine.run_once_cycle(simulate_no_faults=True))
        report["event_loop"] = loop_impl
        print(json.dumps(report, indent=2, default=str))
        return 0
    finally:
        ledger.close()
        history.close()


def _cmd_run_paper(args: argparse.Namespace) -> int:
    loop_impl = install_fast_event_loop()
    settings = load_settings(args.config, mode="live_read_only")
    adapter = PredictFunReadOnlyAdapter(settings)
    ledger = AuditLedger(settings.ledger_db_path)
    try:
        engine = NorthlineEngine(settings, adapter, ledger=ledger)
        engine.install_signal_handlers()
        report = asyncio.run(engine.run_once_cycle(simulate_no_faults=False))
        report["event_loop"] = loop_impl
        print(json.dumps(report, indent=2, default=str))
        return 0
    finally:
        adapter.close()
        ledger.close()


def _cmd_verify_ledger(args: argparse.Namespace) -> int:
    settings = load_settings(args.config)
    db = args.db or settings.ledger_db_path
    with AuditLedger(db) as ledger:
        res = ledger.verify()
        print(json.dumps(asdict(res), indent=2))
        return 0 if res.ok else 1


def _cmd_init_ledger(args: argparse.Namespace) -> int:
    settings = load_settings(args.config)
    db = args.db or settings.ledger_db_path
    with AuditLedger(db) as ledger:
        ledger.init()
        print(json.dumps({"ok": True, "db": db, "events": ledger.count()}))
        return 0


def _cmd_reset_ledger(args: argparse.Namespace) -> int:
    settings = load_settings(args.config)
    db = args.db or settings.ledger_db_path
    with AuditLedger(db) as ledger:
        ledger.reset()
        print(json.dumps({"ok": True, "db": db, "events": ledger.count()}))
        return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="northline", description="Northline 2.0 BNB-only paper arbitrage engine")
    parser.add_argument("--config", default=None, help="Path to TOML configuration file")
    sub = parser.add_subparsers(dest="command", required=True)

    p_sim = sub.add_parser("run-sim", help="Run automated offline replay scenario suite")
    p_sim.add_argument("--in-memory", action="store_true", help="Use in-memory SQLite audit ledger")
    p_sim.set_defaults(func=_cmd_run_sim)

    p_paper = sub.add_parser("run-paper", help="Run live read-only discovery + paper simulation (no trading)")
    p_paper.set_defaults(func=_cmd_run_paper)

    p_ver = sub.add_parser("verify-ledger", help="Verify SHA-256 hash chain of SQLite audit ledger")
    p_ver.add_argument("--db", default=None)
    p_ver.set_defaults(func=_cmd_verify_ledger)

    p_init = sub.add_parser("init-ledger", help="Idempotently initialize SQLite audit ledger")
    p_init.add_argument("--db", default=None)
    p_init.set_defaults(func=_cmd_init_ledger)

    p_rst = sub.add_parser("reset-ledger", help="Wipe all events from SQLite audit ledger")
    p_rst.add_argument("--db", default=None)
    p_rst.set_defaults(func=_cmd_reset_ledger)

    args = parser.parse_args(argv)
    return int(args.func(args))


if __name__ == "__main__":
    sys.exit(main())
