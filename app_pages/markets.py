"""Markets page: monitored BNB markets, interactive depth ladder, and canonical relationship proofs."""

from __future__ import annotations

import streamlit as st


snapshot = st.session_state["northline_snapshot"]
markets_df = snapshot["markets_df"]
ladders = snapshot["orderbook_ladders"]
relationships_df = snapshot["relationships_df"]
rejected_df = snapshot["rejected_relationships_df"]

col_tbl, col_ladder = st.columns([3, 2])

with col_tbl:
    with st.container(border=True):
        st.markdown("**Monitored Predict.fun BNB markets**")
        st.caption("Shared YES-indexed top of book and exact derived NO complement ask (`1 - YES bid`)")
        st.dataframe(
            markets_df,
            column_config={
                "market_id": st.column_config.TextColumn("Market ID", pinned=True),
                "underlying": st.column_config.TextColumn("Asset"),
                "series_id": st.column_config.TextColumn("Series"),
                "fee_bps": st.column_config.NumberColumn("Fee (bps)"),
                "yes_bid": st.column_config.NumberColumn("YES bid", format="$%.2f"),
                "yes_ask": st.column_config.NumberColumn("YES ask", format="$%.2f"),
                "no_ask": st.column_config.NumberColumn("NO ask", format="$%.2f"),
                "executable_depth_usd": st.column_config.NumberColumn("Executable depth", format="$%.2f"),
            },
            hide_index=True,
            height=340,
            key="markets_table",
            alt="Monitored Predict.fun BNB markets with YES bid, YES ask, NO complement ask, and executable depth",
        )

with col_ladder:
    with st.container(border=True):
        st.markdown("**Order-book executable depth ladder**")
        market_options = sorted(ladders.keys())
        if market_options:
            picked_market = st.selectbox(
                "Inspect BNB market book",
                market_options,
                key="selected_ladder_market",
            )
            ladder_df = ladders.get(picked_market)
            if ladder_df is not None and len(ladder_df) > 0:
                chart_df = ladder_df[["level", "notional_usd", "shares"]].rename(
                    columns={
                        "level": "Price level",
                        "notional_usd": "Notional ($)",
                        "shares": "Executable shares",
                    }
                )
                st.echarts_chart(
                    {
                        "legend": {"top": 0},
                        "tooltip": {"trigger": "axis"},
                        "dataset": {"source": chart_df},
                        "xAxis": {"type": "category", "axisLabel": {"rotate": 20, "hideOverlap": False}},
                        "yAxis": {"type": "value"},
                        "series": [{"type": "bar"}, {"type": "bar"}],
                    },
                    height=265,
                    key="market_ladder_chart",
                    alt=f"Executable shares and USD notional across YES and derived NO levels for {picked_market}",
                )
            else:
                st.info(
                    "Selected market currently has no resting executable levels.",
                    title="Empty order book",
                    icon=":material/hourglass_empty:",
                )
        else:
            st.info(
                "No monitored BNB order books loaded.",
                title="No books available",
                icon=":material/storefront:",
            )

col_ver, col_rej = st.columns(2)

with col_ver:
    with st.container(border=True):
        st.markdown("**Verified canonical relationships** :green-badge[:material/verified:]")
        st.caption("Title-free deterministic proofs (`settlement_confidence == 1.0`)")
        st.dataframe(
            relationships_df,
            column_config={
                "relationship_id": st.column_config.TextColumn("Relationship ID", pinned=True),
                "type_tags": st.column_config.MultiselectColumn(
                    "Proof type",
                    options=[
                        "IMPLICATION",
                        "EXHAUSTIVE_GROUP",
                        "COMPLEMENT_PAIR",
                        "CROSS_EXPIRATION_IMPLICATION",
                    ],
                    color="auto",
                ),
                "markets": st.column_config.TextColumn("BNB markets"),
                "confidence": st.column_config.NumberColumn("Confidence", format="%.1f"),
                "proof_summary": st.column_config.TextColumn("Deterministic proof"),
            },
            hide_index=True,
            height=260,
            key="relationships_table",
            alt="Deterministically verified logical and partition relationships among Predict.fun BNB markets",
        )

with col_rej:
    with st.container(border=True):
        st.markdown("**Rejected pairs & decoy traps blocked**")
        st.caption("Pairs blocked due to oracle mismatch, tie-break gaps, or non-partitioning intervals")
        st.dataframe(
            rejected_df,
            column_config={
                "markets": st.column_config.TextColumn("Candidate pair", pinned=True),
                "reason_tags": st.column_config.MultiselectColumn(
                    "Rejection reason",
                    options=sorted(rejected_df["reason_tags"].explode().dropna().unique().tolist())
                    if len(rejected_df) > 0
                    else ["UNVERIFIED_RELATIONSHIP"],
                    color="auto",
                ),
                "detail": st.column_config.TextColumn("Diagnostic detail"),
                "source": st.column_config.TextColumn("Gate"),
            },
            hide_index=True,
            height=260,
            key="rejected_relationships_table",
            alt="Rejected candidate BNB market pairs and oracle mismatch traps blocked by the prover",
        )
