"""Northline 2.0 — Multipage Streamlit entrypoint (paper-only BNB arbitrage monitor)."""

from __future__ import annotations

import os
from typing import Any

import streamlit as st

from northline.adapters.predict_fun import sanitize_api_key
from northline.dashboard_data import STRATEGY_OPTIONS, run_dashboard_simulation
from northline.live_feed import LiveArbitrageFeed


st.set_page_config(
    page_icon=":material/analytics:",
    layout="wide",
)


def _auth_configured() -> bool:
    try:
        return "auth" in st.secrets
    except Exception:
        return False


def _configured_secret_api_key() -> str:
    try:
        val = st.secrets.get("PREDICT_FUN_API_KEY")
        if val:
            return str(val).strip()
    except Exception:
        pass
    return os.environ.get("PREDICT_FUN_API_KEY", "").strip()


if _auth_configured() and not st.user.is_logged_in:
    st.title("Northline 2.0 sign in", anchor=False)
    st.info(
        "Sign in with your configured OpenID Connect provider to access the Northline 2.0 dashboard.",
        title="Authentication required",
        icon=":material/lock:",
    )
    if st.button("Log in", icon=":material/login:", type="primary"):
        st.login()
    st.stop()


@st.cache_data(ttl="60s", max_entries=16)
def load_cached_simulation(
    sim_mode: str,
    api_key: str,
    rest_base_url: str,
    paper_bankroll: float,
) -> dict[str, Any]:
    return run_dashboard_simulation(
        sim_mode=sim_mode,
        seed=42,
        api_key=api_key,
        rest_base_url=rest_base_url,
        paper_capital_usd=paper_bankroll,
    )


@st.cache_resource(max_entries=4)
def get_live_arbitrage_feed(
    api_key: str,
    rest_base_url: str,
    paper_bankroll: float,
) -> LiveArbitrageFeed:
    return LiveArbitrageFeed(
        api_key=api_key,
        rest_base_url=rest_base_url,
        paper_capital_usd=paper_bankroll,
    )


def reset_filters() -> None:
    st.session_state["sim_mode"] = "Deterministic"
    st.session_state["strategies"] = []


def refresh_now() -> None:
    load_cached_simulation.clear()


def _on_api_key_change() -> None:
    entered = sanitize_api_key(st.session_state.get("session_api_key"))
    if entered:
        st.session_state["sim_mode"] = "Live Read-Only"
        load_cached_simulation.clear()


def _on_network_change() -> None:
    net = st.session_state.get("live_network") or "Mainnet"
    if net == "Testnet":
        st.session_state["live_rest_url"] = "https://api-testnet.predict.fun"
        st.session_state["sim_mode"] = "Live Read-Only"
    else:
        st.session_state["live_rest_url"] = "https://api.predict.fun"
    load_cached_simulation.clear()


if "manual_paper_fills" not in st.session_state:
    st.session_state["manual_paper_fills"] = []

env_or_secret_key = _configured_secret_api_key()
if env_or_secret_key and "sim_mode" not in st.session_state:
    st.session_state["sim_mode"] = "Live Read-Only"


pages = [
    st.Page(
        "app_pages/overview.py",
        title="Overview",
        icon=":material/dashboard:",
        help="Certified paper KPIs, trade PnL vs locked capital, and BNB market depth.",
    ),
    st.Page(
        "app_pages/live_trading.py",
        title="Live trading & orderbook",
        icon=":material/candlestick_chart:",
        help="Live Predict.fun BNB prices, dual YES/NO orderbook depth, and paper trade execution ticket.",
    ),
    st.Page(
        "app_pages/opportunities.py",
        title="Opportunities",
        icon=":material/bolt:",
        help="Executed paper arbitrage trades with right-side inspection drawer and ranked candidates.",
    ),
    st.Page(
        "app_pages/markets.py",
        title="Markets",
        icon=":material/storefront:",
        help="Monitored Predict.fun BNB markets, order-book depth ladders, and canonical proofs.",
    ),
    st.Page(
        "app_pages/risk.py",
        title="Risk",
        icon=":material/shield:",
        help="Paper bankroll, per-market exposure, and live circuit-breaker health.",
    ),
    st.Page(
        "app_pages/audit_ledger.py",
        title="Audit ledger",
        icon=":material/receipt_long:",
        help="Tamper-evident SHA-256 hash-chained event log with CSV and JSONL export.",
    ),
]

page = st.navigation(pages, position="top")

with st.sidebar:
    st.markdown("**Northline 2.0 control panel**")
    st.markdown(
        ":green-badge[:material/shield_lock: Paper-only] "
        ":blue-badge[:material/token: BNB only] "
        ":violet-badge[:material/verified: predict.fun]"
    )
    st.caption("All safety locks active. Zero private keys or live order submission.")

    with st.container(border=True):
        st.markdown("**Simulation & refresh**")
        paper_bankroll = st.number_input(
            "Paper bankroll (USD)",
            min_value=50,
            max_value=10000,
            value=300,
            step=50,
            key="paper_bankroll",
            help="Simulated paper capital allocated across Predict.fun BNB opportunities.",
        )
        auto_refresh = st.segmented_control(
            "Auto-refresh",
            ["Off", "100ms", "500ms", "1s", "5s", "15s"],
            default="Off",
            required=True,
            key="auto_refresh",
            help="100ms–1s streams live Predict.fun WebSocket ticks into the arbitrage prover with zero REST polling spam.",
        )
        st.button(
            "Refresh data now",
            key="refresh_now",
            icon=":material/sync:",
            width="stretch",
            on_click=refresh_now,
        )

    with st.container(border=True):
        st.markdown("**Live Predict.fun read-only feed**")
        live_network = st.segmented_control(
            "Network",
            ["Mainnet", "Testnet"],
            default="Mainnet",
            required=True,
            key="live_network",
            on_change=_on_network_change,
            help="Mainnet requires an API key from developers.predict.fun; Testnet works without a key.",
        )
        session_key = st.text_input(
            "Read-only API key (session only)",
            type="password",
            key="session_api_key",
            placeholder="Paste PREDICT_FUN_API_KEY…",
            help="Held only in browser session memory; never written to disk or URLs. Entering a key switches automatically to Live Read-Only mode.",
            on_change=_on_api_key_change,
        )
        live_rest_url = st.text_input(
            "REST base URL",
            value="https://api.predict.fun",
            key="live_rest_url",
        )
        clean_session_key = sanitize_api_key(session_key)
        if clean_session_key:
            st.caption(":green-badge[:material/key: Session key active — live feed ready]")
        elif env_or_secret_key:
            st.caption(":green-badge[:material/check_circle: Key loaded from secrets/env]")
        elif live_network == "Testnet":
            st.caption(":blue-badge[:material/science: Testnet selected (no API key needed)]")
        else:
            st.caption(":orange-badge[:material/info: No live key set (replay ready)]")

    if _auth_configured() and st.user.is_logged_in:
        if st.button("Log out", key="logout_btn", icon=":material/logout:", width="stretch"):
            st.logout()

with st.container(horizontal=True, vertical_alignment="center"):
    st.title(page.title, icon=page.icon, anchor=False)
    st.button(
        "Reset filters",
        key="reset_filters",
        icon=":material/restart_alt:",
        type="tertiary",
        on_click=reset_filters,
    )

with st.container(horizontal=True, vertical_alignment="bottom"):
    selected_mode = st.segmented_control(
        "Data & simulation mode",
        ["Deterministic", "Realistic faults", "Live Read-Only"],
        default="Deterministic",
        required=True,
        key="sim_mode",
        bind="query-params",
    )
    selected_strategies = st.pills(
        "Strategies",
        STRATEGY_OPTIONS,
        selection_mode="multi",
        key="strategies",
        bind="query-params",
    )

active_mode = selected_mode or "Deterministic"
active_strategies = list(selected_strategies) if selected_strategies else []
effective_api_key = sanitize_api_key(st.session_state.get("session_api_key")) or sanitize_api_key(env_or_secret_key)

filter_summary = ", ".join(active_strategies) if active_strategies else "All strategies"
refresh_map = {"100ms": 0.1, "500ms": 0.5, "1s": 1.0, "5s": 5.0, "15s": 15.0}

if auto_refresh in refresh_map and active_mode == "Live Read-Only":
    live_feed = get_live_arbitrage_feed(
        api_key=effective_api_key,
        rest_base_url=live_rest_url,
        paper_bankroll=float(paper_bankroll),
    )
    snapshot = live_feed.get_latest_snapshot()
    st.session_state["northline_snapshot"] = snapshot
    st.session_state["_rendered_feed_version"] = snapshot["summary"].get("feed_version", 0)

    @st.fragment(run_every=refresh_map[auto_refresh])
    def _live_ws_arbitrage_strip() -> None:
        fresh = live_feed.get_latest_snapshot()
        fs = fresh["summary"]
        cur_ver = fs.get("feed_version", 0)
        prev_ver = st.session_state.get("_rendered_feed_version", 0)
        if cur_ver > prev_ver:
            st.session_state["_rendered_feed_version"] = cur_ver
            st.session_state["northline_snapshot"] = fresh
            st.rerun(scope="app")
        ws_badge = (
            ":green-badge[:material/bolt: WS Arbitrage Live]"
            if fs.get("ws_connected")
            else ":orange-badge[:material/sync: WS Connecting]"
        )
        st.caption(
            f"{ws_badge} ({auto_refresh}) · {fs.get('ws_status', 'Active')} · "
            f"WS ticks: **{fs.get('ws_ticks', 0)}** · Arbs proven: **{fs['verified_relationships']}** · "
            f"Paper trades: **{fs['paper_trades_executed']}** · Updated: `{fs['fetched_at_utc']}`"
        )

    _live_ws_arbitrage_strip()
elif auto_refresh in refresh_map:
    snapshot = load_cached_simulation(
        sim_mode=active_mode,
        api_key=effective_api_key,
        rest_base_url=live_rest_url,
        paper_bankroll=float(paper_bankroll),
    )
    st.session_state["northline_snapshot"] = snapshot

    @st.fragment(run_every=refresh_map[auto_refresh])
    def _live_status_strip() -> None:
        fresh = run_dashboard_simulation(
            sim_mode=active_mode,
            seed=42,
            api_key=effective_api_key,
            rest_base_url=live_rest_url,
            paper_capital_usd=float(paper_bankroll),
        )
        st.session_state["northline_snapshot"] = fresh
        s = fresh["summary"]
        st.caption(
            f":green-badge[:material/bolt: Live auto-refresh ({auto_refresh})] · "
            f"Mode: **{active_mode}** · Filter: **{filter_summary}** · "
            f"Updated: `{s['fetched_at_utc']}` · Trades: **{s['paper_trades_executed']}**"
        )

    _live_status_strip()
else:
    snapshot = load_cached_simulation(
        sim_mode=active_mode,
        api_key=effective_api_key,
        rest_base_url=live_rest_url,
        paper_bankroll=float(paper_bankroll),
    )
    st.session_state["northline_snapshot"] = snapshot
    st.caption(
        f"Active view: **{active_mode}** · **{filter_summary}** · "
        f"Snapshot: `{snapshot['summary']['fetched_at_utc']}` · "
        f"Locked scope: `BNB` on `predict.fun` (`paper_only=True`)"
    )

if snapshot["summary"].get("error"):
    st.error(
        snapshot["summary"]["error"],
        title="Live read-only connection requires configuration",
        icon=":material/error:",
    )

page.run()
