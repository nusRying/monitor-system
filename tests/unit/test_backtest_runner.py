"""Tests for the backtest runner + persistence layer.

We use an isolated SQLite DB so the backtest tables are created
fresh; we then seed the historical DB and run the runner end-to-end.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from monitor.research.backtest import event_loop, runner
from monitor.research.backtest.strategies import (
    BuyAndHoldBenchmark,
    MomentumStrategy,
    TopKByScore,
    Universe,
)
from monitor.research.historical import local_store
from monitor.storage import database as db


@pytest.fixture()
def isolated_dbs(tmp_path, monkeypatch):
    """Fresh operational DB + fresh historical DB."""
    monkeypatch.setenv("MONITOR_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("MONITOR_LOG_DIR", str(tmp_path))
    from monitor.core.config import get_settings
    get_settings.cache_clear()
    db.reset_engine()
    db.engine()
    local_store.close_historical_db()
    local_store._connections.clear()
    hist_path = tmp_path / "historical.sqlite"
    local_store.init_historical_db(hist_path)
    yield tmp_path
    db.reset_engine()
    local_store.close_historical_db()
    local_store._connections.clear()


def _seed(asset_kind, asset, closes_by_date):
    bars = sorted(closes_by_date.items())
    start = bars[0][0]
    end = bars[-1][0]
    ds_id = local_store.insert_manifest(
        provider="yahoo",
        asset_kind=asset_kind,
        asset=asset,
        data_kind="ohlcv",
        requested_start=start,
        requested_end=end,
        actual_start=start,
        actual_end=end,
        observation_count=len(bars),
        payload_rows=[(i,) for i in range(len(bars))],
    )
    payloads = [(ts, c, c, c, c, 1e6, None) for ts, c in bars]
    local_store.insert_ohlcv_bars(
        ds_id, asset_kind=asset_kind, asset=asset,
        source="yahoo", bars=payloads,
    )


def _seed_filings(asset, filings):
    ds_id = local_store.insert_manifest(
        provider="sec_edgar",
        asset_kind="stock",
        asset=asset,
        data_kind="fundamentals",
        requested_start=filings[0][1],
        requested_end=filings[-1][2],
        actual_start=filings[0][2],
        actual_end=filings[-1][2],
        observation_count=len(filings),
        payload_rows=[(i,) for i in range(len(filings))],
    )
    obs = []
    for concept, period_end, filed_at, value in filings:
        obs.append((concept, period_end, filed_at, value, "USD", "duration"))
    local_store.insert_fundamental_observations(
        ds_id, asset=asset, cik="0000000000",
        source="sec_edgar", observations=obs,
    )


def test_run_and_persist_inserts_backtest_run(isolated_dbs):
    base = datetime(2024, 1, 1, tzinfo=timezone.utc)
    bars = {base + timedelta(days=d): 100.0 + d for d in range(60)}
    _seed("stock", "NVDA", bars)
    universe = Universe.from_symbols([("NVDA", "stock")])
    summary = runner.run_and_persist(
        name="test1",
        strategies=[BuyAndHoldBenchmark(symbol="NVDA", asset_kind="stock")],
        universe=universe,
        start=base + timedelta(days=14),
        end=base + timedelta(days=28),
        frequency="weekly",
        target_count=1,
    )
    assert summary.run_id > 0
    assert summary.metrics_by_strategy
    assert "BuyAndHold" in summary.metrics_by_strategy


def test_run_and_persist_persists_signals_and_positions(isolated_dbs):
    base = datetime(2024, 1, 1, tzinfo=timezone.utc)
    for sym in ("NVDA", "AMD"):
        bars = {base + timedelta(days=d): 100.0 + d for d in range(60)}
        _seed("stock", sym, bars)
    universe = Universe.from_symbols([("NVDA", "stock"), ("AMD", "stock")])
    summary = runner.run_and_persist(
        name="test2",
        strategies=[TopKByScore()],
        universe=universe,
        start=base + timedelta(days=14),
        end=base + timedelta(days=28),
        frequency="weekly",
        target_count=1,
    )
    # Look up the persisted signals.
    with db.session_scope() as s:
        sig_rows = list(
            s.query(runner.BacktestSignal)
            .filter(runner.BacktestSignal.run_id == summary.run_id)
            .all()
        )
        pos_rows = list(
            s.query(runner.BacktestPosition)
            .filter(runner.BacktestPosition.run_id == summary.run_id)
            .all()
        )
    assert len(sig_rows) > 0
    assert len(pos_rows) > 0


def test_run_and_persist_idempotent_overwrite(isolated_dbs):
    """Re-running with the same name overwrites the previous run."""
    base = datetime(2024, 1, 1, tzinfo=timezone.utc)
    bars = {base + timedelta(days=d): 100.0 + d for d in range(60)}
    _seed("stock", "NVDA", bars)
    universe = Universe.from_symbols([("NVDA", "stock")])
    s1 = runner.run_and_persist(
        name="idem",
        strategies=[BuyAndHoldBenchmark(symbol="NVDA", asset_kind="stock")],
        universe=universe,
        start=base + timedelta(days=14),
        end=base + timedelta(days=28),
        frequency="weekly",
        target_count=1,
    )
    s2 = runner.run_and_persist(
        name="idem",
        strategies=[BuyAndHoldBenchmark(symbol="NVDA", asset_kind="stock")],
        universe=universe,
        start=base + timedelta(days=14),
        end=base + timedelta(days=28),
        frequency="weekly",
        target_count=1,
    )
    # s2 overwrites s1, so there should be exactly one row.
    with db.session_scope() as s:
        n = s.query(runner.BacktestRun).filter(runner.BacktestRun.name == "idem").count()
        assert n == 1


def test_latest_run_summary_returns_persisted(isolated_dbs):
    base = datetime(2024, 1, 1, tzinfo=timezone.utc)
    bars = {base + timedelta(days=d): 100.0 + d for d in range(60)}
    _seed("stock", "NVDA", bars)
    universe = Universe.from_symbols([("NVDA", "stock")])
    runner.run_and_persist(
        name="lookup",
        strategies=[BuyAndHoldBenchmark(symbol="NVDA", asset_kind="stock")],
        universe=universe,
        start=base + timedelta(days=14),
        end=base + timedelta(days=28),
        frequency="weekly",
        target_count=1,
    )
    got = runner.latest_run_summary("lookup")
    assert got is not None
    assert got.metrics_by_strategy


def test_latest_run_summary_missing_returns_none(isolated_dbs):
    assert runner.latest_run_summary("never_run") is None
