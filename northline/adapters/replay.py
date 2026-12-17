"""Deterministic offline ReplayAdapter & synthetic BNB test suite generator."""

from __future__ import annotations

import asyncio
import time
from decimal import Decimal
from typing import AsyncIterator, Dict, List, Sequence

from ..types import (
    ConditionType,
    Direction,
    MarketMetadata,
    MarketStatus,
    ObservationMode,
    ResolutionSource,
    TieBreakRule,
    VoidPolicy,
)
from .base import RawBookSnapshot, VenueAdapter


def build_default_bnb_scenario_suite(now_s: float | None = None) -> tuple[List[MarketMetadata], Dict[str, List[RawBookSnapshot]]]:
    """Construct realistic Predict.fun BNB markets covering strategies A–E plus rejection traps."""
    t = now_s if now_s is not None else time.time()
    ts_ms = t * 1000.0
    exp1 = t + 3600.0
    exp2 = t + 7200.0
    bnb_oracle = ResolutionSource("Chainlink", "BNB/USD", "SPOT", "NONE")
    alt_oracle = ResolutionSource("Pyth", "BNB/USD", "TWAP", "NONE")

    markets = [
        # --- Strategy A: Implication pair (A: BNB >= 750 => B: BNB >= 700) ---
        MarketMetadata(
            market_id="bnb-ge-750-1h", underlying="BNB", venue="predict.fun",
            yes_token_id="tok-750-y", no_token_id="tok-750-n",
            price_tick=Decimal("0.01"), size_step=Decimal("0.01"), fee_rate_bps=200,
            status=MarketStatus.TRADABLE, expiration_ts=exp1,
            series_id="bnb-1h", event_id="ev-imp-1", resolution_source=bnb_oracle,
            settlement_rules="BNB/USD Chainlink spot >= 750 at expiration",
            tie_break_rule=TieBreakRule.GTE_YES, void_policy=VoidPolicy.REFUND_COST,
            condition_type=ConditionType.GREATER_OR_EQUAL, direction=Direction.ABOVE,
            observation_mode=ObservationMode.SPOT_AT_EXPIRY, observation_window_end=exp1,
            threshold_low=Decimal("750"), title="BNB above 750 (1h)",
            min_order_size=Decimal("1"), estimated_liquidity_usd=Decimal("500"),
        ),
        MarketMetadata(
            market_id="bnb-ge-700-1h", underlying="BNB", venue="predict.fun",
            yes_token_id="tok-700-y", no_token_id="tok-700-n",
            price_tick=Decimal("0.01"), size_step=Decimal("0.01"), fee_rate_bps=200,
            status=MarketStatus.TRADABLE, expiration_ts=exp1,
            series_id="bnb-1h", event_id="ev-imp-1", resolution_source=bnb_oracle,
            settlement_rules="BNB/USD Chainlink spot >= 700 at expiration",
            tie_break_rule=TieBreakRule.GTE_YES, void_policy=VoidPolicy.REFUND_COST,
            condition_type=ConditionType.GREATER_OR_EQUAL, direction=Direction.ABOVE,
            observation_mode=ObservationMode.SPOT_AT_EXPIRY, observation_window_end=exp1,
            threshold_low=Decimal("700"), title="BNB above 700 (1h)",
            min_order_size=Decimal("1"), estimated_liquidity_usd=Decimal("500"),
        ),
        # --- Strategy B: 3-bucket Exhaustive group (<680, [680,720), >=720) ---
        MarketMetadata(
            market_id="bnb-bkt-lo", underlying="BNB", venue="predict.fun",
            yes_token_id="tok-bl-y", no_token_id="tok-bl-n",
            price_tick=Decimal("0.01"), size_step=Decimal("0.01"), fee_rate_bps=180,
            status=MarketStatus.TRADABLE, expiration_ts=exp1,
            series_id="bnb-range", event_id="ev-exh-1", group_id="grp-bnb-3way",
            resolution_source=bnb_oracle,
            settlement_rules="BNB/USD spot < 680",
            tie_break_rule=TieBreakRule.STRICT_LT_YES, void_policy=VoidPolicy.REFUND_COST,
            condition_type=ConditionType.LESS_THAN, direction=Direction.BELOW,
            observation_mode=ObservationMode.SPOT_AT_EXPIRY, observation_window_end=exp1,
            threshold_high=Decimal("680"), title="Bucket low",
            min_order_size=Decimal("1"), estimated_liquidity_usd=Decimal("400"),
        ),
        MarketMetadata(
            market_id="bnb-bkt-mid", underlying="BNB", venue="predict.fun",
            yes_token_id="tok-bm-y", no_token_id="tok-bm-n",
            price_tick=Decimal("0.01"), size_step=Decimal("0.01"), fee_rate_bps=180,
            status=MarketStatus.TRADABLE, expiration_ts=exp1,
            series_id="bnb-range", event_id="ev-exh-1", group_id="grp-bnb-3way",
            resolution_source=bnb_oracle,
            settlement_rules="680 <= BNB/USD spot < 720",
            tie_break_rule=TieBreakRule.GTE_YES, void_policy=VoidPolicy.REFUND_COST,
            condition_type=ConditionType.RANGE, direction=Direction.BETWEEN,
            observation_mode=ObservationMode.SPOT_AT_EXPIRY, observation_window_end=exp1,
            threshold_low=Decimal("680"), threshold_high=Decimal("720"), title="Bucket mid",
            min_order_size=Decimal("1"), estimated_liquidity_usd=Decimal("400"),
        ),
        MarketMetadata(
            market_id="bnb-bkt-hi", underlying="BNB", venue="predict.fun",
            yes_token_id="tok-bh-y", no_token_id="tok-bh-n",
            price_tick=Decimal("0.01"), size_step=Decimal("0.01"), fee_rate_bps=180,
            status=MarketStatus.TRADABLE, expiration_ts=exp1,
            series_id="bnb-range", event_id="ev-exh-1", group_id="grp-bnb-3way",
            resolution_source=bnb_oracle,
            settlement_rules="BNB/USD spot >= 720",
            tie_break_rule=TieBreakRule.GTE_YES, void_policy=VoidPolicy.REFUND_COST,
            condition_type=ConditionType.GREATER_OR_EQUAL, direction=Direction.ABOVE,
            observation_mode=ObservationMode.SPOT_AT_EXPIRY, observation_window_end=exp1,
            threshold_low=Decimal("720"), title="Bucket high",
            min_order_size=Decimal("1"), estimated_liquidity_usd=Decimal("400"),
        ),
        # --- Strategy D: Cross-expiration touch implication ---
        MarketMetadata(
            market_id="bnb-touch-760-1h", underlying="BNB", venue="predict.fun",
            yes_token_id="tok-t1-y", no_token_id="tok-t1-n",
            price_tick=Decimal("0.01"), size_step=Decimal("0.01"), fee_rate_bps=200,
            status=MarketStatus.TRADABLE, expiration_ts=exp1,
            series_id="bnb-touch", event_id="ev-touch", resolution_source=bnb_oracle,
            settlement_rules="Touches >= 760 between t0 and t0+1h",
            tie_break_rule=TieBreakRule.GTE_YES, void_policy=VoidPolicy.REFUND_COST,
            condition_type=ConditionType.GREATER_OR_EQUAL, direction=Direction.ABOVE,
            observation_mode=ObservationMode.TOUCH_ANYTIME,
            observation_window_start=t, observation_window_end=exp1,
            threshold_low=Decimal("760"), title="Touch 760 in 1h",
            min_order_size=Decimal("1"), estimated_liquidity_usd=Decimal("300"),
        ),
        MarketMetadata(
            market_id="bnb-touch-760-2h", underlying="BNB", venue="predict.fun",
            yes_token_id="tok-t2-y", no_token_id="tok-t2-n",
            price_tick=Decimal("0.01"), size_step=Decimal("0.01"), fee_rate_bps=200,
            status=MarketStatus.TRADABLE, expiration_ts=exp2,
            series_id="bnb-touch", event_id="ev-touch", resolution_source=bnb_oracle,
            settlement_rules="Touches >= 760 between t0 and t0+2h",
            tie_break_rule=TieBreakRule.GTE_YES, void_policy=VoidPolicy.REFUND_COST,
            condition_type=ConditionType.GREATER_OR_EQUAL, direction=Direction.ABOVE,
            observation_mode=ObservationMode.TOUCH_ANYTIME,
            observation_window_start=t, observation_window_end=exp2,
            threshold_low=Decimal("760"), title="Touch 760 in 2h",
            min_order_size=Decimal("1"), estimated_liquidity_usd=Decimal("300"),
        ),
        # --- Decoy 1: Non-BNB market (MUST be rejected by discovery!) ---
        MarketMetadata(
            market_id="btc-ge-100k-1h", underlying="BTC", venue="predict.fun",
            yes_token_id="tok-btc-y", no_token_id="tok-btc-n",
            price_tick=Decimal("0.01"), size_step=Decimal("0.01"), fee_rate_bps=200,
            status=MarketStatus.TRADABLE, expiration_ts=exp1,
            series_id="btc-1h", event_id="ev-btc", resolution_source=bnb_oracle,
            settlement_rules="BTC/USD >= 100000", tie_break_rule=TieBreakRule.GTE_YES,
            void_policy=VoidPolicy.REFUND_COST, title="BNB spoof BTC market",
            min_order_size=Decimal("1"), estimated_liquidity_usd=Decimal("1000"),
        ),
        # --- Decoy 2: Oracle mismatch trap (SAME title as bnb-ge-700-1h, MUST be rejected by prover!) ---
        MarketMetadata(
            market_id="bnb-ge-700-pyth", underlying="BNB", venue="predict.fun",
            yes_token_id="tok-700p-y", no_token_id="tok-700p-n",
            price_tick=Decimal("0.01"), size_step=Decimal("0.01"), fee_rate_bps=200,
            status=MarketStatus.TRADABLE, expiration_ts=exp1,
            series_id="bnb-1h", event_id="ev-imp-1", resolution_source=alt_oracle,
            settlement_rules="BNB/USD Pyth TWAP >= 700", tie_break_rule=TieBreakRule.GTE_YES,
            void_policy=VoidPolicy.REFUND_COST, condition_type=ConditionType.GREATER_OR_EQUAL,
            direction=Direction.ABOVE, observation_mode=ObservationMode.SPOT_AT_EXPIRY,
            observation_window_end=exp1, threshold_low=Decimal("700"),
            title="BNB above 700 (1h)",  # Intentionally identical title!
            min_order_size=Decimal("1"), estimated_liquidity_usd=Decimal("500"),
        ),
    ]

    # Create snapshots featuring executable mispricings in Strategy A (YES_700 + NO_750 < 1)
    # and Strategy B (sum of 3 YES buckets = 0.25 + 0.30 + 0.35 = 0.90 < 1).
    books: Dict[str, List[RawBookSnapshot]] = {
        "bnb-ge-750-1h": [
            RawBookSnapshot(
                "bnb-ge-750-1h", ts_ms, 1,
                yes_bids=[("0.42", "80"), ("0.40", "120")],  # NO ask = 0.58 (80), 0.60 (120)
                yes_asks=[("0.44", "60"), ("0.46", "100")],
            )
        ],
        "bnb-ge-700-1h": [
            RawBookSnapshot(
                "bnb-ge-700-1h", ts_ms, 1,
                yes_bids=[("0.28", "50")],
                yes_asks=[("0.30", "80"), ("0.35", "120")],  # YES(700)+NO(750) = 0.30+0.58 = 0.88!
            )
        ],
        "bnb-bkt-lo": [
            RawBookSnapshot("bnb-bkt-lo", ts_ms, 1, yes_bids=[("0.23", "60")], yes_asks=[("0.25", "75"), ("0.32", "50")])
        ],
        "bnb-bkt-mid": [
            RawBookSnapshot("bnb-bkt-mid", ts_ms, 1, yes_bids=[("0.28", "60")], yes_asks=[("0.30", "75"), ("0.36", "50")])
        ],
        "bnb-bkt-hi": [
            RawBookSnapshot("bnb-bkt-hi", ts_ms, 1, yes_bids=[("0.33", "60")], yes_asks=[("0.35", "75"), ("0.40", "50")])
        ],
        "bnb-touch-760-1h": [
            RawBookSnapshot("bnb-touch-760-1h", ts_ms, 1, yes_bids=[("0.50", "40")], yes_asks=[("0.52", "40")])
        ],
        "bnb-touch-760-2h": [
            RawBookSnapshot("bnb-touch-760-2h", ts_ms, 1, yes_bids=[("0.38", "40")], yes_asks=[("0.40", "40")])
        ],
        "bnb-ge-700-pyth": [
            RawBookSnapshot("bnb-ge-700-pyth", ts_ms, 1, yes_bids=[("0.10", "50")], yes_asks=[("0.12", "50")])
        ],
    }
    return markets, books


class ReplayAdapter(VenueAdapter):
    """Deterministic in-memory replay venue adapter for offline simulation and testing."""

    def __init__(self, markets: List[MarketMetadata], book_streams: Dict[str, List[RawBookSnapshot]]) -> None:
        self._markets = list(markets)
        self._streams = book_streams

    async def fetch_markets(self) -> List[MarketMetadata]:
        return list(self._markets)

    async def fetch_orderbook_snapshot(self, market_id: str) -> RawBookSnapshot | None:
        seq = self._streams.get(market_id)
        return seq[0] if seq else None

    async def stream_snapshots(self, market_ids: Sequence[str]) -> AsyncIterator[RawBookSnapshot]:
        all_snaps: List[RawBookSnapshot] = []
        allowed = set(market_ids)
        for mid, snaps in self._streams.items():
            if mid in allowed:
                all_snaps.extend(snaps)
        all_snaps.sort(key=lambda s: (s.ts_ms, s.sequence, s.market_id))
        for snap in all_snaps:
            yield snap
            await asyncio.sleep(0)
