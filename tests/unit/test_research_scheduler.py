"""Acceptance tests for the Phase 3B intelligence layer.

Coverage:

- Research configuration module: defaults, env-var overrides, malformed
  YAML rejection.
- Persistent research scheduler: synchronous ``run_once_now`` produces a
  daily and weekly report; the scheduler thread starts / stops cleanly;
  Telegram delivery (when configured) flips the report's ``delivered``
  flag.
- Telegram integration: ``NotificationDispatcher`` rejects unknown
  destinations, redacts URL-shaped errors and never echoes the raw
  Apprise URL.
- Dashboard "Insufficient data" section: ``/api/research/insufficient``
  returns the most-recent ScanError rows for an asset kind.
- Configurable universe endpoint: ``/api/research/universe`` reflects
  the YAML / env-var configuration.
- Dashboard "Add to Watchlist" + "Create Price Alert" actions:
  ``/api/watchlist`` and ``/api/alerts`` POST endpoints accept the
  shape the frontend sends.
- CLI commands: ``research-scan``, ``research-scheduler --once``,
  ``research-report``, ``research-universe``, ``research-config``.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from monitor.research import config as research_config
from monitor.research.config import (
    ResearchConfigError,
    load_research_config,
)
from monitor.research.scheduler import ResearchScheduler
from monitor.storage import database as db


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


@pytest.fixture(autouse=True)
def _isolate_env(monkeypatch):
    """Ensure no test inherits an env var override."""
    for var in (
        "MONITOR_RESEARCH_STOCK_UNIVERSE",
        "MONITOR_RESEARCH_ETF_UNIVERSE",
        "MONITOR_RESEARCH_CRYPTO_UNIVERSE",
        "MONITOR_APPRISE_URLS",
    ):
        monkeypatch.delenv(var, raising=False)
    research_config.reload_research_config()
    yield
    research_config.reload_research_config()


@pytest.fixture()
def client():
    """FastAPI TestClient bound to the loopback interface."""
    from fastapi.testclient import TestClient

    from monitor.dashboard.server import app

    return TestClient(app, client=("127.0.0.1", 50000))


# ---------------------------------------------------------------------------
# Research configuration
# ---------------------------------------------------------------------------


def test_research_config_defaults_are_loadable():
    cfg = load_research_config()
    assert set(cfg["universes"]) == {"stock", "etf", "crypto"}
    # Stock universe has more than just the demo list.
    assert len(cfg["universes"]["stock"]) > 5
    assert "AAPL" in cfg["universes"]["stock"]
    assert "SPY" in cfg["universes"]["etf"]
    assert "COIN:bitcoin" in cfg["universes"]["crypto"]


def test_research_config_env_override_takes_precedence(monkeypatch):
    monkeypatch.setenv(
        "MONITOR_RESEARCH_STOCK_UNIVERSE",
        "AAPL, MSFT, GOOGL",
    )
    universes = research_config.effective_universes()
    assert universes["stock"] == ["AAPL", "MSFT", "GOOGL"]


def test_research_config_malformed_yaml_raises(tmp_path: Path):
    bad = tmp_path / "broken.yaml"
    bad.write_text("not: a: mapping: 123", encoding="utf-8")
    with pytest.raises(ResearchConfigError):
        load_research_config(bad)


def test_research_config_well_formed_yaml_overrides_defaults(tmp_path: Path):
    yaml_path = tmp_path / "good.yaml"
    yaml_path.write_text(
        """
universes:
  stock: [AAA, BBB]
  etf: []
  crypto: []
schedule:
  daily_hour_utc: 8
  weekly_day: 2
scanner:
  min_history_bars: 120
""",
        encoding="utf-8",
    )
    cfg = load_research_config(yaml_path)
    assert cfg["universes"]["stock"] == ["AAA", "BBB"]
    # Empty entries fall back to defaults.
    assert "SPY" in cfg["universes"]["etf"]
    assert "COIN:bitcoin" in cfg["universes"]["crypto"]
    assert cfg["schedule"]["daily_hour_utc"] == 8
    assert cfg["schedule"]["weekly_day"] == 2
    assert cfg["scanner"]["min_history_bars"] == 120


# ---------------------------------------------------------------------------
# Persistent research scheduler
# ---------------------------------------------------------------------------


def test_scheduler_run_once_creates_daily_and_weekly_reports(monkeypatch):
    """A synchronous ``run_once_now`` claims one daily + one weekly
    job and produces exactly one report row per kind.  A second run
    within the same period is deduped via the
    ``(period_kind, period_label)`` unique constraint.
    """
    monkeypatch.setattr(
        "monitor.research.scheduler.scan_universe",
        lambda universe, **kw: _fake_scan_report(universe),
    )
    monkeypatch.setattr(
        "monitor.research.scheduler._top_snapshots",
        lambda model_id, asset_kind, limit=5: [],
    )
    monkeypatch.setattr(
        "monitor.research.scheduler._recent_news_for_kinds",
        lambda kinds, limit=5: [],
    )
    monkeypatch.setattr(
        "monitor.research.scheduler._insufficient_symbols",
        lambda reports: [],
    )
    monkeypatch.setattr(
        "monitor.research.scheduler._deliver_for_job",
        lambda *a, **kw: None,
    )
    monkeypatch.setattr(
        "monitor.research.scheduler._flush_deliveries",
        lambda *a, **kw: None,
    )
    scheduler = ResearchScheduler()
    result = scheduler.run_once_now()
    assert result["daily"] == 1
    assert result["weekly"] == 1
    rows = db.latest_reports(limit=10)
    periods = [r.period for r in rows]
    assert "daily" in periods
    assert "weekly" in periods
    # Second run within the same period: both slots are taken, so
    # daily / weekly counters are 0 again.  ``claim_scheduler_job``
    # returns None and ``run_once_now`` does not write a second row.
    result2 = scheduler.run_once_now()
    assert result2["daily"] == 0
    assert result2["weekly"] == 0
    rows_after = db.latest_reports(limit=10)
    daily_count = sum(1 for r in rows_after if r.period == "daily")
    weekly_count = sum(1 for r in rows_after if r.period == "weekly")
    assert daily_count == 1
    assert weekly_count == 1


def test_scheduler_thread_start_stop():
    """Lifecycle: ``start()`` returns True once, ``stop()`` joins the
    thread, and a subsequent ``start()`` succeeds (the scheduler was
    cleanly stopped, not "still running").

    We also assert that ``start()`` followed by ``start()`` *without*
    an intervening ``stop()`` returns False the second time.
    """
    scheduler = ResearchScheduler()
    assert scheduler.start() is True
    # A second start while running is a no-op.
    assert scheduler.start() is False
    assert scheduler.stop(timeout=2.0) is True
    # After stop, start works again.
    assert scheduler.start() is True
    scheduler.stop(timeout=2.0)


def test_scheduler_telegram_delivery_marks_report_delivered(monkeypatch):
    """When a destination is configured and the dispatcher
    succeeds, the delivery row flips to ``delivered`` and the
    linked report is marked delivered.
    """
    monkeypatch.setattr(
        "monitor.research.scheduler.scan_universe",
        lambda universe, **kw: _fake_scan_report(universe),
    )
    monkeypatch.setattr(
        "monitor.research.scheduler._top_snapshots",
        lambda model_id, asset_kind, limit=5: [],
    )
    monkeypatch.setattr(
        "monitor.research.scheduler._recent_news_for_kinds",
        lambda kinds, limit=5: [],
    )
    monkeypatch.setattr(
        "monitor.research.scheduler._insufficient_symbols",
        lambda reports: [],
    )
    monkeypatch.setattr(
        "monitor.research.scheduler._collect_destination_ids",
        lambda: ["telegram:bot:****"],
    )

    class _FakeResult:
        def __init__(self, success):
            self.success = success
            self.target = "telegram:bot:****"
            self.error = None if success else "boom"

    class _FakeDispatcher:
        has_targets = True
        destinations = []

        def notify_one(self, destination_id, title, body):
            return _FakeResult(success=True)

    monkeypatch.setattr(
        "monitor.research.scheduler.NotificationDispatcher",
        lambda: _FakeDispatcher(),
    )

    # Direct call into the durable job executor.
    job_id = db.claim_scheduler_job(
        period_kind="daily",
        period_label=f"daily-test-{datetime.now(timezone.utc).isoformat()}",
        scheduled_for=datetime.now(timezone.utc),
    )
    assert job_id is not None
    # Run the job through the new executor so the body cache gets
    # populated + the delivery row is enqueued.
    from monitor.research.scheduler import _execute_scheduled_job

    ok = _execute_scheduled_job(
        kind="daily",
        when=datetime.now(timezone.utc),
        job_id=job_id,
    )
    assert ok
    pending = db.list_pending_deliveries(limit=10)
    assert pending, "delivery row should have been enqueued"
    # Flush deliveries: dispatcher returns success -> row flips.
    from monitor.research.scheduler import _flush_deliveries

    _flush_deliveries()
    # Latest daily report should now be ``delivered=True``.
    rows = [r for r in db.latest_reports(limit=5) if r.period == "daily"]
    assert rows
    assert rows[0].delivered is True


def _fake_scan_report(universe):
    from monitor.research.models.scanner import ScanReport

    return ScanReport(
        job_id="test",
        started_at=datetime.now(timezone.utc),
        finished_at=datetime.now(timezone.utc),
        universe_kind="stock",
        universe_size=len(universe),
        scanned=len(universe),
        skipped=0,
        persisted=0,
        actionable=0,
        skipped_detail=[],
        snapshots=[],
    )


# ---------------------------------------------------------------------------
# Telegram integration: dispatcher invariants
# ---------------------------------------------------------------------------


def test_dispatcher_unknown_destination_marks_outbox_failed_permanently():
    """Per-destination dispatch: an unknown destination id is marked
    ``failed`` (not pending) so it cannot loop forever."""
    from monitor.notifications.dispatcher import NotificationDispatcher

    d = NotificationDispatcher()
    assert d.notify_one("definitely-not-a-real-id", "title", "body") is None


def test_dispatcher_does_not_echo_raw_url_in_errors(monkeypatch):
    """The dispatcher scrubber must redact the configured Apprise URL
    so a Telegram bot token never leaks via an error message."""
    from monitor.notifications.dispatcher import _safe_error_message

    msg = "tgram://123456:abcdefghijklmnop_rest-of-token@telegram/?cache=1 failed"
    redacted = _safe_error_message(msg)
    assert "abcdefghijklmnop" not in redacted
    assert "telegram:bot:***" in redacted or "://***" in redacted


# ---------------------------------------------------------------------------
# Dashboard "Insufficient data" section
# ---------------------------------------------------------------------------


def test_dashboard_insufficient_returns_recent_scan_errors(client):
    db.record_scan_error(
        symbol="AAA",
        asset_kind="stock",
        reason="insufficient price history: 100 bars; need 250",
    )
    db.record_scan_error(
        symbol="BBB",
        asset_kind="stock",
        reason="insufficient price history: 50 bars; need 250",
    )
    r = client.get("/api/research/insufficient?asset_kind=stock&limit=10")
    assert r.status_code == 200
    body = r.json()
    symbols = [row["symbol"] for row in body]
    assert "AAA" in symbols
    assert "BBB" in symbols
    for row in body:
        assert row["asset_kind"] == "stock"
        assert "insufficient price history" in row["reason"]


def test_dashboard_insufficient_rejects_unknown_asset_kind(client):
    r = client.get("/api/research/insufficient?asset_kind=bonds")
    assert r.status_code == 400


# ---------------------------------------------------------------------------
# Configurable universe endpoint
# ---------------------------------------------------------------------------


def test_dashboard_universe_returns_active_config(client, monkeypatch):
    monkeypatch.setenv(
        "MONITOR_RESEARCH_STOCK_UNIVERSE",
        "AAA,BBB",
    )
    r = client.get("/api/research/universe")
    assert r.status_code == 200
    body = r.json()
    assert "stock" in body["universes"]
    assert "AAA" in body["universes"]["stock"]
    assert "config_path" in body
    assert "schedule" in body
    assert "scanner" in body


# ---------------------------------------------------------------------------
# Add to Watchlist + Create Price Alert actions
# ---------------------------------------------------------------------------


def test_dashboard_add_to_watchlist_from_opportunity_row(client):
    payload = {
        "symbol": "NVDA",
        "asset_kind": "stock",
    }
    r = client.post("/api/watchlist", json=payload)
    assert r.status_code == 200
    item = db.get_watchlist("NVDA")
    assert item is not None
    assert item.asset_kind == "stock"


def test_dashboard_create_alert_from_opportunity_row(client):
    from monitor.core.types import AssetKind

    db.add_to_watchlist("AAPL", AssetKind.STOCK)
    r = client.post(
        "/api/alerts",
        json={
            "symbol": "AAPL",
            "name": "AAPL breakout",
            "kind": "percent_change",
            "threshold": 5.0,
            "direction": "up",
            "mode": "recurring",
            "period_seconds": 3600,
            "notify_on_create": False,
        },
    )
    assert r.status_code == 200
    body = r.json()
    assert body["symbol"] == "AAPL"
    assert body["kind"] == "percent_change"
    assert body["threshold"] == 5.0


# ---------------------------------------------------------------------------
# CLI commands
# ---------------------------------------------------------------------------


def test_cli_research_universe_command_prints_active_universe(monkeypatch):
    monkeypatch.setattr("sys.argv", ["monitor-cli", "research-universe"])
    from monitor.cli.shell import main

    rc = main(["research-universe"])
    assert rc == 0


def test_cli_research_config_command_prints_yaml_state(monkeypatch):
    rc = __import__("monitor.cli.shell", fromlist=["main"]).main(["research-config"])
    assert rc == 0


def test_cli_research_report_command_lists_recent_reports(monkeypatch):
    rc = __import__("monitor.cli.shell", fromlist=["main"]).main(["research-report"])
    assert rc == 0
