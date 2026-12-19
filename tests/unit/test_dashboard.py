"""Tests for the FastAPI dashboard: auth, input validation, currency grouping, XSS safety."""

from __future__ import annotations

import json
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient

from monitor.core.types import AssetKind
from monitor.dashboard.server import app
from monitor.storage import database as db


@pytest.fixture()
def client():
    return TestClient(app)


@pytest.fixture()
def populated():
    db.add_to_watchlist("AAPL", AssetKind.STOCK)
    db.add_to_watchlist("COIN:bitcoin", AssetKind.CRYPTO)


def test_index_served(client):
    r = client.get("/")
    assert r.status_code == 200
    # The HTML must NOT contain any inline scripts that pre-render untrusted
    # strings. We assert there is no use of innerHTML with literal user data
    # by checking the script src only.
    assert "app.js" in r.text
    assert "innerHTML" not in r.text  # server-rendered HTML does not include innerHTML


def test_watchlist_crud(client, populated):
    r = client.post("/api/watchlist", json={"symbol": "MSFT", "display_name": "Microsoft"})
    assert r.status_code == 200
    r = client.get("/api/watchlist")
    assert r.status_code == 200
    symbols = {i["symbol"] for i in r.json()}
    assert {"AAPL", "COIN:BITCOIN", "MSFT"}.issubset(symbols)


def test_alert_invalid_kind_rejected(client, populated):
    r = client.post(
        "/api/alerts",
        json={"symbol": "AAPL", "name": "x", "kind": "hack", "threshold": 1.0},
    )
    assert r.status_code == 422  # Pydantic validation


def test_alert_unknown_symbol_404(client, populated):
    r = client.post(
        "/api/alerts",
        json={"symbol": "TSLA", "name": "x", "kind": "price_above", "threshold": 1.0},
    )
    assert r.status_code == 404


def test_alert_full_crud(client, populated):
    r = client.post(
        "/api/alerts",
        json={"symbol": "AAPL", "name": "x", "kind": "price_above", "threshold": 100.0},
    )
    assert r.status_code == 200
    aid = r.json()["id"]
    # PATCH
    r = client.patch(f"/api/alerts/{aid}", json={"threshold": 110.0, "mode": "one_time"})
    assert r.status_code == 200
    assert r.json()["threshold"] == 110.0
    # Toggle
    r = client.post(f"/api/alerts/{aid}/enabled", json={"enabled": False})
    assert r.status_code == 200
    assert r.json()["enabled"] is False
    # Delete
    r = client.delete(f"/api/alerts/{aid}")
    assert r.status_code == 200


def test_alert_invalid_threshold_rejected(client, populated):
    # Pydantic rejects non-numeric thresholds before they reach the validator.
    r = client.post(
        "/api/alerts",
        json={"symbol": "AAPL", "name": "x", "kind": "price_above", "threshold": "not-a-number"},
    )
    assert r.status_code == 422

    # Negative threshold on a price-kind alert is a logical error: 400.
    r = client.post(
        "/api/alerts",
        json={"symbol": "AAPL", "name": "x", "kind": "price_above", "threshold": -1.0},
    )
    assert r.status_code == 400


def test_position_currency_grouping(client, populated):
    db.upsert_position("AAPL", quantity=2, cost_basis=300, currency="USD")
    db.upsert_position("COIN:BITCOIN", quantity=0.01, cost_basis=400, currency="EUR")
    r = client.get("/api/portfolio")
    assert r.status_code == 200
    data = r.json()
    assert "USD" in data["by_currency"]
    assert "EUR" in data["by_currency"]
    # Totals are scoped per-currency (no silent mixing).
    assert data["by_currency"]["USD"]["totals"]["positions"] == 1
    assert data["by_currency"]["EUR"]["totals"]["positions"] == 1


def test_history_endpoint_uses_provider(client, populated, monkeypatch):
    """The history endpoint still goes to the provider (explicit user action)."""
    fake_records = [
        {"timestamp": "2025-01-01T00:00:00", "open": 1.0, "high": 1.5, "low": 0.9, "close": 1.4, "volume": 10.0},
        {"timestamp": "2025-01-02T00:00:00", "open": 1.4, "high": 1.6, "low": 1.3, "close": 1.5, "volume": 11.0},
    ]

    class _Prov:
        name = "yahoo"

        def get_history(self, *a, **k):
            import pandas as pd
            idx = pd.date_range("2025-01-01", periods=2, freq="D")
            return pd.DataFrame(
                {"open": [1.0, 1.4], "high": [1.5, 1.6], "low": [0.9, 1.3], "close": [1.4, 1.5], "volume": [10.0, 11.0]},
                index=idx,
            )

    class _Reg:
        def for_kind(self, kind, name=None):
            return _Prov()

    from monitor.providers import registry as reg_mod

    monkeypatch.setattr(reg_mod, "ProviderRegistry", _Reg)
    r = client.get("/api/history/AAPL?range=3mo&interval=1d")
    assert r.status_code == 200
    body = r.json()
    assert body["symbol"] == "AAPL"
    assert len(body["bars"]) == 2
    assert body["source"] == "yahoo"


def test_quotes_served_from_cache_only(client, populated):
    """The /api/quotes endpoint must NOT call providers."""
    from datetime import datetime, timezone

    from monitor.providers.base import Quote

    db.upsert_quote_cache(
        Quote(
            symbol="AAPL",
            asset_kind=AssetKind.STOCK,
            price=150.0,
            currency="USD",
            timestamp=datetime.now(timezone.utc),
            source="yahoo",
            data_kind="live",
        ),
        is_fresh=True,
    )
    r = client.get("/api/quotes")
    assert r.status_code == 200
    body = r.json()
    assert body["fetched_via"] == "worker-owned SQLite cache"
    assert any(q["symbol"] == "AAPL" and q["price"] == 150.0 for q in body["quotes"])


def test_query_param_token_is_ignored(client, monkeypatch):
    """Sup. item #8: ?token=... must not be honoured."""
    monkeypatch.setenv("MONITOR_API_TOKEN", "secret")
    from monitor.core.config import get_settings
    get_settings.cache_clear()
    try:
        r = client.get("/api/status?token=secret")
        assert r.status_code == 401
    finally:
        monkeypatch.setenv("MONITOR_API_TOKEN", "")
        get_settings.cache_clear()


def test_bearer_token_required_for_non_localhost(client, monkeypatch):
    """Auth must be enforced when a token is configured."""
    monkeypatch.setenv("MONITOR_API_TOKEN", "topsecret")
    from monitor.core.config import get_settings
    get_settings.cache_clear()
    try:
        r = client.get("/api/status")
        assert r.status_code == 401
        r = client.get("/api/status", headers={"Authorization": "Bearer wrong"})
        assert r.status_code == 401
        r = client.get("/api/status", headers={"Authorization": "Bearer topsecret"})
        assert r.status_code == 200
    finally:
        monkeypatch.setenv("MONITOR_API_TOKEN", "")
        get_settings.cache_clear()


def test_unsafe_innerhtml_in_static(client):
    """Static JS must not insert user-supplied strings via innerHTML."""
    r = client.get("/static/app.js")
    assert r.status_code == 200
    body = r.text
    # The only acceptable innerHTML usage is on a fully static element.
    assert ".innerHTML" not in body


class _StubQuote:
    """Kept only so the file parses; the real Quote is used in tests."""
    def __init__(self, symbol, price, kind):
        self.symbol = symbol
        self.price = price
        self.data_kind = kind
