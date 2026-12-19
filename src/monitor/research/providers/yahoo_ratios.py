"""Yahoo Finance fundamentals / ratios provider (free, no key required).

Yahoo's chart endpoint exposes ``meta`` with several derived ratios:

- ``regularMarketPrice``
- ``previousClose``
- ``fiftyTwoWeekHigh`` / ``fiftyTwoWeekLow``
- ``marketCap``
- ``regularMarketVolume``
- ``trailingPE``, ``forwardPE`` (only when Yahoo has them)
- ``priceToBook``, ``priceToSalesTrailing12Months``

We surface only what's actually present - never invent ratios. All
values are returned with their currency / unit where Yahoo provides one.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Optional

import requests

from monitor.core.logging import get_logger
from monitor.providers.base import ProviderError

LOG = get_logger(__name__)

_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/120.0.0.0 Safari/537.36"
    ),
    "Accept": "application/json,text/plain,*/*",
}


@dataclass(frozen=True)
class YahooRatioSnapshot:
    symbol: str
    price: Optional[float]
    currency: Optional[str]
    market_cap: Optional[float]
    previous_close: Optional[float]
    fifty_two_week_high: Optional[float]
    fifty_two_week_low: Optional[float]
    regular_market_volume: Optional[float]
    trailing_pe: Optional[float]
    forward_pe: Optional[float]
    price_to_book: Optional[float]
    price_to_sales_trailing_12m: Optional[float]
    earnings_per_share_trailing_12m: Optional[float]
    book_value: Optional[float]
    quote_timestamp: Optional[datetime]
    source_url: str

    def to_dict(self) -> dict:
        return {
            "symbol": self.symbol,
            "price": self.price,
            "currency": self.currency,
            "market_cap": self.market_cap,
            "previous_close": self.previous_close,
            "fifty_two_week_high": self.fifty_two_week_high,
            "fifty_two_week_low": self.fifty_two_week_low,
            "regular_market_volume": self.regular_market_volume,
            "trailing_pe": self.trailing_pe,
            "forward_pe": self.forward_pe,
            "price_to_book": self.price_to_book,
            "price_to_sales_trailing_12m": self.price_to_sales_trailing_12m,
            "earnings_per_share_trailing_12m": self.earnings_per_share_trailing_12m,
            "book_value": self.book_value,
            "quote_timestamp": self.quote_timestamp.isoformat() if self.quote_timestamp else None,
            "source_url": self.source_url,
        }


def fetch_ratio_snapshot(symbol: str, *, timeout: float = 15.0) -> YahooRatioSnapshot:
    """Fetch one ticker snapshot from Yahoo's chart endpoint.

    Raises :class:`ProviderError` on network / parse failure. Returns
    a snapshot with ``None`` for any field Yahoo did not publish.
    """
    url = f"https://query1.finance.yahoo.com/v8/finance/chart/{symbol}"
    params = {"range": "5d", "interval": "1d"}
    try:
        resp = requests.get(url, params=params, headers=_HEADERS, timeout=timeout)
    except requests.RequestException as exc:
        raise ProviderError(f"Yahoo Finance network error for {symbol}: {exc}") from exc
    if resp.status_code == 429:
        raise ProviderError(f"Yahoo Finance rate-limited for {symbol}")
    if resp.status_code >= 400:
        raise ProviderError(
            f"Yahoo Finance HTTP {resp.status_code} for {symbol}: {resp.text[:200]}"
        )
    try:
        payload = resp.json()
    except ValueError as exc:
        raise ProviderError(f"Yahoo Finance returned non-JSON for {symbol}") from exc

    result = (payload.get("chart") or {}).get("result") or []
    if not result:
        raise ProviderError(f"Yahoo Finance returned no data for {symbol}")
    meta = (result[0] or {}).get("meta") or {}
    ts = meta.get("regularMarketTime")
    quote_ts: Optional[datetime] = None
    if isinstance(ts, (int, float)):
        quote_ts = datetime.fromtimestamp(ts, tz=timezone.utc)

    def _f(key: str) -> Optional[float]:
        v = meta.get(key)
        try:
            return float(v) if v is not None else None
        except (TypeError, ValueError):
            return None

    return YahooRatioSnapshot(
        symbol=meta.get("symbol") or symbol.upper(),
        price=_f("regularMarketPrice"),
        currency=meta.get("currency"),
        market_cap=_f("marketCap"),
        previous_close=meta.get("chartPreviousClose"),
        fifty_two_week_high=_f("fiftyTwoWeekHigh"),
        fifty_two_week_low=_f("fiftyTwoWeekLow"),
        regular_market_volume=_f("regularMarketVolume"),
        trailing_pe=_f("trailingPE"),
        forward_pe=_f("forwardPE"),
        price_to_book=_f("priceToBook"),
        price_to_sales_trailing_12m=_f("priceToSalesTrailing12Months"),
        earnings_per_share_trailing_12m=_f("trailingEps"),
        book_value=_f("bookValue"),
        quote_timestamp=quote_ts,
        source_url=url,
    )


__all__ = ["YahooRatioSnapshot", "fetch_ratio_snapshot"]
