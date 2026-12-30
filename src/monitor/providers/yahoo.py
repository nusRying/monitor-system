"""Yahoo Finance public-chart provider (no API key required).

Hits ``query1.finance.yahoo.com`` directly with a normal browser User-Agent.
Suitable for US stocks, ETFs and many international tickers.

Limit guidance (observed in production-like loads):
  - quote endpoint: ~100 req/min comfortably before HTTP 429
  - chart endpoint: ~30 req/min for medium history ranges
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Iterable, Optional

import pandas as pd
import requests

from monitor.core.logging import get_logger
from monitor.core.types import AssetKind
from monitor.providers.base import (
    MarketDataProvider,
    ProviderError,
    Quote,
    RateLimitedError,
    is_us_market_open,
)

LOG = get_logger(__name__)

_CHART_URL = "https://query1.finance.yahoo.com/v8/finance/chart/{symbol}"
_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/120.0.0.0 Safari/537.36"
    ),
    "Accept": "application/json,text/plain,*/*",
}

# Track last-seen rate-limit timestamp for back-off telemetry.
_last_rate_limit_at: Optional[datetime] = None


def last_rate_limit_at() -> Optional[datetime]:
    return _last_rate_limit_at


class YahooFinanceProvider(MarketDataProvider):
    name = "yahoo"

    def supported_kinds(self) -> Iterable[AssetKind]:
        return (AssetKind.STOCK, AssetKind.ETF)

    def get_quote(self, symbol: str, kind: AssetKind) -> Quote:
        sym = self.normalise_symbol(symbol)
        params = {"range": "5d", "interval": "1d"}
        try:
            payload = self._chart_request(sym, params)
        except ProviderError:
            # Upstream genuinely failed for this symbol: surface an
            # unavailable quote (price=None) rather than fabricating a
            # zero or last-known-good value.
            return Quote(
                symbol=sym,
                asset_kind=kind,
                price=None,
                currency="USD",
                source=self.name,
                data_kind="unavailable",
                timestamp=None,
                metadata={"error": "no upstream data"},
            )

        result = payload["chart"]["result"][0]
        meta = result.get("meta") or {}
        ts = meta.get("regularMarketTime")
        timestamp = (
            datetime.fromtimestamp(ts, tz=timezone.utc)
            if isinstance(ts, (int, float))
            else None
        )

        price_raw = meta.get("regularMarketPrice")
        price_present = isinstance(price_raw, (int, float)) and price_raw > 0
        price = float(price_raw) if price_present else None
        change = meta.get("regularMarketChange")
        change_percent = meta.get("regularMarketChangePercent")
        market_open = is_us_market_open()

        if not price_present:
            data_kind = "unavailable"
        elif market_open:
            data_kind = "live"
        else:
            data_kind = "delayed"

        return Quote(
            symbol=meta.get("symbol", sym),
            asset_kind=kind,
            price=price,
            currency=meta.get("currency", "USD") or "USD",
            change=float(change) if isinstance(change, (int, float)) else None,
            change_percent=float(change_percent) if isinstance(change_percent, (int, float)) else None,
            day_high=float(meta.get("regularMarketDayHigh") or 0.0) or None,
            day_low=float(meta.get("regularMarketDayLow") or 0.0) or None,
            volume=float(meta.get("regularMarketVolume") or 0.0) or None,
            timestamp=timestamp,
            source=self.name,
            data_kind=data_kind,
            metadata={
                "exchangeName": meta.get("fullExchangeName") or meta.get("exchangeName"),
                "longName": meta.get("longName"),
                "shortName": meta.get("shortName"),
                "fiftyTwoWeekHigh": meta.get("fiftyTwoWeekHigh"),
                "fiftyTwoWeekLow": meta.get("fiftyTwoWeekLow"),
                "market_state": meta.get("marketState"),
            },
        )

    def get_history(
        self,
        symbol: str,
        kind: AssetKind,
        *,
        range_: str = "1mo",
        interval: str = "1d",
    ) -> pd.DataFrame:
        sym = self.normalise_symbol(symbol)
        params = {"range": range_, "interval": interval}
        payload = self._chart_request(sym, params)

        result = payload["chart"]["result"][0]
        ts = result.get("timestamp") or []
        quote_block = (result.get("indicators") or {}).get("quote") or [{}]
        quote = quote_block[0]

        if not ts:
            return pd.DataFrame(columns=["open", "high", "low", "close", "volume"]).set_index(
                pd.DatetimeIndex([], name="timestamp")
            )

        df = pd.DataFrame(
            {
                "open": quote.get("open", []),
                "high": quote.get("high", []),
                "low": quote.get("low", []),
                "close": quote.get("close", []),
                "volume": quote.get("volume", []),
            },
            index=pd.to_datetime(ts, unit="s", utc=True).tz_convert(None),
        )
        df.index.name = "timestamp"
        df = df.dropna(subset=["close"]).astype(float)
        return df

    def _chart_request(self, symbol: str, params: dict) -> dict:
        url = _CHART_URL.format(symbol=symbol)
        try:
            resp = requests.get(url, params=params, headers=_HEADERS, timeout=15)
        except requests.RequestException as exc:
            raise ProviderError(f"Yahoo Finance network error for {symbol}: {exc}") from exc

        if resp.status_code == 429:
            global _last_rate_limit_at
            _last_rate_limit_at = datetime.now(timezone.utc)
            retry_after = _parse_retry_after(resp.headers.get("Retry-After"))
            raise RateLimitedError(f"Yahoo Finance rate-limited for {symbol}", retry_after=retry_after)
        if resp.status_code >= 400:
            raise ProviderError(
                f"Yahoo Finance HTTP {resp.status_code} for {symbol}: {resp.text[:200]}"
            )

        try:
            payload = resp.json()
        except ValueError as exc:
            raise ProviderError(f"Yahoo Finance returned non-JSON for {symbol}") from exc

        err = payload.get("chart", {}).get("error")
        if err:
            raise ProviderError(f"Yahoo Finance error for {symbol}: {err}")
        if not payload.get("chart", {}).get("result"):
            raise ProviderError(f"Yahoo Finance returned no data for {symbol}")

        return payload


def _parse_retry_after(value) -> Optional[float]:
    if value is None:
        return None
    try:
        return max(0.5, float(value))
    except (TypeError, ValueError):
        return None
