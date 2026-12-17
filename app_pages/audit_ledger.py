"""Audit ledger page: filterable SHA-256 hash-chained event log with CSV/JSONL export."""

from __future__ import annotations

import json

import streamlit as st


snapshot = st.session_state["northline_snapshot"]
summary = snapshot["summary"]
ledger_df = snapshot["ledger_df"]

if summary["ledger_ok"]:
    st.success(
        f"SHA-256 hash chain verified across all **{summary['ledger_events']}** events (`broken_seq = None`).",
        title="Audit ledger integrity verified",
        icon=":material/verified:",
    )
else:
    st.error(
        "Ledger hash-chain verification detected tampering or sequence divergence.",
        title="Audit ledger integrity failure",
        icon=":material/gpp_bad:",
    )

event_options = (
    sorted(ledger_df["event_type"].unique().tolist())
    if len(ledger_df) > 0 and "event_type" in ledger_df.columns
    else ["DISCOVERY_REJECT", "MARKET_SUBSCRIBED", "MARKET_ADDED", "PAPER_TRADE"]
)

with st.container(border=True):
    with st.container(horizontal=True, vertical_alignment="bottom"):
        event_filter = st.pills(
            "Filter ledger event types",
            event_options,
            selection_mode="multi",
            key="ledger_event_filter",
        )
        filtered_ledger = (
            ledger_df[ledger_df["event_type"].isin(event_filter)].reset_index(drop=True)
            if (event_filter and len(ledger_df) > 0)
            else ledger_df
        )
        csv_bytes = filtered_ledger.to_csv(index=False).encode("utf-8")
        jsonl_bytes = "\n".join(
            json.dumps(row, default=str) for row in filtered_ledger.to_dict(orient="records")
        ).encode("utf-8")
        st.download_button(
            "Export CSV",
            data=csv_bytes,
            file_name="northline_audit_ledger.csv",
            mime="text/csv",
            icon=":material/download:",
            key="export_ledger_csv",
        )
        st.download_button(
            "Export JSONL",
            data=jsonl_bytes,
            file_name="northline_audit_ledger.jsonl",
            mime="application/jsonl",
            icon=":material/data_object:",
            key="export_ledger_jsonl",
        )

    display_cols = ["seq", "event_tags", "payload_summary", "prev_hash", "entry_hash"]
    present_cols = [c for c in display_cols if c in filtered_ledger.columns]
    st.dataframe(
        filtered_ledger[present_cols] if present_cols else filtered_ledger,
        column_config={
            "seq": st.column_config.NumberColumn("Seq", pinned=True),
            "event_tags": st.column_config.MultiselectColumn(
                "Event",
                options=event_options,
                color="auto",
            ),
            "payload_summary": st.column_config.TextColumn("Payload"),
            "prev_hash": st.column_config.TextColumn("Prev hash"),
            "entry_hash": st.column_config.TextColumn("Entry hash"),
        },
        hide_index=True,
        height=440,
        key="ledger_events_table",
        alt="Tamper-evident SHA-256 hash-chained audit ledger events",
    )
