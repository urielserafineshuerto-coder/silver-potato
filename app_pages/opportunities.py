"""Opportunities page: executed paper trades with right-side inspection drawer + ranked candidates."""

from __future__ import annotations

from typing import Any

import pandas as pd
import streamlit as st

from northline.dashboard_data import CLASSIFICATION_OPTIONS, STRATEGY_OPTIONS


@st.dialog(
    "Paper trade inspection",
    position="right",
    width="large",
    icon=":material/analytics:",
)
def show_trade_drawer(detail: dict[str, Any]) -> None:
    st.caption(f"Opportunity `{detail['opportunity_id']}` · Strategy `{detail['strategy']}`")
    st.markdown(f"**Deterministic proof:** {detail['proof']}")

    with st.grid(4, gap="small"):
        st.metric("Locked capital", f"${detail['capital_locked']:.4f}", border=True, height="stretch")
        st.metric("Guaranteed PnL", f"${detail['expected_pnl']:.4f}", border=True, height="stretch")
        st.metric("Simulated PnL", f"${detail['simulated_pnl']:.4f}", border=True, height="stretch")
        st.metric("Unhedged USD", f"${detail['unhedged_usd']:.4f}", border=True, height="stretch")

    st.markdown("**Leg-by-leg paper execution & exact fee breakdown**")
    legs_df = pd.DataFrame(detail["legs"])
    st.dataframe(
        legs_df,
        column_config={
            "market_id": st.column_config.TextColumn("Market", pinned=True),
            "side": st.column_config.TextColumn("Side"),
            "outcome": st.column_config.TextColumn("Outcome"),
            "requested_qty": st.column_config.NumberColumn("Requested", format="%.2f"),
            "filled_qty": st.column_config.NumberColumn("Filled", format="%.2f"),
            "avg_price": st.column_config.NumberColumn("VWAP", format="$%.4f"),
            "net_shares": st.column_config.NumberColumn("Net shares", format="%.4f"),
            "net_collateral": st.column_config.NumberColumn("Net collateral", format="$%.4f"),
            "fee_usd": st.column_config.NumberColumn("Fee value", format="$%.4f"),
            "latency_ms": st.column_config.NumberColumn("Latency (ms)", format="%.1f"),
            "status": st.column_config.TextColumn("Status"),
        },
        hide_index=True,
        alt="Per-leg simulated execution quantities, prices, share-deducted fees, and net shares",
    )

    if detail["scenarios"]:
        st.markdown("**Settlement scenario payoff proof (zero double-counting)**")
        scen_df = pd.DataFrame(detail["scenarios"])
        chart_scen_df = scen_df[["scenario", "payout_usd", "net_profit_usd"]].rename(
            columns={
                "scenario": "Scenario",
                "payout_usd": "Gross payout ($)",
                "net_profit_usd": "Net profit ($)",
            }
        )
        st.echarts_chart(
            {
                "legend": {"top": 0},
                "tooltip": {"trigger": "axis", "valueFormatter": "dollar"},
                "dataset": {"source": chart_scen_df},
                "xAxis": {"type": "category"},
                "yAxis": {"type": "value"},
                "series": [{"type": "bar"}, {"type": "bar"}],
            },
            height=240,
            alt="Gross payout and guaranteed net profit across every valid settlement scenario",
        )
        st.dataframe(
            scen_df,
            column_config={
                "scenario": st.column_config.TextColumn("Settlement scenario", pinned=True),
                "payout_usd": st.column_config.NumberColumn("Redemption payout", format="$%.4f"),
                "net_profit_usd": st.column_config.NumberColumn("Net profit", format="$%.4f"),
                "is_worst_case": st.column_config.CheckboxColumn("Worst-case bound"),
            },
            hide_index=True,
            alt="Exact payout and net profit table across valid settlement scenarios",
        )


snapshot = st.session_state["northline_snapshot"]
trades_df = snapshot["trades_df"]
trade_details = snapshot["trade_details"]
candidates_df = snapshot["candidates_df"]
active_strategies = st.session_state.get("strategies") or []

if active_strategies and len(trades_df) > 0:
    filtered_trades_df = trades_df[trades_df["strategy"].isin(active_strategies)].reset_index(drop=True)
else:
    filtered_trades_df = trades_df

with st.container(border=True):
    st.markdown("**Executed paper arbitrage trades**")
    st.caption("Click Inspect on any trade row to open its leg-by-leg fee and scenario proof drawer")
    st.dataframe(
        filtered_trades_df[
            [
                "trade_id",
                "strategy_tags",
                "status_tags",
                "capital_locked",
                "expected_pnl",
                "simulated_pnl",
                "unhedged_usd",
                "legs_count",
                "legs_summary",
                "inspect",
            ]
        ],
        column_config={
            "trade_id": st.column_config.TextColumn("Trade ID", pinned=True),
            "strategy_tags": st.column_config.MultiselectColumn(
                "Strategy",
                options=STRATEGY_OPTIONS,
                color="auto",
            ),
            "status_tags": st.column_config.MultiselectColumn(
                "Outcome",
                options=["OK_VERIFIED_ARB", "PARTIAL_FILL_RESIDUAL", "FAILED_LEG_EVENT"],
                color="auto",
            ),
            "capital_locked": st.column_config.NumberColumn("Locked capital", format="$%.4f"),
            "expected_pnl": st.column_config.NumberColumn("Guaranteed PnL", format="$%.4f"),
            "simulated_pnl": st.column_config.NumberColumn("Simulated PnL", format="$%.4f"),
            "unhedged_usd": st.column_config.NumberColumn("Unhedged", format="$%.4f"),
            "legs_count": st.column_config.NumberColumn("Legs"),
            "legs_summary": st.column_config.TextColumn("Leg fills & net shares"),
            "inspect": st.column_config.ButtonColumn(
                "Details",
                type="tertiary",
                key="inspect_trade_click",
            ),
        },
        hide_index=True,
        key="paper_trades_table",
        alt="Executed BNB paper arbitrage trades with locked capital, guaranteed profit, simulated profit, and inspect actions",
    )

click_state = st.session_state.get("inspect_trade_click")
if click_state is not None:
    row_idx = int(click_state["row"])
    if 0 <= row_idx < len(filtered_trades_df):
        clicked_tid = str(filtered_trades_df.iloc[row_idx]["trade_id"])
        if clicked_tid in trade_details:
            show_trade_drawer(trade_details[clicked_tid])

with st.container(border=True):
    with st.container(horizontal=True, vertical_alignment="bottom"):
        with st.container(gap=None):
            st.markdown("**All ranked opportunity candidates**")
            st.caption("Includes PAPER_TEST executions as well as WATCH, INVESTIGATE, and REJECT evaluations")
        cls_filter = st.pills(
            "Classification filter",
            CLASSIFICATION_OPTIONS,
            selection_mode="multi",
            key="candidate_cls_filter",
        )

    filtered_cands = candidates_df
    if active_strategies and len(filtered_cands) > 0:
        filtered_cands = filtered_cands[filtered_cands["strategy"].isin(active_strategies)]
    if cls_filter and len(filtered_cands) > 0:
        filtered_cands = filtered_cands[filtered_cands["classification"].isin(cls_filter)]
    filtered_cands = filtered_cands.reset_index(drop=True)

    st.dataframe(
        filtered_cands[
            [
                "opportunity_id",
                "classification_tags",
                "reason_tags",
                "guaranteed_profit",
                "net_edge_bps",
                "selected_size",
                "score",
                "markets",
                "detail",
            ]
        ],
        column_config={
            "opportunity_id": st.column_config.TextColumn("Opportunity ID", pinned=True),
            "classification_tags": st.column_config.MultiselectColumn(
                "Classification",
                options=CLASSIFICATION_OPTIONS,
                color="auto",
            ),
            "reason_tags": st.column_config.MultiselectColumn(
                "Reason code",
                options=sorted(candidates_df["reason_tags"].explode().dropna().unique().tolist())
                if len(candidates_df) > 0
                else ["OK_VERIFIED_ARB"],
                color="auto",
            ),
            "guaranteed_profit": st.column_config.NumberColumn("Guaranteed PnL", format="$%.4f"),
            "net_edge_bps": st.column_config.NumberColumn("Net edge (bps)", format="%.1f"),
            "selected_size": st.column_config.NumberColumn("Target size", format="%.2f"),
            "score": st.column_config.NumberColumn("8-factor score", format="%.1f"),
            "markets": st.column_config.TextColumn("BNB markets"),
            "detail": st.column_config.TextColumn("Proof / hold reason"),
        },
        hide_index=True,
        key="ranked_candidates_table",
        alt="All ranked BNB arbitrage candidates with classification, reason code, edge, and composite score",
    )
