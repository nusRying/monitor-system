"""Network integration tests against the live Yahoo Finance and CoinGecko
endpoints. These are skipped automatically if the relevant hosts are
unreachable or if the upstream returns HTTP 429 (free-tier rate limit).
"""

from __future__ import annotations

import socket
from datetime import datetime, timezone

import pandas as pd
import pytest

from monitor.core.types import AssetKind
from monitor.providers.coingecko import CoinGeckoProvider
from monitor.providers.yahoo import YahooFinanceProvider


def _reachable(host: str, port: int = 443, timeout: float = 3.0) -> bool:
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


pytestmark = pytest.mark.network


@pytest.fixture(scope="module", autouse=True)
def _skip_if_no_network():
    if not (_reachable("query1.finance.yahoo.com") and _reachable("api.coingecko.com")):
        pytest.skip("Yahoo Finance / CoinGecko not reachable")


def test_yahoo_quote_is_valid():
    p = YahooFinanceProvider()
    q = p.get_quote("AAPL", AssetKind.STOCK)
    assert q.symbol == "AAPL"
    assert q.is_valid_price() is True
    assert q.currency == "USD"
    assert q.source == "yahoo"
    assert q.data_kind in {"live", "delayed"}
    assert q.timestamp is not None


def test_yahoo_history_returns_dataframe():
    p = YahooFinanceProvider()
    df = p.get_history("AAPL", AssetKind.STOCK, range_="3mo", interval="1d")
    assert isinstance(df, pd.DataFrame)
    assert {"open", "high", "low", "close", "volume"}.issubset(df.columns)
    assert len(df) > 10


def test_coingecko_resolves_ticker():
    from monitor.providers.crypto_map import resolve_coingecko_id

    assert resolve_coingecko_id("BTC") == "bitcoin"
    assert resolve_coingecko_id("ETH") == "ethereum"
    assert resolve_coingecko_id("COIN:bitcoin") == "bitcoin"


def test_coingecko_quote_is_valid():
    from monitor.providers.base import RateLimitedError

    p = CoinGeckoProvider()
    try:
        q = p.get_quote("COIN:bitcoin", AssetKind.CRYPTO)
    except RateLimitedError:
        pytest.skip("CoinGecko rate-limited")
    if q.data_kind == "unavailable":
        pytest.skip("CoinGecko returned no data for this symbol")
    assert q.is_valid_price() is True
    assert q.currency == "USD"
    assert q.source == "coingecko"
    assert q.data_kind == "live"


def test_coingecko_history():
    from monitor.providers.base import RateLimitedError

    p = CoinGeckoProvider()
    try:
        df = p.get_history("COIN:bitcoin", AssetKind.CRYPTO, range_="5d")
    except RateLimitedError:
        pytest.skip("CoinGecko market_chart rate-limited")
    assert isinstance(df, pd.DataFrame)
    assert {"open", "high", "low", "close", "volume"}.issubset(df.columns)
    assert len(df) > 0
