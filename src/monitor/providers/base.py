"""Market data provider abstraction.

A provider returns canonical :class:`Quote` and :class:`HistoricalBar` records
without leaking provider-specific shapes to the rest of the app.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from datetime import datetime
from typing import Iterable, List, Optional

import pandas as pd

from monitor.core.types import AssetKind


@dataclass(frozen=True)
class Quote:
    """Canonical latest-quote record returned by every provider.

    ``data_kind`` describes the freshness / nature of the price so callers
    can flag demo / delayed / stale values honestly.
    """

    symbol: str
    asset_kind: AssetKind
    price: float
    currency: str
    change: Optional[float] = None
    change_percent: Optional[float] = None
    day_high: Optional[float] = None
    day_low: Optional[float] = None
    volume: Optional[float] = None
    market_cap: Optional[float] = None
    timestamp: Optional[datetime] = None
    source: str = ""
    data_kind: str = "live"  # live | delayed | historical | demo
    metadata: dict = field(default_factory=dict)


@dataclass(frozen=True)
class HistoricalBar:
    timestamp: datetime
    open: float
    high: float
    low: float
    close: float
    volume: Optional[float] = None


class ProviderError(RuntimeError):
    """Raised when a provider call fails. Callers should treat this as transient."""


class RateLimitedError(ProviderError):
    """Raised when the provider responds with a rate-limit signal."""


class MarketDataProvider(ABC):
    """Abstract base class for market data providers."""

    name: str = "abstract"

    @abstractmethod
    def supported_kinds(self) -> Iterable[AssetKind]:
        ...

    @abstractmethod
    def get_quote(self, symbol: str, kind: AssetKind) -> Quote:
        ...

    @abstractmethod
    def get_history(
        self,
        symbol: str,
        kind: AssetKind,
        *,
        range_: str = "1mo",
        interval: str = "1d",
    ) -> pd.DataFrame:
        """Return a pandas DataFrame indexed by timestamp with columns
        ``open, high, low, close, volume``."""
        ...

    def normalise_symbol(self, symbol: str) -> str:
        return symbol.upper().strip()


def filter_supported(provider: MarketDataProvider, kind: AssetKind) -> bool:
    return kind in list(provider.supported_kinds())


def quote_to_dict(q: Quote) -> dict:
    return {
        "symbol": q.symbol,
        "asset_kind": q.asset_kind.value,
        "price": q.price,
        "currency": q.currency,
        "change": q.change,
        "change_percent": q.change_percent,
        "day_high": q.day_high,
        "day_low": q.day_low,
        "volume": q.volume,
        "market_cap": q.market_cap,
        "timestamp": q.timestamp.isoformat() if q.timestamp else None,
        "source": q.source,
        "data_kind": q.data_kind,
    }


def history_to_records(df: pd.DataFrame) -> List[dict]:
    if df.empty:
        return []
    out: List[dict] = []
    for ts, row in df.iterrows():
        out.append(
            {
                "timestamp": ts.isoformat() if hasattr(ts, "isoformat") else str(ts),
                "open": float(row.get("open", row.get("Open", 0.0))),
                "high": float(row.get("high", row.get("High", 0.0))),
                "low": float(row.get("low", row.get("Low", 0.0))),
                "close": float(row.get("close", row.get("Close", 0.0))),
                "volume": float(row.get("volume", row.get("Volume", 0.0) or 0.0)),
            }
        )
    return out
