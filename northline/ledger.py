"""Append-only SHA-256 hash-chained SQLite audit ledger (Section 13).

Supports idempotent `init()`, tamper-evident `verify()`, clean `reset()`,
and full event replay. Works identically on Windows and Linux.
"""

from __future__ import annotations

import hashlib
import json
import math
import sqlite3
import threading
import time
from dataclasses import dataclass
from typing import Any, List

GENESIS_HASH = "0" * 64


@dataclass(frozen=True, slots=True)
class LedgerVerifyResult:
    ok: bool
    event_count: int
    broken_seq: int | None = None
    reason: str = ""


def _compute_entry_hash(seq: int, ts_ms: float, event_type: str, payload_json: str, prev_hash: str) -> str:
    body = f"{seq}|{ts_ms:.6f}|{event_type}|{payload_json}|{prev_hash}".encode("utf-8")
    return hashlib.sha256(body).hexdigest()


class AuditLedger:
    """Immutable hash-chained event ledger backed by SQLite."""

    def __init__(self, db_path: str = ":memory:") -> None:
        self.db_path = db_path
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(db_path, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self.init()

    def init(self) -> None:
        """Idempotently initialize ledger schema and metadata."""
        with self._lock:
            try:
                self._conn.execute("PRAGMA journal_mode=WAL;")
            except sqlite3.OperationalError:
                pass
            self._conn.execute(
                """
                CREATE TABLE IF NOT EXISTS events (
                    seq INTEGER PRIMARY KEY AUTOINCREMENT,
                    ts_ms REAL NOT NULL,
                    event_type TEXT NOT NULL,
                    payload_json TEXT NOT NULL,
                    prev_hash TEXT NOT NULL,
                    entry_hash TEXT NOT NULL
                )
                """
            )
            self._conn.execute(
                """
                CREATE TABLE IF NOT EXISTS metadata (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL
                )
                """
            )
            self._conn.execute(
                "INSERT OR IGNORE INTO metadata (key, value) VALUES ('schema_version', '2.0.0')"
            )
            self._conn.commit()

    def append_event(self, event_type: str, payload: dict[str, Any], ts_ms: float | None = None) -> str:
        """Append a single tamper-evident event and return its SHA-256 entry_hash."""
        if not event_type or not event_type.strip():
            raise ValueError("event_type must be non-empty")
        ts = ts_ms if ts_ms is not None else time.time() * 1000.0
        if not math.isfinite(ts):
            raise ValueError(f"Non-finite ledger timestamp: {ts}")
        payload_json = json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str)
        with self._lock:
            row = self._conn.execute(
                "SELECT seq, entry_hash FROM events ORDER BY seq DESC LIMIT 1"
            ).fetchone()
            prev_hash = row["entry_hash"] if row else GENESIS_HASH
            next_seq = (row["seq"] + 1) if row else 1
            entry_hash = _compute_entry_hash(next_seq, ts, event_type, payload_json, prev_hash)
            self._conn.execute(
                "INSERT INTO events (seq, ts_ms, event_type, payload_json, prev_hash, entry_hash) VALUES (?, ?, ?, ?, ?, ?)",
                (next_seq, ts, event_type, payload_json, prev_hash, entry_hash),
            )
            self._conn.commit()
            return entry_hash

    def verify(self) -> LedgerVerifyResult:
        """Verify complete hash-chain integrity across every persisted event."""
        with self._lock:
            rows = self._conn.execute(
                "SELECT seq, ts_ms, event_type, payload_json, prev_hash, entry_hash FROM events ORDER BY seq ASC"
            ).fetchall()
        expected_prev = GENESIS_HASH
        expected_seq = 1
        for r in rows:
            if r["seq"] != expected_seq:
                return LedgerVerifyResult(False, len(rows), r["seq"], f"Sequence gap: expected {expected_seq}, got {r['seq']}")
            if r["prev_hash"] != expected_prev:
                return LedgerVerifyResult(False, len(rows), r["seq"], "prev_hash chain mismatch")
            recomputed = _compute_entry_hash(
                r["seq"], r["ts_ms"], r["event_type"], r["payload_json"], r["prev_hash"]
            )
            if r["entry_hash"] != recomputed:
                return LedgerVerifyResult(False, len(rows), r["seq"], "entry_hash payload divergence")
            expected_prev = r["entry_hash"]
            expected_seq += 1
        return LedgerVerifyResult(True, len(rows), None, "OK")

    def reset(self) -> None:
        """Wipe all events and reset autoincrement counter cleanly."""
        with self._lock:
            self._conn.execute("DELETE FROM events")
            try:
                self._conn.execute("DELETE FROM sqlite_sequence WHERE name='events'")
            except sqlite3.OperationalError:
                pass
            self._conn.commit()

    def count(self) -> int:
        with self._lock:
            row = self._conn.execute("SELECT COUNT(*) AS c FROM events").fetchone()
            return int(row["c"]) if row else 0

    def list_events(self, event_type: str | None = None, limit: int = 500) -> List[dict[str, Any]]:
        with self._lock:
            if event_type:
                rows = self._conn.execute(
                    "SELECT * FROM events WHERE event_type = ? ORDER BY seq ASC LIMIT ?",
                    (event_type, limit),
                ).fetchall()
            else:
                rows = self._conn.execute(
                    "SELECT * FROM events ORDER BY seq ASC LIMIT ?",
                    (limit,),
                ).fetchall()
        return [
            {
                "seq": r["seq"],
                "ts_ms": r["ts_ms"],
                "event_type": r["event_type"],
                "payload": json.loads(r["payload_json"]),
                "prev_hash": r["prev_hash"],
                "entry_hash": r["entry_hash"],
            }
            for r in rows
        ]

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    def __enter__(self) -> "AuditLedger":
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.close()
