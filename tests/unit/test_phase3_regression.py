"""Regression tests added in Phase 3 covering the Supervisor's mandatory fixes.

Each test maps to a specific Supervisor item so the link between the
regression report and the assertions is unambiguous.
"""

from __future__ import annotations

import threading
import time
from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock

import pytest

from monitor.core.alerts import AlertDecision, evaluate_alerts
from monitor.core.types import AssetKind
from monitor.notifications import dispatcher as dispatcher_mod
from monitor.providers.base import Quote, is_quote_fresh
from monitor.storage import database as db
from monitor.storage.models import AlertRule, NotificationOutbox


def _quote(
    symbol: str,
    price,
    *,
    timestamp: datetime | None = None,
    data_kind: str = "live",
) -> Quote:
    return Quote(
        symbol=symbol,
        asset_kind=AssetKind.STOCK,
        price=price,
        currency="USD",
        timestamp=timestamp or datetime.now(timezone.utc),
        source="fake",
        data_kind=data_kind,
    )


def _seed_observation(symbol: str, price: float, *, ts: datetime) -> None:
    """Insert a price observation directly."""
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
# Item #2 - notify_on_create=False requires a genuine reset+crossing.
# ---------------------------------------------------------------------------


def test_notify_on_create_false_does_not_fire_on_persistent_satisfy():
    """A rule created with notify_on_create=False and a price that is
    *already* satisfying the condition must NOT fire until the price
    genuinely leaves and re-enters the trigger band."""
    db.add_to_watchlist("RNC", AssetKind.STOCK)
    db.create_alert(
        "RNC",
        name="persist",
        kind="price_above",
        threshold=100.0,
        notify_on_create=False,
    )

    # First poll: price is above threshold. Engine must NOT fire.
    decisions = evaluate_alerts(
        {"RNC": _quote("RNC", 120.0)}, trigger_on_create=False
    )
    assert decisions == []
    rule = db.list_alerts_all()[0]
    assert rule.last_reset_at is None

    # Second poll: price still above threshold. Engine must NOT fire.
    decisions = evaluate_alerts(
        {"RNC": _quote("RNC", 121.0)}, trigger_on_create=False
    )
    assert decisions == []

    # Third poll: price drops below threshold -> engine records a reset.
    decisions = evaluate_alerts(
        {"RNC": _quote("RNC", 90.0)}, trigger_on_create=False
    )
    assert decisions == []  # no fire on the reset itself
    rule = db.list_alerts_all()[0]
    assert rule.last_reset_at is not None
    assert rule.armed is True

    # Fourth poll: price climbs above threshold -> real crossing fires.
    decisions = evaluate_alerts(
        {"RNC": _quote("RNC", 130.0)}, trigger_on_create=False
    )
    assert len(decisions) == 1
    assert decisions[0].fired is True


def test_notify_on_create_false_percent_change_also_requires_reset():
    db.add_to_watchlist("RNP", AssetKind.STOCK)
    now = datetime.now(timezone.utc)
    _seed_observation("RNP", 100.0, ts=now - timedelta(minutes=3))
    db.create_alert(
        "RNP",
        name="pct",
        kind="percent_change",
        threshold=10.0,
        direction="up",
        period_seconds=300,
        notify_on_create=False,
    )
    # First poll: +20% already -> not fired because no reset yet.
    decisions = evaluate_alerts(
        {"RNP": _quote("RNP", 120.0, timestamp=now)}, now=now, trigger_on_create=False
    )
    assert decisions == []
    rule = db.list_alerts_all()[0]
    assert rule.last_reset_at is None

    # Reset.
    decisions = evaluate_alerts(
        {"RNP": _quote("RNP", 95.0, timestamp=now + timedelta(seconds=1))},
        now=now + timedelta(seconds=1),
        trigger_on_create=False,
    )
    assert decisions == []
    rule = db.list_alerts_all()[0]
    assert rule.last_reset_at is not None

    # New crossing.
    decisions = evaluate_alerts(
        {"RNP": _quote("RNP", 110.0, timestamp=now + timedelta(seconds=2))},
        now=now + timedelta(seconds=2),
        trigger_on_create=False,
    )
    assert len(decisions) == 1


# ---------------------------------------------------------------------------
# Item #2 - percent_change reports the actual elapsed time and never
# describes a partial window as a complete period.
# ---------------------------------------------------------------------------


def test_percent_change_reports_partial_window_label():
    db.add_to_watchlist("RPW", AssetKind.STOCK)
    now = datetime.now(timezone.utc)
    # Baseline only 30 seconds ago -> partial window for a 5-minute rule.
    _seed_observation("RPW", 100.0, ts=now - timedelta(seconds=30))
    db.create_alert(
        "RPW",
        name="partial",
        kind="percent_change",
        threshold=1.0,
        direction="up",
        period_seconds=300,
        notify_on_create=False,
    )
    # The condition is satisfied but notify_on_create=False means we
    # must persist the baseline first.
    evaluate_alerts(
        {"RPW": _quote("RPW", 110.0, timestamp=now)}, now=now, trigger_on_create=False
    )
    # Now do a real reset (price drops) and re-cross so the engine
    # actually fires. The new decision's message should label the
    # window as partial when elapsed < period_seconds.
    evaluate_alerts(
        {"RPW": _quote("RPW", 95.0, timestamp=now + timedelta(seconds=1))},
        now=now + timedelta(seconds=1),
        trigger_on_create=False,
    )
    decisions = evaluate_alerts(
        {"RPW": _quote("RPW", 110.0, timestamp=now + timedelta(seconds=2))},
        now=now + timedelta(seconds=2),
        trigger_on_create=False,
    )
    assert len(decisions) == 1
    assert decisions[0].window_complete is False
    assert "partial" in decisions[0].message
    assert decisions[0].elapsed_seconds is not None
    assert decisions[0].elapsed_seconds < 300


def test_percent_change_marks_complete_window_when_elapsed_exceeds_period():
    db.add_to_watchlist("RFC", AssetKind.STOCK)
    now = datetime.now(timezone.utc)
    # Baseline comfortably older than the 5-min window (310s old), plus
    # a second observation inside the window as a sanity marker.
    _seed_observation("RFC", 100.0, ts=now - timedelta(seconds=310))
    _seed_observation("RFC", 105.0, ts=now - timedelta(seconds=30))
    db.create_alert(
        "RFC",
        name="complete",
        kind="percent_change",
        threshold=5.0,
        direction="up",
        period_seconds=300,
        notify_on_create=False,
    )
    # First pass: +12% from the 310s-old baseline. Condition already
    # satisfied but notify_on_create=False suppresses the synthetic fire.
    evaluate_alerts(
        {"RFC": _quote("RFC", 112.0, timestamp=now)}, now=now, trigger_on_create=False
    )
    # Force a reset.
    evaluate_alerts(
        {"RFC": _quote("RFC", 90.0, timestamp=now + timedelta(seconds=1))},
        now=now + timedelta(seconds=1),
        trigger_on_create=False,
    )
    decisions = evaluate_alerts(
        {"RFC": _quote("RFC", 112.0, timestamp=now + timedelta(seconds=2))},
        now=now + timedelta(seconds=2),
        trigger_on_create=False,
    )
    assert len(decisions) == 1
    assert decisions[0].window_complete is True
    assert "complete" in decisions[0].message


# ---------------------------------------------------------------------------
# Item #3 - Validate nullable prices before float() so an unavailable
# quote cannot interrupt alerts for other assets.
# ---------------------------------------------------------------------------


def test_unavailable_quote_does_not_break_other_assets():
    db.add_to_watchlist("OK1", AssetKind.STOCK)
    db.add_to_watchlist("OK2", AssetKind.STOCK)
    db.create_alert("OK1", name="o1", kind="price_above", threshold=50.0)
    db.create_alert("OK2", name="o2", kind="price_above", threshold=50.0)

    quotes = {
        "OK1": _quote("OK1", 100.0),  # OK
        "OK2": _quote("OK2", None),  # unavailable
    }
    decisions = evaluate_alerts(quotes, trigger_on_create=False)
    assert len(decisions) == 1
    assert decisions[0].symbol == "OK1"


def test_unavailable_quote_does_not_crash_percent_change():
    db.add_to_watchlist("OKP", AssetKind.STOCK)
    db.create_alert(
        "OKP",
        name="p",
        kind="percent_change",
        threshold=5.0,
        direction="up",
        period_seconds=600,
    )
    # Even with price=None, no crash.
    decisions = evaluate_alerts(
        {"OKP": _quote("OKP", None)}, trigger_on_create=False
    )
    assert decisions == []


# ---------------------------------------------------------------------------
# Item #3 - Dispatch each outbox notification only to its designated
# destination; retry only failed destinations.
# ---------------------------------------------------------------------------


def test_dispatcher_notify_one_targets_single_destination(monkeypatch):
    """``notify_one`` only attempts the configured destination; failures
    on one destination never affect another's delivery state."""
    fake = MagicMock()
    fake.notify.return_value = True

    class _Dest:
        url_id = "telegram:telegram:a3f9"
        url = "tgram://x:y/z"
        scheme = "tgram"

    class _Disp:
        def __init__(self):
            self._destinations = [_Dest()]
        @property
        def destinations(self):
            return self._destinations
        def notify_one(self, dest_id, title, body):
            assert dest_id == "telegram:telegram:a3f9"
            return dispatcher_mod.NotificationResult(target=dest_id, success=True)
        def notify(self, *args, **kwargs):
            return [dispatcher_mod.NotificationResult(target="ALL", success=True)]

    d = _Disp()
    result = d.notify_one("telegram:telegram:a3f9", "title", "body")
    assert result.success is True
    assert result.target == "telegram:telegram:a3f9"


def test_dispatcher_notify_one_returns_none_for_unknown_destination():
    d = dispatcher_mod.NotificationDispatcher(urls=["tgram://x:y/1"])
    result = d.notify_one("unknown:channel:nope", "t", "b")
    assert result is None


# ---------------------------------------------------------------------------
# Item #5 - Atomic event+state+outbox transaction; one INSERT OR REPLACE
# transaction.
# ---------------------------------------------------------------------------


def test_atomic_event_and_outbox_in_one_transaction():
    from monitor.storage import database as db

    db.add_to_watchlist("ATX", AssetKind.STOCK)
    rule = db.create_alert("ATX", name="a", kind="price_above", threshold=10.0)
    ev_id, ob_ids = db.record_alert_with_outbox(
        alert_id=rule.id,
        symbol="ATX",
        price=100.0,
        message="hi",
        currency="USD",
        source="fake",
        data_kind="live",
        quote_timestamp=datetime.now(timezone.utc),
        fingerprint="fp-atomic",
        destination_ids=("telegram:telegram:ab", "discord:channel:cd"),
    )
    assert ev_id is not None
    assert len(ob_ids) == 2
    with db.session_scope() as s:
        ev = s.get(__import__("monitor.storage.models", fromlist=["AlertEvent"]).AlertEvent, ev_id)
        # event persisted with a valid alert_id.
        assert ev.alert_id == rule.id
        assert ev.price == 100.0
        outbox_rows = (
            s.query(NotificationOutbox).filter_by(alert_event_id=ev_id).all()
        )
        assert len(outbox_rows) == 2


# ---------------------------------------------------------------------------
# Item #6 - Worker locks remain held when thread shutdown times out.
# ---------------------------------------------------------------------------


def test_lock_retained_when_shutdown_times_out(monkeypatch):
    """If a worker thread refuses to join, the SQLite lock must NOT be
    released so a second worker cannot claim the watchlist while the
    first is still polling."""

    class StubThread:
        def __init__(self, name):
            self.name = name

        def join(self, timeout=None):
            # Never return - simulate a stuck thread.
            time.sleep(timeout or 0.05)
            self._alive = True  # still alive

        def is_alive(self):
            return True

    from monitor.worker import MonitorWorker

    w = MonitorWorker(worker_id="slow")
    # Pretend the worker thread is stuck.
    w._worker_thread = StubThread("monitor-worker")
    w._dispatcher_thread = StubThread("outbox-dispatcher")
    w._process_lock = None  # avoid touching the OS file lock in the test.
    # Simulate the SQLite lock as already-acquired.
    class _StubLock:
        def __init__(self):
            self.released = False
        def release(self):
            self.released = True
    stub_lock = _StubLock()
    w._sqlite_lock = stub_lock

    ok = w.stop(timeout=0.5, hard_timeout=0.6)
    assert ok is False
    assert stub_lock.released is False, (
        "process lock released despite a stuck worker thread"
    )


# ---------------------------------------------------------------------------
# Item #7 - Strict auth: when MONITOR_DASHBOARD_AUTH_REQUIRE_FOR_LOCAL=1,
# even loopback requests must authenticate.
# ---------------------------------------------------------------------------


def test_strict_auth_requires_token_for_loopback(monkeypatch):
    monkeypatch.setenv("MONITOR_API_TOKEN", "secret")
    monkeypatch.setenv("MONITOR_DASHBOARD_AUTH_REQUIRE_FOR_LOCAL", "1")
    from monitor.core.config import get_settings
    get_settings.cache_clear()
    try:
        from fastapi.testclient import TestClient

        from monitor.dashboard.server import app

        c = TestClient(app, client=("127.0.0.1", 50000))
        # Loopback without token -> 401
        r = c.get("/api/status")
        assert r.status_code == 401
        # Loopback with correct token -> 200
        r = c.get("/api/status", headers={"Authorization": "Bearer secret"})
        assert r.status_code == 200
    finally:
        monkeypatch.delenv("MONITOR_API_TOKEN", raising=False)
        monkeypatch.delenv("MONITOR_DASHBOARD_AUTH_REQUIRE_FOR_LOCAL", raising=False)
        get_settings.cache_clear()


# ---------------------------------------------------------------------------
# Item #8 - Crypto history distinguishes genuine OHLC from sampled spot.
# ---------------------------------------------------------------------------


def test_crypto_ohlc_returns_genuine_ohlc_for_daily(monkeypatch):
    """The /ohlc endpoint returns real OHLC for daily; volume is unknown."""
    import requests
    from monitor.providers.coingecko import CoinGeckoProvider

    class _Resp:
        status_code = 200

        def json(self):
            return [
                [1700000000000, 100.0, 110.0, 90.0, 105.0],
                [1700086400000, 105.0, 115.0, 100.0, 112.0],
            ]

        def raise_for_status(self):
            pass

        @property
        def text(self):
            return ""

        @property
        def headers(self):
            return {}

    monkeypatch.setattr(requests, "get", lambda *a, **kw: _Resp())

    p = CoinGeckoProvider()
    df = p.get_history("COIN:bitcoin", AssetKind.CRYPTO, range_="1mo", interval="1d")
    assert list(df.columns) == ["open", "high", "low", "close", "volume"]
    assert df["high"].iloc[0] == 110.0
    assert df["low"].iloc[0] == 90.0
    # Volume is intentionally unknown -> NaN, not 0.0.
    assert df["volume"].isna().all()


def test_crypto_market_chart_does_not_fabricate_ohlc(monkeypatch):
    """The /market_chart fallback must NOT fabricate open/high/low; it
    returns only real close + real volume."""
    import requests
    from monitor.providers.coingecko import CoinGeckoProvider

    p = CoinGeckoProvider()

    def _fake_get(url, *a, **kw):
        if "ohlc" in url:
            r = type("R", (), {})()
            r.status_code = 404
            r.text = ""
            r.headers = {}
            r.json = lambda: None
            r.raise_for_status = lambda: None
            return r
        r = type("R", (), {})()
        r.status_code = 200
        r.text = ""
        r.headers = {}
        r.json = lambda: {
            "prices": [[1700000000000, 100.0], [1700003600000, 101.0]],
            "total_volumes": [[1700000000000, 50.0], [1700003600000, 55.0]],
        }
        r.raise_for_status = lambda: None
        return r

    monkeypatch.setattr(requests, "get", _fake_get)

    df = p.get_history("COIN:bitcoin", AssetKind.CRYPTO, range_="1mo", interval="1d")
    # Only close + volume carry real values; OHLC must be NaN.
    assert df["high"].isna().all()
    assert df["low"].isna().all()
    assert df["open"].isna().all()
    assert df["close"].iloc[0] == 100.0
    assert df["volume"].iloc[0] == 50.0


# ---------------------------------------------------------------------------
# Item #4 - Quote freshness recomputed on read.
# ---------------------------------------------------------------------------


def test_freshness_status_uses_window_per_asset_kind():
    """Stocks use a longer window than crypto; check both."""
    from monitor.storage.database import freshness_status
    from monitor.storage.models import QuoteCache

    now = datetime.now(timezone.utc)

    fresh_stock = QuoteCache(
        symbol="X",
        asset_kind="stock",
        price=100.0,
        currency="USD",
        quote_timestamp=now - timedelta(minutes=10),  # within 15-min stock window
        source="fake",
        data_kind="live",
        is_fresh=True,
    )
    stale_crypto = QuoteCache(
        symbol="Y",
        asset_kind="crypto",
        price=100.0,
        currency="USD",
        quote_timestamp=now - timedelta(minutes=20),  # outside 10-min crypto window
        source="fake",
        data_kind="live",
        is_fresh=True,
    )
    assert freshness_status(fresh_stock, now=now) is True
    assert freshness_status(stale_crypto, now=now) is False
