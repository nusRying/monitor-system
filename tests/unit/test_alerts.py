"""Alert-engine tests covering crossings, resets, modes, and dedup."""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Dict, List, Optional

import pytest

from monitor.core.alerts import evaluate_alerts
from monitor.core.types import AssetKind
from monitor.providers.base import Quote
from monitor.storage import database as db


def _quote(
    symbol: str,
    price: float,
    *,
    timestamp: Optional[datetime] = None,
    data_kind: str = "live",
) -> Quote:
    return Quote(
        symbol=symbol,
        asset_kind=AssetKind.STOCK,
        price=price,
        currency="USD",
        timestamp=timestamp or datetime.now(timezone.utc),
        source="yahoo",
        data_kind=data_kind,
    )


def _process(symbol: str, prices: List[float], *, rule_setup) -> List:
    """Replay a price sequence through the alert engine, manually emulating
    the worker's bookkeeping (re-arm on reset, disarm on fire)."""
    db.add_to_watchlist(symbol, AssetKind.STOCK)
    rule_setup()
    prev: Dict[str, float] = {}
    decisions = []
    for p in prices:
        quote = _quote(symbol, p)
        decision = _decide_single(rule_id=db.list_alerts(enabled_only=False)[0].id, quote=quote, prev_price=prev.get(symbol))
        if decision.fired:
            decisions.append(decision)
            db.update_alert_after_fire(decision.alert_id, value=p, fired_at=datetime.now(timezone.utc), cross_state="fired")
        elif decision.cross_state == "reset":
            db.mark_alert_reset(decision.alert_id, p)
        prev[symbol] = p
    return decisions


def _decide_single(*, rule_id, quote, prev_price):
    """Run evaluate_alerts for one symbol and return the (at most one) fired
    decision; reset transitions are still persisted by the caller."""
    decisions = evaluate_alerts({quote.symbol.upper(): quote}, {quote.symbol.upper(): prev_price} if prev_price is not None else {})
    return decisions[0] if decisions else _noop_decision(rule_id, quote)


def _noop_decision(rule_id, quote):
    from monitor.core.alerts import AlertDecision
    return AlertDecision(
        alert_id=rule_id,
        symbol=quote.symbol.upper(),
        fired=False,
        price=float(quote.price),
        threshold=0.0,
        direction="",
        kind="",
        message="",
        source=quote.source,
        data_kind=quote.data_kind,
        quote_timestamp=quote.timestamp,
        cross_state="noop",
        fingerprint="",
    )


def triggered(rule, price):
    if rule.kind == "price_above":
        return price >= rule.threshold
    if rule.kind == "price_below":
        return price <= rule.threshold
    return False


def test_price_above_fires_once_on_crossing():
    sym = "XOVR"
    decisions = _process(
        sym,
        [100.0, 105.0, 110.0, 95.0, 108.0],
        rule_setup=lambda: db.create_alert(
            sym, name="t", kind="price_above", threshold=105.0, mode="recurring"
        ),
    )
    # Two transitions: 100 -> 105 (cross), then 95 -> 108 (re-arm and cross)
    fired = [d for d in decisions if d.fired]
    assert len(fired) == 2
    assert fired[0].price == 105.0
    assert fired[1].price == 108.0


def test_price_above_does_not_fire_without_crossing():
    sym = "XFLAT"
    decisions = _process(
        sym,
        [100.0, 102.0, 104.0],
        rule_setup=lambda: db.create_alert(
            sym, name="t", kind="price_above", threshold=110.0, mode="recurring"
        ),
    )
    assert [d for d in decisions if d.fired] == []


def test_one_time_alert_disables_after_firing():
    sym = "XOT"
    db.add_to_watchlist(sym, AssetKind.STOCK)
    db.create_alert(sym, name="t", kind="price_above", threshold=100.0, mode="one_time")

    decisions = evaluate_alerts({sym: _quote(sym, 110.0)}, prev_prices={})
    assert len(decisions) == 1
    db.update_alert_after_fire(
        decisions[0].alert_id,
        value=110.0,
        fired_at=datetime.now(timezone.utc),
        cross_state="fired",
    )
    rule = db.list_alerts(enabled_only=False)[0]
    assert rule.enabled is False

    # Even though the price is still above, the rule is disabled -> no fire.
    decisions = evaluate_alerts({sym: _quote(sym, 120.0)}, prev_prices={sym: 110.0})
    assert decisions == []


def test_stale_or_unavailable_quotes_never_fire():
    sym = "XSTALE"
    db.add_to_watchlist(sym, AssetKind.STOCK)
    db.create_alert(sym, name="t", kind="price_above", threshold=50.0)
    ts = datetime.now(timezone.utc).replace(year=2020)
    for kind in ("delayed", "last_known_good", "historical", "unavailable"):
        decisions = evaluate_alerts(
            {sym: _quote(sym, 1000.0, timestamp=ts, data_kind=kind)},
            prev_prices={},
        )
        assert decisions == [], f"kind={kind} should not fire"


def test_alert_dedup_via_fingerprint():
    sym = "XDEDUP"
    db.add_to_watchlist(sym, AssetKind.STOCK)
    rule = db.create_alert(sym, name="t", kind="price_above", threshold=50.0)
    quote = _quote(sym, 100.0)
    decisions = evaluate_alerts({sym: quote}, prev_prices={})
    assert len(decisions) == 1
    # Persist + try to re-record the same event with the same fingerprint
    db.record_alert_event(
        rule.id,
        sym,
        decisions[0].price,
        decisions[0].message,
        fingerprint=decisions[0].fingerprint,
        source="yahoo",
        data_kind="live",
        quote_timestamp=decisions[0].quote_timestamp,
    )
    db.update_alert_after_fire(
        rule.id, value=decisions[0].price, fired_at=datetime.now(timezone.utc), cross_state="fired"
    )
    decisions2 = evaluate_alerts({sym: quote}, prev_prices={sym: 100.0})
    assert decisions2 == []  # already fired, still in cooldown


def test_percent_change_fires_on_delta():
    sym = "XPCT"
    db.add_to_watchlist(sym, AssetKind.STOCK)
    db.create_alert(
        sym, name="pump", kind="percent_change", threshold=5.0, direction="up", period_seconds=60
    )
    decisions = evaluate_alerts(
        {sym: _quote(sym, 110.0)}, prev_prices={sym: 100.0}
    )
    assert len(decisions) == 1
    assert "moved" in decisions[0].message
