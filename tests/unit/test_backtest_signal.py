"""Tests for the backtest signal layer (no network).

We seed the historical SQLite DB with hand-built bars + filings and
verify that the signal layer reads only data ``<= as_of``.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from monitor.research.backtest import signal
from monitor.research.historical import local_store


@pytest.fixture()
def isolated_db(tmp_path, monkeypatch):
    monkeypatch.setenv("MONITOR_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("MONITOR_LOG_DIR", str(tmp_path))
    from monitor.core.config import get_settings
    get_settings.cache_clear()
    local_store.close_historical_db()
    local_store._connections.clear()
    db_path = tmp_path / "historical.sqlite"
    local_store.init_historical_db(db_path)
    yield db_path
    local_store.close_historical_db(db_path)
    local_store._connections.clear()


def _seed_ohlcv(asset_kind: str, asset: str, bars: list):
    """bars: list of (datetime, close)."""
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
    payloads = []
    for ts, close in bars:
        payloads.append((ts, close, close, close, close, 1e6, None))
    local_store.insert_ohlcv_bars(
        ds_id, asset_kind=asset_kind, asset=asset,
        source="yahoo", bars=payloads,
    )


def _seed_fundamentals(asset: str, filings: list):
    """filings: list of (concept, period_end, filed_at, value)."""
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


def test_bars_as_of_excludes_future(isolated_db):
    """A bar dated after as_of must not appear in the as_of slice."""
    bars = [
        (datetime(2024, 1, 1, tzinfo=timezone.utc), 100.0),
        (datetime(2024, 2, 1, tzinfo=timezone.utc), 110.0),
        (datetime(2024, 3, 1, tzinfo=timezone.utc), 120.0),
        (datetime(2024, 4, 1, tzinfo=timezone.utc), 130.0),  # future
    ]
    _seed_ohlcv("stock", "NVDA", bars)
    as_of = datetime(2024, 3, 15, tzinfo=timezone.utc)
    rows = local_store.get_ohlcv_as_of(
        asset_kind="stock", asset="NVDA", as_of=as_of,
    )
    assert len(rows) == 3
    assert rows[-1][0] == "2024-03-01T00:00:00+00:00"


def test_momentum_3m_return(isolated_db):
    """3m return measured from the as_of date minus 90 days to as_of."""
    bars = [
        (datetime(2024, 1, 1, tzinfo=timezone.utc), 100.0),
        (datetime(2024, 4, 1, tzinfo=timezone.utc), 150.0),
    ]
    _seed_ohlcv("stock", "AAPL", bars)
    as_of = datetime(2024, 4, 1, tzinfo=timezone.utc)
    r = signal.momentum_3m_return(
        asset_kind="stock", asset="AAPL", as_of=as_of,
    )
    # 150 / 100 - 1 = 0.5
    assert r == pytest.approx(0.5)


def test_momentum_3m_return_no_future_leakage(isolated_db):
    """Even when a future bar exists, the return uses only as_of bars."""
    bars = [
        (datetime(2024, 1, 1, tzinfo=timezone.utc), 100.0),
        (datetime(2024, 4, 1, tzinfo=timezone.utc), 150.0),
        (datetime(2024, 7, 1, tzinfo=timezone.utc), 999.0),  # future
    ]
    _seed_ohlcv("stock", "AAPL", bars)
    as_of = datetime(2024, 4, 1, tzinfo=timezone.utc)
    r = signal.momentum_3m_return(
        asset_kind="stock", asset="AAPL", as_of=as_of,
    )
    assert r == pytest.approx(0.5)


def test_momentum_empty_returns_none(isolated_db):
    r = signal.momentum_3m_return(
        asset_kind="stock", asset="BADSYM", as_of=datetime.now(timezone.utc),
    )
    assert r is None


def test_filings_count_as_of(isolated_db):
    filings = [
        ("Revenues",
         datetime(2022, 12, 31, tzinfo=timezone.utc),
         datetime(2023, 2, 15, tzinfo=timezone.utc),
         30e9),
        ("Revenues",
         datetime(2023, 12, 31, tzinfo=timezone.utc),
         datetime(2024, 2, 15, tzinfo=timezone.utc),
         40e9),
        ("Revenues",
         datetime(2024, 12, 31, tzinfo=timezone.utc),
         datetime(2025, 2, 15, tzinfo=timezone.utc),
         50e9),
    ]
    _seed_fundamentals("NVDA", filings)
    n = signal.count_filings_as_of(
        asset="NVDA", as_of=datetime(2024, 6, 1, tzinfo=timezone.utc),
        concept="Revenues",
    )
    # Only 2 filings visible at as_of=2024-06-01.
    assert n == 2


def test_latest_price(isolated_db):
    bars = [
        (datetime(2024, 1, 1, tzinfo=timezone.utc), 100.0),
        (datetime(2024, 2, 1, tzinfo=timezone.utc), 110.0),
    ]
    _seed_ohlcv("stock", "AAPL", bars)
    p = signal.latest_price(
        asset_kind="stock", asset="AAPL",
        as_of=datetime(2024, 1, 15, tzinfo=timezone.utc),
    )
    assert p == 100.0
