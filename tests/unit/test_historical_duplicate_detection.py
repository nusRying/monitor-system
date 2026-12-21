"""Pin down the duplicate-timestamp detection: a timestamp that
appears in two manifests is a duplicate; one that appears in only
one manifest is not.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from monitor.research.historical import coverage, local_store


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


def _insert_manifest_with_bars(asset, *, n_bars, start_day):
    start = datetime(2024, 1, 1, tzinfo=timezone.utc)
    end = start + timedelta(days=n_bars - 1)
    ds_id = local_store.insert_manifest(
        provider="yahoo",
        asset_kind="stock",
        asset=asset,
        data_kind="ohlcv",
        requested_start=start,
        requested_end=end,
        actual_start=start,
        actual_end=end,
        observation_count=n_bars,
        payload_rows=[(i,) for i in range(n_bars)],
    )
    bars = []
    for i in range(n_bars):
        cur = start + timedelta(days=i)
        bars.append((cur, 100.0, 105.0, 95.0, 102.0, 1e6, None))
    local_store.insert_ohlcv_bars(
        ds_id, asset_kind="stock", asset=asset, source="yahoo", bars=bars
    )
    return ds_id


def test_duplicate_detection_with_two_manifests(isolated_db):
    """Same bar in two manifests is flagged."""
    _insert_manifest_with_bars("NVDA", n_bars=10, start_day=1)
    _insert_manifest_with_bars("NVDA", n_bars=10, start_day=1)
    manifests = local_store.get_manifests(
        asset="NVDA", asset_kind="stock", data_kind="ohlcv"
    )
    assert len(manifests) == 2
    dups = coverage._duplicate_timestamps(manifests)
    assert len(dups) == 10  # all 10 dates appear in both manifests


def test_duplicate_detection_with_single_manifest(isolated_db):
    """A single manifest has no duplicates."""
    _insert_manifest_with_bars("NVDA", n_bars=10, start_day=1)
    manifests = local_store.get_manifests(
        asset="NVDA", asset_kind="stock", data_kind="ohlcv"
    )
    assert len(manifests) == 1
    assert coverage._duplicate_timestamps(manifests) == []


def test_coverage_report_no_duplicates_for_single_manifest(isolated_db):
    _insert_manifest_with_bars("NVDA", n_bars=10, start_day=1)
    r = coverage.coverage_for(asset_kind="stock", asset="NVDA")
    assert r.duplicated_timestamps == []
