# AGENTS.md — Northline 2.0 Workspace Rules (Antigravity)

You are working inside **Northline 2.0**, a fully automated, event-driven, depth-aware **paper-only** BNB arbitrage engine for **Predict.fun**. Correctness always overrides speed or convenience.

## 1. Non-Negotiable Safety Locks (NEVER Modify or Bypass)

- **Asset lock:** `Settings.assets` MUST remain exclusively `("BNB",)`. Never add BTC, ETH, SOL, or multi-asset overrides.
- **Venue lock:** `Settings.allowed_venue` MUST remain `"predict.fun"`. Never add Polymarket or other venues.
- **Paper-only lock:** `Settings.paper_only` MUST remain `True`. Never add private keys, wallet handling, transaction signing, live order submission, cancellation, or fund movement anywhere in `northline/`.
- **No hardcoded IDs or title matching:** Never hardcode market IDs in production code and never prove or match relationships from `title` strings. Compare structured canonical fields only (`underlying`, `resolution_source`, `tie_break_rule`, `void_policy`, `observation_mode`, window bounds, and numeric thresholds).
- **No AI arbitrage approval:** AI proposals must stay quarantined (`submit_ai_proposal`) and may never approve arbitrage or set `settlement_confidence = Decimal("1.0")`.
- **Reject uncertainty:** When data quality, settlement compatibility, or profitability is uncertain, reject rather than reporting a false arbitrage.

## 2. Mathematical & Order-Book Invariants

- **Fixed-point math only:** Use `decimal.Decimal` for all prices, quantities, fees, costs, payoffs, slippage, and position sizes. Never introduce `float` into financial or sizing calculations.
- **Shared YES book + exact complement:** Canonical books are stored on `YES` (`indexSet 1`) only. Derive `NO` by exact decimal complement (`NO_ask = 1 - YES_bid`, `NO_bid = 1 - YES_ask`) so `YES + NO == 1` holds at every level.
- **Full snapshots only:** Treat every WebSocket order-book message as a complete snapshot replacement—never merge deltas onto stale books.
- **No invented liquidity:** Exclude `settlementsPending` from executable depth. Never assume passive touch fills or liquidity beyond resting levels.
- **Exact Predict.fun fees:**
  - Maker fee = `0`.
  - Taker fee = `(effective_fee_bps / 10000) * min(price, 1 - price) * shares`.
  - `BUY` fees are deducted in **shares** (rounded conservatively UP); `SELL` fees reduce **collateral** (rounded conservatively UP).
  - Apply referral discounts ONLY when `referral_discount_verified = True`.
  - Never double-count BUY share-deducted fees in scenario payoffs (`payout[s]` uses `net_shares` directly).
- **Worst-case guarantee:** Verified arbitrage strictly requires `guaranteed_profit = min(profit[s]) > 0` across every valid settlement scenario `s` after all fees, slippage buffers, and safety buffers.

## 3. Windows & Virtual Environment Rules

- Always invoke the local virtual environment explicitly—never global Python:
  - `.\.venv\Scripts\python.exe -m pip check`
  - `.\.venv\Scripts\python.exe -m pytest -q` (fallback: `.\.venv\Scripts\python.exe -m unittest discover -s tests -v`)
  - `.\.venv\Scripts\python.exe -m northline run-sim --in-memory`
  - `.\.venv\Scripts\python.exe -m northline verify-ledger`
- Keep `uvloop` guarded with `sys_platform != "win32"`. On Windows, fall back cleanly to standard `asyncio`.
- Never use `.__dict__` on `slots=True` dataclasses (such as `LedgerVerifyResult`); always use `dataclasses.asdict(...)`.

## 4. Debugging & Diff Discipline

- **Never weaken tests to make them pass.** Do not relax assertions, lower `min_settlement_confidence`, skip failing tests, or loosen `RiskManager` caps.
- **Keep `walk_multiple_sizes` bit-for-bit identical to `walk_order_book`** across all fields (`filled_quantity`, `gross_collateral`, `net_shares`, `total_fee_shares`, `vwap`, `levels_consumed`).
- **Verify after every change:** Run the full test suite and `run-sim --in-memory`, and confirm `ledger_verify.ok` is `true` before finishing a task.
- Do not switch `mode` from `"replay"` to `"live_read_only"` or make outbound network requests unless explicitly instructed.

## 5. Sequential 14-Step Audit Order

When asked to debug step-by-step, audit one layer at a time, write regression tests for any defect found, and pass the full suite before advancing:

1. Automated Discovery & Lifecycle (`northline/discovery.py`, `northline/adapters/predict_fun.py`, `northline/config.py`) — *Completed*
2. Market Data Normalization (`northline/orderbook.py`) — *Completed*
3. Canonical Model & Relationship Prover (`northline/canonical.py`, `northline/relationships.py`) — *Completed*
4. Strategy Modules A–E (`northline/strategies/`) — *Completed*
5. Depth-Aware Execution Calculator (`northline/execution.py`) — *Completed*
6. Exact Fee Engine (`northline/fees.py`) — *Completed*
7. Scenario-Based Worst-Case Profit Engine (`northline/scenarios.py`) — *Completed*
8. Optimal Position Sizing (`northline/sizing.py`) — *Completed*
9. Execution Risk & Paper Simulator (`northline/simulator.py`) — *Completed*
10. Capital, Risk & Portfolio Controls (`northline/risk.py`) — *Completed*
11. Ranking, Classification & Lifecycle (`northline/ranking.py`) — *Completed*
12. Event-Driven Architecture & Concurrency (`northline/engine.py`) — *Completed*
13. Observability, Audit Ledger & Telemetry (`northline/ledger.py`, `northline/telemetry.py`, `northline/cli.py`) — *Completed*
14. Historical Store, Causal Replay & Benchmarks (`northline/backtest.py`, `tests/test_properties.py`, `tests/test_benchmarks.py`) — *Completed*
