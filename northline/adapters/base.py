"""Read-only VenueAdapter interface.

By hard architectural contract, VenueAdapter exposes NO signing, wallet, order
placement, cancellation, or fund-movement methods.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from typing import AsyncIterator, List, Sequence

from ..types import MarketMetadata


@dataclass(frozen=True, slots=True)
class RawBookSnapshot:
    """Full order-book snapshot from a venue (always YES-indexed, never delta)."""
    market_id: str
    ts_ms: float
    sequence: int
    yes_bids: list
    yes_asks: list
    settlements_pending: list | dict = field(default_factory=list)


class VenueAdapter(ABC):
    """Strictly read-only market data connector."""

    @abstractmethod
    async def fetch_markets(self) -> List[MarketMetadata]:
        """Query venue market listing endpoint (no hardcoded IDs)."""

    @abstractmethod
    async def fetch_orderbook_snapshot(self, market_id: str) -> RawBookSnapshot | None:
        """Fetch full YES-indexed order-book snapshot for a single market."""

    @abstractmethod
    async def stream_snapshots(self, market_ids: Sequence[str]) -> AsyncIterator[RawBookSnapshot]:
        """Yield full snapshot updates over WebSocket / replay feed."""
