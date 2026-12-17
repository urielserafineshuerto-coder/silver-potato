"""High-resolution historical snapshot store & causal replay engine (Section 14).

Strict guarantees:
- Causal delivery ONLY: timestamps must be monotonically non-decreasing; any attempt
  to query beyond the current replay cursor raises `LookAheadError`.
- Observed vs. unobserved states: flags gaps > `max_history_gap_ms` explicitly and
  NEVER invents intermediate historical liquidity.
- Built-in walk-forward and holdout splitting utilities.
"""

from __future__ import annotations

import json
import math
import sqlite3
import threading
from dataclasses import dataclass
from typing import Any, Iterator, List, Tuple

from .types import LookAheadError


@dataclass(frozen=True, slots=True)
class HistoricalRecord:
    seq: int
    ts_ms: float
    kind: str  # "METADATA" | "BOOK_SNAPSHOT" | "DECISION"
    market_id: str
    payload: dict[str, Any]
    observed: bool = True


@dataclass(frozen=True, slots=True)
class UnobservedGap:
    market_id: str
    start_ts_ms: float
    end_ts_ms: float
    gap_ms: float


class HistoricalStore:
    """SQLite-backed timestamped market snapshot & decision archive."""

    def __init__(self, db_path: str = ":memory:") -> None:
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(db_path, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self.init()

    def init(self) -> None:
        with self._lock:
            self._conn.execute(
                """
                CREATE TABLE IF NOT EXISTS records (
                    seq INTEGER PRIMARY KEY AUTOINCREMENT,
                    ts_ms REAL NOT NULL,
                    kind TEXT NOT NULL,
                    market_id TEXT NOT NULL,
                    payload_json TEXT NOT NULL,
                    observed INTEGER NOT NULL DEFAULT 1
                )
                """
            )
            self._conn.execute("CREATE INDEX IF NOT EXISTS idx_records_ts ON records (ts_ms, seq)")
            self._conn.commit()

    def record(self, ts_ms: float, kind: str, market_id: str, payload: dict[str, Any]) -> None:
        if not math.isfinite(ts_ms):
            raise ValueError(f"Non-finite historical timestamp: {ts_ms}")
        with self._lock:
            self._conn.execute(
                "INSERT INTO records (ts_ms, kind, market_id, payload_json, observed) VALUES (?, ?, ?, ?, 1)",
                (ts_ms, kind, market_id, json.dumps(payload, sort_keys=True, default=str)),
            )
            self._conn.commit()

    def load_all(self, start_ts_ms: float | None = None, end_ts_ms: float | None = None) -> List[HistoricalRecord]:
        clauses = []
        params: list[Any] = []
        if start_ts_ms is not None:
            clauses.append("ts_ms >= ?")
            params.append(start_ts_ms)
        if end_ts_ms is not None:
            clauses.append("ts_ms <= ?")
            params.append(end_ts_ms)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        with self._lock:
            rows = self._conn.execute(
                f"SELECT seq, ts_ms, kind, market_id, payload_json, observed FROM records {where} ORDER BY ts_ms ASC, seq ASC",
                params,
            ).fetchall()
        return [
            HistoricalRecord(
                seq=r["seq"],
                ts_ms=r["ts_ms"],
                kind=r["kind"],
                market_id=r["market_id"],
                payload=json.loads(r["payload_json"]),
                observed=bool(r["observed"]),
            )
            for r in rows
        ]

    def detect_gaps(self, max_gap_ms: float) -> List[UnobservedGap]:
        """Explicitly mark intervals with no observed snapshots (never interpolate liquidity)."""
        if max_gap_ms < 0:
            raise ValueError(f"max_gap_ms must be >= 0, got {max_gap_ms}")
        rows = self.load_all()
        last_ts: dict[str, float] = {}
        gaps: list[UnobservedGap] = []
        for rec in rows:
            if rec.kind != "BOOK_SNAPSHOT":
                continue
            prev = last_ts.get(rec.market_id)
            if prev is not None and (rec.ts_ms - prev) > max_gap_ms:
                gaps.append(UnobservedGap(rec.market_id, prev, rec.ts_ms, rec.ts_ms - prev))
            last_ts[rec.market_id] = rec.ts_ms
        return gaps

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    def __enter__(self) -> "HistoricalStore":
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.close()


class CausalReplayEngine:
    """Strict causal event cursor guaranteeing zero look-ahead bias."""

    def __init__(self, records: List[HistoricalRecord]) -> None:
        self._records = sorted(records, key=lambda r: (r.ts_ms, r.seq))
        self.cursor_ts_ms: float = float("-inf")
        self._idx = 0

    def __iter__(self) -> Iterator[HistoricalRecord]:
        self.cursor_ts_ms = float("-inf")
        self._idx = 0
        for rec in self._records:
            if rec.ts_ms < self.cursor_ts_ms:
                raise LookAheadError(f"Non-causal event order: {rec.ts_ms} < {self.cursor_ts_ms}")
            self.cursor_ts_ms = rec.ts_ms
            self._idx += 1
            yield rec

    def read_at_or_before(self, query_ts_ms: float) -> List[HistoricalRecord]:
        """Strictly refuse queries that peek ahead of the current replay cursor."""
        if query_ts_ms > self.cursor_ts_ms:
            raise LookAheadError(
                f"Look-ahead forbidden: requested ts={query_ts_ms} > cursor={self.cursor_ts_ms}"
            )
        # Slice strictly to already-yielded prefix `_records[:_idx]` so simultaneous-ts future events never leak!
        return [r for r in self._records[:self._idx] if r.ts_ms <= query_ts_ms]


def walk_forward_splits(
    records: List[HistoricalRecord],
    n_folds: int = 3,
    train_ratio: float = 0.7,
) -> List[Tuple[List[HistoricalRecord], List[HistoricalRecord]]]:
    """Chronological walk-forward train/test splits without shuffling."""
    if not (0.0 < train_ratio < 1.0):
        raise ValueError(f"train_ratio must be in (0, 1), got {train_ratio}")
    ordered = sorted(records, key=lambda r: (r.ts_ms, r.seq))
    n = len(ordered)
    if n < n_folds or n_folds < 1:
        return []
    window = n // n_folds
    splits: List[Tuple[List[HistoricalRecord], List[HistoricalRecord]]] = []
    for i in range(n_folds):
        seg_start = i * window
        seg_end = n if i == n_folds - 1 else (i + 1) * window
        seg = ordered[seg_start:seg_end]
        cut = max(1, int(len(seg) * train_ratio))
        if len(seg) >= 2 and cut >= len(seg):
            cut = len(seg) - 1
        splits.append((seg[:cut], seg[cut:]))
    return splits


def holdout_split(
    records: List[HistoricalRecord],
    holdout_fraction: float = 0.2,
) -> Tuple[List[HistoricalRecord], List[HistoricalRecord]]:
    """Chronological dev / untouched holdout partition."""
    if not (0.0 < holdout_fraction < 1.0):
        raise ValueError(f"holdout_fraction must be in (0, 1), got {holdout_fraction}")
    ordered = sorted(records, key=lambda r: (r.ts_ms, r.seq))
    if not ordered:
        return [], []
    cut = max(1, int(len(ordered) * (1.0 - holdout_fraction)))
    if len(ordered) >= 2 and cut >= len(ordered):
        cut = len(ordered) - 1
    return ordered[:cut], ordered[cut:]
