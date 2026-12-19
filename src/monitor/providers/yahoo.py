"""Yahoo Finance public-chart provider (no API key required).

Hits ``query1.finance.yahoo.com`` directly with a normal browser User-Agent.
Suitable for US stocks, ETFs and many international tickers.

Rate-limit guidance: ~100 req/min is comfortable; the monitor throttles to
respect this.
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Iterable

import pandas as pd
import requests

from monitor.core.logging import get_logger
from monitor.core.types import AssetKind
from monitor.providers.base import (
    MarketDataProvider,
    ProviderError,
    Quote,
    RateLimitedError,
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


class YahooFinanceProvider(MarketDataProvider):
    name = "yahoo"

    def supported_kinds(self) -> Iterable[AssetKind]:
        return (AssetKind.STOCK, AssetKind.ETF)

    def get_quote(self, symbol: str, kind: AssetKind) -> Quote:
        sym = self.normalise_symbol(symbol)
        params = {"range": "5d", "interval": "1d"}
        payload = self._chart_request(sym, params)

        result = payload["chart"]["result"][0]
        meta = result["meta"]
        ts = meta.get("regularMarketTime")
        timestamp = (
            datetime.fromtimestamp(ts, tz=timezone.utc)
            if isinstance(ts, (int, float))
            else None
        )
        return Quote(
            symbol=meta.get("symbol", sym),
            asset_kind=kind,
            price=float(meta.get("regularMarketPrice", 0.0) or 0.0),
            currency=meta.get("currency", "USD") or "USD",
            change=float(meta.get("regularMarketChange", 0.0) or 0.0) or None,
            change_percent=float(meta.get("regularMarketChangePercent", 0.0) or 0.0) or None,
            day_high=float(meta.get("regularMarketDayHigh", 0.0) or 0.0) or None,
            day_low=float(meta.get("regularMarketDayLow", 0.0) or 0.0) or None,
            volume=float(meta.get("regularMarketVolume", 0.0) or 0.0) or None,
            timestamp=timestamp,
            source=self.name,
            data_kind="live" if meta.get("regularMarketPrice") else "delayed",
            metadata={
                "exchangeName": meta.get("fullExchangeName") or meta.get("exchangeName"),
                "longName": meta.get("longName"),
                "shortName": meta.get("shortName"),
                "fiftyTwoWeekHigh": meta.get("fiftyTwoWeekHigh"),
                "fiftyTwoWeekLow": meta.get("fiftyTwoWeekLow"),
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
            raise RateLimitedError(f"Yahoo Finance rate-limited for {symbol}")
        if resp.status_code >= 400:
            raise ProviderError(
                f"Yahoo Finance HTTP {resp.status_code} for {symbol}: {resp.text[:200]}"
            )

        payload = resp.json()
        err = payload.get("chart", {}).get("error")
        if err:
            raise ProviderError(f"Yahoo Finance error for {symbol}: {err}")
        if not payload.get("chart", {}).get("result"):
            raise ProviderError(f"Yahoo Finance returned no data for {symbol}")

        return payload
