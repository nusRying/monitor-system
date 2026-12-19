"""Worker tests: round-robin, lock, mock providers, heartbeat persistence."""

from __future__ import annotations

import threading
import time
from datetime import datetime, timezone
from typing import Dict, List

import pytest

from monitor.core.types import AssetKind
from monitor.providers import base as base_mod
from monitor.providers import registry as reg_mod
from monitor.storage import database as db
from monitor.worker import MonitorWorker


def _populate(n: int) -> List[str]:
    symbols = []
    for i in range(n):
        sym = f"AAA{i:03d}"
        db.add_to_watchlist(sym, AssetKind.STOCK)
        symbols.append(sym)
    return symbols


def _fast_worker(worker_id: str) -> MonitorWorker:
    """Worker with the rate-limiter disabled so test runs stay fast."""
    w = MonitorWorker(worker_id=worker_id)
    w.limiter.min_interval = 0.0
    w.limiter.BACKOFF_BASE_SECONDS = 0.01
    return w


def test_round_robin_visits_every_symbol_every_round(monkeypatch):
    for i in range(5):
        db.add_to_watchlist(f"RR{i:03d}", AssetKind.STOCK)
    worker = _fast_worker("test-rr-1")
    monkeypatch.setattr(worker.settings, "monitor_tick_interval_seconds", 0.01)
    assert worker.start() is True
    time.sleep(0.2)
    worker.stop()
    state = worker.status.symbol_progress
    assert len(state) == 5
    assert all(k.startswith("RR") for k in state)
    cache = {r.symbol for r in db.list_quote_cache(active_only=True)}
    assert {f"RR{i:03d}" for i in range(5)}.issubset(cache)


def test_round_robin_with_50_symbols(monkeypatch):
    symbols = _populate(50)
    worker = _fast_worker("test-rr-50")
    monkeypatch.setattr(worker.settings, "monitor_tick_interval_seconds", 0.01)
    assert worker.start() is True
    time.sleep(0.5)
    worker.stop()
    assert len(worker.status.symbol_progress) == 50
    cache = {r.symbol for r in db.list_quote_cache(active_only=True)}
    assert set(symbols).issubset(cache)


def test_round_robin_with_25_symbols(monkeypatch):
    symbols = _populate(25)
    worker = _fast_worker("test-rr-25")
    monkeypatch.setattr(worker.settings, "monitor_tick_interval_seconds", 0.01)
    assert worker.start() is True
    time.sleep(0.3)
    worker.stop()
    cache = {r.symbol for r in db.list_quote_cache(active_only=True)}
    assert set(symbols).issubset(cache)


def test_round_robin_with_10_symbols(monkeypatch):
    symbols = _populate(10)
    worker = _fast_worker("test-rr-10")
    monkeypatch.setattr(worker.settings, "monitor_tick_interval_seconds", 0.01)
    assert worker.start() is True
    time.sleep(0.2)
    worker.stop()
    cache = {r.symbol for r in db.list_quote_cache(active_only=True)}
    assert set(symbols).issubset(cache)


def test_one_provider_failure_does_not_block_others(monkeypatch):
    db.add_to_watchlist("GOOD", AssetKind.STOCK)
    db.add_to_watchlist("BAD", AssetKind.STOCK)

    class _BoomProvider(base_mod.MarketDataProvider):
        name = "fake"

        def supported_kinds(self):
            return (AssetKind.STOCK, AssetKind.CRYPTO, AssetKind.ETF)

        def get_quote(self, s, k):
            if s.upper() == "BAD":
                raise base_mod.ProviderError("boom")
            return base_mod.Quote(
                symbol=s.upper(),
                asset_kind=k,
                price=1.0,
                currency="USD",
                timestamp=datetime.now(timezone.utc),
                source="fake",
                data_kind="live",
            )

        def get_history(self, s, k, *, range_="1mo", interval="1d"):
            raise NotImplementedError

    class _BoomRegistry:
        def for_kind(self, kind, name=None):
            return _BoomProvider()

    monkeypatch.setattr(reg_mod, "ProviderRegistry", _BoomRegistry)
    worker = _fast_worker("test-mixed")
    monkeypatch.setattr(worker.settings, "monitor_tick_interval_seconds", 0.01)
    assert worker.start() is True
    time.sleep(0.2)
    worker.stop()
    good_row = db.get_quote_cache("GOOD")
    bad_row = db.get_quote_cache("BAD")
    assert good_row is not None and good_row.price == 1.0
    assert bad_row is not None and bad_row.data_kind == "unavailable"


def test_worker_heartbeat_persisted(monkeypatch):
    db.add_to_watchlist("AAA001", AssetKind.STOCK)
    worker1 = _fast_worker("hb-test")
    monkeypatch.setattr(worker1.settings, "monitor_tick_interval_seconds", 0.01)
    worker1.start()
    time.sleep(0.15)
    worker1.stop()
    worker2 = _fast_worker("hb-test2")
    monkeypatch.setattr(worker2.settings, "monitor_tick_interval_seconds", 0.01)
    worker2.start()
    time.sleep(0.15)
    hb2 = db.get_heartbeat("hb-test2")
    worker2.stop()
    assert hb2 is not None
    assert hb2.symbols_tracked == 1
    assert hb2.polls_succeeded >= 1


def test_two_workers_cannot_run_simultaneously(monkeypatch):
    db.add_to_watchlist("AAA001", AssetKind.STOCK)
    worker1 = _fast_worker("dual-1")
    monkeypatch.setattr(worker1.settings, "monitor_tick_interval_seconds", 0.01)
    assert worker1.start() is True
    worker2 = MonitorWorker(worker_id="dual-2")
    assert worker2.start() is False
    worker1.stop()


def test_alert_pipeline_emits_event(monkeypatch):
    db.add_to_watchlist("AAA001", AssetKind.STOCK)
    db.create_alert("AAA001", name="t", kind="price_above", threshold=50.0)
    worker = _fast_worker("alert-test")
    monkeypatch.setattr(worker.settings, "monitor_tick_interval_seconds", 0.01)
    assert worker.start() is True
    time.sleep(0.4)
    worker.stop()
    events = db.recent_alert_events(limit=10)
    assert len(events) >= 1, f"got events: {[e.id for e in events]}"
    assert events[0].symbol == "AAA001"
    assert events[0].fingerprint != ""
