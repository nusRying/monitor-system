"""Integration tests that touch the real provider HTTP endpoints.

These are skipped automatically if the relevant hosts are unreachable.
Mark them with ``pytest.mark.network`` so they can be excluded on CI
without internet access via ``-m "not network"``.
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


def test_yahoo_quote():
    p = YahooFinanceProvider()
    q = p.get_quote("AAPL", AssetKind.STOCK)
    assert q.symbol == "AAPL"
    assert q.price > 0
    assert q.currency == "USD"
    assert q.source == "yahoo"


def test_yahoo_history():
    p = YahooFinanceProvider()
    df = p.get_history("AAPL", AssetKind.STOCK, range_="3mo", interval="1d")
    assert isinstance(df, pd.DataFrame)
    assert {"open", "high", "low", "close", "volume"}.issubset(df.columns)
    assert len(df) > 10
    assert df["close"].iloc[-1] > 0


def test_coingecko_quote():
    from monitor.providers.base import RateLimitedError

    p = CoinGeckoProvider()
    try:
        q = p.get_quote("COIN:bitcoin", AssetKind.CRYPTO)
    except RateLimitedError:
        pytest.skip("CoinGecko rate-limited right now")
    assert q.symbol == "COIN:BITCOIN"
    assert q.price > 0
    assert q.currency == "USD"
    assert q.source == "coingecko"


def test_coingecko_history():
    from monitor.providers.base import RateLimitedError

    p = CoinGeckoProvider()
    try:
        df = p.get_history("COIN:bitcoin", AssetKind.CRYPTO, range_="5d")
    except RateLimitedError:
        pytest.skip("CoinGecko market_chart endpoint is rate-limited right now")
    assert isinstance(df, pd.DataFrame)
    assert {"open", "high", "low", "close", "volume"}.issubset(df.columns)
    assert len(df) > 0
    assert df["close"].iloc[-1] > 0
