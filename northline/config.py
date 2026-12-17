"""Immutable, safety-locked configuration loader for Northline 2.0.

Guarantees:
- `assets` is permanently exposed and locked to `("BNB",)`.
- `allowed_venue` is permanently locked to `"predict.fun"`.
- `paper_only` is permanently locked to `True`.
- Cross-platform: uses stdlib `tomllib` on Python 3.11+, `tomli` if installed,
  or a clean built-in TOML subset parser on Python 3.10 so no external dependency
  is strictly required.
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from decimal import Decimal
from pathlib import Path
from typing import Any, Tuple

from .types import SafetyViolationError, ZERO, to_decimal

try:
    import tomllib  # type: ignore[import-not-found]
except ModuleNotFoundError:  # Python 3.10
    try:
        import tomli as tomllib  # type: ignore[no-redef]
    except ModuleNotFoundError:
        tomllib = None


def _parse_toml_value(raw: str) -> Any:
    val = raw.strip()
    if val.startswith('"') and val.endswith('"'):
        return val[1:-1]
    if val.startswith("'") and val.endswith("'"):
        return val[1:-1]
    if val.lower() == "true":
        return True
    if val.lower() == "false":
        return False
    if val.startswith("[") and val.endswith("]"):
        inner = val[1:-1].strip()
        if not inner:
            return []
        return [_parse_toml_value(item) for item in inner.split(",")]
    if re.fullmatch(r"-?\d+", val):
        return int(val)
    if re.fullmatch(r"-?\d+\.\d+", val):
        return float(val)
    return val


def _fallback_parse_toml(text: str) -> dict[str, dict[str, Any]]:
    """Minimal TOML table parser for Python 3.10 environments without tomli."""
    data: dict[str, dict[str, Any]] = {}
    section = ""
    for line in text.splitlines():
        # Strip comments outside quotes.
        cleaned_chars = []
        in_quote: str | None = None
        for ch in line:
            if ch in ('"', "'"):
                if in_quote == ch:
                    in_quote = None
                elif in_quote is None:
                    in_quote = ch
            elif ch == "#" and in_quote is None:
                break
            cleaned_chars.append(ch)
        stripped = "".join(cleaned_chars).strip()
        if not stripped:
            continue
        if stripped.startswith("[") and stripped.endswith("]"):
            section = stripped[1:-1].strip()
            data.setdefault(section, {})
            continue
        if "=" in stripped:
            key, raw_val = stripped.split("=", 1)
            target = data.setdefault(section, {}) if section else data
            target[key.strip()] = _parse_toml_value(raw_val)
    return data


def _read_toml_file(path: Path) -> dict[str, Any]:
    raw_bytes = path.read_bytes()
    if tomllib is not None:
        return tomllib.loads(raw_bytes.decode("utf-8"))
    return _fallback_parse_toml(raw_bytes.decode("utf-8"))


@dataclass(frozen=True)
class Settings:
    """Validated immutable engine settings.

    Note: `assets` is explicitly kept as a class-compatible/instance attribute
    `("BNB",)` so both `Settings.assets` and `settings.assets` resolve reliably.
    """

    # Hard safety locks (defaults also exposed at class level for inspection).
    allowed_venue: str = "predict.fun"
    assets: Tuple[str, ...] = ("BNB",)
    paper_only: bool = True

    # Predict.fun read-only connector
    mode: str = "replay"  # "replay" | "live_read_only"
    rest_base_url: str = "https://api.predict.fun"
    ws_url: str = "wss://ws.predict.fun/ws"
    api_key_env: str = "PREDICT_FUN_API_KEY"
    markets_path: str = "/v1/markets"
    orderbook_path_template: str = "/v1/markets/{market_id}/orderbook"
    ws_permessage_deflate: bool = True
    request_timeout_s: float = 5.0
    max_requests_per_minute: int = 120
    throttle_threshold: float = 0.80

    # Discovery & lifecycle
    base_scan_interval_s: float = 15.0
    urgent_scan_interval_s: float = 3.0
    urgent_tte_threshold_s: float = 1800.0
    cache_ttl_s: float = 10.0
    min_market_liquidity_usd: Decimal = Decimal("10.00")
    min_time_to_expiration_s: float = 0.0
    max_time_to_expiration_s: float = 2_592_000.0
    min_threshold: Decimal | None = None
    max_threshold: Decimal | None = None

    # Order book normalization
    max_staleness_ms: float = 2500.0
    exclude_pending_settlement: bool = True
    strict_crossed_check: bool = True
    strict_complement_check: bool = True

    # Fee model
    referral_discount_verified: bool = False
    referral_discount_fraction: Decimal = Decimal("0.0")
    fee_buy_mode: str = "shares_by_price"  # "shares_by_price" | "direct_shares"

    # Execution & simulation
    slippage_buffer_bps: int = 10
    safety_buffer_usd: Decimal = Decimal("0.02")
    max_slippage_bps: int = 250
    min_order_size: Decimal = Decimal("1")
    max_sizing_breakpoints: int = 64
    default_execution_latency_ms: float = 120.0
    adverse_drift_bps_per_sec: int = 5
    settlement_delay_s: float = 7200.0
    passive_queue_decay: Decimal = Decimal("0.25")
    partial_fill_probability: Decimal = Decimal("0.05")
    leg_failure_probability: Decimal = Decimal("0.01")

    # Opportunity thresholds
    min_guaranteed_profit_usd: Decimal = Decimal("0.05")
    min_net_edge_bps: int = 15
    prefilter_min_edge_bps: int = 5
    min_settlement_confidence: Decimal = Decimal("1.0")

    # Risk & portfolio controls (default $300 paper bankroll)
    total_paper_capital_usd: Decimal = Decimal("300.00")
    max_capital_per_opportunity_usd: Decimal = Decimal("100.00")
    max_capital_per_market_usd: Decimal = Decimal("150.00")
    max_concurrent_exposure_usd: Decimal = Decimal("250.00")
    max_unhedged_exposure_usd: Decimal = Decimal("25.00")
    max_series_concentration_pct: Decimal = Decimal("0.60")
    daily_loss_limit_usd: Decimal = Decimal("15.00")
    max_drawdown_pct: Decimal = Decimal("0.10")

    # Engine concurrency & circuit breakers
    max_queue_size: int = 4096
    worker_count: int = 4
    invalidation_grace_ms: float = 5.0
    max_latency_p99_ms: float = 250.0
    max_data_quality_error_rate: float = 0.25
    backpressure_drop_policy: str = "coalesce_stale"

    # Storage
    ledger_db_path: str = "northline_ledger.db"
    history_db_path: str = "northline_history.db"
    max_history_gap_ms: float = 5000.0

    # Extra validated secondary filters
    allowed_series: Tuple[str, ...] = field(default_factory=tuple)

    def __post_init__(self) -> None:
        normalized_assets = tuple(a.strip().upper() for a in self.assets)
        object.__setattr__(self, "assets", normalized_assets)
        if normalized_assets != ("BNB",):
            raise SafetyViolationError(
                f"Absolute prohibition breached: assets must be exclusively ('BNB',), got {normalized_assets}"
            )
        if self.allowed_venue.strip().lower() != "predict.fun":
            raise SafetyViolationError(
                f"Absolute prohibition breached: allowed_venue must be 'predict.fun', got {self.allowed_venue!r}"
            )
        if not self.paper_only:
            raise SafetyViolationError(
                "Absolute prohibition breached: Northline 2.0 is strictly paper_only=True"
            )
        if self.mode not in ("replay", "live_read_only"):
            raise SafetyViolationError(
                f"Unsupported mode {self.mode!r}; only 'replay' and 'live_read_only' are permitted"
            )
        if self.fee_buy_mode not in ("shares_by_price", "direct_shares"):
            raise ValueError(f"Invalid fee_buy_mode: {self.fee_buy_mode!r}")
        if not (ZERO <= self.referral_discount_fraction <= Decimal("0.50")):
            raise ValueError(
                f"referral_discount_fraction out of safe range [0, 0.50]: {self.referral_discount_fraction}"
            )
        if self.total_paper_capital_usd <= ZERO:
            raise ValueError("total_paper_capital_usd must be positive")
        if self.max_capital_per_opportunity_usd <= ZERO or self.max_capital_per_opportunity_usd > self.total_paper_capital_usd:
            raise ValueError("max_capital_per_opportunity_usd must be in (0, total_paper_capital_usd]")
        if self.max_queue_size < 1:
            raise ValueError("max_queue_size must be >= 1")
        if self.worker_count < 1:
            raise ValueError("worker_count must be >= 1")
        if self.max_staleness_ms <= 0:
            raise ValueError("max_staleness_ms must be > 0")
        if self.min_time_to_expiration_s < 0 or self.max_time_to_expiration_s <= self.min_time_to_expiration_s:
            raise ValueError("Invalid time-to-expiration bounds")
        if self.min_threshold is not None and self.max_threshold is not None and self.min_threshold > self.max_threshold:
            raise ValueError("min_threshold must be <= max_threshold")


def load_settings(config_path: str | Path | None = None, **overrides: Any) -> Settings:
    """Load Settings from TOML file, apply NORTHLINE_* env overrides and explicit kwargs."""
    raw: dict[str, Any] = {}
    if config_path is not None:
        p = Path(config_path)
        if p.exists():
            raw = _read_toml_file(p)
    else:
        default_p = Path(__file__).resolve().parent.parent / "config.default.toml"
        if default_p.exists():
            raw = _read_toml_file(default_p)

    flat: dict[str, Any] = {}
    for section_name, section_val in raw.items():
        if isinstance(section_val, dict):
            for k, v in section_val.items():
                flat[k] = v
        else:
            flat[section_name] = section_val

    # Convert known Decimal and tuple fields safely.
    decimal_fields = {
        "min_market_liquidity_usd",
        "min_threshold",
        "max_threshold",
        "referral_discount_fraction",
        "safety_buffer_usd",
        "min_order_size",
        "passive_queue_decay",
        "partial_fill_probability",
        "leg_failure_probability",
        "min_guaranteed_profit_usd",
        "min_settlement_confidence",
        "total_paper_capital_usd",
        "max_capital_per_opportunity_usd",
        "max_capital_per_market_usd",
        "max_concurrent_exposure_usd",
        "max_unhedged_exposure_usd",
        "max_series_concentration_pct",
        "daily_loss_limit_usd",
        "max_drawdown_pct",
    }
    tuple_fields = {"assets", "allowed_series"}

    # Environment overrides (only safe operational params; safety locks still validated).
    env_map = {
        "NORTHLINE_MODE": ("mode", str),
        "NORTHLINE_ASSETS": ("assets", lambda s: tuple(x.strip() for x in s.split(",") if x.strip())),
        "NORTHLINE_VENUE": ("allowed_venue", str),
        "NORTHLINE_PAPER_ONLY": ("paper_only", lambda s: s.strip().lower() not in ("0", "false", "no")),
        "NORTHLINE_CAPITAL_USD": ("total_paper_capital_usd", to_decimal),
        "NORTHLINE_LEDGER_DB": ("ledger_db_path", str),
        "NORTHLINE_HISTORY_DB": ("history_db_path", str),
    }
    for env_key, (field_name, converter) in env_map.items():
        if env_key in os.environ:
            flat[field_name] = converter(os.environ[env_key])

    flat.update(overrides)

    kwargs: dict[str, Any] = {}
    valid_names = set(Settings.__dataclass_fields__.keys())
    for k, v in flat.items():
        if k not in valid_names:
            continue
        if k in decimal_fields:
            kwargs[k] = None if v is None else to_decimal(v)
        elif k in tuple_fields:
            kwargs[k] = tuple(v) if isinstance(v, (list, tuple, set)) else (str(v),)
        else:
            kwargs[k] = v

    return Settings(**kwargs)
