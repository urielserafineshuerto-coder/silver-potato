"""Opportunity ranking, mandatory classification, and lifecycle state machine (Section 11)."""

from __future__ import annotations

from dataclasses import dataclass, field
from decimal import Decimal
from typing import List, Tuple

from .config import Settings
from .risk import RiskDecision
from .strategies.base import OpportunityCandidate
from .types import (
    Classification,
    LifecycleState,
    ONE,
    ReasonCode,
    VALID_LIFECYCLE_TRANSITIONS,
    ZERO,
)


@dataclass(frozen=True, slots=True)
class RankedOpportunity:
    opportunity: OpportunityCandidate
    classification: Classification
    reason_code: ReasonCode
    detail: str
    score: Decimal
    score_breakdown: dict


@dataclass
class OpportunityLifecycleRecord:
    opportunity_id: str
    state: LifecycleState = LifecycleState.DETECTED
    market_ids: Tuple[str, ...] = ()
    classification: Classification = Classification.WATCH
    reason_code: ReasonCode = ReasonCode.OK_VERIFIED_ARB
    history: List[tuple[float, LifecycleState, str]] = field(default_factory=list)

    def transition(self, new_state: LifecycleState, ts_ms: float, note: str = "") -> None:
        allowed = VALID_LIFECYCLE_TRANSITIONS[self.state]
        if new_state not in allowed:
            raise ValueError(f"Illegal lifecycle transition: {self.state.value} -> {new_state.value}")
        self.state = new_state
        self.history.append((ts_ms, new_state, note))


def classify_and_score(
    opp: OpportunityCandidate,
    settings: Settings,
    risk_decision: RiskDecision | None = None,
) -> RankedOpportunity:
    """Assign mandatory classification + reason code and compute 8-factor ranking score."""
    ev = opp.evaluation
    if opp.settlement_confidence < ONE or opp.settlement_confidence < settings.min_settlement_confidence:
        return RankedOpportunity(
            opp, Classification.INVESTIGATE, ReasonCode.UNVERIFIED_RELATIONSHIP,
            "Settlement confidence below 1.0; deterministic proof required", ZERO, {},
        )
    if ev is None or not opp.is_verified_arb or not ev.is_verified_arb or ev.guaranteed_profit <= ZERO:
        # Watch near-misses that almost cleared profitability; reject clear losers.
        if opp.reason_code in (ReasonCode.BELOW_MIN_PROFIT, ReasonCode.BELOW_MIN_EDGE):
            cls = Classification.WATCH
        elif opp.reason_code in (ReasonCode.UNVERIFIED_RELATIONSHIP, ReasonCode.AI_PROPOSAL_UNVERIFIED):
            cls = Classification.INVESTIGATE
        else:
            cls = Classification.REJECT
        return RankedOpportunity(opp, cls, opp.reason_code, opp.detail, ZERO, {})

    if risk_decision is not None and not risk_decision.approved:
        reason = risk_decision.reason or ReasonCode.RISK_CAPITAL_EXCEEDED
        is_breaker = reason in (
            ReasonCode.CIRCUIT_BREAKER_DRAWDOWN,
            ReasonCode.CIRCUIT_BREAKER_DAILY_LOSS,
            ReasonCode.CIRCUIT_BREAKER_DATA_QUALITY,
            ReasonCode.CIRCUIT_BREAKER_LATENCY,
        )
        cls = Classification.REJECT if is_breaker else Classification.WATCH
        return RankedOpportunity(opp, cls, reason, risk_decision.detail, ZERO, {})

    # 8-factor composite ranking (guaranteed profit and net edge dominate).
    guaranteed_profit = ev.guaranteed_profit
    net_edge_bps = ev.net_edge_bps
    size_score = min(Decimal("10"), max(ZERO, opp.selected_size / Decimal("50")))
    exec_risk_score = max(Decimal("0.50"), ONE - Decimal("0.15") * Decimal(max(0, len(opp.legs_desc) - 2)))
    settlement_score = opp.settlement_confidence
    freshness_score = min(
        ONE,
        max(ZERO, ONE - Decimal(str(opp.data_freshness_ms / max(settings.max_staleness_ms, 1.0)))),
    )
    tte_score = Decimal("1.0") if opp.min_time_to_expiration_s <= 86400 else Decimal("0.7")
    cap_util = (
        ev.required_capital / settings.max_capital_per_opportunity_usd
        if settings.max_capital_per_opportunity_usd > ZERO
        else ZERO
    )
    cap_eff_score = min(ONE, cap_util)

    # Weighted sum matching exact prompt priority order 1..8.
    score = (
        guaranteed_profit * Decimal("100")
        + net_edge_bps * Decimal("1.5")
        + size_score * Decimal("5")
        + exec_risk_score * Decimal("4")
        + settlement_score * Decimal("3")
        + freshness_score * Decimal("2")
        + tte_score * Decimal("1.5")
        + cap_eff_score * Decimal("1.0")
    )
    breakdown = {
        "guaranteed_profit": str(guaranteed_profit),
        "net_edge_bps": str(net_edge_bps),
        "size_score": str(size_score),
        "exec_risk_score": str(exec_risk_score),
        "settlement_score": str(settlement_score),
        "freshness_score": str(freshness_score),
        "tte_score": str(tte_score),
        "cap_eff_score": str(cap_eff_score),
    }
    return RankedOpportunity(
        opp,
        Classification.PAPER_TEST,
        ReasonCode.OK_VERIFIED_ARB,
        opp.detail,
        score,
        breakdown,
    )


def rank_opportunities(items: list[RankedOpportunity]) -> list[RankedOpportunity]:
    """Deterministic ordering: guaranteed net profit, net edge, composite score."""
    class_order = {
        Classification.PAPER_TEST: 0,
        Classification.WATCH: 1,
        Classification.INVESTIGATE: 2,
        Classification.REJECT: 3,
    }
    return sorted(
        items,
        key=lambda r: (
            class_order[r.classification],
            -(r.opportunity.evaluation.guaranteed_profit if r.opportunity.evaluation else ZERO),
            -(r.opportunity.evaluation.net_edge_bps if r.opportunity.evaluation else ZERO),
            -r.score,
            r.opportunity.opportunity_id,
        ),
    )
