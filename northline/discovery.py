"""Automated BNB-only market discovery, registry, caching, and rate limiting (Section 1)."""

from __future__ import annotations

import threading
import time
from dataclasses import dataclass
from decimal import Decimal
from typing import Dict, Iterable, List, Set, Tuple

from .config import Settings
from .types import (
    MarketMetadata,
    MarketStatus,
    ONE,
    ReasonCode,
    ZERO,
    is_multiple_of,
)


@dataclass(frozen=True, slots=True)
class DiscoveryDiff:
    added: Tuple[MarketMetadata, ...]
    updated: Tuple[MarketMetadata, ...]
    removed: Tuple[str, ...]
    rejected: Tuple[Tuple[str, ReasonCode, str], ...]
    from_cache: bool = False


class PredictiveRateLimiter:
    """Thread-safe token bucket with predictive throttling before exhausting API quota."""

    def __init__(
        self,
        max_per_minute: int = 120,
        throttle_threshold: float = 0.80,
        initial_time: float | None = None,
    ) -> None:
        self._max = max(1, max_per_minute)
        self._rate_per_s = self._max / 60.0
        self._throttle_threshold = throttle_threshold
        self._tokens = float(self._max)
        self._last = initial_time if initial_time is not None else time.monotonic()
        self._lock = threading.Lock()
        self.requests_made = 0
        self.throttled_events = 0

    def _refill(self, now: float) -> None:
        # Never rewind _last backward (prevents synthetic clock bursts).
        if now <= self._last:
            return
        elapsed = now - self._last
        self._tokens = min(float(self._max), self._tokens + elapsed * self._rate_per_s)
        self._last = now

    def utilization(self, now: float | None = None) -> float:
        t = now if now is not None else time.monotonic()
        with self._lock:
            self._refill(t)
            return 1.0 - (self._tokens / float(self._max))

    def try_acquire(self, cost: float = 1.0, now: float | None = None) -> Tuple[bool, float]:
        """Return (allowed, recommended_backoff_seconds)."""
        t = now if now is not None else time.monotonic()
        with self._lock:
            self._refill(t)
            used_ratio = 1.0 - (self._tokens / float(self._max))
            if used_ratio >= self._throttle_threshold:
                self.throttled_events += 1
            if self._tokens < cost:
                wait_s = (cost - self._tokens) / self._rate_per_s
                return False, wait_s
            self._tokens -= cost
            self.requests_made += 1
            backoff = 0.0
            if (1.0 - (self._tokens / float(self._max))) >= self._throttle_threshold:
                backoff = max(0.1, 1.0 / self._rate_per_s)
            return True, backoff


class MarketRegistry:
    """Hot, concurrent-safe registry of strictly eligible Predict.fun BNB markets."""

    def __init__(self, settings: Settings) -> None:
        self._s = settings
        self._lock = threading.RLock()
        self._markets: Dict[str, MarketMetadata] = {}
        self._fingerprints: Dict[str, Tuple] = {}
        self._last_scan_ts: float = 0.0
        self._cached_listing: List[MarketMetadata] = []

    def is_eligible(self, meta: MarketMetadata, now_s: float) -> Tuple[bool, ReasonCode | None, str]:
        """Deterministic strict filter: Predict.fun + BNB + tradable + metadata completeness + secondary filters."""
        if not meta.market_id or not meta.market_id.strip():
            return False, ReasonCode.DATA_INTEGRITY_ALERT, "Blank market_id"
        if meta.venue.strip().lower() != "predict.fun":
            return False, ReasonCode.NON_BNB_REJECTED, f"Disallowed venue: {meta.venue}"
        if meta.underlying.strip().upper() != "BNB":
            return False, ReasonCode.NON_BNB_REJECTED, f"Underlying {meta.underlying!r} != BNB"
        if meta.status != MarketStatus.TRADABLE:
            return False, ReasonCode.MARKET_NOT_TRADABLE, f"Status={meta.status.value}"

        # Required registry metadata integrity checks (Section 1).
        if not meta.yes_token_id or not meta.no_token_id:
            return False, ReasonCode.DATA_INTEGRITY_ALERT, "Missing YES/NO outcome token IDs"
        if meta.yes_token_id == meta.no_token_id:
            return False, ReasonCode.DATA_INTEGRITY_ALERT, "Identical YES and NO token IDs"
        if meta.price_tick <= ZERO or meta.price_tick >= ONE or not is_multiple_of(ONE, meta.price_tick):
            return False, ReasonCode.PRECISION_VIOLATION, f"Invalid price_tick={meta.price_tick}"
        if meta.size_step <= ZERO:
            return False, ReasonCode.PRECISION_VIOLATION, f"Invalid size_step={meta.size_step}"
        if not (0 <= meta.fee_rate_bps <= 10000):
            return False, ReasonCode.DATA_INTEGRITY_ALERT, f"Invalid fee_rate_bps={meta.fee_rate_bps}"
        if not meta.settlement_rules or not meta.settlement_rules.strip():
            return False, ReasonCode.UNVERIFIED_RELATIONSHIP, "Empty settlement_rules"

        # Expiration bounds.
        tte = meta.expiration_ts - now_s
        if tte <= 0:
            return False, ReasonCode.MARKET_EXPIRED, f"Expired {-tte:.1f}s ago"
        if tte < self._s.min_time_to_expiration_s:
            return False, ReasonCode.MARKET_NOT_TRADABLE, f"TTE {tte:.0f}s < min {self._s.min_time_to_expiration_s:.0f}s"
        if tte > self._s.max_time_to_expiration_s:
            return False, ReasonCode.MARKET_NOT_TRADABLE, f"TTE {tte:.0f}s > max {self._s.max_time_to_expiration_s:.0f}s"

        # Configurable secondary filters.
        if meta.estimated_liquidity_usd < self._s.min_market_liquidity_usd:
            return False, ReasonCode.INSUFFICIENT_LIQUIDITY, f"liq={meta.estimated_liquidity_usd} < {self._s.min_market_liquidity_usd}"
        if self._s.allowed_series and meta.series_id not in self._s.allowed_series:
            return False, ReasonCode.MARKET_NOT_TRADABLE, f"Series {meta.series_id!r} filtered out"

        thresholds = [x for x in (meta.threshold_low, meta.threshold_high) if x is not None]
        if self._s.min_threshold is not None and thresholds:
            if any(x < self._s.min_threshold for x in thresholds):
                return False, ReasonCode.MARKET_NOT_TRADABLE, f"Threshold below min_threshold={self._s.min_threshold}"
        if self._s.max_threshold is not None and thresholds:
            if any(x > self._s.max_threshold for x in thresholds):
                return False, ReasonCode.MARKET_NOT_TRADABLE, f"Threshold above max_threshold={self._s.max_threshold}"

        return True, None, "ELIGIBLE"

    @staticmethod
    def _fingerprint(m: MarketMetadata) -> Tuple:
        """Contract-critical fingerprint; changes here trigger relationship re-eval & opp invalidation."""
        return (
            m.status, m.expiration_ts, m.fee_rate_bps, m.price_tick, m.size_step,
            m.yes_token_id, m.no_token_id, m.min_order_size,
            m.resolution_source.normalized_key(), m.settlement_rules, m.tie_break_rule,
            m.void_policy, m.threshold_low, m.threshold_high, m.group_id, m.series_id,
            m.event_id, m.category_label, m.condition_type, m.direction,
            m.observation_mode, m.observation_window_start, m.observation_window_end,
            m.outcome_set,
        )

    def apply_listing(self, raw_markets: Iterable[MarketMetadata], now_s: float | None = None) -> DiscoveryDiff:
        """Apply differential update from market discovery endpoint; update cache & emit diffs."""
        t = now_s if now_s is not None else time.time()
        added: list[MarketMetadata] = []
        updated: list[MarketMetadata] = []
        removed: list[str] = []
        rejected: list[Tuple[str, ReasonCode, str]] = []
        seen_raw_ids: Set[str] = set()
        seen_eligible: Set[str] = set()

        with self._lock:
            self._last_scan_ts = t
            for meta in raw_markets:
                if meta.market_id in seen_raw_ids:
                    rejected.append((meta.market_id, ReasonCode.DATA_INTEGRITY_ALERT, "Duplicate market_id in listing"))
                    continue
                seen_raw_ids.add(meta.market_id)

                ok, reason, detail = self.is_eligible(meta, t)
                if not ok:
                    rejected.append((meta.market_id, reason or ReasonCode.MARKET_NOT_TRADABLE, detail))
                    continue

                seen_eligible.add(meta.market_id)
                fp = self._fingerprint(meta)
                prev_fp = self._fingerprints.get(meta.market_id)
                if prev_fp is None:
                    self._markets[meta.market_id] = meta
                    self._fingerprints[meta.market_id] = fp
                    added.append(meta)
                elif prev_fp != fp:
                    self._markets[meta.market_id] = meta
                    self._fingerprints[meta.market_id] = fp
                    updated.append(meta)
                else:
                    # Refresh operational stats (activity_score, estimated_liquidity_usd) in-place
                    # without triggering unnecessary relationship/opportunity invalidation.
                    self._markets[meta.market_id] = meta

            for existing_id in list(self._markets.keys()):
                if existing_id not in seen_eligible:
                    self._markets.pop(existing_id, None)
                    self._fingerprints.pop(existing_id, None)
                    removed.append(existing_id)

            self._cached_listing = list(self._markets.values())

        return DiscoveryDiff(tuple(added), tuple(updated), tuple(removed), tuple(rejected), from_cache=False)

    def sweep_expired(self, now_s: float | None = None) -> Tuple[str, ...]:
        """Evict any active markets that crossed expiration_ts (or min_tte) between REST polls."""
        t = now_s if now_s is not None else time.time()
        expired_ids: list[str] = []
        with self._lock:
            for mid, meta in list(self._markets.items()):
                tte = meta.expiration_ts - t
                if tte <= 0 or tte < self._s.min_time_to_expiration_s:
                    self._markets.pop(mid, None)
                    self._fingerprints.pop(mid, None)
                    expired_ids.append(mid)
            if expired_ids:
                self._cached_listing = list(self._markets.values())
        return tuple(expired_ids)

    def adaptive_scan_interval_s(self, now_s: float | None = None) -> float:
        """Shorten scan interval automatically when active BNB markets near expiration or heat up."""
        t = now_s if now_s is not None else time.time()
        with self._lock:
            if not self._markets:
                return self._s.base_scan_interval_s
            min_tte = min(m.expiration_ts - t for m in self._markets.values())
            max_act = max(m.activity_score for m in self._markets.values())
        if min_tte <= self._s.urgent_tte_threshold_s or max_act >= 2.0:
            return self._s.urgent_scan_interval_s
        return self._s.base_scan_interval_s

    def cache_valid(self, now_s: float | None = None) -> bool:
        t = now_s if now_s is not None else time.time()
        with self._lock:
            if self._last_scan_ts <= 0.0:
                return False
            return (t - self._last_scan_ts) < self._s.cache_ttl_s

    def get(self, market_id: str, now_s: float | None = None) -> MarketMetadata | None:
        with self._lock:
            meta = self._markets.get(market_id)
            if meta is not None and now_s is not None and meta.expiration_ts <= now_s:
                return None
            return meta

    def snapshot_all(self) -> Dict[str, MarketMetadata]:
        with self._lock:
            return dict(self._markets)

    def count(self) -> int:
        with self._lock:
            return len(self._markets)
