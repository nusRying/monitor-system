"""Unit tests for the asset-kind helper and freshness/validation helpers."""

from datetime import datetime, timedelta, timezone

import pytest

from monitor.core.types import AssetKind
from monitor.providers.base import Quote, is_quote_fresh, is_us_market_open


def test_stock_detection():
    assert AssetKind.from_symbol("AAPL") is AssetKind.STOCK
    assert AssetKind.from_symbol("vti") is AssetKind.STOCK


def test_crypto_detection():
    assert AssetKind.from_symbol("COIN:bitcoin") is AssetKind.CRYPTO
    assert AssetKind.from_symbol("coin:ETH") is AssetKind.CRYPTO
    assert AssetKind.from_symbol("btc") is AssetKind.CRYPTO


def test_quote_validity():
    now = datetime.now(timezone.utc)
    q = Quote(
        symbol="AAPL",
        asset_kind=AssetKind.STOCK,
        price=150.0,
        currency="USD",
        timestamp=now,
    )
    assert q.is_valid_price() is True

    bad = [
        Quote("AAPL", AssetKind.STOCK, price=0, currency="USD", timestamp=now),
        Quote("AAPL", AssetKind.STOCK, price=-1, currency="USD", timestamp=now),
        Quote("AAPL", AssetKind.STOCK, price=float("nan"), currency="USD", timestamp=now),
        Quote("AAPL", AssetKind.STOCK, price=float("inf"), currency="USD", timestamp=now),
        Quote("AAPL", AssetKind.STOCK, price=150.0, currency="WAYTOOLONG", timestamp=now),
    ]
    for b in bad:
        assert b.is_valid_price() is False


def test_quote_freshness():
    now = datetime.now(timezone.utc)
    fresh = Quote("AAPL", AssetKind.STOCK, price=150.0, currency="USD", timestamp=now)
    stale = Quote(
        "AAPL",
        AssetKind.STOCK,
        price=150.0,
        currency="USD",
        timestamp=now - timedelta(minutes=30),
    )
    assert is_quote_fresh(fresh, now=now) is True
    assert is_quote_fresh(stale, now=now) is False


def test_us_market_open():
    # Saturday -> closed
    saturday = datetime(2025, 1, 11, 15, 0, tzinfo=timezone.utc)  # 10:00 ET
    assert is_us_market_open(saturday) is False
    # Friday 14:30 ET -> open
    friday = datetime(2025, 1, 10, 19, 30, tzinfo=timezone.utc)  # 14:30 ET
    assert is_us_market_open(friday) is True
