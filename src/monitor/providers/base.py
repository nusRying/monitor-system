"""Market data provider abstraction.

A provider returns canonical :class:`Quote` and historical-bar records
without leaking provider-specific shapes to the rest of the app.

Every concrete provider should:
  - implement :meth:`get_quote` / :meth:`get_history`;
  - mark :attr:`Quote.data_kind` honestly (``live``, ``delayed``,
    ``last_known_good``, ``historical``, ``unavailable``);
  - raise :class:`ProviderError` for transport or schema failures;
  - raise :class:`RateLimitedError` when the upstream signals throttling;
  - restrict itself to assets it actually supports via
    :meth:`supported_kinds`; the registry rejects mismatches at the
    boundary.
"""

from __future__ import annotations

import math
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Iterable, List, Optional

import pandas as pd

from monitor.core.types import AssetKind


@dataclass(frozen=True)
class Quote:
    """Canonical latest-quote record returned by every provider."""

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
    data_kind: str = "live"  # live | delayed | last_known_good | historical | unavailable | demo
    metadata: dict = field(default_factory=dict)

    def is_valid_price(self) -> bool:
        """A quote is *usable* when the price is finite and non-zero."""
        if self.price is None:
            return False
        try:
            p = float(self.price)
        except (TypeError, ValueError):
            return False
        if math.isnan(p) or math.isinf(p):
            return False
        if p <= 0:
            return False
        if self.currency and len(self.currency) > 8:
            return False
        return True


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
    """Raised when the provider responds with a rate-limit signal.

    The engine backs off the affected provider without blocking other
    symbols. ``retry_after`` is an optional hint (seconds).
    """

    def __init__(self, message: str, retry_after: Optional[float] = None) -> None:
        super().__init__(message)
        self.retry_after = retry_after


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


# ---------------------------------------------------------------------------
# Helpers shared across providers
# ---------------------------------------------------------------------------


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
        "metadata": {k: v for k, v in (q.metadata or {}).items() if _safe_metadata(v)},
    }


def _safe_metadata(value: Any) -> bool:
    """Filter out metadata keys whose values would be unsafe to expose."""
    if isinstance(value, (str, int, float, bool)) or value is None:
        return True
    if isinstance(value, (list, tuple)) and all(isinstance(x, (str, int, float, bool)) for x in value):
        return True
    return False


def history_to_records(df: pd.DataFrame) -> List[dict]:
    """Convert a provider history DataFrame to JSON-safe records.

    NaN values are preserved as JSON ``null`` (not 0.0) so the consumer
    can distinguish "the value was zero" from "the value is unknown".
    """
    if df.empty:
        return []
    out: List[dict] = []
    for ts, row in df.iterrows():
        def _safe(v):
            try:
                if v is None:
                    return None
                f = float(v)
                from math import isfinite, isnan
                if isnan(f) or not isfinite(f):
                    return None
                return f
            except (TypeError, ValueError):
                return None

        out.append(
            {
                "timestamp": ts.isoformat() if hasattr(ts, "isoformat") else str(ts),
                "open": _safe(row.get("open", row.get("Open"))),
                "high": _safe(row.get("high", row.get("High"))),
                "low": _safe(row.get("low", row.get("Low"))),
                "close": _safe(row.get("close", row.get("Close"))),
                "volume": _safe(row.get("volume", row.get("Volume"))),
            }
        )
    return out


# ---------------------------------------------------------------------------
# Freshness + market-open helpers
# ---------------------------------------------------------------------------


# Per-kind max staleness window in seconds. Anything older than this is
# treated as stale by the dashboard.
FRESHNESS_WINDOWS: dict = {
    AssetKind.STOCK: 15 * 60,        # 15 min - aligns with most US-market
                                    # delayed quote policies; live is ~real-time.
    AssetKind.ETF: 15 * 60,
    AssetKind.CRYPTO: 10 * 60,       # crypto trades 24/7
}


def freshness_window(kind: AssetKind) -> int:
    return FRESHNESS_WINDOWS.get(kind, 30 * 60)


def is_quote_fresh(quote: Quote, *, now: Optional[datetime] = None) -> bool:
    """Decide whether ``quote`` should be flagged as fresh on the dashboard."""
    if not quote.is_valid_price():
        return False
    if quote.timestamp is None:
        return False
    now = now or datetime.now(timezone.utc)
    ts = quote.timestamp
    if ts.tzinfo is None:
        ts = ts.replace(tzinfo=timezone.utc)
    age = (now - ts).total_seconds()
    return 0 <= age <= freshness_window(quote.asset_kind)


def is_us_market_open(now: Optional[datetime] = None) -> bool:
    """Approximate US equity market hours: Mon-Fri 09:30-16:00 America/New_York.

    Daylight saving is honoured via :mod:`zoneinfo` (Python 3.9+).
    US market holidays (e.g. Thanksgiving, Christmas, Independence Day)
    are **not** honoured - this helper reports "open" on those days.
    For personal-use monitoring this is an acceptable approximation;
    price feeds already carry the closed-day's last trade so a holiday
    "open" classification just means the dashboard labels the quote
    ``delayed`` rather than ``live`` even when an upstream returns a
    sub-second observation.
    """
    from zoneinfo import ZoneInfo

    now = now or datetime.now(timezone.utc)
    ny = now.astimezone(ZoneInfo("America/New_York"))
    weekday = ny.weekday()
    if weekday >= 5:
        return False
    open_at = ny.replace(hour=9, minute=30, second=0, microsecond=0)
    close_at = ny.replace(hour=16, minute=0, second=0, microsecond=0)
    return open_at <= ny < close_at
