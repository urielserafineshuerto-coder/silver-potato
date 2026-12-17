"""Capital, risk, concentration, and drawdown circuit-breaker controls (Section 10)."""

from __future__ import annotations

import threading
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Dict, Mapping, Tuple

from .config import Settings
from .types import ReasonCode, ZERO


@dataclass(frozen=True, slots=True)
class RiskDecision:
    approved: bool
    reason: ReasonCode | None = None
    detail: str = ""


@dataclass
class PaperPortfolioState:
    initial_capital: Decimal
    cash_available: Decimal
    locked_capital: Decimal = ZERO
    realized_pnl: Decimal = ZERO
    daily_pnl: Decimal = ZERO
    peak_equity: Decimal = ZERO
    unhedged_exposure: Decimal = ZERO
    max_unhedged_exposure_seen: Decimal = ZERO
    market_exposure: Dict[str, Decimal] = field(default_factory=dict)
    series_exposure: Dict[str, Decimal] = field(default_factory=dict)
    active_positions: int = 0

    def __post_init__(self) -> None:
        if self.peak_equity == ZERO:
            self.peak_equity = self.initial_capital

    @property
    def equity(self) -> Decimal:
        return self.cash_available + self.locked_capital

    @property
    def drawdown_pct(self) -> Decimal:
        if self.peak_equity <= ZERO:
            return ZERO
        dd = self.peak_equity - self.equity
        return dd / self.peak_equity if dd > ZERO else ZERO

    @property
    def capital_utilization(self) -> Decimal:
        total = self.equity
        if total <= ZERO:
            return ZERO
        return self.locked_capital / total


class RiskManager:
    """Thread-safe portfolio risk gate enforced before every simulated paper fill."""

    def __init__(self, settings: Settings) -> None:
        self._s = settings
        self._lock = threading.RLock()
        self.portfolio = PaperPortfolioState(
            initial_capital=settings.total_paper_capital_usd,
            cash_available=settings.total_paper_capital_usd,
            peak_equity=settings.total_paper_capital_usd,
        )
        self._halted_reason: ReasonCode | None = None

    def check_circuit_breakers(self) -> RiskDecision:
        with self._lock:
            if self._halted_reason is not None:
                return RiskDecision(False, self._halted_reason, "Risk circuit breaker tripped")
            if self.portfolio.daily_pnl <= -self._s.daily_loss_limit_usd:
                self._halted_reason = ReasonCode.CIRCUIT_BREAKER_DAILY_LOSS
                return RiskDecision(
                    False,
                    self._halted_reason,
                    f"daily_pnl={self.portfolio.daily_pnl} <= -{self._s.daily_loss_limit_usd}",
                )
            if self.portfolio.drawdown_pct >= self._s.max_drawdown_pct:
                self._halted_reason = ReasonCode.CIRCUIT_BREAKER_DRAWDOWN
                return RiskDecision(
                    False,
                    self._halted_reason,
                    f"drawdown={self.portfolio.drawdown_pct:.4f} >= {self._s.max_drawdown_pct}",
                )
            return RiskDecision(True)

    def trip_breaker(self, reason: ReasonCode) -> None:
        with self._lock:
            self._halted_reason = reason

    def reset_breaker(self) -> None:
        with self._lock:
            self._halted_reason = None

    def remaining_capital_for_market(self, market_id: str) -> Decimal:
        with self._lock:
            used = self.portfolio.market_exposure.get(market_id, ZERO)
            rem = self._s.max_capital_per_market_usd - used
            return rem if rem > ZERO else ZERO

    def evaluate_trade(
        self,
        required_capital: Decimal,
        per_market_capital: Mapping[str, Decimal],
        per_series_capital: Mapping[str, Decimal],
        estimated_unhedged: Decimal = ZERO,
    ) -> RiskDecision:
        if estimated_unhedged < ZERO:
            raise ValueError(f"estimated_unhedged must be >= 0, got {estimated_unhedged}")
        for mid, cap in per_market_capital.items():
            if cap < ZERO:
                raise ValueError(f"Negative per-market capital for {mid}: {cap}")
        for sid, cap in per_series_capital.items():
            if cap < ZERO:
                raise ValueError(f"Negative per-series capital for {sid}: {cap}")
        with self._lock:
            cb = self.check_circuit_breakers()
            if not cb.approved:
                return cb
            p = self.portfolio
            if required_capital <= ZERO:
                return RiskDecision(False, ReasonCode.BELOW_MIN_PROFIT, "Required capital <= 0")
            if required_capital > self._s.max_capital_per_opportunity_usd:
                return RiskDecision(
                    False,
                    ReasonCode.RISK_CAPITAL_EXCEEDED,
                    f"{required_capital} > max_capital_per_opportunity {self._s.max_capital_per_opportunity_usd}",
                )
            if required_capital > p.cash_available:
                return RiskDecision(
                    False,
                    ReasonCode.RISK_CAPITAL_EXCEEDED,
                    f"{required_capital} > cash_available {p.cash_available}",
                )
            if (p.locked_capital + required_capital) > self._s.max_concurrent_exposure_usd:
                return RiskDecision(
                    False,
                    ReasonCode.RISK_CONCURRENT_EXCEEDED,
                    f"concurrent {p.locked_capital + required_capital} > {self._s.max_concurrent_exposure_usd}",
                )
            if (p.unhedged_exposure + estimated_unhedged) > self._s.max_unhedged_exposure_usd:
                return RiskDecision(
                    False,
                    ReasonCode.RISK_UNHEDGED_EXCEEDED,
                    f"unhedged {p.unhedged_exposure + estimated_unhedged} > {self._s.max_unhedged_exposure_usd}",
                )
            for mid, cap in per_market_capital.items():
                cur = p.market_exposure.get(mid, ZERO)
                if cur + cap > self._s.max_capital_per_market_usd:
                    return RiskDecision(
                        False,
                        ReasonCode.RISK_MARKET_LIMIT_EXCEEDED,
                        f"market {mid}: {cur + cap} > {self._s.max_capital_per_market_usd}",
                    )
            base_capital = min(self._s.total_paper_capital_usd, max(ZERO, p.equity))
            max_series_usd = base_capital * self._s.max_series_concentration_pct
            for sid, cap in per_series_capital.items():
                if not sid:
                    continue
                cur = p.series_exposure.get(sid, ZERO)
                if cur + cap > max_series_usd:
                    return RiskDecision(
                        False,
                        ReasonCode.RISK_CONCENTRATION_EXCEEDED,
                        f"series {sid}: {cur + cap} > {max_series_usd}",
                    )
            return RiskDecision(True)

    def reserve_position(
        self,
        required_capital: Decimal,
        per_market_capital: Mapping[str, Decimal],
        per_series_capital: Mapping[str, Decimal],
        unhedged_amount: Decimal = ZERO,
    ) -> None:
        if required_capital < ZERO or unhedged_amount < ZERO:
            raise ValueError("reserve_position requires non-negative capital and unhedged_amount")
        with self._lock:
            p = self.portfolio
            p.cash_available -= required_capital
            p.locked_capital += required_capital
            p.active_positions += 1
            p.unhedged_exposure += unhedged_amount
            if p.unhedged_exposure > p.max_unhedged_exposure_seen:
                p.max_unhedged_exposure_seen = p.unhedged_exposure
            for mid, cap in per_market_capital.items():
                if cap < ZERO:
                    raise ValueError(f"Negative per-market reserve for {mid}: {cap}")
                p.market_exposure[mid] = p.market_exposure.get(mid, ZERO) + cap
            for sid, cap in per_series_capital.items():
                if cap < ZERO:
                    raise ValueError(f"Negative per-series reserve for {sid}: {cap}")
                if sid:
                    p.series_exposure[sid] = p.series_exposure.get(sid, ZERO) + cap

    def settle_position(
        self,
        released_capital: Decimal,
        realized_pnl: Decimal,
        per_market_capital: Mapping[str, Decimal],
        per_series_capital: Mapping[str, Decimal],
        unhedged_released: Decimal = ZERO,
    ) -> None:
        if released_capital < ZERO or unhedged_released < ZERO:
            raise ValueError("settle_position requires non-negative released_capital and unhedged_released")
        with self._lock:
            p = self.portfolio
            p.locked_capital = max(ZERO, p.locked_capital - released_capital)
            p.cash_available += released_capital + realized_pnl
            p.realized_pnl += realized_pnl
            p.daily_pnl += realized_pnl
            p.unhedged_exposure = max(ZERO, p.unhedged_exposure - unhedged_released)
            p.active_positions = max(0, p.active_positions - 1)
            for mid, cap in per_market_capital.items():
                rem = p.market_exposure.get(mid, ZERO) - cap
                if rem <= ZERO:
                    p.market_exposure.pop(mid, None)
                else:
                    p.market_exposure[mid] = rem
            for sid, cap in per_series_capital.items():
                if sid:
                    rem = p.series_exposure.get(sid, ZERO) - cap
                    if rem <= ZERO:
                        p.series_exposure.pop(sid, None)
                    else:
                        p.series_exposure[sid] = rem
            if p.equity > p.peak_equity:
                p.peak_equity = p.equity
            # Immediately latch circuit breakers if settlement breached daily loss or drawdown.
            self.check_circuit_breakers()
