"""Tests for the FastAPI dashboard."""

from __future__ import annotations

from unittest.mock import patch

import pandas as pd
import pytest
from fastapi.testclient import TestClient

from monitor.core.types import AssetKind
from monitor.dashboard.server import app, engine
from monitor.providers.base import Quote
from monitor.storage import database as db


@pytest.fixture()
def client():
    return TestClient(app)


@pytest.fixture()
def stop_monitor():
    engine.stop()
    yield
    engine.stop()


def test_index_served(client):
    r = client.get("/")
    assert r.status_code == 200
    assert "Monitor System" in r.text


def test_watchlist_post_and_list(client, stop_monitor):
    r = client.post("/api/watchlist", json={"symbol": "AAPL", "display_name": "Apple"})
    assert r.status_code == 200
    listed = client.get("/api/watchlist").json()
    symbols = {i["symbol"] for i in listed}
    assert "AAPL" in symbols


def test_alert_requires_watchlist(client, stop_monitor):
    r = client.post(
        "/api/alerts",
        json={"symbol": "TSLA", "name": "x", "kind": "price_above", "threshold": 1.0},
    )
    assert r.status_code == 404


def test_quote_and_history_use_provider(client, stop_monitor, monkeypatch):
    # Patch the registry to avoid network.
    fake_quote = Quote(
        symbol="AAPL",
        asset_kind=AssetKind.STOCK,
        price=123.45,
        currency="USD",
        timestamp=pd.Timestamp.now(tz="UTC").to_pydatetime(),
        source="yahoo",
    )
    fake_df = pd.DataFrame(
        {
            "open": [1.0, 2.0],
            "high": [1.5, 2.5],
            "low": [0.9, 1.9],
            "close": [1.4, 2.4],
            "volume": [10.0, 20.0],
        },
        index=pd.date_range("2025-01-01", periods=2, freq="D"),
    )

    from monitor.providers.registry import ProviderRegistry

    class FakeProvider:
        name = "yahoo"
        def supported_kinds(self): return (AssetKind.STOCK,)
        def get_quote(self, symbol, kind): return fake_quote
        def get_history(self, symbol, kind, *, range_="3mo", interval="1d"): return fake_df

    monkeypatch.setattr(
        ProviderRegistry, "for_kind", lambda self, kind: FakeProvider()
    )
    db.add_to_watchlist("AAPL", AssetKind.STOCK)

    r = client.get("/api/quote/AAPL")
    assert r.status_code == 200
    assert r.json()["price"] == pytest.approx(123.45)

    r = client.get("/api/history/AAPL")
    assert r.status_code == 200
    body = r.json()
    assert len(body["bars"]) == 2
    assert body["stats"]["rows"] == 2
