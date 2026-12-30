"""Alert-engine tests.

Phase 2B additions vs. Phase 2A:

- percent_change / window alerts use the persistent
  :class:`PriceObservation` table and respect ``period_seconds``.
- Distinct tests for a 5-minute window vs a 1-hour window.
- ``notify_on_create`` honoured: a rule with ``notify_on_create=False``
  must not synthesise a crossing on creation.
- Stale observations cannot become valid baselines.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import List

import pytest

from monitor.core.alerts import AlertDecision, evaluate_alerts
from monitor.core.types import AssetKind
from monitor.providers.base import Quote
from monitor.storage import database as db


def _quote(symbol, price, *, timestamp=None, data_kind="live", source="fake"):
    return Quote(
        symbol=symbol.upper(),
        asset_kind=AssetKind.STOCK,
        price=price,
        currency="USD",
        timestamp=timestamp or datetime.now(timezone.utc),
        source=source,
        data_kind=data_kind,
    )


def _seed_observation(symbol, price, *, ts):
    """Helper to write a price observation at a specific timestamp."""
    from monitor.storage import database as db

    db.add_to_watchlist(symbol, AssetKind.STOCK)
    db.record_price_observation(
        Quote(
            symbol=symbol,
            asset_kind=AssetKind.STOCK,
            price=price,
            currency="USD",
            timestamp=ts,
            source="fake",
            data_kind="live",
        )
    )


# ---------------------------------------------------------------------------
# Crossing detection
# ---------------------------------------------------------------------------


def test_price_above_fires_once_on_crossing():
    db.add_to_watchlist("XOVR", AssetKind.STOCK)
    db.create_alert("XOVR", name="t", kind="price_above", threshold=105.0, mode="recurring")
    prev = {}
    fired = []
    for p in (100.0, 105.0, 110.0, 95.0, 108.0):
        q = _quote("XOVR", p)
        decision = evaluate_alerts({"XOVR": q}, trigger_on_create=False)[0] if evaluate_alerts({"XOVR": q}, trigger_on_create=False) else None
        if decision and decision.fired:
            fired.append(decision)
            db.update_alert_after_fire(decision.alert_id, value=p, fired_at=datetime.now(timezone.utc), cross_state="fired")
        elif decision and decision.cross_state == "reset":
            db.mark_alert_reset(decision.alert_id, p)
        prev["XOVR"] = p
    assert len(fired) == 2


def test_price_above_no_crossing_does_not_fire():
    db.add_to_watchlist("XFLAT", AssetKind.STOCK)
    db.create_alert("XFLAT", name="t", kind="price_above", threshold=110.0)
    decisions = evaluate_alerts({"XFLAT": _quote("XFLAT", 104.0)}, trigger_on_create=False)
    assert decisions == []


def test_one_time_alert_disables_after_firing():
    db.add_to_watchlist("XOT", AssetKind.STOCK)
    db.create_alert("XOT", name="t", kind="price_above", threshold=100.0, mode="one_time")
    decisions = evaluate_alerts({"XOT": _quote("XOT", 110.0)}, trigger_on_create=False)
    assert len(decisions) == 1
    db.update_alert_after_fire(decisions[0].alert_id, value=110.0, fired_at=datetime.now(timezone.utc), cross_state="fired")
    rule = db.list_alerts(enabled_only=False)[0]
    assert rule.enabled is False


def test_stale_quote_does_not_fire():
    db.add_to_watchlist("XSTALE", AssetKind.STOCK)
    db.create_alert("XSTALE", name="t", kind="price_above", threshold=50.0)
    for kind in ("delayed", "last_known_good", "historical", "unavailable"):
        decisions = evaluate_alerts(
            {"XSTALE": _quote("XSTALE", 1000.0, timestamp=datetime(2020, 1, 1, tzinfo=timezone.utc), data_kind=kind)},
            trigger_on_create=False,
        )
        assert decisions == [], f"kind={kind} should not fire"


def test_alert_dedup_via_fingerprint():
    db.add_to_watchlist("XDEDUP", AssetKind.STOCK)
    rule = db.create_alert("XDEDUP", name="t", kind="price_above", threshold=50.0)
    q = _quote("XDEDUP", 100.0)
    decisions = evaluate_alerts({"XDEDUP": q}, trigger_on_create=False)
    assert len(decisions) == 1
    db.record_alert_with_outbox(
        alert_id=rule.id,
        symbol="XDEDUP",
        price=decisions[0].price,
        message=decisions[0].message,
        currency="USD",
        source="fake",
        data_kind="live",
        quote_timestamp=decisions[0].quote_timestamp,
        fingerprint=decisions[0].fingerprint,
        destination_ids=["telegram:telegram:abc"],
    )
    db.update_alert_after_fire(
        rule.id, value=decisions[0].price, fired_at=datetime.now(timezone.utc), cross_state="fired"
    )
    decisions2 = evaluate_alerts({"XDEDUP": q}, trigger_on_create=False)
    assert decisions2 == []


# ---------------------------------------------------------------------------
# Window-based percent_change
# ---------------------------------------------------------------------------


def test_percent_change_no_history_does_not_fire():
    db.add_to_watchlist("XNEW", AssetKind.STOCK)
    db.create_alert("XNEW", name="pump", kind="percent_change", threshold=5.0, direction="up", period_seconds=300)
    decisions = evaluate_alerts({"XNEW": _quote("XNEW", 110.0)}, trigger_on_create=False)
    assert decisions == []


def test_percent_change_uses_5min_window():
    db.add_to_watchlist("X5M", AssetKind.STOCK)
    now = datetime.now(timezone.utc)
    # Baseline 4 minutes ago: 100.0 (inside the 5-min window)
    _seed_observation("X5M", 100.0, ts=now - timedelta(minutes=4))
    db.create_alert("X5M", name="pump5", kind="percent_change", threshold=5.0, direction="up", period_seconds=300)
    # Now price = 106 (+6% in last 5 minutes)
    decisions = evaluate_alerts({"X5M": _quote("X5M", 106.0, timestamp=now)}, trigger_on_create=False)
    assert len(decisions) == 1
    assert "moved +6.00%" in decisions[0].message
    assert decisions[0].baseline_price == 100.0


def test_percent_change_uses_1hour_window():
    db.add_to_watchlist("X1H", AssetKind.STOCK)
    now = datetime.now(timezone.utc)
    # Baseline 55 minutes ago: inside the 1-hour window.
    _seed_observation("X1H", 100.0, ts=now - timedelta(minutes=55))
    db.create_alert("X1H", name="pump1h", kind="percent_change", threshold=10.0, direction="up", period_seconds=3600)
    # Price +12% now
    decisions = evaluate_alerts({"X1H": _quote("X1H", 112.0, timestamp=now)}, trigger_on_create=False)
    assert len(decisions) == 1
    assert decisions[0].baseline_price == 100.0


def test_percent_change_5min_and_1hour_distinguished():
    """A 5% move over 1h is NOT a 5% move over 5m."""
    db.add_to_watchlist("XDIFF", AssetKind.STOCK)
    now = datetime.now(timezone.utc)
    _seed_observation("XDIFF", 100.0, ts=now - timedelta(minutes=10))
    # 5-minute window: price is 104 (+4%, below threshold 5%)
    db.create_alert("XDIFF", name="5m", kind="percent_change", threshold=5.0, direction="up", period_seconds=300)
    decisions_5m = evaluate_alerts(
        {"XDIFF": _quote("XDIFF", 104.0, timestamp=now)}, trigger_on_create=False
    )
    assert decisions_5m == []
    # Add a 1-hour alert with threshold 4% so it sees the +4% move
    # _and_ the 1-hour window which has a baseline 10 minutes ago (still
    # 100), so the actual change inside the window is +4%, firing the
    # 1h alert.
    db.create_alert("XDIFF", name="1h", kind="percent_change", threshold=3.0, direction="up", period_seconds=3600)
    decisions_all = evaluate_alerts(
        {"XDIFF": _quote("XDIFF", 104.0, timestamp=now)}, trigger_on_create=False
    )
    fired_kinds = {d.kind for d in decisions_all if d.fired}
    assert "percent_change" in fired_kinds
    # Only the 1h rule should fire (5m is +4% < 5%).
    rules = db.list_alerts_all()
    fired_names = {
        db.get_alert(d.alert_id).name
        for d in decisions_all
        if d.fired
    }
    assert "1h" in fired_names
    assert "5m" not in fired_names


def test_percent_change_stale_observation_not_used():
    """An old observation outside the window must not become the baseline."""
    db.add_to_watchlist("XST", AssetKind.STOCK)
    now = datetime.now(timezone.utc)
    # Old observation: 1 hour ago at price 200
    _seed_observation("XST", 200.0, ts=now - timedelta(hours=2))
    # Recent observation: 2 minutes ago at price 100 (the true baseline)
    _seed_observation("XST", 100.0, ts=now - timedelta(minutes=2))
    db.create_alert("XST", name="p", kind="percent_change", threshold=4.0, direction="up", period_seconds=300)
    decisions = evaluate_alerts({"XST": _quote("XST", 106.0, timestamp=now)}, trigger_on_create=False)
    assert len(decisions) == 1
    # Baseline must be the 100 observation, NOT the 200.
    assert decisions[0].baseline_price == 100.0


def test_percent_change_handles_irregular_polls():
    """Polling irregularly should not affect the window calculation."""
    db.add_to_watchlist("XIRR", AssetKind.STOCK)
    now = datetime.now(timezone.utc)
    # Single observation 90 minutes ago; nothing more recent.
    _seed_observation("XIRR", 100.0, ts=now - timedelta(minutes=90))
    # 1h window threshold +10% should not fire because the baseline is
    # older than 1h (no observation in window).
    db.create_alert("XIRR", name="h", kind="percent_change", threshold=10.0, direction="up", period_seconds=3600)
    decisions = evaluate_alerts({"XIRR": _quote("XIRR", 130.0, timestamp=now)}, trigger_on_create=False)
    assert decisions == []


def test_percent_change_handles_worker_restart():
    """Even after a restart, the persisted baseline is honoured."""
    db.add_to_watchlist("XRST", AssetKind.STOCK)
    # Baseline 5 minutes ago (safely inside the 10-minute window).
    _seed_observation(
        "XRST",
        100.0,
        ts=datetime.now(timezone.utc) - timedelta(minutes=5),
    )
    rule = db.create_alert("XRST", name="p", kind="percent_change", threshold=5.0, direction="up", period_seconds=600)
    # Fire once with +10% above the baseline.
    decisions = evaluate_alerts(
        {"XRST": _quote("XRST", 110.0, timestamp=datetime.now(timezone.utc))},
        trigger_on_create=False,
    )
    assert len(decisions) == 1
    db.update_alert_after_fire(
        rule.id, value=110.0, fired_at=datetime.now(timezone.utc), cross_state="fired"
    )

    # Simulate a restart: reset the engine cache. The observation table
    # is unchanged.
    db.reset_engine()
    db.engine()

    # A new quote that does not yet exceed the threshold should not
    # fire (armed=False after the fire).
    decisions = evaluate_alerts(
        {"XRST": _quote("XRST", 109.0, timestamp=datetime.now(timezone.utc))},
        trigger_on_create=False,
    )
    assert decisions == []

    # Reset: arm back to True.
    db.mark_alert_reset(rule.id, 100.5)
    decisions = evaluate_alerts(
        {"XRST": _quote("XRST", 112.0, timestamp=datetime.now(timezone.utc))},
        trigger_on_create=False,
    )
    assert len(decisions) == 1


# ---------------------------------------------------------------------------
# notify_on_create
# ---------------------------------------------------------------------------


def test_notify_on_create_off_does_not_fire_immediately():
    db.add_to_watchlist("XNC", AssetKind.STOCK)
    _seed_observation(
        "XNC", 100.0, ts=datetime.now(timezone.utc) - timedelta(minutes=3)
    )
    db.create_alert(
        "XNC",
        name="t",
        kind="percent_change",
        threshold=5.0,
        direction="up",
        period_seconds=300,
        notify_on_create=False,
    )
    # The condition is satisfied (+10%) but notify_on_create is False,
    # so the caller (worker) will not ask evaluate_alerts to fire.
    # evaluate_alerts with trigger_on_create=False must not return a
    # crossing decision because the rule is brand new and only fires
    # when trigger_on_create=True is explicitly requested.
    decisions = evaluate_alerts(
        {"XNC": _quote("XNC", 110.0, timestamp=datetime.now(timezone.utc))},
        trigger_on_create=False,
    )
    assert decisions == []


def test_notify_on_create_on_does_fire_immediately():
    db.add_to_watchlist("XNC2", AssetKind.STOCK)
    # Baseline safely inside the 5-minute window.
    _seed_observation(
        "XNC2", 100.0, ts=datetime.now(timezone.utc) - timedelta(minutes=3)
    )
    db.create_alert(
        "XNC2",
        name="t",
        kind="percent_change",
        threshold=5.0,
        direction="up",
        period_seconds=300,
        notify_on_create=True,
    )
    decisions = evaluate_alerts(
        {"XNC2": _quote("XNC2", 110.0, timestamp=datetime.now(timezone.utc))},
        trigger_on_create=True,
    )
    assert len(decisions) == 1


# ---------------------------------------------------------------------------
# Invalid combinations
# ---------------------------------------------------------------------------


def test_invalid_kind_direction_combination_rejected(fresh_db):
    db.add_to_watchlist("BAD", AssetKind.STOCK)
    with pytest.raises(db.AlertValidationError):
        db.create_alert("BAD", name="x", kind="price_above", threshold=10, direction="up")
    with pytest.raises(db.AlertValidationError):
        db.create_alert("BAD", name="x", kind="percent_change", threshold=5, direction="above")


def test_stale_observation_not_baseline(fresh_db):
    db.add_to_watchlist("ST", AssetKind.STOCK)
    now = datetime.now(timezone.utc)
    # Stale = 2h old. The 5m window has no observation.
    _seed_observation("ST", 200.0, ts=now - timedelta(hours=2))
    db.create_alert("ST", name="x", kind="percent_change", threshold=10, direction="up", period_seconds=300)
    decisions = evaluate_alerts({"ST": _quote("ST", 300.0, timestamp=now)}, trigger_on_create=False)
    assert decisions == []
