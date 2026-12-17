# Northline 2.0 — BNB-Only Depth-Aware Paper Arbitrage Engine

Predict.fun · **BNB markets exclusively** · Fully automated · Paper-trading only · Correctness first.

## Hard Architectural Guarantees

- **Locked Safety Scope** (`northline/config.py`): `Settings.assets == ("BNB",)`, `allowed_venue == "predict.fun"`, `paper_only == True`. Any override breaching these raises `SafetyViolationError`.
- **Zero Live Execution**: `VenueAdapter` and `PredictFunReadOnlyAdapter` contain zero signing, wallet, order-submission, or fund-movement code.
- **Shared YES-Indexed Order Book** (`northline/orderbook.py`): Stores indexSet 1 (`YES`) only and derives `NO` by exact `Decimal` complement (`NO_ask = 1 - YES_bid`, `NO_bid = 1 - YES_ask`), enforcing `YES + NO == 1`, rejecting crossed/stale/precision-violating books, treating WS updates as full snapshots, and excluding `settlementsPending` depth.
- **Exact Fee Engine** (`northline/fees.py`): Maker = 0; taker `fee = (effective_bps / 10000) * min(price, 1 - price) * shares`. BUY fees deduct **shares** (conservative ceiling rounding); SELL fees deduct **collateral**. Only verified referral discounts apply.
- **Worst-Case Scenario Proof** (`northline/scenarios.py`): Exact `Decimal` payout across every valid settlement scenario with **zero double-counting** of share-deducted BUY fees. Verified arbitrage strictly requires `guaranteed_profit > 0` and deterministic `settlement_confidence == 1.0`.
- **Title-Free Canonical Relationship Prover** (`northline/relationships.py`): Compares structured oracle, feed ID, aggregation, tie-break, void policy, observation window, and thresholds only. Free-text titles are ignored. AI proposals are quarantined and never approve arbitrage.
- **Two-Phase Strategies A–E** (`northline/strategies/`): Logical Implication, Exhaustive Rebalancing (Long + Short bundles), Related-Market UP/DOWN Complement, Cross-Expiration Monotonic Touch, and Same-Market Integrity Monitoring.
- **Tamper-Evident Audit Ledger** (`northline/ledger.py`): Append-only SHA-256 hash-chained SQLite ledger (`init`, `verify`, `reset`).

## Quick Start (Windows PowerShell / Linux / macOS)

```powershell
# Inside extracted northline-2.0 directory
python -m venv .venv
.\.venv\Scripts\Activate.ps1    # Linux/macOS: source .venv/bin/activate
pip install -r requirements.txt
pip install -e .                # Optional; pyproject.toml + conftest.py already configure pythonpath

# Run full test suite (uvloop is automatically skipped on Windows)
pytest -q

# Run offline automated BNB scenario suite
python -m northline run-sim --in-memory

# Verify / init / reset ledger
python -m northline init-ledger
python -m northline verify-ledger

# Launch multipage Streamlit dashboard (localhost-only: http://127.0.0.1:8501)
streamlit run streamlit_app.py --server.address=127.0.0.1 --server.port=8501
# Or on Windows: double-click start_dashboard_local.bat
```

## Multipage Dashboard & Deployment

- **Pages (`app_pages/`):** `Overview`, `Opportunities` (with right-side trade inspection drawer), `Markets` (with interactive order-book depth ladder), `Risk` (exposure & circuit breakers), and `Audit ledger` (filterable SHA-256 chain with CSV/JSONL export).
- **Cloud & OIDC Login:** See `DEPLOYMENT.md` and `.streamlit/secrets.toml.example` for Streamlit Community Cloud setup with OpenID Connect (`st.login()`) and `PREDICT_FUN_API_KEY`.

## Live Read-Only Mode Notes

Set `PREDICT_FUN_API_KEY` in your environment and switch `mode = "live_read_only"` in a copy of `config.default.toml` after confirming `rest_base_url`, `ws_url`, `markets_path`, and `orderbook_path_template` against the latest Predict.fun developer documentation.
