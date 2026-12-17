"""Core immutable domain types, fixed-point helpers, enums, and reason codes."""

from __future__ import annotations

from dataclasses import dataclass, field
from decimal import Decimal, ROUND_CEILING, ROUND_FLOOR, ROUND_HALF_UP, getcontext
from enum import Enum
from typing import Tuple

# High working context precision so intermediate divisions never leak float drift.
getcontext().prec = 38

ZERO = Decimal("0")
ONE = Decimal("1")
BPS_DENOM = Decimal("10000")


def to_decimal(value: object) -> Decimal:
    """Safely convert numeric/string inputs into exact Decimal without float artifacts."""
    if isinstance(value, Decimal):
        if value.is_nan() or value.is_infinite():
            raise ValueError(f"Non-finite Decimal value: {value}")
        return value
    if isinstance(value, bool):
        raise TypeError("Boolean cannot be converted to Decimal")
    if isinstance(value, int):
        return Decimal(value)
    if isinstance(value, str):
        d = Decimal(value.strip())
    elif isinstance(value, float):
        d = Decimal(str(value))
    else:
        raise TypeError(f"Unsupported type for Decimal conversion: {type(value).__name__}")
    if d.is_nan() or d.is_infinite():
        raise ValueError(f"Non-finite Decimal value: {value}")
    return d


def quantize_floor(value: Decimal, quantum: Decimal) -> Decimal:
    """Round conservatively DOWN to an exact step/quantum."""
    if quantum <= ZERO:
        raise ValueError(f"Quantum must be positive, got {quantum}")
    return (value / quantum).to_integral_value(rounding=ROUND_FLOOR) * quantum


def quantize_ceil(value: Decimal, quantum: Decimal) -> Decimal:
    """Round conservatively UP to an exact step/quantum."""
    if quantum <= ZERO:
        raise ValueError(f"Quantum must be positive, got {quantum}")
    return (value / quantum).to_integral_value(rounding=ROUND_CEILING) * quantum


def quantize_price(value: Decimal, tick_size: Decimal) -> Decimal:
    """Round price to exact tick_size using standard nearest check for complement symmetry."""
    if tick_size <= ZERO:
        raise ValueError(f"tick_size must be positive, got {tick_size}")
    steps = (value / tick_size).to_integral_value(rounding=ROUND_HALF_UP)
    return steps * tick_size


def is_multiple_of(value: Decimal, step: Decimal) -> bool:
    """Check whether value is an exact integer multiple of step."""
    if step <= ZERO:
        return False
    return (value % step) == ZERO


class Side(str, Enum):
    BUY = "BUY"
    SELL = "SELL"


class Outcome(str, Enum):
    YES = "YES"  # indexSet 1 (canonical shared book side)
    NO = "NO"    # indexSet 2 (derived complement)


class MarketStatus(str, Enum):
    TRADABLE = "TRADABLE"
    HALTED = "HALTED"
    RESOLVING = "RESOLVING"
    RESOLVED = "RESOLVED"
    EXPIRED = "EXPIRED"
    DELISTED = "DELISTED"


class ConditionType(str, Enum):
    GREATER_THAN = "GREATER_THAN"
    GREATER_OR_EQUAL = "GREATER_OR_EQUAL"
    LESS_THAN = "LESS_THAN"
    LESS_OR_EQUAL = "LESS_OR_EQUAL"
    RANGE = "RANGE"              # [low, high) or configurable open/closed bounds
    UP = "UP"                    # S_end > S_start (or >= based on tie_break)
    DOWN = "DOWN"                # S_end < S_start (or <= based on tie_break)
    CATEGORY = "CATEGORY"        # Discrete mutually exclusive bucket in an event group


class Direction(str, Enum):
    ABOVE = "ABOVE"
    BELOW = "BELOW"
    UP = "UP"
    DOWN = "DOWN"
    BETWEEN = "BETWEEN"
    EXACT = "EXACT"


class ObservationMode(str, Enum):
    SPOT_AT_EXPIRY = "SPOT_AT_EXPIRY"
    TOUCH_ANYTIME = "TOUCH_ANYTIME"
    TWAP = "TWAP"
    INTERVAL_CLOSE = "INTERVAL_CLOSE"


class TieBreakRule(str, Enum):
    STRICT_GT_YES = "STRICT_GT_YES"      # Exact tie resolves NO (for >)
    GTE_YES = "GTE_YES"                  # Exact tie resolves YES (for >=)
    STRICT_LT_YES = "STRICT_LT_YES"      # Exact tie resolves NO (for <)
    LTE_YES = "LTE_YES"                  # Exact tie resolves YES (for <=)
    REFUND_ON_TIE = "REFUND_ON_TIE"      # Exact tie voids/refunds 0.50 or collateral
    UNKNOWN = "UNKNOWN"


class VoidPolicy(str, Enum):
    REFUND_COST = "REFUND_COST"
    PAY_HALF = "PAY_HALF"
    EXTEND_WINDOW = "EXTEND_WINDOW"
    UNKNOWN = "UNKNOWN"


class StrategyKind(str, Enum):
    IMPLICATION = "A_IMPLICATION"
    EXHAUSTIVE = "B_EXHAUSTIVE"
    RELATED_MARKET = "C_RELATED_MARKET"
    CROSS_EXPIRATION = "D_CROSS_EXPIRATION"
    CONSISTENCY = "E_CONSISTENCY"


class Classification(str, Enum):
    PAPER_TEST = "PAPER_TEST"
    WATCH = "WATCH"
    INVESTIGATE = "INVESTIGATE"
    REJECT = "REJECT"


class LifecycleState(str, Enum):
    DETECTED = "DETECTED"
    VALIDATED = "VALIDATED"
    SIZED = "SIZED"
    PAPER_SIMULATED = "PAPER_SIMULATED"
    ACTIVE = "ACTIVE"
    EXPIRED = "EXPIRED"
    INVALIDATED = "INVALIDATED"
    SETTLED = "SETTLED"


VALID_LIFECYCLE_TRANSITIONS = {
    LifecycleState.DETECTED: {LifecycleState.VALIDATED, LifecycleState.INVALIDATED, LifecycleState.EXPIRED},
    LifecycleState.VALIDATED: {LifecycleState.SIZED, LifecycleState.INVALIDATED, LifecycleState.EXPIRED},
    LifecycleState.SIZED: {LifecycleState.PAPER_SIMULATED, LifecycleState.ACTIVE, LifecycleState.INVALIDATED, LifecycleState.EXPIRED},
    LifecycleState.PAPER_SIMULATED: {LifecycleState.ACTIVE, LifecycleState.SETTLED, LifecycleState.INVALIDATED, LifecycleState.EXPIRED},
    LifecycleState.ACTIVE: {LifecycleState.SETTLED, LifecycleState.INVALIDATED, LifecycleState.EXPIRED},
    LifecycleState.EXPIRED: set(),
    LifecycleState.INVALIDATED: set(),
    LifecycleState.SETTLED: set(),
}


class ReasonCode(str, Enum):
    OK_VERIFIED_ARB = "OK_VERIFIED_ARB"
    NON_BNB_REJECTED = "NON_BNB_REJECTED"
    MARKET_NOT_TRADABLE = "MARKET_NOT_TRADABLE"
    MARKET_EXPIRED = "MARKET_EXPIRED"
    STALE_ORDERBOOK = "STALE_ORDERBOOK"
    CROSSED_ORDERBOOK = "CROSSED_ORDERBOOK"
    COMPLEMENT_INVARIANT_VIOLATION = "COMPLEMENT_INVARIANT_VIOLATION"
    PRECISION_VIOLATION = "PRECISION_VIOLATION"
    PENDING_SETTLEMENT_ONLY = "PENDING_SETTLEMENT_ONLY"
    UNVERIFIED_RELATIONSHIP = "UNVERIFIED_RELATIONSHIP"
    AI_PROPOSAL_UNVERIFIED = "AI_PROPOSAL_UNVERIFIED"
    RESOLUTION_SOURCE_MISMATCH = "RESOLUTION_SOURCE_MISMATCH"
    TIE_BREAK_MISMATCH = "TIE_BREAK_MISMATCH"
    VOID_POLICY_MISMATCH = "VOID_POLICY_MISMATCH"
    OBSERVATION_MODE_MISMATCH = "OBSERVATION_MODE_MISMATCH"
    PREFILTER_NO_EDGE = "PREFILTER_NO_EDGE"
    INSUFFICIENT_LIQUIDITY = "INSUFFICIENT_LIQUIDITY"
    EXCESSIVE_SLIPPAGE = "EXCESSIVE_SLIPPAGE"
    MIN_ORDER_SIZE_NOT_MET = "MIN_ORDER_SIZE_NOT_MET"
    NEGATIVE_WORST_CASE_SCENARIO = "NEGATIVE_WORST_CASE_SCENARIO"
    BELOW_MIN_PROFIT = "BELOW_MIN_PROFIT"
    BELOW_MIN_EDGE = "BELOW_MIN_EDGE"
    RISK_CAPITAL_EXCEEDED = "RISK_CAPITAL_EXCEEDED"
    RISK_MARKET_LIMIT_EXCEEDED = "RISK_MARKET_LIMIT_EXCEEDED"
    RISK_CONCURRENT_EXCEEDED = "RISK_CONCURRENT_EXCEEDED"
    RISK_UNHEDGED_EXCEEDED = "RISK_UNHEDGED_EXCEEDED"
    RISK_CONCENTRATION_EXCEEDED = "RISK_CONCENTRATION_EXCEEDED"
    CIRCUIT_BREAKER_DRAWDOWN = "CIRCUIT_BREAKER_DRAWDOWN"
    CIRCUIT_BREAKER_DAILY_LOSS = "CIRCUIT_BREAKER_DAILY_LOSS"
    CIRCUIT_BREAKER_DATA_QUALITY = "CIRCUIT_BREAKER_DATA_QUALITY"
    CIRCUIT_BREAKER_LATENCY = "CIRCUIT_BREAKER_LATENCY"
    DATA_INTEGRITY_ALERT = "DATA_INTEGRITY_ALERT"
    PARTIAL_FILL_RESIDUAL = "PARTIAL_FILL_RESIDUAL"
    FAILED_LEG_EVENT = "FAILED_LEG_EVENT"
    LOW_CONFIDENCE_WATCH = "LOW_CONFIDENCE_WATCH"


class SafetyViolationError(RuntimeError):
    """Raised when an absolute prohibition (non-BNB, live order, other venue, etc.) is breached."""


class InvariantViolationError(AssertionError):
    """Raised when a mathematical or order-book hard invariant fails."""


class LookAheadError(RuntimeError):
    """Raised by the causal replay engine if future information is accessed."""


@dataclass(frozen=True, slots=True)
class PriceLevel:
    """Single immutable order-book level (YES-indexed price and available executable shares)."""
    price: Decimal
    quantity: Decimal
    pending_quantity: Decimal = ZERO

    @property
    def executable_quantity(self) -> Decimal:
        avail = self.quantity - self.pending_quantity
        return avail if avail > ZERO else ZERO


@dataclass(frozen=True, slots=True)
class TopOfBook:
    """Ultra-lightweight TOB view for microsecond pre-filtering."""
    market_id: str
    ts_ms: float
    yes_best_bid: Decimal | None
    yes_best_bid_qty: Decimal
    yes_best_ask: Decimal | None
    yes_best_ask_qty: Decimal
    no_best_bid: Decimal | None
    no_best_bid_qty: Decimal
    no_best_ask: Decimal | None
    no_best_ask_qty: Decimal


@dataclass(frozen=True, slots=True)
class ResolutionSource:
    """Structured resolution oracle descriptor; never relies on free-text titles."""
    oracle: str
    feed_id: str
    aggregation: str
    fallback: str = "NONE"

    def normalized_key(self) -> Tuple[str, str, str, str]:
        return (
            self.oracle.strip().lower(),
            self.feed_id.strip().lower(),
            self.aggregation.strip().lower(),
            self.fallback.strip().lower(),
        )


@dataclass(frozen=True, slots=True)
class MarketMetadata:
    """Complete registry entry for an eligible Predict.fun BNB market."""
    market_id: str
    underlying: str
    venue: str
    yes_token_id: str
    no_token_id: str
    price_tick: Decimal
    size_step: Decimal
    fee_rate_bps: int
    status: MarketStatus
    expiration_ts: float
    series_id: str
    event_id: str
    resolution_source: ResolutionSource
    settlement_rules: str
    tie_break_rule: TieBreakRule = TieBreakRule.UNKNOWN
    void_policy: VoidPolicy = VoidPolicy.UNKNOWN
    condition_type: ConditionType = ConditionType.GREATER_OR_EQUAL
    direction: Direction = Direction.ABOVE
    observation_mode: ObservationMode = ObservationMode.SPOT_AT_EXPIRY
    observation_window_start: float = 0.0
    observation_window_end: float = 0.0
    threshold_low: Decimal | None = None
    threshold_high: Decimal | None = None
    category_label: str = ""
    group_id: str = ""
    title: str = ""  # Stored strictly for human observability — NEVER used for matching!
    outcome_set: Tuple[str, ...] = ("YES", "NO")
    min_order_size: Decimal = Decimal("1")
    estimated_liquidity_usd: Decimal = ZERO
    activity_score: float = 1.0
    extra: dict = field(default_factory=dict)
