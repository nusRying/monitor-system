"""CoinGecko public REST provider for cryptocurrencies (no API key required).

Symbols can be addressed three ways:
  1. ``COIN:bitcoin`` (canonical form used throughout this app)
  2. ``bitcoin`` (raw CoinGecko id)
  3. ``BTC`` (a popular ticker; resolved via :mod:`crypto_map`)

Historical OHLC data is sourced from ``/coins/{id}/ohlc`` (true OHLC
candles). The legacy ``/market_chart`` endpoint is only used for fine-
grained intraday series because ``ohlc`` is limited to four granularities
(1/7/14/30 days). When neither endpoint returns clean OHLC, the returned
DataFrame is *not* labelled as live - the calling code should treat its
``data_kind`` as ``historical``.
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
)
from monitor.providers.crypto_map import resolve_coingecko_id

LOG = get_logger(__name__)

_BASE = "https://api.coingecko.com/api/v3"
_HEADERS = {
    "User-Agent": "MonitorSystem/0.2 (+https://github.com/nusRying/monitor-system)",
    "Accept": "application/json",
}


class CoinGeckoProvider(MarketDataProvider):
    name = "coingecko"

    def supported_kinds(self) -> Iterable[AssetKind]:
        return (AssetKind.CRYPTO,)

    def parse_symbol(self, symbol: str) -> str:
        cid = resolve_coingecko_id(symbol)
        if not cid:
            raise ProviderError(f"unable to resolve crypto symbol '{symbol}' to a CoinGecko id")
        return cid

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
            resp = self._request(url, params=params, coin_id=coin_id)
        except ProviderError:
            return Quote(
                symbol=symbol.upper(),
                asset_kind=kind,
                price=None,
                currency="USD",
                source=self.name,
                data_kind="unavailable",
                timestamp=None,
                metadata={"coingecko_id": coin_id, "error": "no upstream data"},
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

        # CoinGecko's /simple/price endpoint returns a *spot* observation,
        # not a true OHLC candle. day_high / day_low / volume are not
        # available here, so we leave them None and let the caller treat
        # these as spot price points, not candles.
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
            metadata={
                "coingecko_id": coin_id,
                "interval": "spot",
                "is_ohlc": False,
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
        coin_id = self.parse_symbol(symbol)

        # The CoinGecko ``/ohlc`` endpoint returns real daily OHLC candles
        # for ranges <= 1 year, but does NOT include volume. We surface the
        # missing volume as ``None`` (not zero) so downstream code can tell
        # "no data" from "volume was zero".
        if interval == "1d":
            days = _range_to_days(range_)
            url = f"{_BASE}/coins/{coin_id}/ohlc"
            params = {"vs_currency": "usd", "days": days}
            try:
                resp = self._request(url, params=params, coin_id=coin_id, allow_404=True)
                if resp.status_code == 200:
                    payload = resp.json()
                    if payload:
                        rows = pd.DataFrame(
                            payload, columns=["timestamp_ms", "open", "high", "low", "close"]
                        )
                        rows["timestamp"] = pd.to_datetime(
                            rows["timestamp_ms"], unit="ms", utc=True
                        ).dt.tz_convert(None)
                        rows["volume"] = float("nan")  # CoinGecko OHLC omits volume
                        rows = rows.set_index("timestamp")
                        return rows[["open", "high", "low", "close", "volume"]].astype(float)
            except RateLimitedError:
                raise
            except ProviderError:
                pass

        # ``/market_chart`` returns raw price *samples*, not candles. We
        # do NOT fabricate open / high / low columns; we surface the
        # available ``price`` as ``close`` only and leave OHLC as NaN so
        # downstream consumers can detect the lack of true candles.
        url = f"{_BASE}/coins/{coin_id}/market_chart"
        params = {"vs_currency": "usd", "days": _range_to_days(range_)}
        try:
            resp = self._request(url, params=params, coin_id=coin_id)
        except RateLimitedError:
            raise

        data = resp.json()
        prices = data.get("prices") or []
        volumes = data.get("total_volumes") or []
        if not prices:
            return pd.DataFrame(
                {"open": [], "high": [], "low": [], "close": [], "volume": []},
                index=pd.DatetimeIndex([], name="timestamp"),
            ).astype(float)

        df = pd.DataFrame(prices, columns=["timestamp_ms", "price"])
        df["timestamp"] = pd.to_datetime(df["timestamp_ms"], unit="ms", utc=True).dt.tz_convert(None)
        df = df.set_index("timestamp")
        df = df.rename(columns={"price": "close"})
        # Mark OHLC as NaN: ``/market_chart`` is sampled, not candle data.
        df["open"] = float("nan")
        df["high"] = float("nan")
        df["low"] = float("nan")
        vol_series = (
            pd.Series(
                {
                    pd.to_datetime(v[0], unit="ms", utc=True).tz_convert(None): v[1]
                    for v in volumes
                }
            )
            .reindex(df.index)
            .astype(float)
        )
        df["volume"] = vol_series
        return df[["open", "high", "low", "close", "volume"]].astype(float)

    # ------------------------------------------------------------------

    def _request(
        self,
        url: str,
        *,
        params: dict,
        coin_id: str,
        allow_404: bool = False,
        timeout: float = 20.0,
    ) -> requests.Response:
        try:
            resp = requests.get(url, params=params, headers=_HEADERS, timeout=timeout)
        except requests.RequestException as exc:
            raise ProviderError(f"CoinGecko network error for {coin_id}: {exc}") from exc

        if resp.status_code == 429:
            retry_after = _parse_retry_after(resp.headers.get("Retry-After"))
            raise RateLimitedError(
                f"CoinGecko rate-limited for {coin_id}", retry_after=retry_after
            )
        if resp.status_code == 404 and allow_404:
            return resp
        if resp.status_code >= 400:
            raise ProviderError(
                f"CoinGecko HTTP {resp.status_code} for {coin_id}: {resp.text[:200]}"
            )
        return resp


_RANGE_DAYS = {
    "1d": 1,
    "5d": 5,
    "1mo": 30,
    "3mo": 90,
    "6mo": 180,
    "1y": 365,
}


def _range_to_days(range_: str) -> int:
    try:
        return _RANGE_DAYS[range_]
    except KeyError:
        return 30


def _parse_retry_after(value) -> Optional[float]:
    if value is None:
        return None
    try:
        return max(0.5, float(value))
    except (TypeError, ValueError):
        return None
