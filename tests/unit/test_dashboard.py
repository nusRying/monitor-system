"""Tests for the dashboard.

Phase 2B focus:

- Non-loopback access without ``MONITOR_API_TOKEN`` is rejected (403).
- Loopback access is allowed.
- Header bearer token is enforced for non-loopback when configured.
- Query-parameter token is rejected.
- Provider selection inputs are validated.
- Currency mismatches in portfolio produce ``valuation_unavailable``.
- HTML escaping for all untrusted strings (no ``innerHTML`` in app.js).
"""

from __future__ import annotations

import json
import time
from datetime import datetime, timezone

import pandas as pd
import pytest
from fastapi.testclient import TestClient

from monitor.core.types import AssetKind
from monitor.dashboard.server import app
from monitor.storage import database as db


@pytest.fixture()
def client():
    # Report the connection as loopback so the Phase 2B auth rules
    # (which refuse non-loopback when MONITOR_API_TOKEN is empty) let
    # the request through. Tests that exercise the non-loopback path
    # override this via the same TestClient constructor.
    from starlette.testclient import TestClient as _TC

    c = _TC(app, client=("127.0.0.1", 50000))
    return c


@pytest.fixture()
def populated():
    db.add_to_watchlist("AAPL", AssetKind.STOCK)
    db.add_to_watchlist("COIN:bitcoin", AssetKind.CRYPTO)


# ---------------------------------------------------------------------------
# Authentication
# ---------------------------------------------------------------------------


def test_index_served(client):
    r = client.get("/")
    assert r.status_code == 200
    assert "Monitor System" in r.text
    # The server-rendered HTML does not include any ``innerHTML`` use
    # for untrusted strings; the entire dashboard is hydrated by
    # ``app.js``.
    assert "innerHTML" not in r.text


def test_non_loopback_without_token_is_rejected():
    """Non-loopback requests are refused when MONITOR_API_TOKEN is empty."""
    from starlette.testclient import TestClient as _TC

    c = _TC(app, client=("10.0.0.5", 50000))
    monkeypatch = None  # placeholder for readability
    try:
        r = c.get("/api/status")
        assert r.status_code == 403
        assert "MONITOR_API_TOKEN" in r.json()["detail"]
    finally:
        c.close()


def test_query_param_token_ignored():
    """``?token=...`` is never accepted; non-loopback clients must send a
    bearer header."""
    from starlette.testclient import TestClient as _TC

    c = _TC(app, client=("10.0.0.5", 50000))
    from monitor.core.config import get_settings

    import os
    os.environ["MONITOR_API_TOKEN"] = "secret"
    get_settings.cache_clear()
    try:
        r = c.get("/api/status?token=secret")
        # Query-param is ignored, no header -> 401.
        assert r.status_code == 401
    finally:
        os.environ["MONITOR_API_TOKEN"] = ""
        get_settings.cache_clear()
        c.close()


def test_bearer_token_required_for_non_localhost():
    """Non-loopback clients must present a valid bearer token."""
    from starlette.testclient import TestClient as _TC

    c = _TC(app, client=("10.0.0.5", 50000))
    import os
    from monitor.core.config import get_settings

    os.environ["MONITOR_API_TOKEN"] = "topsecret"
    get_settings.cache_clear()
    try:
        r = c.get("/api/status")
        assert r.status_code == 401
        r = c.get("/api/status", headers={"Authorization": "Bearer wrong"})
        assert r.status_code == 401
        r = c.get("/api/status", headers={"Authorization": "Bearer topsecret"})
        assert r.status_code == 200
    finally:
        os.environ["MONITOR_API_TOKEN"] = ""
        get_settings.cache_clear()
        c.close()


# ---------------------------------------------------------------------------
# Provider selection validation
# ---------------------------------------------------------------------------


def test_invalid_provider_selection_rejected(client, populated):
    r = client.post("/api/watchlist", json={"symbol": "AAPL", "preferred_provider": "unknown"})
    assert r.status_code == 400


def test_invalid_provider_for_kind_rejected(client, populated):
    # Crypto provider for stock kind
    r = client.post(
        "/api/watchlist",
        json={"symbol": "AAPL", "asset_kind": "stock", "preferred_provider": "coingecko"},
    )
    assert r.status_code == 400


# ---------------------------------------------------------------------------
# Quotes from cache
# ---------------------------------------------------------------------------


def test_quotes_served_from_cache_only(client, populated):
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


def test_unavailable_quote_returns_null_price(client, populated):
    db.upsert_quote_cache(
        __import__("monitor.providers.base", fromlist=["Quote"]).Quote(
            symbol="AAPL",
            asset_kind=AssetKind.STOCK,
            price=None,
            currency="USD",
            timestamp=None,
            source="fake",
            data_kind="unavailable",
        ),
        is_fresh=False,
    )
    body = client.get("/api/quotes").json()
    aapl = next(q for q in body["quotes"] if q["symbol"] == "AAPL")
    assert aapl["price"] is None
    assert aapl["data_kind"] == "unavailable"


# ---------------------------------------------------------------------------
# Portfolio FX-or-unavailable
# ---------------------------------------------------------------------------


def test_portfolio_currency_mismatch_marks_unavailable(client, populated):
    db.upsert_position("AAPL", quantity=2, cost_basis=300, currency="USD")
    db.upsert_position("COIN:BITCOIN", quantity=0.01, cost_basis=400, currency="EUR")
    db.upsert_quote_cache(
        __import__("monitor.providers.base", fromlist=["Quote"]).Quote(
            symbol="AAPL",
            asset_kind=AssetKind.STOCK,
            price=150.0,
            currency="USD",
            timestamp=datetime.now(timezone.utc),
            source="fake",
            data_kind="live",
        ),
        is_fresh=True,
    )
    db.upsert_quote_cache(
        __import__("monitor.providers.base", fromlist=["Quote"]).Quote(
            symbol="COIN:BITCOIN",
            asset_kind=AssetKind.CRYPTO,
            price=50000.0,
            currency="USD",
            timestamp=datetime.now(timezone.utc),
            source="fake",
            data_kind="live",
        ),
        is_fresh=True,
    )
    r = client.get("/api/portfolio")
    assert r.status_code == 200
    data = r.json()
    assert "USD" in data["by_currency"]
    assert "EUR" in data["by_currency"]
    # EUR bucket has one position; the position must be flagged
    # valuation_unavailable=True because USD->EUR rate is unknown.
    eur = data["by_currency"]["EUR"]
    pos = eur["positions"][0]
    assert pos["valuation_unavailable"] is True
    assert "cross_currency" in pos["valuation_reason"]
    # USD bucket includes AAPL only.
    assert data["by_currency"]["USD"]["totals"]["positions"] == 1


def test_portfolio_missing_quote_marks_unavailable(client, populated):
    db.upsert_position("AAPL", quantity=2, cost_basis=300, currency="USD")
    # No quote cached.
    r = client.get("/api/portfolio")
    data = r.json()
    usd = data["by_currency"]["USD"]
    assert usd["positions"][0]["valuation_unavailable"] is True
    assert usd["positions"][0]["valuation_reason"] == "missing_quote"
    # Totals should not include the unavailable row's cost.
    assert usd["totals"]["is_complete"] is False


def test_portfolio_complete_marks_complete(client, populated):
    db.upsert_position("AAPL", quantity=2, cost_basis=300, currency="USD")
    db.upsert_quote_cache(
        __import__("monitor.providers.base", fromlist=["Quote"]).Quote(
            symbol="AAPL",
            asset_kind=AssetKind.STOCK,
            price=180.0,
            currency="USD",
            timestamp=datetime.now(timezone.utc),
            source="fake",
            data_kind="live",
        ),
        is_fresh=True,
    )
    r = client.get("/api/portfolio")
    data = r.json()
    usd = data["by_currency"]["USD"]
    assert usd["totals"]["is_complete"] is True
    assert usd["totals"]["unavailable"] == 0


# ---------------------------------------------------------------------------
# Alert validation
# ---------------------------------------------------------------------------


def test_alert_invalid_kind_rejected(client, populated):
    r = client.post(
        "/api/alerts",
        json={"symbol": "AAPL", "name": "x", "kind": "hack", "threshold": 1.0},
    )
    assert r.status_code == 422


def test_alert_unknown_symbol_404(client, populated):
    r = client.post(
        "/api/alerts",
        json={"symbol": "TSLA", "name": "x", "kind": "price_above", "threshold": 1.0},
    )
    assert r.status_code == 404


def test_alert_invalid_kind_direction_rejected(client, populated):
    r = client.post(
        "/api/alerts",
        json={
            "symbol": "AAPL",
            "name": "x",
            "kind": "price_above",
            "threshold": 1.0,
            "direction": "up",
        },
    )
    assert r.status_code == 400


def test_alert_invalid_threshold_rejected(client, populated):
    r = client.post(
        "/api/alerts",
        json={"symbol": "AAPL", "name": "x", "kind": "price_above", "threshold": "not-a-number"},
    )
    assert r.status_code == 422


def test_alert_full_crud(client, populated):
    r = client.post(
        "/api/alerts",
        json={"symbol": "AAPL", "name": "x", "kind": "price_above", "threshold": 100.0},
    )
    assert r.status_code == 200
    aid = r.json()["id"]
    r = client.patch(f"/api/alerts/{aid}", json={"threshold": 110.0, "mode": "one_time"})
    assert r.status_code == 200
    assert r.json()["threshold"] == 110.0
    r = client.post(f"/api/alerts/{aid}/enabled", json={"enabled": False})
    assert r.status_code == 200
    r = client.delete(f"/api/alerts/{aid}")
    assert r.status_code == 200


# ---------------------------------------------------------------------------
# XSS-safe frontend
# ---------------------------------------------------------------------------


def test_no_innerhtml_in_static(client):
    r = client.get("/static/app.js")
    assert r.status_code == 200
    assert ".innerHTML" not in r.text


# ---------------------------------------------------------------------------
# History endpoint
# ---------------------------------------------------------------------------


def test_history_endpoint_uses_provider(client, populated, monkeypatch):
    class _Prov:
        name = "yahoo"

        def get_history(self, *a, **k):
            idx = pd.date_range("2025-01-01", periods=2, freq="D")
            return pd.DataFrame(
                {
                    "open": [1.0, 1.4],
                    "high": [1.5, 1.6],
                    "low": [0.9, 1.3],
                    "close": [1.4, 1.5],
                    "volume": [10.0, 11.0],
                },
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
    assert body["data_kind"] == "historical"
    assert body["actual_interval"] == "1d"
    assert len(body["bars"]) == 2
