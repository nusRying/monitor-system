"""Tests for ``run_comparison_windows`` (no network)."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from monitor.research.backtest import runner, stats
from monitor.research.backtest.runner import WindowSpec
from monitor.research.backtest.strategies import (
    BuyAndHoldBenchmark,
    TopKByScore,
    Universe,
)
from monitor.research.historical import local_store
from monitor.storage import database as db


@pytest.fixture()
def isolated_dbs(tmp_path, monkeypatch):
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


def test_run_comparison_windows_runs_each_strategy_per_window(isolated_dbs):
    base = datetime(2024, 1, 1, tzinfo=timezone.utc)
    bars = {base + timedelta(days=d): 100.0 + d for d in range(120)}
    for sym in ("NVDA", "SPY"):
        _seed("stock" if sym == "NVDA" else "etf", sym, bars)
    universe = Universe.from_symbols([("NVDA", "stock"), ("SPY", "etf")])
    windows = [
        WindowSpec(label="w1", start=base + timedelta(days=14),
                   end=base + timedelta(days=42)),
        WindowSpec(label="w2", start=base + timedelta(days=49),
                   end=base + timedelta(days=77)),
    ]
    summary = runner.run_comparison_windows(
        name="multiwin_test",
        strategies=[TopKByScore(), BuyAndHoldBenchmark(symbol="SPY", asset_kind="etf")],
        universe=universe,
        windows=windows,
        frequency="weekly",
        target_count=1,
        n_bootstrap=50,
    )
    assert len(summary.windows) == 2
    # 2 unique strategies (TopKByScore + BuyAndHold supplied; default
    # baseline dedups by name).
    assert len(summary.per_window_returns) == 2
    # Every strategy ran every window.
    for strat_name, wdict in summary.per_window_returns.items():
        assert set(wdict) == {"w1", "w2"}
    # Aggregate has the same strategies.
    assert set(summary.aggregate) == {"TopKByScore", "BuyAndHold"}
    # Deflated Sharpe dict has expected keys.
    assert "observed_sharpe" in summary.deflated_sharpe
    assert summary.deflated_sharpe["n_trials"] == 4  # 2 strategies x 2 windows


def test_run_comparison_windows_significance_against_baseline(isolated_dbs):
    """The paired-bootstrap CI and t-test are computed for each
    strategy vs the supplied baseline."""
    base = datetime(2024, 1, 1, tzinfo=timezone.utc)
    bars = {base + timedelta(days=d): 100.0 + d for d in range(120)}
    for sym in ("NVDA", "SPY"):
        _seed("stock" if sym == "NVDA" else "etf", sym, bars)
    universe = Universe.from_symbols([("NVDA", "stock"), ("SPY", "etf")])
    windows = [
        WindowSpec(label="w1", start=base + timedelta(days=14),
                   end=base + timedelta(days=42)),
        WindowSpec(label="w2", start=base + timedelta(days=49),
                   end=base + timedelta(days=77)),
    ]
    summary = runner.run_comparison_windows(
        name="significance_test",
        strategies=[TopKByScore()],
        universe=universe,
        windows=windows,
        frequency="weekly",
        target_count=1,
        n_bootstrap=50,
    )
    # The default baseline is BuyAndHold SPY.
    assert "BuyAndHold" in summary.paired_bootstrap
    assert "TopKByScore" in summary.paired_bootstrap["BuyAndHold"]
    ci = summary.paired_bootstrap["BuyAndHold"]["TopKByScore"]
    assert ci.metric_name == "sharpe"
    assert ci.n_bootstrap == 50
    # T-test paired entry exists.
    assert "TopKByScore" in summary.paired_t_test["BuyAndHold"]
