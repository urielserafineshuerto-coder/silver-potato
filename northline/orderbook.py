"""Shared YES-indexed order book with exact complement NO derivation (Section 2).

Hard invariants:
1. Canonical book is ALWAYS stored on YES (indexSet 1).
2. NO side is derived by exact decimal complement: `no_price = 1 - yes_price`,
   same executable quantities:
   - `NO asks` (buy NO)   <- reversed `YES bids` (`1 - yes_bid`, ascending)
   - `NO bids` (sell NO)  <- reversed `YES asks` (`1 - yes_ask`, descending)
3. At every level, `YES price + NO price == 1` exactly within market precision.
4. WebSocket messages are FULL SNAPSHOTS -> always replace the entire book, never merge deltas.
5. Pending-settlement liquidity (`pending_quantity` / `settlementsPending`) is excluded from
   executable depth.
6. Stale, crossed, out-of-range, or precision-violating books are rejected immediately.
"""

from __future__ import annotations

import math
import threading
import time
from dataclasses import dataclass
from decimal import Decimal
from typing import Iterable, Tuple

from .types import (
    InvariantViolationError,
    ONE,
    Outcome,
    PriceLevel,
    ReasonCode,
    Side,
    TopOfBook,
    ZERO,
    is_multiple_of,
    to_decimal,
)


@dataclass(frozen=True, slots=True)
class BookValidationResult:
    valid: bool
    reason: ReasonCode | None = None
    detail: str = ""


@dataclass(frozen=True, slots=True)
class NormalizedOrderBook:
    """Immutable snapshot of a single market's shared YES-indexed order book."""
    market_id: str
    price_tick: Decimal
    size_step: Decimal
    ts_ms: float
    received_ts_ms: float
    sequence: int
    yes_bids: Tuple[PriceLevel, ...]  # Sorted descending by price
    yes_asks: Tuple[PriceLevel, ...]  # Sorted ascending by price
    exclude_pending_settlement: bool = True
    pending_settlement_total: Decimal = ZERO

    def level_qty(self, level: PriceLevel) -> Decimal:
        return level.executable_quantity if self.exclude_pending_settlement else level.quantity

    @property
    def yes_best_bid(self) -> PriceLevel | None:
        for lvl in self.yes_bids:
            if self.level_qty(lvl) > ZERO:
                return lvl
        return None

    @property
    def yes_best_ask(self) -> PriceLevel | None:
        for lvl in self.yes_asks:
            if self.level_qty(lvl) > ZERO:
                return lvl
        return None

    @property
    def no_best_ask(self) -> PriceLevel | None:
        """Lowest price to BUY NO = 1 - highest YES bid."""
        yb = self.yes_best_bid
        if yb is None:
            return None
        return PriceLevel(
            price=ONE - yb.price,
            quantity=yb.quantity,
            pending_quantity=yb.pending_quantity,
        )

    @property
    def no_best_bid(self) -> PriceLevel | None:
        """Highest price to SELL NO = 1 - lowest YES ask."""
        ya = self.yes_best_ask
        if ya is None:
            return None
        return PriceLevel(
            price=ONE - ya.price,
            quantity=ya.quantity,
            pending_quantity=ya.pending_quantity,
        )

    def iter_executable_levels(self, outcome: Outcome, side: Side) -> Iterable[PriceLevel]:
        """Yield executable (price, available_qty) levels in strict price-priority order.

        Mapping from shared YES book:
        - BUY YES  -> walk `yes_asks` ascending
        - SELL YES -> walk `yes_bids` descending
        - BUY NO   -> walk complement of `yes_bids` ascending  (`1 - p`)
        - SELL NO  -> walk complement of `yes_asks` descending (`1 - p`)
        """
        if outcome == Outcome.YES and side == Side.BUY:
            for lvl in self.yes_asks:
                q = self.level_qty(lvl)
                if q > ZERO:
                    yield PriceLevel(lvl.price, q, ZERO)
        elif outcome == Outcome.YES and side == Side.SELL:
            for lvl in self.yes_bids:
                q = self.level_qty(lvl)
                if q > ZERO:
                    yield PriceLevel(lvl.price, q, ZERO)
        elif outcome == Outcome.NO and side == Side.BUY:
            for lvl in self.yes_bids:
                q = self.level_qty(lvl)
                if q > ZERO:
                    comp_price = ONE - lvl.price
                    yield PriceLevel(comp_price, q, ZERO)
        else:  # NO, SELL
            for lvl in self.yes_asks:
                q = self.level_qty(lvl)
                if q > ZERO:
                    comp_price = ONE - lvl.price
                    yield PriceLevel(comp_price, q, ZERO)

    def top_of_book(self) -> TopOfBook:
        yb = self.yes_best_bid
        ya = self.yes_best_ask
        nb = self.no_best_bid
        na = self.no_best_ask
        return TopOfBook(
            market_id=self.market_id,
            ts_ms=self.ts_ms,
            yes_best_bid=yb.price if yb else None,
            yes_best_bid_qty=self.level_qty(yb) if yb else ZERO,
            yes_best_ask=ya.price if ya else None,
            yes_best_ask_qty=self.level_qty(ya) if ya else ZERO,
            no_best_bid=nb.price if nb else None,
            no_best_bid_qty=self.level_qty(nb) if nb else ZERO,
            no_best_ask=na.price if na else None,
            no_best_ask_qty=self.level_qty(na) if na else ZERO,
        )

    def is_stale(self, now_ms: float, max_staleness_ms: float) -> bool:
        if not math.isfinite(self.ts_ms) or not math.isfinite(now_ms) or not math.isfinite(max_staleness_ms):
            return True
        return (now_ms - self.ts_ms) > max_staleness_ms

    def is_crossed(self) -> bool:
        yb = self.yes_best_bid
        ya = self.yes_best_ask
        return yb is not None and ya is not None and yb.price >= ya.price

    def executable_notional_usd(self, depth_cap_levels: int = 20) -> Decimal:
        total = ZERO
        for lvl in self.yes_bids[:depth_cap_levels]:
            total += lvl.price * self.level_qty(lvl)
        for lvl in self.yes_asks[:depth_cap_levels]:
            total += (ONE - lvl.price) * self.level_qty(lvl)
        return total

    def verify_invariants(self, strict_crossed: bool = True) -> BookValidationResult:
        """Exhaustively verify all hard invariants on this snapshot."""
        if not math.isfinite(self.ts_ms):
            return BookValidationResult(False, ReasonCode.STALE_ORDERBOOK, f"Non-finite snapshot timestamp: {self.ts_ms}")
        if self.price_tick <= ZERO or not is_multiple_of(ONE, self.price_tick):
            return BookValidationResult(False, ReasonCode.PRECISION_VIOLATION, f"Invalid price_tick {self.price_tick}")
        if self.size_step <= ZERO:
            return BookValidationResult(False, ReasonCode.PRECISION_VIOLATION, f"Invalid size_step {self.size_step}")

        # Check bid ordering, bounds, precision, and exact complement.
        prev_bid: Decimal | None = None
        for lvl in self.yes_bids:
            if not (ZERO < lvl.price < ONE):
                return BookValidationResult(False, ReasonCode.PRECISION_VIOLATION, f"YES bid out of (0,1): {lvl.price}")
            if not is_multiple_of(lvl.price, self.price_tick):
                return BookValidationResult(False, ReasonCode.PRECISION_VIOLATION, f"YES bid off tick {self.price_tick}: {lvl.price}")
            if lvl.quantity < ZERO or lvl.pending_quantity < ZERO:
                return BookValidationResult(False, ReasonCode.PRECISION_VIOLATION, f"Negative qty at bid {lvl.price}")
            if lvl.quantity > ZERO and not is_multiple_of(lvl.quantity, self.size_step):
                return BookValidationResult(False, ReasonCode.PRECISION_VIOLATION, f"YES bid qty off size_step {self.size_step}: {lvl.quantity}")
            if prev_bid is not None and lvl.price >= prev_bid:
                return BookValidationResult(False, ReasonCode.PRECISION_VIOLATION, "YES bids not strictly descending")
            comp = ONE - lvl.price
            if lvl.price + comp != ONE or not is_multiple_of(comp, self.price_tick):
                return BookValidationResult(False, ReasonCode.COMPLEMENT_INVARIANT_VIOLATION, f"Complement broken at {lvl.price}")
            prev_bid = lvl.price

        prev_ask: Decimal | None = None
        for lvl in self.yes_asks:
            if not (ZERO < lvl.price < ONE):
                return BookValidationResult(False, ReasonCode.PRECISION_VIOLATION, f"YES ask out of (0,1): {lvl.price}")
            if not is_multiple_of(lvl.price, self.price_tick):
                return BookValidationResult(False, ReasonCode.PRECISION_VIOLATION, f"YES ask off tick {self.price_tick}: {lvl.price}")
            if lvl.quantity < ZERO or lvl.pending_quantity < ZERO:
                return BookValidationResult(False, ReasonCode.PRECISION_VIOLATION, f"Negative qty at ask {lvl.price}")
            if lvl.quantity > ZERO and not is_multiple_of(lvl.quantity, self.size_step):
                return BookValidationResult(False, ReasonCode.PRECISION_VIOLATION, f"YES ask qty off size_step {self.size_step}: {lvl.quantity}")
            if prev_ask is not None and lvl.price <= prev_ask:
                return BookValidationResult(False, ReasonCode.PRECISION_VIOLATION, "YES asks not strictly ascending")
            comp = ONE - lvl.price
            if lvl.price + comp != ONE or not is_multiple_of(comp, self.price_tick):
                return BookValidationResult(False, ReasonCode.COMPLEMENT_INVARIANT_VIOLATION, f"Complement broken at {lvl.price}")
            prev_ask = lvl.price

        if strict_crossed and self.is_crossed():
            return BookValidationResult(
                False,
                ReasonCode.CROSSED_ORDERBOOK,
                f"Crossed YES book: bid={self.yes_best_bid.price} >= ask={self.yes_best_ask.price}",
            )
        return BookValidationResult(True)


def _normalize_raw_levels(
    raw_levels: Iterable[dict | Tuple | list],
    descending: bool,
    price_tick: Decimal,
    size_step: Decimal,
    exclude_pending: bool,
    pending_by_price: dict[Decimal, Decimal],
) -> Tuple[Tuple[PriceLevel, ...], Decimal]:
    """Aggregate identical price levels cleanly, subtract pending settlement shares, sort."""
    agg_qty: dict[Decimal, Decimal] = {}
    agg_pending: dict[Decimal, Decimal] = {}
    total_pending = ZERO

    for item in raw_levels:
        if isinstance(item, dict):
            p = to_decimal(item["price"])
            q = to_decimal(item.get("size", item.get("quantity", "0")))
            pend = to_decimal(item.get("pending", item.get("settlementsPending", "0")))
        else:
            p = to_decimal(item[0])
            q = to_decimal(item[1])
            pend = to_decimal(item[2]) if len(item) > 2 else ZERO

        if q < ZERO or pend < ZERO:
            raise InvariantViolationError(f"Negative order-book quantity at price {p}: qty={q}, pending={pend}")
        if not (ZERO < p < ONE):
            raise InvariantViolationError(f"Price outside (0, 1): {p}")
        if not is_multiple_of(p, price_tick):
            raise InvariantViolationError(f"Price {p} violates tick_size {price_tick}")
        if q > ZERO and not is_multiple_of(q, size_step):
            raise InvariantViolationError(f"Quantity {q} violates size_step {size_step}")

        agg_qty[p] = agg_qty.get(p, ZERO) + q
        agg_pending[p] = agg_pending.get(p, ZERO) + pend

    for p, ext_pend in pending_by_price.items():
        if p in agg_qty:
            agg_pending[p] = agg_pending.get(p, ZERO) + ext_pend
        else:
            total_pending += ext_pend

    levels: list[PriceLevel] = []
    for p in sorted(agg_qty.keys(), reverse=descending):
        q = agg_qty[p]
        pend = agg_pending.get(p, ZERO)
        total_pending += pend
        lvl = PriceLevel(price=p, quantity=q, pending_quantity=pend)
        if exclude_pending:
            if lvl.executable_quantity > ZERO:
                levels.append(lvl)
        elif q > ZERO:
            levels.append(lvl)
    return tuple(levels), total_pending


def build_snapshot_book(
    market_id: str,
    raw_yes_bids: Iterable[dict | Tuple | list],
    raw_yes_asks: Iterable[dict | Tuple | list],
    price_tick: Decimal,
    size_step: Decimal,
    ts_ms: float,
    sequence: int = 0,
    received_ts_ms: float | None = None,
    settlements_pending: Iterable[dict] | dict | None = None,
    exclude_pending_settlement: bool = True,
    strict_crossed_check: bool = True,
) -> Tuple[NormalizedOrderBook | None, BookValidationResult]:
    """Normalize a FULL YES-indexed snapshot into an immutable NormalizedOrderBook.

    Never merges with prior snapshots. Rejects invalid, crossed, or precision-violating books.
    """
    recv = received_ts_ms if received_ts_ms is not None else time.time() * 1000.0
    if not math.isfinite(ts_ms):
        return None, BookValidationResult(False, ReasonCode.STALE_ORDERBOOK, f"Non-finite snapshot timestamp: {ts_ms}")
    if price_tick <= ZERO or not is_multiple_of(ONE, price_tick):
        return None, BookValidationResult(False, ReasonCode.PRECISION_VIOLATION, f"1 not divisible by tick {price_tick}")
    if size_step <= ZERO:
        return None, BookValidationResult(False, ReasonCode.PRECISION_VIOLATION, f"Invalid size_step {size_step}")

    pending_bids: dict[Decimal, Decimal] = {}
    pending_asks: dict[Decimal, Decimal] = {}
    try:
        if settlements_pending:
            if isinstance(settlements_pending, dict):
                for side_key, side_items in settlements_pending.items():
                    sk = str(side_key).strip().upper()
                    if sk in ("BIDS", "BID", "BUY"):
                        target_pending = pending_bids
                    elif sk in ("ASKS", "ASK", "SELL"):
                        target_pending = pending_asks
                    else:
                        raise ValueError(f"Unknown settlementsPending side key: {side_key!r}")
                    if side_items is None:
                        continue
                    if not isinstance(side_items, (list, tuple)):
                        raise TypeError(f"Malformed settlementsPending levels for {side_key!r}: {type(side_items).__name__}")
                    for item in side_items:
                        if isinstance(item, dict):
                            p = to_decimal(item["price"])
                            q = to_decimal(item.get("size", item.get("quantity", "0")))
                        elif isinstance(item, (list, tuple)) and len(item) >= 2:
                            p = to_decimal(item[0])
                            q = to_decimal(item[1])
                        else:
                            raise TypeError(f"Malformed settlementsPending level: {type(item).__name__}")
                        if q < ZERO:
                            raise InvariantViolationError(f"Negative settlementsPending quantity at price {p}: {q}")
                        if q == ZERO:
                            continue
                        if not (ZERO < p < ONE) or not is_multiple_of(p, price_tick):
                            raise InvariantViolationError(f"Invalid settlementsPending price {p} for tick {price_tick}")
                        target_pending[p] = target_pending.get(p, ZERO) + q
            elif isinstance(settlements_pending, (str, bytes)):
                raise TypeError(f"Malformed settlementsPending container: {type(settlements_pending).__name__}")
            else:
                for entry in settlements_pending:
                    if not isinstance(entry, dict):
                        raise TypeError(f"Malformed settlementsPending entry: {type(entry).__name__}")
                    side_str = str(entry.get("side", "")).upper()
                    p = to_decimal(entry["price"])
                    q = to_decimal(entry.get("size", entry.get("quantity", "0")))
                    if q < ZERO:
                        raise InvariantViolationError(f"Negative settlementsPending quantity at price {p}: {q}")
                    if q == ZERO:
                        continue
                    if not (ZERO < p < ONE) or not is_multiple_of(p, price_tick):
                        raise InvariantViolationError(f"Invalid settlementsPending price {p} for tick {price_tick}")
                    if side_str in ("BID", "BUY"):
                        pending_bids[p] = pending_bids.get(p, ZERO) + q
                    elif side_str in ("ASK", "SELL"):
                        pending_asks[p] = pending_asks.get(p, ZERO) + q
                    else:
                        raise ValueError(f"Unknown settlementsPending side: {side_str!r}")

        yes_bids, pend_b = _normalize_raw_levels(
            raw_yes_bids, True, price_tick, size_step, exclude_pending_settlement, pending_bids
        )
        yes_asks, pend_a = _normalize_raw_levels(
            raw_yes_asks, False, price_tick, size_step, exclude_pending_settlement, pending_asks
        )
    except (InvariantViolationError, ValueError, KeyError, TypeError, ArithmeticError) as exc:
        return None, BookValidationResult(False, ReasonCode.PRECISION_VIOLATION, str(exc))

    book = NormalizedOrderBook(
        market_id=market_id,
        price_tick=price_tick,
        size_step=size_step,
        ts_ms=ts_ms,
        received_ts_ms=recv,
        sequence=sequence,
        yes_bids=yes_bids,
        yes_asks=yes_asks,
        exclude_pending_settlement=exclude_pending_settlement,
        pending_settlement_total=pend_b + pend_a,
    )
    check = book.verify_invariants(strict_crossed=strict_crossed_check)
    if not check.valid:
        return None, check
    return book, check


class OrderBookStore:
    """Low-contention snapshot store using immutable copy-on-write replacement.

    Readers never block or lock: they read the current atomic dict reference.
    Writers always replace the entire book snapshot (never delta merge) and reject
    out-of-order sequences or stale timestamps.
    """

    def __init__(self, max_staleness_ms: float = 2500.0, strict_crossed_check: bool = True) -> None:
        self._max_staleness_ms = max_staleness_ms
        self._strict_crossed_check = strict_crossed_check
        self._write_lock = threading.Lock()
        self._books: dict[str, NormalizedOrderBook] = {}
        self._last_seq: dict[str, int] = {}

    def replace_snapshot(
        self,
        book: NormalizedOrderBook,
        now_ms: float | None = None,
    ) -> BookValidationResult:
        now = now_ms if now_ms is not None else time.time() * 1000.0
        inv = book.verify_invariants(strict_crossed=self._strict_crossed_check)
        if not inv.valid:
            return inv
        if book.is_stale(now, self._max_staleness_ms):
            return BookValidationResult(
                False,
                ReasonCode.STALE_ORDERBOOK,
                f"Snapshot age {now - book.ts_ms:.1f}ms > {self._max_staleness_ms}ms",
            )
        with self._write_lock:
            prev = self._books.get(book.market_id)
            if prev is not None and book.sequence > 0 and prev.sequence > 0 and book.sequence < prev.sequence:
                return BookValidationResult(
                    False,
                    ReasonCode.STALE_ORDERBOOK,
                    f"Out-of-order sequence {book.sequence} < {prev.sequence}",
                )
            if prev is not None and book.ts_ms < prev.ts_ms:
                return BookValidationResult(
                    False,
                    ReasonCode.STALE_ORDERBOOK,
                    f"Non-monotonic timestamp {book.ts_ms} < {prev.ts_ms}",
                )
            new_map = dict(self._books)
            new_map[book.market_id] = book
            self._books = new_map
            self._last_seq[book.market_id] = book.sequence
        return BookValidationResult(True)

    def get(self, market_id: str, now_ms: float | None = None) -> NormalizedOrderBook | None:
        book = self._books.get(market_id)
        if book is None:
            return None
        if now_ms is not None and book.is_stale(now_ms, self._max_staleness_ms):
            return None
        return book

    def get_unchecked(self, market_id: str) -> NormalizedOrderBook | None:
        return self._books.get(market_id)

    def remove(self, market_id: str) -> None:
        with self._write_lock:
            if market_id in self._books:
                new_map = dict(self._books)
                new_map.pop(market_id, None)
                self._books = new_map
                self._last_seq.pop(market_id, None)

    def snapshot_all(self) -> dict[str, NormalizedOrderBook]:
        """Atomic reference read of all live snapshots."""
        return self._books
