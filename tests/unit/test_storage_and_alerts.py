"""Unit tests that don't hit the network."""

from __future__ import annotations

from datetime import datetime, timezone
from unittest.mock import MagicMock, patch

import pandas as pd
import pytest

from monitor.core.alerts import evaluate_alerts
from monitor.core.types import AssetKind
from monitor.notifications.dispatcher import NotificationDispatcher
from monitor.providers.base import Quote
from monitor.storage import database as db
from monitor.storage.models import AlertRule


@pytest.fixture()
def watchlist_setup():
    db.add_to_watchlist("AAPL", AssetKind.STOCK, display_name="Apple")
    db.add_to_watchlist("COIN:bitcoin", AssetKind.CRYPTO)
    db.add_to_watchlist("MSFT", AssetKind.STOCK)


def test_watchlist_crud(watchlist_setup):
    items = db.list_watchlist(active_only=True)
    symbols = {i.symbol for i in items}
    assert {"AAPL", "COIN:BITCOIN", "MSFT"} == symbols

    ok = db.remove_from_watchlist("AAPL")
    assert ok is True
    items = db.list_watchlist(active_only=True)
    assert "AAPL" not in {i.symbol for i in items}
    # Adding it again reactivates without creating a duplicate.
    db.add_to_watchlist("AAPL", AssetKind.STOCK)
    assert sum(1 for i in db.list_watchlist(active_only=False) if i.symbol == "AAPL") == 1


def test_alert_creation(watchlist_setup):
    rule = db.create_alert("AAPL", name="breakout", kind="price_above", threshold=200.0)
    assert rule.id is not None
    rules = db.list_alerts(enabled_only=True)
    assert len(rules) == 1
    assert rules[0].kind == "price_above"
    assert rules[0].threshold == pytest.approx(200.0)


def test_alert_unknown_symbol(watchlist_setup):
    with pytest.raises(LookupError):
        db.create_alert("TSLA", name="x", kind="price_above", threshold=1.0)


def test_evaluate_price_above_fires(watchlist_setup):
    db.create_alert("AAPL", name="breakout", kind="price_above", threshold=200.0)
    quote = Quote(
        symbol="AAPL",
        asset_kind=AssetKind.STOCK,
        price=215.0,
        currency="USD",
        timestamp=datetime.now(timezone.utc),
        source="yahoo",
    )
    decisions = evaluate_alerts({"AAPL": quote}, prev_prices={})
    assert len(decisions) == 1
    assert decisions[0].fired is True
    assert "above" in decisions[0].message


def test_evaluate_price_above_does_not_fire(watchlist_setup):
    db.create_alert("AAPL", name="x", kind="price_above", threshold=300.0)
    quote = Quote(
        symbol="AAPL",
        asset_kind=AssetKind.STOCK,
        price=215.0,
        currency="USD",
        timestamp=datetime.now(timezone.utc),
        source="yahoo",
    )
    decisions = evaluate_alerts({"AAPL": quote}, prev_prices={})
    assert decisions == []


def test_evaluate_percent_change_fires(watchlist_setup):
    db.create_alert("COIN:BITCOIN", name="pump", kind="percent_change", threshold=5.0, direction="up")
    quote = Quote(
        symbol="COIN:BITCOIN",
        asset_kind=AssetKind.CRYPTO,
        price=110.0,
        currency="USD",
        timestamp=datetime.now(timezone.utc),
        source="coingecko",
    )
    decisions = evaluate_alerts({"COIN:BITCOIN": quote}, prev_prices={"COIN:BITCOIN": 100.0})
    assert len(decisions) == 1
    assert "up" in decisions[0].message


def test_evaluate_percent_change_uses_direction_down(watchlist_setup):
    db.create_alert(
        "COIN:BITCOIN", name="dump", kind="percent_change", threshold=-5.0, direction="down"
    )
    quote = Quote(
        symbol="COIN:BITCOIN",
        asset_kind=AssetKind.CRYPTO,
        price=90.0,
        currency="USD",
        timestamp=datetime.now(timezone.utc),
        source="coingecko",
    )
    decisions = evaluate_alerts({"COIN:BITCOIN": quote}, prev_prices={"COIN:BITCOIN": 100.0})
    assert len(decisions) == 1


def test_alert_cooldown_prevents_duplicate(watchlist_setup, monkeypatch):
    from monitor.core import alerts as alerts_module

    rule = db.create_alert("AAPL", name="x", kind="price_above", threshold=100.0)
    quote = Quote(
        symbol="AAPL",
        asset_kind=AssetKind.STOCK,
        price=150.0,
        currency="USD",
        timestamp=datetime.now(timezone.utc),
        source="yahoo",
    )
    decisions = evaluate_alerts({"AAPL": quote}, prev_prices={})
    assert len(decisions) == 1
    # Commit the alert and verify the cooldown prevents re-firing.
    alerts_module.commit_alert(decisions[0])
    decisions_again = evaluate_alerts({"AAPL": quote}, prev_prices={"AAPL": 150.0})
    assert decisions_again == []


def test_position_upsert(watchlist_setup):
    pos = db.upsert_position("AAPL", quantity=10.0, cost_basis=1500.0)
    assert pos.id is not None
    # Upserting again updates the existing position.
    pos2 = db.upsert_position("AAPL", quantity=12.0, cost_basis=1800.0)
    assert pos2.id == pos.id
    assert pos2.quantity == pytest.approx(12.0)
    assert pos2.cost_basis == pytest.approx(1800.0)


def test_dispatcher_without_urls(monkeypatch):
    # Empty MONITOR_APPRISE_URLS by default from the conftest fixture.
    d = NotificationDispatcher(urls=[])
    assert d.has_targets is False
    assert d.notify("hi", "there") == []


def test_dispatcher_logs_redaction(monkeypatch, caplog):
    fake = MagicMock()
    fake.notify.return_value = True
    # tgram://<bot_token>/<chat_id>
    token = "123456:ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefg"
    chat_id = "987654321"
    url = f"tgram://{token}/{chat_id}"
    with patch("monitor.notifications.dispatcher.apprise.Apprise", return_value=fake):
        d = NotificationDispatcher(urls=[url])
        result = d.notify("title", "body")
    assert result and result[0].success is True
    # The token part should not appear in logs.
    assert token not in caplog.text
    # The bot_id portion of the token (numeric prefix) is acceptable to
    # remain visible; the secret half must be redacted.
    assert ":ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefg" not in caplog.text


def test_provider_registry_routes_by_kind(watchlist_setup):
    from monitor.providers.registry import ProviderRegistry

    reg = ProviderRegistry()
    p_stock = reg.for_kind(AssetKind.STOCK)
    p_crypto = reg.for_kind(AssetKind.CRYPTO)
    assert p_stock.name == "yahoo"
    assert p_crypto.name == "coingecko"


def test_portfolio_valuation_matches_quote(watchlist_setup):
    from monitor.analysis.portfolio import portfolio_totals, value_positions

    db.upsert_position("AAPL", quantity=2.0, cost_basis=300.0)
    positions = db.list_positions(active_only=True)
    quotes = [
        Quote(
            symbol="AAPL",
            asset_kind=AssetKind.STOCK,
            price=180.0,
            currency="USD",
            timestamp=datetime.now(timezone.utc),
            source="yahoo",
        )
    ]
    vals = value_positions(quotes, positions)
    totals = portfolio_totals(vals)
    assert totals["positions"] == 1
    assert totals["total_market_value"] == pytest.approx(360.0)
    assert totals["unrealized_pnl"] == pytest.approx(60.0)


def test_technicals_summary():
    from monitor.analysis.technicals import summary_stats

    idx = pd.date_range("2025-01-01", periods=120, freq="D")
    closes = (pd.Series(range(120), index=idx).astype(float) * 0.5) + 50.0
    df = pd.DataFrame({"open": closes, "high": closes, "low": closes, "close": closes, "volume": 1000.0}, index=idx)
    stats = summary_stats(df)
    assert stats["rows"] == 120
    assert stats["sma_20"] is not None
    assert stats["sma_50"] is not None
    assert stats["rsi_14"] is not None
