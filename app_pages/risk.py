"""Risk page: paper bankroll, per-market exposure chart, and circuit-breaker health."""

from __future__ import annotations

import streamlit as st


snapshot = st.session_state["northline_snapshot"]
risk = snapshot["risk"]
summary = snapshot["summary"]
exposure_df = snapshot["exposure_df"]
breakers_df = snapshot["breakers_df"]

with st.grid(4, gap="medium"):
    st.metric(
        "Paper bankroll",
        f"${risk['initial_capital']:.2f}",
        0,
        delta_description=f"${risk['cash_available']:.2f} cash free",
        border=True,
        height="stretch",
    )
    st.metric(
        "Concurrent locked",
        f"${risk['locked_capital']:.2f}",
        0,
        delta_description=f"Cap ${risk['max_concurrent_usd']:.2f} ({risk['utilization_pct']:.1f}%)",
        border=True,
        height="stretch",
    )
    st.metric(
        "Unhedged exposure",
        summary["total_unhedged_str"],
        0,
        delta_description=f"Cap ${risk['max_unhedged_usd']:.2f}",
        border=True,
        height="stretch",
    )
    st.metric(
        "Circuit breakers",
        "Tripped" if risk["breaker_tripped"] else "All healthy",
        0,
        delta_description=f"Status: {risk['breaker_reason']}",
        border=True,
        height="stretch",
    )

col_exp, col_cb = st.columns([3, 2])

with col_exp:
    with st.container(border=True):
        st.markdown("**Per-market paper exposure vs remaining capacity**")
        st.caption(f"Per-market cap: ${risk['max_market_usd']:.2f} · Per-opportunity cap: ${risk['max_opportunity_usd']:.2f}")
        if len(exposure_df) > 0:
            chart_exp_df = exposure_df[["market_id", "locked_usd", "remaining_cap_usd"]].rename(
                columns={
                    "market_id": "Market",
                    "locked_usd": "Locked ($)",
                    "remaining_cap_usd": "Remaining capacity ($)",
                }
            )
            st.echarts_chart(
                {
                    "legend": {"top": 0},
                    "tooltip": {"trigger": "axis", "valueFormatter": "dollar"},
                    "dataset": {"source": chart_exp_df},
                    "xAxis": {"type": "category", "axisLabel": {"rotate": 25, "hideOverlap": False}},
                    "yAxis": {"type": "value"},
                    "series": [
                        {"type": "bar", "stack": "cap"},
                        {"type": "bar", "stack": "cap"},
                    ],
                },
                height=300,
                key="market_exposure_chart",
                alt="Locked paper collateral versus remaining per-market risk capacity across BNB markets",
            )
        else:
            st.info(
                "No market exposure records available.",
                title="No active exposure",
                icon=":material/shield:",
            )

with col_cb:
    with st.container(border=True):
        st.markdown("**Circuit-breaker monitors**")
        st.caption("Automatic halt gates guarding paper bankroll and data quality")
        st.dataframe(
            breakers_df,
            column_config={
                "breaker": st.column_config.TextColumn("Circuit breaker", pinned=True),
                "current": st.column_config.TextColumn("Observed"),
                "threshold": st.column_config.TextColumn("Trip limit"),
                "status_tags": st.column_config.MultiselectColumn(
                    "State",
                    options=["HEALTHY", "TRIPPED"],
                    color="auto",
                ),
            },
            hide_index=True,
            key="breakers_table",
            alt="Real-time status of daily loss, drawdown, data quality, and latency circuit breakers",
        )
        st.table(
            {
                "Max capital per opportunity": f"${risk['max_opportunity_usd']:.2f}",
                "Max capital per market": f"${risk['max_market_usd']:.2f}",
                "Max concurrent exposure": f"${risk['max_concurrent_usd']:.2f}",
                "Max unhedged exposure": f"${risk['max_unhedged_usd']:.2f}",
            },
            border="horizontal",
            width="stretch",
            alt="Summary of configured Northline 2.0 paper capital risk limits",
        )
