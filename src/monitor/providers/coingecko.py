"""CoinGecko public REST provider for cryptocurrencies (no API key required).

Symbols are addressed with the ``COIN:coingecko_id`` convention
(e.g. ``COIN:bitcoin``). The plain id (``bitcoin``) is also accepted.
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

_BASE = "https://api.coingecko.com/api/v3"
_HEADERS = {
    "User-Agent": "MonitorSystem/0.1 (+https://github.com/nusRying/monitor-system)",
    "Accept": "application/json",
}


class CoinGeckoProvider(MarketDataProvider):
    name = "coingecko"

    def supported_kinds(self) -> Iterable[AssetKind]:
        return (AssetKind.CRYPTO,)

    @staticmethod
    def parse_symbol(symbol: str) -> str:
        s = symbol.strip()
        if s.upper().startswith("COIN:"):
            return s.split(":", 1)[1].lower()
        return s.lower()

    def get_quote(self, symbol: str, kind: AssetKind) -> Quote:
        coin_id = self.parse_symbol(symbol)
        url = f"{_BASE}/simple/price"
        params = {
            "ids": coin_id,
            "vs_currencies": "usd",
            "include_24hr_change": "true",
            "include_24hr_vol": "true",
            "include_market_cap": "true",
            "include_last_updated_at": "true",
        }
        try:
            resp = requests.get(url, params=params, headers=_HEADERS, timeout=15)
        except requests.RequestException as exc:
            raise ProviderError(f"CoinGecko network error for {coin_id}: {exc}") from exc

        if resp.status_code == 429:
            raise RateLimitedError(f"CoinGecko rate-limited for {coin_id}")
        if resp.status_code >= 400:
            raise ProviderError(
                f"CoinGecko HTTP {resp.status_code} for {coin_id}: {resp.text[:200]}"
            )

        data = resp.json()
        if coin_id not in data:
            raise ProviderError(f"CoinGecko returned no data for {coin_id}")
        entry = data[coin_id]
        usd = entry.get("usd")
        if usd is None:
            raise ProviderError(f"CoinGecko missing USD price for {coin_id}")

        ts_unix = entry.get("last_updated_at")
        timestamp = (
            datetime.fromtimestamp(ts_unix, tz=timezone.utc)
            if isinstance(ts_unix, (int, float))
            else None
        )

        price = float(usd)
        change_24h = entry.get("usd_24h_change")
        if change_24h is not None:
            change = price - (price / (1.0 + float(change_24h) / 100.0))
        else:
            change = None

        return Quote(
            symbol=symbol.upper(),
            asset_kind=kind,
            price=price,
            currency="USD",
            change=change,
            change_percent=float(change_24h) if change_24h is not None else None,
            day_high=None,
            day_low=None,
            volume=float(entry.get("usd_24h_vol")) if entry.get("usd_24h_vol") else None,
            market_cap=float(entry.get("usd_market_cap"))
            if entry.get("usd_market_cap")
            else None,
            timestamp=timestamp,
            source=self.name,
            data_kind="live",
            metadata={"coingecko_id": coin_id},
        )

    def get_history(
        self,
        symbol: str,
        kind: AssetKind,
        *,
        range_: str = "1mo",
        interval: str = "1d",
    ) -> pd.DataFrame:
        coin_id = self.parse_symbol(symbol)
        days = _range_to_days(range_)
        url = f"{_BASE}/coins/{coin_id}/market_chart"
        params = {"vs_currency": "usd", "days": days}
        try:
            resp = requests.get(url, params=params, headers=_HEADERS, timeout=20)
        except requests.RequestException as exc:
            raise ProviderError(f"CoinGecko history error for {coin_id}: {exc}") from exc

        if resp.status_code == 429:
            # The free-tier market_chart endpoint is heavily rate-limited.
            # Surface a clear hint so callers (engine / tests) can decide.
            raise RateLimitedError(
                f"CoinGecko rate-limited for {coin_id} (market_chart). Free-tier "
                f"limit is aggressive; consider Alpha Vantage / Yahoo for longer ranges."
            )
        if resp.status_code >= 400:
            raise ProviderError(
                f"CoinGecko HTTP {resp.status_code} for {coin_id}: {resp.text[:200]}"
            )

        data = resp.json()
        prices = data.get("prices") or []
        volumes = data.get("total_volumes") or []
        if not prices:
            return pd.DataFrame(columns=["open", "high", "low", "close", "volume"]).set_index(
                pd.DatetimeIndex([], name="timestamp")
            )

        df = pd.DataFrame(prices, columns=["timestamp_ms", "price"])
        df["timestamp"] = pd.to_datetime(df["timestamp_ms"], unit="ms", utc=True).dt.tz_convert(None)
        df = df.set_index("timestamp")
        df = df.rename(columns={"price": "close"})
        df["open"] = df["close"]
        df["high"] = df["close"]
        df["low"] = df["close"]
        df["volume"] = (
            pd.Series({pd.to_datetime(v[0], unit="ms", utc=True).tz_convert(None): v[1] for v in volumes})
            .reindex(df.index)
            .astype(float)
        )
        return df[["open", "high", "low", "close", "volume"]].astype(float)


_RANGE_DAYS = {
    "1d": 1,
    "5d": 5,
    "1mo": 30,
    "3mo": 90,
    "6mo": 180,
    "1y": 365,
}


def _range_to_days(range_: str) -> int:
    return _RANGE_DAYS.get(range_, 30)
