"""Overview page: certified KPIs, card menus with methodology drawer, and ECharts."""

from __future__ import annotations

import streamlit as st


@st.dialog(
    "Worst-case arbitrage methodology",
    position="right",
    width="medium",
    icon=":material/menu_book:",
)
def show_methodology_drawer() -> None:
    st.markdown(
        """
**Northline 2.0** verifies every Predict.fun **BNB** candidate with exact `decimal.Decimal` arithmetic:

1. **Shared YES book & exact complement:** Stores `YES` (`indexSet 1`) only and derives `NO` via `1 - YES`, excluding `settlementsPending` depth.
2. **Exact Predict.fun taker fees:**
   - `fee = (effective_bps / 10000) * min(p, 1 - p) * shares`
   - `BUY` fees deduct **shares** (rounded conservatively up); `SELL` fees reduce **collateral**.
3. **Zero double-counting scenario proof:** `payout[s]` uses post-fee `net_shares` directly, and verified arbitrage strictly requires `min(profit[s]) > 0` across every valid settlement state `s` with `settlement_confidence == 1.0`.
"""
    )


snapshot = st.session_state["northline_snapshot"]
summary = snapshot["summary"]
trades_df = snapshot["trades_df"]
markets_df = snapshot["markets_df"]
active_strategies = st.session_state.get("strategies") or []

if active_strategies and len(trades_df) > 0:
    filtered_trades_df = trades_df[trades_df["strategy"].isin(active_strategies)].reset_index(drop=True)
else:
    filtered_trades_df = trades_df

filtered_sim_pnl = float(filtered_trades_df["simulated_pnl"].sum()) if len(filtered_trades_df) else 0.0
filtered_exp_pnl = float(filtered_trades_df["expected_pnl"].sum()) if len(filtered_trades_df) else 0.0
filtered_drift = round(filtered_sim_pnl - filtered_exp_pnl, 4)
pnl_delta: int | str = 0 if filtered_drift == 0.0 else f"${filtered_drift:+.4f}"

pnl_spark = filtered_trades_df["simulated_pnl"].tolist() if len(filtered_trades_df) >= 2 else None
depth_spark = markets_df["executable_depth_usd"].tolist() if len(markets_df) >= 2 else None

ledger_status_text = (
    f"Verified ({summary['ledger_events']} events)"
    if summary["ledger_ok"]
    else "Hash mismatch"
)

with st.grid(4, gap="medium"):
    st.metric(
        "Simulated net profit :green[:material/verified:]",
        f"${filtered_sim_pnl:.4f}",
        pnl_delta,
        delta_description="vs. pre-execution guaranteed minimum",
        border=True,
        height="stretch",
        chart_data=pnl_spark,
        chart_type="bar",
        help="Post-fee, post-latency simulated paper PnL across filtered trades.",
    )
    st.metric(
        "Paper capital locked",
        summary["locked_capital_str"],
        0,
        delta_description=f"{summary['utilization_pct_str']} · {summary['cash_available_str']} cash free",
        border=True,
        height="stretch",
    )
    st.metric(
        "Paper trades shown",
        f"{len(filtered_trades_df)} / {summary['paper_trades_executed']}",
        0,
        delta_description=(
            f"{summary['partial_fills']} partial · {summary['failed_legs']} failed legs · "
            f"{summary['total_unhedged_str']} unhedged"
        ),
        border=True,
        height="stretch",
    )
    st.metric(
        "Audit ledger chain :green[:material/verified:]",
        ledger_status_text,
        0,
        delta_description=f"{summary['markets_monitored']} BNB markets · {summary['verified_relationships']} proven rules",
        border=True,
        height="stretch",
        chart_data=depth_spark,
        chart_type="area",
    )

col_pnl, col_depth = st.columns(2)

with col_pnl:
    with st.container(border=True):
        with st.container(horizontal=True, vertical_alignment="center"):
            with st.container(gap=None):
                st.markdown("**Profit and locked capital by paper trade** :green-badge[:material/verified:]")
                st.caption("Worst-case guaranteed profit, simulated profit, and collateral locked per trade")
            action = st.menu_button(
                ":material/more_vert:",
                [":material/menu_book: How worst-case PnL is proven"],
                type="tertiary",
                help="Methodology details",
                key="pnl_card_menu",
            )
            if action:
                show_methodology_drawer()

        if len(filtered_trades_df) > 0:
            trade_chart_df = filtered_trades_df[
                ["trade_id", "expected_pnl", "simulated_pnl", "capital_locked"]
            ].rename(
                columns={
                    "trade_id": "Trade",
                    "expected_pnl": "Expected PnL ($)",
                    "simulated_pnl": "Simulated PnL ($)",
                    "capital_locked": "Locked capital ($)",
                }
            )
            st.echarts_chart(
                {
                    "legend": {"top": 0},
                    "tooltip": {"trigger": "axis", "valueFormatter": "dollar"},
                    "dataset": {"source": trade_chart_df},
                    "xAxis": {"type": "category"},
                    "yAxis": [
                        {"type": "value", "name": "Profit ($)"},
                        {"type": "value", "name": "Capital ($)"},
                    ],
                    "series": [
                        {"type": "bar", "yAxisIndex": 0},
                        {"type": "bar", "yAxisIndex": 0},
                        {"type": "line", "yAxisIndex": 1},
                    ],
                },
                height=320,
                key="trades_pnl_chart",
                alt="Expected and simulated paper profit alongside locked capital for each executed trade",
            )
        else:
            st.info(
                "No executed paper trades matched the active mode or strategy filter.",
                title="No matching trades",
                icon=":material/filter_alt_off:",
            )

with col_depth:
    with st.container(border=True):
        st.markdown("**Executable depth across monitored BNB markets**")
        st.caption("Shared YES-indexed book notional excluding pending-settlement liquidity")
        if len(markets_df) > 0:
            market_chart_df = markets_df[["market_id", "executable_depth_usd"]].rename(
                columns={
                    "market_id": "Market",
                    "executable_depth_usd": "Executable depth ($)",
                }
            )
            st.echarts_chart(
                {
                    "tooltip": {"trigger": "axis", "valueFormatter": "dollar"},
                    "dataset": {"source": market_chart_df},
                    "xAxis": {"type": "category", "axisLabel": {"rotate": 25, "hideOverlap": False}},
                    "yAxis": {"type": "value"},
                    "series": [{"type": "bar"}],
                },
                height=320,
                key="markets_depth_chart",
                alt="Executable USD order-book depth across the monitored Predict.fun BNB markets",
            )
        else:
            st.info(
                "No BNB market depth snapshots available in this view.",
                title="No market depth",
                icon=":material/storefront:",
            )
