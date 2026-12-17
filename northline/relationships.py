"""Deterministic canonical relationship engine (Section 3).

Strict rules:
- Compares canonical settlement rules, observation windows, tie-breaks, void policies,
  and resolution sources ONLY — NEVER market titles.
- Only deterministic logical proofs may approve relationships (`confidence = Decimal("1.0")`).
- AI proposals are quarantined in `unverified_proposals` and CANNOT approve arbitrage.
- Supports incremental graph updates when markets are added, updated, or removed.
"""

from __future__ import annotations

import threading
from dataclasses import dataclass, field
from decimal import Decimal
from enum import Enum
from typing import Dict, Iterable, List, Set, Tuple

from .canonical import CanonicalMarket, canonicalize_market, rules_fingerprints_compatible
from .types import (
    ConditionType,
    MarketMetadata,
    ONE,
    ObservationMode,
    ReasonCode,
    TieBreakRule,
    VoidPolicy,
    ZERO,
)


class RelationshipType(str, Enum):
    IMPLICATION = "IMPLICATION"              # A(YES) => B(YES)
    MUTUALLY_EXCLUSIVE_EXHAUSTIVE = "EXHAUSTIVE_GROUP"  # sum YES == 1
    COMPLEMENT_PAIR = "COMPLEMENT_PAIR"      # A(YES) <=> B(NO) (UP vs DOWN exact partition)
    RANGE_DECOMPOSITION = "RANGE_DECOMPOSITION"  # A U B == C disjoint union
    CROSS_EXPIRATION_IMPLICATION = "CROSS_EXPIRATION_IMPLICATION"  # T1 <= T2 monotone touch/barrier
    SAME_SERIES_UNVERIFIED = "SAME_SERIES_UNVERIFIED"


@dataclass(frozen=True, slots=True)
class VerifiedRelationship:
    relationship_id: str
    rel_type: RelationshipType
    market_ids: Tuple[str, ...]
    # For IMPLICATION / CROSS_EXPIRATION: market_ids = (antecedent_A, consequent_B) where A => B
    # For COMPLEMENT_PAIR: market_ids = (market_A, market_B) where A == not B
    # For EXHAUSTIVE_GROUP: market_ids = (M_1, ..., M_n) partitioning the outcome space
    confidence: Decimal  # MUST be Decimal("1.0") for verified deterministic relationships
    proof_summary: str
    source: str = "deterministic_prover"


@dataclass(frozen=True, slots=True)
class RejectedRelationship:
    market_ids: Tuple[str, ...]
    reason: ReasonCode
    detail: str
    source: str = "deterministic_prover"


def _upper_bound_check(a: CanonicalMarket, b: CanonicalMarket) -> Tuple[bool, str]:
    """Check if A => B for lower-tail inequalities (<, <=)."""
    if a.threshold_high is None or b.threshold_high is None:
        return False, "Missing threshold_high"
    if a.condition_type in (ConditionType.LESS_THAN, ConditionType.LESS_OR_EQUAL) and b.condition_type in (
        ConditionType.LESS_THAN,
        ConditionType.LESS_OR_EQUAL,
    ):
        a_inc = a.condition_type == ConditionType.LESS_OR_EQUAL
        b_inc = b.condition_type == ConditionType.LESS_OR_EQUAL
        if a.threshold_high < b.threshold_high:
            return True, f"S <={a.threshold_high} => S < {b.threshold_high}"
        if a.threshold_high == b.threshold_high and (not a_inc or b_inc):
            return True, f"Same upper threshold {a.threshold_high} with compatible inclusivity"
    return False, "Not implied"


def _lower_bound_check(a: CanonicalMarket, b: CanonicalMarket) -> Tuple[bool, str]:
    """Check if A => B for upper-tail inequalities (>, >=)."""
    if a.threshold_low is None or b.threshold_low is None:
        return False, "Missing threshold_low"
    if a.condition_type in (ConditionType.GREATER_THAN, ConditionType.GREATER_OR_EQUAL) and b.condition_type in (
        ConditionType.GREATER_THAN,
        ConditionType.GREATER_OR_EQUAL,
    ):
        a_inc = a.condition_type == ConditionType.GREATER_OR_EQUAL
        b_inc = b.condition_type == ConditionType.GREATER_OR_EQUAL
        if a.threshold_low > b.threshold_low:
            return True, f"S >={a.threshold_low} => S > {b.threshold_low}"
        if a.threshold_low == b.threshold_low and (not a_inc or b_inc):
            return True, f"Same lower threshold {a.threshold_low} with compatible inclusivity"
    return False, "Not implied"


def _tie_break_strict_compatible(a: CanonicalMarket, b: CanonicalMarket) -> bool:
    """Confirm neither market has UNKNOWN/REFUND_ON_TIE tie-break when proving boundary equality."""
    blocked = (TieBreakRule.UNKNOWN, TieBreakRule.REFUND_ON_TIE)
    return a.tie_break_rule not in blocked and b.tie_break_rule not in blocked


def _tie_break_consistent_with_condition(m: CanonicalMarket) -> bool:
    """Reject self-contradictory condition_type vs tie_break_rule declarations."""
    tb = m.tie_break_rule
    if tb == TieBreakRule.UNKNOWN:
        return True
    if tb == TieBreakRule.REFUND_ON_TIE:
        return False
    if m.condition_type == ConditionType.GREATER_THAN:
        return tb == TieBreakRule.STRICT_GT_YES
    if m.condition_type == ConditionType.GREATER_OR_EQUAL:
        return tb == TieBreakRule.GTE_YES
    if m.condition_type == ConditionType.LESS_THAN:
        return tb == TieBreakRule.STRICT_LT_YES
    if m.condition_type == ConditionType.LESS_OR_EQUAL:
        return tb == TieBreakRule.LTE_YES
    if m.condition_type == ConditionType.RANGE:
        return tb == TieBreakRule.GTE_YES
    return True


def _valid_up_down_partition(a: CanonicalMarket, b: CanonicalMarket) -> bool:
    """Verify exact directional UP/DOWN partition at the shared reference threshold."""
    if {a.condition_type, b.condition_type} != {ConditionType.UP, ConditionType.DOWN}:
        return False
    if a.threshold_low is None or b.threshold_low is None or a.threshold_low != b.threshold_low:
        return False
    up_m = a if a.condition_type == ConditionType.UP else b
    dn_m = b if a.condition_type == ConditionType.UP else a
    return (up_m.tie_break_rule, dn_m.tie_break_rule) in (
        (TieBreakRule.GTE_YES, TieBreakRule.STRICT_LT_YES),
        (TieBreakRule.STRICT_GT_YES, TieBreakRule.LTE_YES),
    )


def prove_pair_relationship(
    a: CanonicalMarket,
    b: CanonicalMarket,
) -> Tuple[list[VerifiedRelationship], list[RejectedRelationship]]:
    """Deterministically prove all valid logical relationships between two BNB markets."""
    verified: list[VerifiedRelationship] = []
    rejected: list[RejectedRelationship] = []
    pair = (a.market_id, b.market_id)

    if a.market_id == b.market_id:
        return verified, rejected

    # Hard check: resolution source and void policy MUST match identically and be non-empty.
    ka = a.resolution_source.normalized_key()
    kb = b.resolution_source.normalized_key()
    if not (ka[0] and ka[1] and ka[2]) or ka != kb:
        rejected.append(
            RejectedRelationship(pair, ReasonCode.RESOLUTION_SOURCE_MISMATCH, "Oracle/feed/aggregation missing or differs")
        )
        return verified, rejected
    if a.void_policy != b.void_policy or a.void_policy == VoidPolicy.UNKNOWN:
        rejected.append(
            RejectedRelationship(pair, ReasonCode.VOID_POLICY_MISMATCH, f"Void policies: {a.void_policy} vs {b.void_policy}")
        )
        return verified, rejected
    if not rules_fingerprints_compatible(a, b):
        rejected.append(RejectedRelationship(pair, ReasonCode.UNVERIFIED_RELATIONSHIP, "Incompatible canonical fingerprint"))
        return verified, rejected

    # Case 1: Same observation mode, same window & expiration.
    if a.window_key() == b.window_key():
        # 1a. Exact UP/DOWN complement pair check (explicitly guards against exact-tie gap!)
        if {a.condition_type, b.condition_type} == {ConditionType.UP, ConditionType.DOWN}:
            if a.threshold_low == b.threshold_low and a.threshold_low is not None:
                if _valid_up_down_partition(a, b):
                    rid = f"comp:{min(pair)}:{max(pair)}"
                    verified.append(
                        VerifiedRelationship(
                            rid,
                            RelationshipType.COMPLEMENT_PAIR,
                            (min(pair), max(pair)),
                            ONE,
                            f"Exact UP/DOWN partition at reference={a.threshold_low} with tie-breaks ({a.tie_break_rule.value}, {b.tie_break_rule.value})",
                        )
                    )
                else:
                    rejected.append(
                        RejectedRelationship(
                            pair,
                            ReasonCode.TIE_BREAK_MISMATCH,
                            f"UP/DOWN tie-breaks {a.tie_break_rule} & {b.tie_break_rule} do not partition S==ref",
                        )
                    )
            return verified, rejected

        # 1b. Same-expiration threshold implications (both directions tested).
        for ant, cons in ((a, b), (b, a)):
            if not (_tie_break_consistent_with_condition(ant) and _tie_break_consistent_with_condition(cons)):
                rejected.append(
                    RejectedRelationship(
                        (ant.market_id, cons.market_id),
                        ReasonCode.TIE_BREAK_MISMATCH,
                        "Condition type contradicts declared tie-break rule",
                    )
                )
                continue
            if not _tie_break_strict_compatible(ant, cons):
                # Still safe if thresholds strictly separated (S==K cannot cause inversion), check both:
                strict_sep = (
                    (ant.threshold_low is not None and cons.threshold_low is not None and ant.threshold_low > cons.threshold_low)
                    or (ant.threshold_high is not None and cons.threshold_high is not None and ant.threshold_high < cons.threshold_high)
                )
                if not strict_sep:
                    rejected.append(
                        RejectedRelationship(
                            (ant.market_id, cons.market_id),
                            ReasonCode.TIE_BREAK_MISMATCH,
                            "Boundary equality requires explicit tie-break rules",
                        )
                    )
                    continue

            ok, proof = _lower_bound_check(ant, cons)
            if ok:
                verified.append(
                    VerifiedRelationship(
                        f"imp:{ant.market_id}->{cons.market_id}",
                        RelationshipType.IMPLICATION,
                        (ant.market_id, cons.market_id),
                        ONE,
                        proof,
                    )
                )
                continue

            ok, proof = _upper_bound_check(ant, cons)
            if ok:
                verified.append(
                    VerifiedRelationship(
                        f"imp:{ant.market_id}->{cons.market_id}",
                        RelationshipType.IMPLICATION,
                        (ant.market_id, cons.market_id),
                        ONE,
                        proof,
                    )
                )
                continue

            # Range [l, h) implies >= l, > l' (l' < l), < h, <= h, and wider ranges
            if (
                ant.condition_type == ConditionType.RANGE
                and ant.threshold_low is not None
                and ant.threshold_high is not None
                and ant.threshold_low < ant.threshold_high
            ):
                if cons.condition_type == ConditionType.GREATER_OR_EQUAL and cons.threshold_low is not None and ant.threshold_low >= cons.threshold_low:
                    verified.append(
                        VerifiedRelationship(
                            f"imp:{ant.market_id}->{cons.market_id}",
                            RelationshipType.IMPLICATION,
                            (ant.market_id, cons.market_id),
                            ONE,
                            f"Range [{ant.threshold_low},{ant.threshold_high}) => >= {cons.threshold_low}",
                        )
                    )
                elif cons.condition_type == ConditionType.GREATER_THAN and cons.threshold_low is not None and ant.threshold_low > cons.threshold_low:
                    verified.append(
                        VerifiedRelationship(
                            f"imp:{ant.market_id}->{cons.market_id}",
                            RelationshipType.IMPLICATION,
                            (ant.market_id, cons.market_id),
                            ONE,
                            f"Range [{ant.threshold_low},{ant.threshold_high}) => > {cons.threshold_low}",
                        )
                    )
                elif cons.condition_type in (ConditionType.LESS_THAN, ConditionType.LESS_OR_EQUAL) and cons.threshold_high is not None and ant.threshold_high <= cons.threshold_high:
                    op = "<" if cons.condition_type == ConditionType.LESS_THAN else "<="
                    verified.append(
                        VerifiedRelationship(
                            f"imp:{ant.market_id}->{cons.market_id}",
                            RelationshipType.IMPLICATION,
                            (ant.market_id, cons.market_id),
                            ONE,
                            f"Range [{ant.threshold_low},{ant.threshold_high}) => {op} {cons.threshold_high}",
                        )
                    )
                elif (
                    cons.condition_type == ConditionType.RANGE
                    and cons.threshold_low is not None
                    and cons.threshold_high is not None
                    and cons.threshold_low < cons.threshold_high
                    and ant.threshold_low >= cons.threshold_low
                    and ant.threshold_high <= cons.threshold_high
                ):
                    verified.append(
                        VerifiedRelationship(
                            f"imp:{ant.market_id}->{cons.market_id}",
                            RelationshipType.IMPLICATION,
                            (ant.market_id, cons.market_id),
                            ONE,
                            f"Sub-range [{ant.threshold_low},{ant.threshold_high}) => [{cons.threshold_low},{cons.threshold_high})",
                        )
                    )
        return verified, rejected

    # Case 2: Cross-expiration logical implications (monotone TOUCH_ANYTIME or SPOT->TOUCH).
    for ant, cons in ((a, b), (b, a)):
        if not (_tie_break_consistent_with_condition(ant) and _tie_break_consistent_with_condition(cons)):
            rejected.append(
                RejectedRelationship(
                    (ant.market_id, cons.market_id),
                    ReasonCode.TIE_BREAK_MISMATCH,
                    "Condition type contradicts declared tie-break rule",
                )
            )
            continue
        # 2a. TOUCH_ANYTIME over [s1, e1] => TOUCH_ANYTIME over [s2, e2] when [s1, e1] subset of [s2, e2]
        if (
            ant.observation_mode == ObservationMode.TOUCH_ANYTIME
            and cons.observation_mode == ObservationMode.TOUCH_ANYTIME
            and ant.observation_window_start <= ant.observation_window_end
            and cons.observation_window_start <= cons.observation_window_end
            and cons.observation_window_start <= ant.observation_window_start
            and ant.observation_window_end <= cons.observation_window_end
        ):
            ok_lo, p_lo = _lower_bound_check(ant, cons)
            ok_hi, p_hi = _upper_bound_check(ant, cons)
            if ok_lo or ok_hi:
                same_boundary = (
                    (ok_lo and ant.threshold_low == cons.threshold_low)
                    or (ok_hi and ant.threshold_high == cons.threshold_high)
                )
                if same_boundary and not _tie_break_strict_compatible(ant, cons):
                    rejected.append(
                        RejectedRelationship(
                            (ant.market_id, cons.market_id),
                            ReasonCode.TIE_BREAK_MISMATCH,
                            "Cross-expiration equal-threshold implication requires explicit tie-break rules",
                        )
                    )
                    continue
                verified.append(
                    VerifiedRelationship(
                        f"ximp:{ant.market_id}->{cons.market_id}",
                        RelationshipType.CROSS_EXPIRATION_IMPLICATION,
                        (ant.market_id, cons.market_id),
                        ONE,
                        f"Nested touch window [{ant.observation_window_start},{ant.observation_window_end}] <= [{cons.observation_window_start},{cons.observation_window_end}]: {p_lo if ok_lo else p_hi}",
                    )
                )
        # 2b. SPOT_AT_EXPIRY at T1 => TOUCH_ANYTIME covering T1
        elif (
            ant.observation_mode == ObservationMode.SPOT_AT_EXPIRY
            and cons.observation_mode == ObservationMode.TOUCH_ANYTIME
            and cons.observation_window_start <= cons.observation_window_end
            and cons.observation_window_start <= ant.expiration_ts <= cons.observation_window_end
        ):
            ok_lo, p_lo = _lower_bound_check(ant, cons)
            ok_hi, p_hi = _upper_bound_check(ant, cons)
            if ok_lo or ok_hi:
                same_boundary = (
                    (ok_lo and ant.threshold_low == cons.threshold_low)
                    or (ok_hi and ant.threshold_high == cons.threshold_high)
                )
                if same_boundary and not _tie_break_strict_compatible(ant, cons):
                    rejected.append(
                        RejectedRelationship(
                            (ant.market_id, cons.market_id),
                            ReasonCode.TIE_BREAK_MISMATCH,
                            "Cross-expiration equal-threshold implication requires explicit tie-break rules",
                        )
                    )
                    continue
                verified.append(
                    VerifiedRelationship(
                        f"ximp:{ant.market_id}->{cons.market_id}",
                        RelationshipType.CROSS_EXPIRATION_IMPLICATION,
                        (ant.market_id, cons.market_id),
                        ONE,
                        f"Spot at T={ant.expiration_ts} inside touch window: {p_lo if ok_lo else p_hi}",
                    )
                )
        elif ant.observation_mode != cons.observation_mode and not (
            ant.observation_mode == ObservationMode.TOUCH_ANYTIME and cons.observation_mode == ObservationMode.SPOT_AT_EXPIRY
        ):
            rejected.append(
                RejectedRelationship(
                    (ant.market_id, cons.market_id),
                    ReasonCode.OBSERVATION_MODE_MISMATCH,
                    f"{ant.observation_mode} vs {cons.observation_mode} not monotonically comparable",
                )
            )

    return verified, rejected


def prove_exhaustive_group(group: list[CanonicalMarket]) -> Tuple[VerifiedRelationship | None, RejectedRelationship | None]:
    """Prove whether a group of >=2 BNB markets forms a mutually exclusive & exhaustive partition."""
    if len(group) < 2:
        return None, None
    ids = tuple(sorted(m.market_id for m in group))
    ref = group[0]
    for m in group[1:]:
        if not rules_fingerprints_compatible(ref, m):
            return None, RejectedRelationship(ids, ReasonCode.RESOLUTION_SOURCE_MISMATCH, "Group source/void mismatch")
        if m.window_key() != ref.window_key():
            return None, RejectedRelationship(ids, ReasonCode.OBSERVATION_MODE_MISMATCH, "Group window/expiry mismatch")

    # Numeric threshold partition proof: (-inf, b1), [b1, b2), ..., [bk, +inf)
    # Using canonical half-open intervals represented by (low_or_None, high_or_None).
    intervals: list[Tuple[Decimal | None, Decimal | None]] = []
    all_interval_typed = True
    for m in group:
        if m.condition_type == ConditionType.LESS_THAN and m.threshold_high is not None:
            if m.tie_break_rule != TieBreakRule.STRICT_LT_YES:
                return None, RejectedRelationship(ids, ReasonCode.TIE_BREAK_MISMATCH, f"LESS_THAN bucket {m.market_id} requires STRICT_LT_YES")
            intervals.append((None, m.threshold_high))
        elif m.condition_type == ConditionType.RANGE and m.threshold_low is not None and m.threshold_high is not None:
            if m.threshold_low >= m.threshold_high:
                return None, RejectedRelationship(ids, ReasonCode.UNVERIFIED_RELATIONSHIP, "Degenerate range bucket")
            if m.tie_break_rule != TieBreakRule.GTE_YES:
                return None, RejectedRelationship(ids, ReasonCode.TIE_BREAK_MISMATCH, f"RANGE bucket {m.market_id} requires GTE_YES")
            intervals.append((m.threshold_low, m.threshold_high))
        elif m.condition_type == ConditionType.GREATER_OR_EQUAL and m.threshold_low is not None:
            if m.tie_break_rule != TieBreakRule.GTE_YES:
                return None, RejectedRelationship(ids, ReasonCode.TIE_BREAK_MISMATCH, f"GREATER_OR_EQUAL bucket {m.market_id} requires GTE_YES")
            intervals.append((m.threshold_low, None))
        else:
            all_interval_typed = False
            break

    if all_interval_typed and len(intervals) == len(group):
        ordered = sorted(intervals, key=lambda iv: (0 if iv[0] is None else 1, ZERO if iv[0] is None else iv[0]))
        if ordered[0][0] is None and ordered[-1][1] is None:
            contiguous = True
            for i in range(len(ordered) - 1):
                if ordered[i][1] is None or ordered[i + 1][0] is None or ordered[i][1] != ordered[i + 1][0]:
                    contiguous = False
                    break
            if contiguous:
                return (
                    VerifiedRelationship(
                        f"exh:{ref.group_id}:{len(ids)}",
                        RelationshipType.MUTUALLY_EXCLUSIVE_EXHAUSTIVE,
                        ids,
                        ONE,
                        f"Proven exact numeric partition across {len(ids)} buckets",
                    ),
                    None,
                )
        return None, RejectedRelationship(ids, ReasonCode.UNVERIFIED_RELATIONSHIP, "Intervals have gap or overlap")

    # Explicit metadata-declared exhaustive UP/DOWN pair with tie-break partition check.
    if len(group) == 2 and {group[0].condition_type, group[1].condition_type} == {ConditionType.UP, ConditionType.DOWN}:
        if _valid_up_down_partition(group[0], group[1]):
            return (
                VerifiedRelationship(
                    f"exh:{ref.group_id}:updown",
                    RelationshipType.MUTUALLY_EXCLUSIVE_EXHAUSTIVE,
                    ids,
                    ONE,
                    "Proven exhaustive UP/DOWN binary partition",
                ),
                None,
            )
        return None, RejectedRelationship(ids, ReasonCode.TIE_BREAK_MISMATCH, "UP/DOWN group tie-break gap or missing reference")

    return None, RejectedRelationship(
        ids,
        ReasonCode.UNVERIFIED_RELATIONSHIP,
        "Group lacks deterministic numeric partition proof",
    )


class RelationshipEngine:
    """Incremental, concurrent-safe deterministic relationship graph."""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._canonical: Dict[str, CanonicalMarket] = {}
        self._relationships: Dict[str, VerifiedRelationship] = {}
        self._market_to_rels: Dict[str, Set[str]] = {}
        self._rejected: Dict[Tuple[str, ...], RejectedRelationship] = {}
        self._ai_quarantine: List[dict] = []

    def upsert_market(self, meta: MarketMetadata) -> list[VerifiedRelationship]:
        """Add or update a single BNB market and incrementally re-evaluate neighbors."""
        cm = canonicalize_market(meta)
        with self._lock:
            prev_cm = self._canonical.get(cm.market_id)
            old_group = prev_cm.group_id if prev_cm is not None else ""
            self._remove_market_unlocked(cm.market_id)
            self._canonical[cm.market_id] = cm
            if old_group and old_group != cm.group_id:
                self._purge_group_rels_unlocked(old_group)
                old_members = [m for m in self._canonical.values() if m.group_id == old_group]
                if len(old_members) >= 2:
                    ver_old, _ = prove_exhaustive_group(old_members)
                    if ver_old is not None:
                        self._add_rel_unlocked(ver_old)
            added: list[VerifiedRelationship] = []

            # Pairwise checks only against same-series or same-event or same-resolution-source markets.
            for other_id, other in self._canonical.items():
                if other_id == cm.market_id:
                    continue
                if (
                    cm.series_id != other.series_id
                    and cm.event_id != other.event_id
                    and cm.resolution_source.normalized_key() != other.resolution_source.normalized_key()
                ):
                    continue
                ver, rej = prove_pair_relationship(cm, other)
                for r in ver:
                    self._add_rel_unlocked(r)
                    added.append(r)
                for rj in rej:
                    self._rejected[rj.market_ids] = rj

            # Group exhaustive check if group_id is populated; purge stale group proofs first.
            if cm.group_id:
                self._purge_group_rels_unlocked(cm.group_id)
                group_members = [m for m in self._canonical.values() if m.group_id == cm.group_id]
                if len(group_members) >= 2:
                    ver_g, rej_g = prove_exhaustive_group(group_members)
                    if ver_g is not None:
                        self._add_rel_unlocked(ver_g)
                        added.append(ver_g)
                    elif rej_g is not None:
                        self._rejected[rej_g.market_ids] = rej_g
            return added

    def remove_market(self, market_id: str) -> list[str]:
        """Remove a market and return all invalidated relationship IDs."""
        with self._lock:
            prev = self._canonical.get(market_id)
            removed_rels = self._remove_market_unlocked(market_id)
            if prev is not None and prev.group_id:
                removed_rels.extend(self._purge_group_rels_unlocked(prev.group_id))
                group_members = [m for m in self._canonical.values() if m.group_id == prev.group_id]
                if len(group_members) >= 2:
                    ver_g, rej_g = prove_exhaustive_group(group_members)
                    if ver_g is not None:
                        self._add_rel_unlocked(ver_g)
                    elif rej_g is not None:
                        self._rejected[rej_g.market_ids] = rej_g
            return removed_rels

    def _purge_group_rels_unlocked(self, group_id: str) -> list[str]:
        prefix = f"exh:{group_id}:"
        stale_rids = [rid for rid in self._relationships if rid.startswith(prefix)]
        for rid in stale_rids:
            rel = self._relationships.pop(rid, None)
            if rel:
                for mid in rel.market_ids:
                    if mid in self._market_to_rels:
                        self._market_to_rels[mid].discard(rid)
        return stale_rids

    def _add_rel_unlocked(self, rel: VerifiedRelationship) -> None:
        self._relationships[rel.relationship_id] = rel
        for mid in rel.market_ids:
            self._market_to_rels.setdefault(mid, set()).add(rel.relationship_id)

    def _remove_market_unlocked(self, market_id: str) -> list[str]:
        self._canonical.pop(market_id, None)
        rel_ids = list(self._market_to_rels.pop(market_id, set()))
        for rid in rel_ids:
            rel = self._relationships.pop(rid, None)
            if rel:
                for mid in rel.market_ids:
                    if mid != market_id and mid in self._market_to_rels:
                        self._market_to_rels[mid].discard(rid)
        return rel_ids

    def submit_ai_proposal(self, market_a: str, market_b: str, rationale: str) -> RejectedRelationship | VerifiedRelationship:
        """Quarantine an AI-proposed candidate and run the deterministic prover.

        AI can NEVER approve arbitrage or bypass deterministic proof.
        """
        with self._lock:
            self._ai_quarantine.append(
                {"market_a": market_a, "market_b": market_b, "rationale": rationale, "approved": False}
            )
            ca = self._canonical.get(market_a)
            cb = self._canonical.get(market_b)
            if ca is None or cb is None:
                rj = RejectedRelationship(
                    (market_a, market_b),
                    ReasonCode.AI_PROPOSAL_UNVERIFIED,
                    "AI proposal references missing/non-eligible BNB market",
                    source="ai_quarantine",
                )
                self._rejected[rj.market_ids] = rj
                return rj
            ver, rej = prove_pair_relationship(ca, cb)
            if ver:
                self._add_rel_unlocked(ver[0])
                self._ai_quarantine[-1]["approved"] = True
                return ver[0]
            rj = (
                rej[0]
                if rej
                else RejectedRelationship(
                    (market_a, market_b),
                    ReasonCode.AI_PROPOSAL_UNVERIFIED,
                    "Deterministic prover could not verify AI proposal",
                    source="ai_quarantine",
                )
            )
            self._rejected[rj.market_ids] = rj
            return rj

    def relationships_for_market(self, market_id: str) -> list[VerifiedRelationship]:
        with self._lock:
            rids = self._market_to_rels.get(market_id, set())
            return [self._relationships[r] for r in rids if r in self._relationships]

    def all_verified(self) -> list[VerifiedRelationship]:
        with self._lock:
            return list(self._relationships.values())

    def all_rejected(self) -> list[RejectedRelationship]:
        with self._lock:
            return list(self._rejected.values())

    def ai_proposals_count(self) -> int:
        with self._lock:
            return len(self._ai_quarantine)
