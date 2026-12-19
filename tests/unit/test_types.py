"""Smoke tests for the asset-kind helper."""

from monitor.core.types import AssetKind


def test_stock_detection():
    assert AssetKind.from_symbol("AAPL") is AssetKind.STOCK
    assert AssetKind.from_symbol("vti") is AssetKind.STOCK


def test_crypto_detection():
    assert AssetKind.from_symbol("COIN:bitcoin") is AssetKind.CRYPTO
    assert AssetKind.from_symbol("coin:ETH") is AssetKind.CRYPTO
