"""Live trading & orderbook view: live Predict.fun BNB prices, dual YES/NO depth, and paper ticket."""

from __future__ import annotations

from datetime import datetime, timezone
from decimal import Decimal
from typing import Any

import pandas as pd
import streamlit as st

from northline.execution import walk_order_book
from northline.fees import FeeSchedule
from northline.orderbook import NormalizedOrderBook
from northline.types import Outcome, Side, ZERO


snapshot = st.session_state["northline_snapshot"]
summary = snapshot["summary"]
markets_df: pd.DataFrame = snapshot["markets_df"]
live_books: dict[str, dict[str, Any]] = snapshot.get("live_books", {})
ladders: dict[str, pd.DataFrame] = snapshot.get("orderbook_ladders", {})

is_live_mode = summary.get("mode") == "live_read_only"
feed_badge = (
    ":green-badge[:material/sensors: Live Predict.fun v1 REST feed]"
    if is_live_mode
    else ":blue-badge[:material/science: Offline replay book]"
)
st.markdown(
    f"{feed_badge} · Monitored BNB markets: **{summary['markets_monitored']}** "
    f"(books loaded: **{summary.get('books_loaded', 0)}**, raw listings scanned: **{summary.get('raw_markets_discovered', 0)}**) · "
    f"Last sync: `{summary['fetched_at_utc']}`"
)

if is_live_mode and summary.get("book_errors_count", 0) > 0:
    st.warning(
        f"**{summary['book_errors_count']}** order-book fetch/validation issue(s) occurred during sync: "
        f"`{summary.get('book_error_sample') or 'Check Audit ledger for details'}`",
        title="Live order-book sync diagnostic",
        icon=":material/warning:",
    )

if not is_live_mode:
    st.info(
        "Paste your read-only `PREDICT_FUN_API_KEY` in the left sidebar to switch automatically to live "
        "Predict.fun BNB prices and real-time order books (all execution tickets remain strictly paper-only).",
        title="Viewing replay scenario books",
        icon=":material/sensors:",
    )

def _book_depth_usd(mid: str) -> float:
    bk: NormalizedOrderBook | None = live_books.get(mid, {}).get("book")
    return float(bk.executable_notional_usd()) if bk is not None else 0.0


market_ids = sorted(live_books.keys(), key=lambda m: (-_book_depth_usd(m), m))

if not market_ids:
    st.warning(
        "No active open BNB markets were returned in the current snapshot. Click **Refresh data now** in the "
        "sidebar or verify that Predict.fun currently lists an open BNB market.",
        title="No open BNB order books available",
        icon=":material/storefront:",
    )
    with st.grid(4, gap="medium"):
        st.metric("YES best ask", "$0.00", 0, delta_description="No active book", border=True)
        st.metric("YES best bid", "$0.00", 0, delta_description="No active book", border=True)
        st.metric("Derived NO best ask", "$0.00", 0, delta_description="1 - YES bid", border=True)
        st.metric("Derived NO best bid", "$0.00", 0, delta_description="1 - YES ask", border=True)
else:
    def _format_market_option(mid: str) -> str:
        entry = live_books.get(mid, {})
        title = entry.get("title", "")
        depth = _book_depth_usd(mid)
        tag = f"depth ${depth:,.2f}" if depth > 0 else "empty book"
        if title and title != mid:
            return f"{mid} — {title} ({tag})"
        return f"{mid} ({tag})"

    selected_mid = st.selectbox(
        "Active Predict.fun BNB market",
        market_ids,
        format_func=_format_market_option,
        key="live_selected_market",
    )

    entry = live_books[selected_mid]
    book: NormalizedOrderBook | None = entry.get("book")
    fee_bps = int(entry.get("fee_bps", 200))
    yes_book_df: pd.DataFrame = entry["yes_book_df"]
    no_book_df: pd.DataFrame = entry["no_book_df"]

    yb = book.yes_best_bid if book else None
    ya = book.yes_best_ask if book else None
    nb = book.no_best_bid if book else None
    na = book.no_best_ask if book else None

    yb_p = float(yb.price) if yb else 0.0
    yb_q = float(book.level_qty(yb)) if (book and yb) else 0.0
    ya_p = float(ya.price) if ya else 0.0
    ya_q = float(book.level_qty(ya)) if (book and ya) else 0.0
    nb_p = float(nb.price) if nb else 0.0
    nb_q = float(book.level_qty(nb)) if (book and nb) else 0.0
    na_p = float(na.price) if na else 0.0
    na_q = float(book.level_qty(na)) if (book and na) else 0.0
    spread_bps = float((ya.price - yb.price) * Decimal("10000")) if (ya and yb) else 0.0
    depth_usd = float(book.executable_notional_usd()) if book else 0.0
    pending_shares = float(book.pending_settlement_total) if book else 0.0
    seq_num = int(book.sequence) if book else 0

    st.caption(
        f"Market `{selected_mid}` · Series: `{entry.get('series_id') or 'bnb'}` · "
        f"Taker fee: **{fee_bps} bps** · Book version: `v{seq_num}` · "
        f"Pending settlement excluded: **{pending_shares:,.2f} shares**"
    )

    with st.grid(4, gap="medium"):
        st.metric(
            "YES best ask (buy YES)",
            f"${ya_p:.2f}" if ya else "No ask",
            f"{spread_bps:.0f} bps spread" if (ya and yb) else 0,
            delta_color="off",
            delta_description=f"{ya_q:,.2f} executable shares",
            border=True,
            height="stretch",
        )
        st.metric(
            "YES best bid (sell YES)",
            f"${yb_p:.2f}" if yb else "No bid",
            0,
            delta_description=f"{yb_q:,.2f} executable shares",
            border=True,
            height="stretch",
        )
        st.metric(
            "Derived NO best ask (buy NO)",
            f"${na_p:.2f}" if na else "No ask",
            0,
            delta_description=f"1 - YES bid · {na_q:,.2f} shares",
            border=True,
            height="stretch",
        )
        st.metric(
            "Derived NO best bid (sell NO)",
            f"${nb_p:.2f}" if nb else "No bid",
            f"${depth_usd:,.2f} depth",
            delta_color="off",
            delta_description=f"1 - YES ask · {nb_q:,.2f} shares",
            border=True,
            height="stretch",
        )

    col_book, col_ticket = st.columns([3, 2])

    with col_book:
        with st.container(border=True):
            st.markdown("**Order-book executable depth profile**")
            st.caption("Executable USD notional and resting shares across YES bids, YES asks, and derived NO asks")
            ladder_df = ladders.get(selected_mid)
            if ladder_df is not None and len(ladder_df) > 0:
                depth_chart_df = ladder_df[["level", "notional_usd", "shares"]].rename(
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
                        "dataset": {"source": depth_chart_df},
                        "xAxis": {"type": "category", "axisLabel": {"rotate": 20, "hideOverlap": False}},
                        "yAxis": {"type": "value"},
                        "series": [{"type": "bar"}, {"type": "bar"}],
                    },
                    height=260,
                    key="live_orderbook_depth_chart",
                    alt=f"Executable USD notional and share depth across YES and derived NO levels for {selected_mid}",
                )
            else:
                if pending_shares > 0:
                    empty_msg = (
                        f"All resting depth ({pending_shares:,.2f} shares) is currently locked in "
                        "`settlementsPending` and excluded from executable liquidity."
                    )
                else:
                    empty_msg = (
                        "Predict.fun returned `0` resting bids and `0` resting asks for this market. "
                        "Testnet BNB markets often have no active market makers; switch **Network** to **Mainnet** "
                        "with an API key from `developers.predict.fun` for live quotes, or select **Deterministic** mode."
                    )
                st.info(
                    empty_msg,
                    title="Empty executable book",
                    icon=":material/hourglass_empty:",
                )

        b_yes, b_no = st.columns(2)
        with b_yes:
            with st.container(border=True):
                st.markdown("**YES order book (`indexSet 1`)**")
                st.caption("Resting asks & bids (`settlementsPending` excluded)")
                st.dataframe(
                    yes_book_df,
                    column_config={
                        "side_tags": st.column_config.MultiselectColumn(
                            "Side",
                            options=["YES ASK", "YES BID"],
                            color="auto",
                        ),
                        "price": st.column_config.NumberColumn("Price", format="$%.2f"),
                        "shares": st.column_config.NumberColumn("Shares", format="%.2f"),
                        "pending_excluded": st.column_config.NumberColumn("Pending excl.", format="%.2f"),
                        "cum_shares": st.column_config.NumberColumn("Cum. shares", format="%.2f"),
                        "notional_usd": st.column_config.NumberColumn("Notional", format="$%.2f"),
                    },
                    hide_index=True,
                    height=270,
                    key="live_yes_book_table",
                    alt=f"YES asks and bids with cumulative executable shares for Predict.fun market {selected_mid}",
                )

        with b_no:
            with st.container(border=True):
                st.markdown("**Derived NO book (`1 - YES`)**")
                st.caption("Exact decimal complement (`YES + NO == 1.00`)")
                st.dataframe(
                    no_book_df,
                    column_config={
                        "side_tags": st.column_config.MultiselectColumn(
                            "Side",
                            options=["NO ASK", "NO BID"],
                            color="auto",
                        ),
                        "price": st.column_config.NumberColumn("Price", format="$%.2f"),
                        "shares": st.column_config.NumberColumn("Shares", format="%.2f"),
                        "cum_shares": st.column_config.NumberColumn("Cum. shares", format="%.2f"),
                        "notional_usd": st.column_config.NumberColumn("Notional", format="$%.2f"),
                    },
                    hide_index=True,
                    height=270,
                    key="live_no_book_table",
                    alt=f"Derived NO complement asks and bids for Predict.fun market {selected_mid}",
                )

    with col_ticket:
        with st.container(border=True):
            st.markdown("**Paper trade execution ticket** :green-badge[:material/shield_lock: Paper-only]")
            st.caption(
                "Simulates an immediate taker sweep against live Predict.fun depth using exact `Decimal` "
                "share/collateral fee rules. Zero live orders are ever transmitted."
            )

            outcome_choice = st.segmented_control(
                "Outcome token",
                ["YES", "NO"],
                default="YES",
                required=True,
                key="ticket_outcome",
            )
            side_choice = st.segmented_control(
                "Order side",
                ["BUY", "SELL"],
                default="BUY",
                required=True,
                key="ticket_side",
            )
            qty_input = st.number_input(
                "Order size (shares)",
                min_value=1.0,
                max_value=50000.0,
                value=25.0,
                step=5.0,
                key="ticket_qty",
            )

            outcome_enum = Outcome.YES if (outcome_choice or "YES") == "YES" else Outcome.NO
            side_enum = Side.BUY if (side_choice or "BUY") == "BUY" else Side.SELL
            target_qty = Decimal(str(qty_input))

            walk_res = None
            if book is not None:
                fee_sched = FeeSchedule(
                    fee_rate_bps=fee_bps,
                    share_step=book.size_step,
                )
                walk_res = walk_order_book(
                    book=book,
                    outcome=outcome_enum,
                    side=side_enum,
                    target_quantity=target_qty,
                    fee_schedule=fee_sched,
                    allow_partial=False,
                )

            if walk_res is not None and walk_res.filled_quantity > ZERO:
                vwap_val = walk_res.vwap or ZERO
                fee_desc = (
                    f"{walk_res.total_fee_shares:.4f} shares (${walk_res.total_fee_value_usd:.4f})"
                    if side_enum == Side.BUY
                    else f"${walk_res.total_fee_collateral_cash:.4f} collateral"
                )
                net_settlement_label = (
                    f"{walk_res.net_shares:.4f} net {outcome_enum.value} shares received"
                    if side_enum == Side.BUY
                    else f"${walk_res.net_collateral:.4f} net USD proceeds"
                )
                st.markdown(
                    f"""
- **Execution VWAP:** `${vwap_val:.4f}` across **{walk_res.levels_consumed}** level(s) (`best ${walk_res.best_price:.2f}` → `worst ${walk_res.worst_price:.2f}`)
- **Filled / target shares:** `{walk_res.filled_quantity:.2f} / {walk_res.target_quantity:.2f}` (book max: `{walk_res.max_book_quantity:.2f}`)
- **Gross notional:** `${walk_res.gross_collateral:.4f}`
- **Predict.fun taker fee ({fee_bps} bps):** `{fee_desc}`
- **Post-fee settlement:** `{net_settlement_label}`
- **Price impact:** `{walk_res.impact_bps:.2f} bps`
"""
                )
                if walk_res.rejected_reason is not None:
                    st.warning(
                        f"Requested size exceeds resting depth (`{walk_res.rejected_reason.value}`). "
                        f"Maximum executable size on this side is **{walk_res.max_book_quantity:.2f} shares**.",
                        title="Partial depth warning",
                        icon=":material/warning:",
                    )
                else:
                    st.caption(":green-badge[:material/check_circle: Full resting depth verified]")
            else:
                st.warning(
                    "No executable liquidity is resting on the selected side.",
                    title="Insufficient resting depth",
                    icon=":material/block:",
                )

            can_submit = walk_res is not None and walk_res.filled_quantity > ZERO
            if st.button(
                "Simulate paper trade fill",
                key="submit_paper_ticket",
                type="primary",
                icon=":material/play_arrow:",
                width="stretch",
                disabled=not can_submit,
            ):
                assert walk_res is not None
                fills_list: list[dict[str, Any]] = list(st.session_state.get("manual_paper_fills", []))
                fills_list.append(
                    {
                        "fill_id": f"PT-{len(fills_list) + 1:03d}",
                        "timestamp_utc": datetime.now(timezone.utc).strftime("%H:%M:%S UTC"),
                        "feed_mode": "Live Read-Only" if is_live_mode else "Replay",
                        "market_id": selected_mid,
                        "side": side_enum.value,
                        "outcome": outcome_enum.value,
                        "filled_shares": float(walk_res.filled_quantity),
                        "vwap": float(walk_res.vwap or ZERO),
                        "gross_usd": float(walk_res.gross_collateral),
                        "fee_usd": float(walk_res.total_fee_value_usd),
                        "net_shares": float(walk_res.net_shares),
                        "net_collateral_usd": float(walk_res.net_collateral),
                        "impact_bps": float(walk_res.impact_bps),
                    }
                )
                st.session_state["manual_paper_fills"] = fills_list

    if len(markets_df) > 1:
        with st.container(border=True):
            st.markdown("**All live Predict.fun BNB markets top-of-book**")
            st.caption("Quick comparison across every monitored BNB contract in the active snapshot")
            st.dataframe(
                markets_df[
                    [
                        "market_id",
                        "title",
                        "fee_bps",
                        "yes_bid",
                        "yes_ask",
                        "no_bid",
                        "no_ask",
                        "spread_bps",
                        "executable_depth_usd",
                    ]
                ],
                column_config={
                    "market_id": st.column_config.TextColumn("Market ID", pinned=True),
                    "title": st.column_config.TextColumn("Question / title"),
                    "fee_bps": st.column_config.NumberColumn("Fee (bps)"),
                    "yes_bid": st.column_config.NumberColumn("YES bid", format="$%.2f"),
                    "yes_ask": st.column_config.NumberColumn("YES ask", format="$%.2f"),
                    "no_bid": st.column_config.NumberColumn("NO bid", format="$%.2f"),
                    "no_ask": st.column_config.NumberColumn("NO ask", format="$%.2f"),
                    "spread_bps": st.column_config.NumberColumn("Spread (bps)", format="%.0f"),
                    "executable_depth_usd": st.column_config.NumberColumn("Executable depth", format="$%.2f"),
                },
                hide_index=True,
                height=230,
                key="live_all_bnb_markets_table",
                alt="All monitored Predict.fun BNB markets with live YES/NO bids, asks, spreads, and USD depth",
            )

manual_fills: list[dict[str, Any]] = st.session_state.get("manual_paper_fills", [])
if manual_fills:
    with st.container(border=True):
        with st.container(horizontal=True, vertical_alignment="center"):
            st.markdown(f"**Session simulated paper fills ({len(manual_fills)})**")
            if st.button(
                "Clear blotter",
                key="clear_paper_blotter",
                type="tertiary",
                icon=":material/delete_sweep:",
            ):
                st.session_state["manual_paper_fills"] = []
                st.rerun()
        blotter_df = pd.DataFrame(manual_fills)
        st.dataframe(
            blotter_df,
            column_config={
                "fill_id": st.column_config.TextColumn("Fill ID", pinned=True),
                "timestamp_utc": st.column_config.TextColumn("Time"),
                "feed_mode": st.column_config.TextColumn("Feed"),
                "market_id": st.column_config.TextColumn("Market"),
                "side": st.column_config.TextColumn("Side"),
                "outcome": st.column_config.TextColumn("Outcome"),
                "filled_shares": st.column_config.NumberColumn("Filled shares", format="%.2f"),
                "vwap": st.column_config.NumberColumn("VWAP", format="$%.4f"),
                "gross_usd": st.column_config.NumberColumn("Gross ($)", format="$%.4f"),
                "fee_usd": st.column_config.NumberColumn("Fee ($)", format="$%.4f"),
                "net_shares": st.column_config.NumberColumn("Net shares", format="%.4f"),
                "net_collateral_usd": st.column_config.NumberColumn("Net cash ($)", format="$%.4f"),
                "impact_bps": st.column_config.NumberColumn("Impact (bps)", format="%.2f"),
            },
            hide_index=True,
            key="manual_paper_blotter",
            alt="Simulated paper trade fills executed from the live Predict.fun orderbook ticket during this session",
        )
